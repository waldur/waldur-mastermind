import copy
import html
import logging
import re
import textwrap
import uuid
from decimal import Decimal

import yaml
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.template import Context
from django.template.loader import get_template
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions

from waldur_core.configuration import config
from waldur_core.core.utils import format_homeport_link, is_uuid_like, text2html
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import get_users
from waldur_core.structure.exceptions import ServiceBackendError
from waldur_mastermind.common import option_types
from waldur_mastermind.common.serializers import (
    OPTION_GROUP_MAIN,
    OPTION_GROUPS,
    RESOURCE_REFERENCE_FIELD_TYPE,
    get_option_group,
    order_by_option_group,
)
from waldur_mastermind.marketplace import billing_mode
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
    OPENSTACK_VOLUME_OFFERING,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders.utils import format_limits_list, get_order_url
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace_k8s.constants import K8S_CLUSTER_CONFIG_FIELD_TYPE
from waldur_mastermind.proposal import models as proposal_models
from waldur_mastermind.support import backend as support_backend
from waldur_mastermind.support import exceptions as support_exceptions
from waldur_mastermind.support import models as support_models
from waldur_mastermind.support import serializers as support_serializers

logger = logging.getLogger(__name__)


def get_order_issue(order):
    order_content_type = ContentType.objects.get_for_model(order)
    return support_models.Issue.objects.get(
        resource_object_id=order.id,
        resource_content_type=order_content_type,
    )


def get_request_link(resource: resources_models.Resource):
    return format_homeport_link(
        "projects/{project_uuid}/support/{request_uuid}/",
        project_uuid=resource.project.uuid,
        request_uuid=resource.uuid,
    )


def format_description(template_name, context):
    template = get_template("marketplace_support/" + template_name + ".txt")
    return template.template.render(Context(context, autoescape=False))


def get_allocating_proposal(order):
    """The proposal that granted this order's resource, or None.

    Allocation links each requested resource to the resource it creates, so
    the proposal is found through that link rather than inferred from the
    project. The order author need not be the applicant -- a call can
    attribute its orders to a call manager or a shared mailbox -- so the
    ticket names the applicant separately.
    """
    if not order.resource_id:
        return None
    requested = (
        proposal_models.RequestedResource.objects.filter(resource_id=order.resource_id)
        .select_related("proposal__created_by")
        .first()
    )
    return requested.proposal if requested else None


def get_project_team(order):
    """Active project members, for offerings that track team changes.

    Membership tickets are only raised once the project holds a resource of
    the offering, so whoever joined before it -- the whole proposal team, when
    a call allocates -- would otherwise never be reported.
    """
    if not order.offering.plugin_options.get("enable_issues_for_membership_changes"):
        return []
    return list(
        UserRole.objects.filter(
            is_active=True, scope=order.project, user__is_active=True
        )
        .select_related("user", "role")
        .order_by("user__first_name", "user__last_name", "user__username")
    )


# A resource picker (an option type with references_offering_type, such as
# the OpenStack ones) submits bare backend IDs. Providers often act on the
# ticket from a machine without copy-paste, so the ticket names each resource
# rather than leaving them to retype and cross-check UUIDs.
def picked_offering_type(option_type) -> str | None:
    """The offering type of the resources a picker option names; None for an
    option that is no picker."""
    return option_types.by_name(option_type).references_offering_type


def get_picked_resource_names(order, option_type, backend_ids):
    # Scoped to the ordering customer, as the picker is, so a colliding or
    # crafted ID cannot put another organization's resource name in the ticket.
    return dict(
        resources_models.Resource.objects.filter(
            project__customer_id=order.project.customer_id,
            offering__type=picked_offering_type(option_type),
            backend_id__in=[backend_id for backend_id in backend_ids if backend_id],
        ).values_list("backend_id", "name")
    )


def format_picked_resources_option(order, label, option_type, value):
    backend_ids = value if isinstance(value, list) else [value]
    names = get_picked_resource_names(order, option_type, backend_ids)
    entries = [
        f"{backend_id} ({names[backend_id]})" if backend_id in names else backend_id
        for backend_id in backend_ids
    ]
    if isinstance(value, list):
        return f"{label}:\n" + "\n".join(f"- {entry}" for entry in entries)
    return f"{label}: '{entries[0]}'"


def format_resource_reference_option(label, value):
    """A reference to existing resources, one line each, with the names
    Waldur stored when it checked them."""
    entries = []
    for item in value if isinstance(value, list) else [value]:
        if not isinstance(item, dict):
            entries.append(str(item))
            continue
        context = ", ".join(
            part
            for part in (
                item.get("offering_name"),
                item.get("project_name") and f"project {item['project_name']}",
            )
            if part
        )
        # One line per resource, whatever its name holds.
        name = " ".join(str(item.get("name") or item.get("uuid")).split())
        entries.append(
            f"{name} ({context}) {item.get('uuid')}" if context else str(name)
        )
    return f"{label}:\n" + "\n".join(f"- {entry}" for entry in entries)


# Characters YAML treats as line breaks. A string holding one is written
# double-quoted, with the break as an escape, so that no value spans lines.
YAML_LINE_BREAKS = ("\n", "\r", "\x85", "\u2028", "\u2029")


class TicketYamlDumper(yaml.SafeDumper):
    """Writes each value on a single line of the dump.

    A multi-line string in plain or single-quoted style leaves a blank line
    in the dump, and textile ends a block at a blank line, which would split
    the preformatted block in an HTML ticket. Lines are not folded at 80
    columns either, so a long value such as an SSH key stays copyable.
    """

    def represent_str(self, data):
        style = '"' if any(char in data for char in YAML_LINE_BREAKS) else None
        return self.represent_scalar("tag:yaml.org,2002:str", data, style=style)


TicketYamlDumper.add_representer(str, TicketYamlDumper.represent_str)


class DeskMarkup:
    """The markup the operator's desk reads ticket text in."""

    #: Textile, turned into HTML by ``text2html`` (SMAX).
    HTML = "html"
    #: Jira wiki markup.
    ATLASSIAN = "atlassian"
    #: Plain text, shown as written.
    TEXT = "text"


def get_desk_markup():
    backend = support_backend.get_active_backend()
    if backend.message_format == support_backend.SupportedFormat.HTML:
        return DeskMarkup.HTML
    if (
        config.WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE
        == support_backend.SupportBackendType.ATLASSIAN
    ):
        return DeskMarkup.ATLASSIAN
    return DeskMarkup.TEXT


# Characters that end or split a link in one of the desks' syntaxes: Jira's
# [label|url|tip] and {macro}, textile's "label":url.
LINK_LABEL_UNSAFE = str.maketrans({**{char: " " for char in "[]|{}"}, '"': "'"})


def link_label(text):
    """Link text that stays link text in every desk's syntax.

    It often holds a name the customer chose. ``|`` or ``]`` in it would let
    the name point the agent's link elsewhere in Jira, and a line break
    would start a line of its own in any desk.
    """
    return " ".join(str(text).translate(LINK_LABEL_UNSAFE).split())


def format_ticket_link(text, url):
    """A link in the syntax of the operator's desk.

    Jira's ``[text|url]`` is plain text to the others: textile leaves it as
    written, and SMAX then drops the bracketed part, link and all.
    """
    label = link_label(text)
    markup = get_desk_markup()
    if markup == DeskMarkup.HTML:
        return f'"{label}":{url}'
    if markup == DeskMarkup.ATLASSIAN:
        return f"[{label}|{url}]"
    return f"{label}: {url}"


def dump_ticket_yaml(value):
    return yaml.dump(
        value,
        Dumper=TicketYamlDumper,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=float("inf"),
    ).rstrip("\n")


NOFORMAT_TOKEN_RE = re.compile(r"\{(noformat)", re.IGNORECASE)


def escape_noformat(text):
    """``text`` with any ``{noformat}`` token broken by a zero-width space.

    Jira ends a noformat block at the first token, so one in a value the
    customer typed would close the block early and let the rest of it render
    as markup: a forged link, an image.
    """
    return NOFORMAT_TOKEN_RE.sub("{\u200b\\1", text)


def format_structured_option(label, value):
    """A nested option value (a dict or a list, such as a Kubernetes cluster
    configuration) as YAML under its label.

    Its Python repr is one unbroken line of quoted keys that a service desk
    agent cannot read. Each backend gets the YAML in its own preformatted form:

    - HTML (SMAX): a ``notextile.`` block, so that textile neither ends it
      early nor rewrites it. The YAML is escaped here, so a ``</pre>`` in a
      value cannot close the block.
    - Atlassian: a ``{noformat}`` block, as Jira renders descriptions as wiki
      markup, which would collapse the indentation and read ``- `` as bullets.
    - Other text backends: indented under the label.
    """
    dumped = dump_ticket_yaml(value)
    markup = get_desk_markup()
    if markup == DeskMarkup.HTML:
        escaped = html.escape(dumped, quote=False)
        return f"{label}:\n\nnotextile. <pre>\n{escaped}\n</pre>\n"
    if markup == DeskMarkup.ATLASSIAN:
        return f"{label}:\n{{noformat}}\n{escape_noformat(dumped)}\n{{noformat}}"
    return f"{label}:\n" + textwrap.indent(dumped, "  ")


#: Offering plugin option value: the create-order ticket is one YAML document.
TICKET_DESCRIPTION_FORMAT_YAML = "yaml"


def _uuid(instance):
    return instance.uuid.hex


def _site_vpcs(order, site_offering):
    """The order's project's tenants of ``site_offering``, each with the
    Instance and Volume offerings Waldur made for it.

    Only the ordering project's are listed: the ticket goes to the provider of
    the cluster offering, who need not see another organization's tenants.
    """
    vpcs = list(
        resources_models.Resource.objects.filter(
            offering=site_offering, project=order.project
        )
        .exclude(state=resources_models.Resource.States.TERMINATED)
        .order_by("created")
    )
    if not vpcs:
        return []
    # A tenant's own offerings share its scope (the tenant), so they are
    # matched by it without reaching into the OpenStack app.
    derived = {}
    for offering in catalog_models.Offering.objects.filter(
        parent=site_offering,
        project=order.project,
        type__in=(OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING),
    ).exclude(state=catalog_models.Offering.States.ARCHIVED):
        key = (offering.content_type_id, offering.object_id, offering.type)
        derived[key] = {"uuid": _uuid(offering), "name": offering.name}

    result = []
    for vpc in vpcs:
        scope = (vpc.content_type_id, vpc.object_id)
        result.append(
            {
                "uuid": _uuid(vpc),
                "name": vpc.name,
                "backend_id": vpc.backend_id,
                "state": vpc.get_state_display(),
                "url": vpc.get_homeport_link(),
                "instance_offering": derived.get((*scope, OPENSTACK_INSTANCE_OFFERING)),
                "volume_offering": derived.get((*scope, OPENSTACK_VOLUME_OFFERING)),
            }
        )
    return result


#: The order a datacenter's keys are written in: where it runs first, then
#: what runs there. Keys not listed follow, as sent.
DATACENTER_KEY_ORDER = (
    "id",
    "name",
    "openstack_infrastructure",
    "vpc",
    "vpcs",
    "network",
    "subnet",
    "instance_offering",
    "volume_offering",
    "node_groups",
)


def _ordered_datacenter(datacenter):
    ordered = {
        key: datacenter[key] for key in DATACENTER_KEY_ORDER if key in datacenter
    }
    ordered.update(
        (key, value) for key, value in datacenter.items() if key not in ordered
    )
    return ordered


def _resolve_k8s_sites(order, value):
    """A Kubernetes cluster configuration with each datacenter's site named.

    The order holds a site as the UUID of an OpenStack tenant offering, which
    an agent cannot look up from a tenant's page. Each datacenter's
    ``openstack_infrastructure`` gets the offering's name, provider and link,
    and, unless the order names its VPC, the project's VPCs there.
    """
    if not isinstance(value, dict) or not isinstance(value.get("datacenters"), list):
        return value
    value = copy.deepcopy(value)

    def site_key(datacenter):
        """The datacenter's site UUID as hex, or None when it holds none."""
        if not isinstance(datacenter, dict):
            return None
        infrastructure = datacenter.get("openstack_infrastructure")
        site_uuid = (
            infrastructure.get("uuid") if isinstance(infrastructure, dict) else None
        )
        if not isinstance(site_uuid, str) or not is_uuid_like(site_uuid):
            return None
        return uuid.UUID(site_uuid).hex

    customer = order.project.customer
    # Only sites the ordering organization could pick, or has a VPC on, are
    # named: a crafted UUID must not put another organization's private
    # offering in the ticket.
    sites = {
        _uuid(offering): offering
        for offering in catalog_models.Offering.objects.filter(
            Q(
                pk__in=catalog_models.Offering.objects.all()
                .filter_for_customer(customer.uuid.hex)
                .values("pk")
            )
            | Q(
                pk__in=resources_models.Resource.objects.filter(
                    project=order.project
                ).values("offering_id")
            ),
            uuid__in=list(filter(None, map(site_key, value["datacenters"]))),
            type=OPENSTACK_TENANT_OFFERING,
        )
        .select_related("customer")
        .distinct()
    }
    datacenters = []
    for datacenter in value["datacenters"]:
        if not isinstance(datacenter, dict):
            datacenters.append(datacenter)
            continue
        site = sites.get(site_key(datacenter))
        if site is not None:
            # The site's owner is its provider: customer_name says the same.
            datacenter["openstack_infrastructure"] = {
                "uuid": _uuid(site),
                "name": site.name,
                "provider": site.customer.name,
                "url": format_homeport_link(
                    "marketplace-public-offering/{offering_uuid}/",
                    offering_uuid=_uuid(site),
                ),
            }
            # A cluster ordered into the project's VPCs names its own; listing
            # the project's other VPCs there would only blur which one it is.
            if "vpc" not in datacenter:
                datacenter["vpcs"] = _site_vpcs(order, site)
        datacenters.append(_ordered_datacenter(datacenter))
    value["datacenters"] = datacenters
    return value


def _yaml_option_value(order, option_type, value):
    if picked_offering_type(option_type):
        backend_ids = value if isinstance(value, list) else [value]
        names = get_picked_resource_names(order, option_type, backend_ids)
        entries = [
            {"backend_id": backend_id, "name": names.get(backend_id)}
            for backend_id in backend_ids
        ]
        return entries if isinstance(value, list) else entries[0]
    if option_type == K8S_CLUSTER_CONFIG_FIELD_TYPE:
        return _resolve_k8s_sites(order, value)
    return value


def _plan_components(plan):
    """What the plan charges for, as the text ticket's plan details list it:
    each component with its billing type, the amount the plan includes and
    its price."""
    components = []
    for plan_component in plan.components.select_related("component"):
        offering_component = plan_component.component
        if offering_component is None:
            continue
        effective = billing_mode.resolve_component(offering_component, plan)
        components.append(
            {
                "type": offering_component.type,
                "name": offering_component.name,
                "billing_type": effective.billing_type,
                "amount": plan_component.amount,
                "price": f"{plan_component.price}",
            }
        )
    return components


def build_create_ticket_document(order):
    """Everything a create-order ticket says, as one structure.

    Keys are stable identifiers rather than labels, so that the document can
    be read by a person and parsed by the desk's automation alike. Options
    keep the types the order form sent them with.
    """
    resource = order.resource
    project = order.project
    customer = project.customer
    offering = order.offering
    user = order.created_by

    document = {
        "order": {
            "uuid": _uuid(order),
            "type": order.get_type_display(),
            "url": get_order_url(order),
        },
        "resource": resource
        and {
            "uuid": _uuid(resource),
            "name": resource.name,
            "slug": resource.slug,
        },
        "customer": {
            "uuid": _uuid(customer),
            "name": customer.name,
            "slug": customer.slug,
            "registration_code": customer.registration_code,
        },
        "project": {
            "uuid": _uuid(project),
            "name": project.name,
            "slug": project.slug,
        },
        "offering": {
            "uuid": _uuid(offering),
            "name": offering.name,
            "provider": offering.customer.name,
        },
        "plan": order.plan
        and {
            "uuid": _uuid(order.plan),
            "name": order.plan.name,
            "article_code": order.plan.article_code,
            "components": _plan_components(order.plan),
        },
        "created_by": user
        and {
            "full_name": user.full_name,
            "email": user.email,
            "civil_number": user.civil_number,
        },
    }
    if order.type == OrderTypes.RESTORE:
        document["restoration"] = True
    if order.start_date:
        document["start_date"] = order.start_date.isoformat()
    if resource and resource.end_date:
        document["end_date"] = resource.end_date.isoformat()

    proposal = get_allocating_proposal(order)
    if proposal:
        document["proposal"] = {
            "name": proposal.name,
            "url": format_homeport_link(
                "proposals/{proposal_uuid}/", proposal_uuid=_uuid(proposal)
            ),
            "applicant": proposal.created_by
            and {
                "full_name": proposal.created_by.full_name,
                "email": proposal.created_by.email,
            },
        }
    team = get_project_team(order)
    if team:
        document["project_team"] = [
            {
                "full_name": user_role.user.full_name,
                "email": user_role.user.email,
                "username": user_role.user.username,
                "role": user_role.role.name,
            }
            for user_role in team
        ]

    if order.limits:
        components = order.offering.get_limit_components(order.plan)
        document["limits"] = [
            {
                "type": key,
                "name": components[key].name,
                "value": value,
                "unit": components[key].measured_unit,
            }
            for key, value in order.limits.items()
            if key in components
        ]
    if order.cost is not None:
        document["cost"] = f"{order.cost:.2f}"

    option_specs = offering.options.get("options") or {}
    options = {}
    for key in order_by_option_group(option_specs, offering.options.get("order") or []):
        if key in order.attributes:
            option_type = option_specs.get(key, {}).get("type")
            options[key] = _yaml_option_value(order, option_type, order.attributes[key])
    document["options"] = options
    if order.attributes.get("description"):
        document["description"] = order.attributes["description"]
    return document


def format_create_description_as_yaml(order):
    """A create-order ticket as a short header and one YAML document.

    The document goes in the desk's preformatted block, as nested options do
    in the text form.
    """
    resource_name = order.resource.name if order.resource else ""
    user = order.created_by
    header = [
        format_ticket_link("Order", get_order_url(order)),
        f"Request: {order.offering.name}"
        + (f" / {resource_name}" if resource_name else ""),
    ]
    if user:
        header.append(f"Requested by: {user.full_name} ({user.email})")
    block = format_structured_option(
        "Request details", build_create_ticket_document(order)
    )
    return "\n".join(header) + "\n\n" + block


def format_create_description(order):
    if (
        order.offering.plugin_options.get("ticket_description_format")
        == TICKET_DESCRIPTION_FORMAT_YAML
    ):
        return format_create_description_as_yaml(order)

    result = []

    if order.type == OrderTypes.RESTORE:
        result.append(
            "This is a restoration request for a previously terminated resource."
        )

    option_specs = order.offering.options.get("options") or {}
    keys = [
        key
        for key in order_by_option_group(
            option_specs, order.offering.options.get("order") or []
        )
        if key in order.attributes
    ]
    # Group headings only when the offering uses groups beyond the main one,
    # so a ticket of an offering without groups reads as before.
    groups = {get_option_group(option_specs.get(key)) for key in keys}
    show_groups = groups != {OPTION_GROUP_MAIN} and bool(groups)
    group_labels = dict(OPTION_GROUPS)
    current_group = None
    for key in keys:
        group = get_option_group(option_specs.get(key))
        if show_groups and group != current_group:
            result.append(f"\n{group_labels[group]}")
            current_group = group

        label = option_specs.get(key, {})
        label_value = label.get("label", key)
        option_type = label.get("type")
        if picked_offering_type(option_type):
            result.append(
                format_picked_resources_option(
                    order, label_value, option_type, order.attributes[key]
                )
            )
        elif option_type == RESOURCE_REFERENCE_FIELD_TYPE:
            result.append(
                format_resource_reference_option(label_value, order.attributes[key])
            )
        elif isinstance(order.attributes[key], (dict, list)):
            result.append(format_structured_option(label_value, order.attributes[key]))
        else:
            result.append(f"{label_value}: '{order.attributes[key]}'")

    if "description" in order.attributes:
        result.append("\n %s" % order.attributes["description"])

    proposal = get_allocating_proposal(order)
    proposal_url = proposal and format_homeport_link(
        "proposals/{proposal_uuid}/", proposal_uuid=proposal.uuid.hex
    )
    result.append(
        format_description(
            "create_resource_template",
            {
                "order": order,
                "order_url": get_order_url(order),
                "resource": order.resource,
                "proposal": proposal,
                "proposal_url": proposal_url,
                "team": get_project_team(order),
            },
        )
    )

    if order.limits:
        components_map = order.offering.get_limit_components(order.plan)
        for key, value in order.limits.items():
            component = components_map.get(key)
            if component:
                result.append(
                    f"\n{component.name} ({component.type}): {value} {component.measured_unit}"
                )

    # Add total cost (includes prepaid duration multiplier via order.init_cost)
    if order.cost is not None:
        result.append(f"\nTotal cost: {order.cost:.2f}")

    # Add resource, project and customer slugs
    resource = order.resource
    if resource:
        result.append(f"\nResource slug: {resource.slug}")
    if order.project:
        result.append(f"Project slug: {order.project.slug}")
        if order.project.customer:
            result.append(f"Customer slug: {order.project.customer.slug}")

    description = "\n".join(result)

    return description


# Roles to fall back through, most accountable first, when the order names
# nobody who can actually receive a ticket.
CALLER_FALLBACK_PROJECT_ROLES = (
    RoleEnum.PROJECT_MANAGER,
    RoleEnum.PROJECT_ADMIN,
    RoleEnum.PROJECT_MEMBER,
)


def _first_reachable_user(scope, role_name):
    """First user holding ``role_name`` on ``scope`` who has an email.

    Ordered by id so the pick is stable: a project with several managers must
    not hand consecutive tickets to different people. ``get_users`` queries
    through ``User.objects``, which already excludes deactivated users -- an
    inactive caller is refused by the backend anyway.
    """
    return get_users(scope, role_name).exclude(email="").order_by("id").first()


def _reachable(user):
    """The user, if they can actually receive a ticket, else None.

    Unlike ``_first_reachable_user`` this checks ``is_active`` itself:
    ``created_by`` is a plain foreign key, not read through the active
    manager.
    """
    if user and user.is_active and user.email:
        return user
    return None


def resolve_issue_caller(order):
    """Return the person the helpdesk request is raised on behalf of.

    The backend opens the request on behalf of the caller's email address, and
    Waldur addresses its own ticket notifications to them, so it has to be a
    real, reachable person.

    It does not decide who can read the ticket in the customer portal. These
    tickets carry a project and a customer, and
    ``IssueCallerOrRoleFilterBackend`` only lets a caller through on a ticket
    that has neither -- so a caller holding no role on the project gets the
    mail but cannot open the link in it.

    ``order.created_by`` is that person. Whoever placed the order themselves
    is the obvious answer, and an order placed on somebody's behalf carries
    the same field: a call names the author of the orders it places when it
    grants resources (``proposal.utils.resolve_order_author``), so nothing
    here has to know about calls.

    The fallback is for an order whose author cannot receive a ticket -- an
    SSO user provisioned without an email claim, someone deactivated since,
    or one of the automated sweeps that still place orders as a robot.

    Returns None when nobody reachable can be found, so the caller can fail the
    order the same way the other backend failures in ``create_issue`` do.
    """
    # Same reachability test as everyone else: an order placed by someone who
    # has since been deactivated is refused by the backend with
    # SupportUserInactive, which is the failure this resolver exists to avoid.
    caller = _reachable(order.created_by)
    if caller:
        return caller

    project = order.project
    for role_name in CALLER_FALLBACK_PROJECT_ROLES:
        caller = _first_reachable_user(project, role_name)
        if caller:
            return caller

    return _first_reachable_user(project.customer, RoleEnum.CUSTOMER_OWNER)


def create_issue(order, description, summary, confirmation_comment=None):
    order_content_type = ContentType.objects.get_for_model(order)
    active_backend = support_backend.get_active_backend()

    if support_models.Issue.objects.filter(
        resource_object_id=order.id, resource_content_type=order_content_type
    ).exists():
        logger.warning(
            "An issue creating is skipped because an issue for order %s exists already.",
            order.uuid,
        )
        return

    issue_details = active_backend.get_issue_details()

    caller = resolve_issue_caller(order)
    if caller is None:
        # Mirrors the two ServiceBackendError branches below: the resource has
        # to be marked before raising, or create_issue_for_pending_order --
        # which has no exception handling of its own -- leaves it in CREATING
        # for good.
        resources_services.sync_resource_from_backend(
            resource=order.resource, state=ResourceStates.ERRED
        )
        raise rf_exceptions.ValidationError(
            _(
                "Issue is not created because no user with an email address "
                "could be found on project %(project)s to raise it on behalf of."
            )
            % {"project": order.project.name}
        )

    issue_details.update(
        dict(
            caller=caller,
            project=order.project,
            customer=order.project.customer,
            description=description,
            summary=summary,
            resource=order,
        )
    )
    issue_details["summary"] = support_serializers.render_issue_template(
        "ATLASSIAN_SUMMARY_TEMPLATE", "summary", issue_details
    )
    issue_details["description"] = support_serializers.render_issue_template(
        "ATLASSIAN_DESCRIPTION_TEMPLATE", "description", issue_details
    )

    if (
        support_backend.get_active_backend().message_format
        == support_backend.SupportedFormat.HTML
    ):
        issue_details["description"] = text2html(issue_details["description"])

    issue = support_models.Issue.objects.create(**issue_details)
    try:
        active_backend.create_issue(issue)
        issue.refresh_from_db()
    except support_exceptions.SupportUserInactive:
        issue.delete()
        resources_services.sync_resource_from_backend(
            resource=order.resource, state=ResourceStates.ERRED
        )
        raise rf_exceptions.ValidationError(
            _(
                "Delete resource process is canceled and issue not created "
                "because a caller is inactive."
            )
        )
    except ServiceBackendError as e:
        issue.delete()
        resources_services.sync_resource_from_backend(
            resource=order.resource, state=ResourceStates.ERRED
        )
        raise rf_exceptions.ValidationError(e)

    ids = orders_models.Order.objects.filter(resource=order.resource).values_list(
        "id", flat=True
    )
    linked_issues = support_models.Issue.objects.filter(
        resource_object_id__in=ids,
        resource_content_type=order_content_type,
    ).exclude(id=issue.id)
    try:
        active_backend.create_issue_links(issue, list(linked_issues))
    except ServiceBackendError as e:
        logger.exception("Linked issues have not been added: %s", e)

    if confirmation_comment:
        try:
            active_backend.create_confirmation_comment(issue, confirmation_comment)
        except ServiceBackendError as e:
            logger.exception("Unable to create confirmation comment: %s", e)

    if order.attachment:
        try:
            attachment = support_models.Attachment.objects.create(
                issue=issue,
                file=order.attachment,
            )
            active_backend.create_attachment(attachment)
        except Exception as e:
            logger.exception(
                "Unable to attach purchase order for order %s: %s", order.uuid, e
            )

    return issue


def format_update_description(order):
    request_url = get_request_link(order.resource)
    return format_description(
        "update_resource_template",
        {"order": order, "request_url": request_url},
    )


def _quoted_prepaid_total(order):
    """What a quoted limit change charges once for its prepaid components:
    its recorded lines less their volume discounts, a credit negative."""
    total = Decimal("0")
    for line in order.attributes.get("cost_lines") or []:
        try:
            total += Decimal(str(line.get("total") or 0)) - Decimal(
                str(line.get("discount_total") or 0)
            )
        except ArithmeticError:
            continue
    return total


def _format_recurring(order, amount):
    """The estimated change of the cost of the components that are not
    prepaid, per the plan's billing period."""
    plan = order.plan
    if plan and plan.unit != catalog_models.Plan.Units.QUANTITY:
        return f"{amount:+.2f} {plan.get_unit_display().lower()}"
    return f"{amount:+.2f}"


def format_update_limits_description(order):
    offering = order.resource.offering
    request_url = get_request_link(order.resource)
    components_map = offering.get_limit_components(order.resource.plan)
    old_limits = format_limits_list(components_map, order.resource.limits)
    new_limits = format_limits_list(components_map, order.limits)
    context = {
        "order": order,
        "request_url": request_url,
        "old_limits": old_limits,
        "new_limits": new_limits,
    }
    if order.is_quoted_limit_change and order.cost is not None:
        prepaid = _quoted_prepaid_total(order)
        context["cost_change"] = f"{prepaid:.2f}"
        recurring = order.cost - prepaid
        if recurring:
            context["recurring_cost_change"] = _format_recurring(order, recurring)
        context["new_end_date"] = order.attributes.get("new_end_date", "")
    return format_description(
        "update_limits_template",
        context,
    )


def _renewal_volume_discount(order):
    """How the renewal's volume discount reads on the ticket: the amount the
    cost already has taken off, a note when it is only known on the invoice, or
    an empty string when there is none."""
    lines = order.attributes.get("cost_lines") or []
    try:
        amount = sum(
            (Decimal(str(line.get("discount_total") or 0)) for line in lines),
            Decimal("0"),
        )
    except ArithmeticError:
        amount = Decimal("0")
    if amount > 0:
        return f"{amount:.2f}, included in the renewal cost"
    if any(line.get("discount_deferred") for line in lines):
        return "applied on the invoice"
    return ""


def format_renewal_description(order):
    offering = order.resource.offering
    request_url = get_request_link(order.resource)
    components_map = offering.get_limit_components(order.resource.plan)
    old_limits = format_limits_list(
        components_map, order.attributes.get("old_limits", {})
    )
    new_limits = format_limits_list(components_map, order.limits)
    resource = order.resource
    context = {
        "order": order,
        "request_url": request_url,
        "old_limits": old_limits,
        "new_limits": new_limits,
        "extension_months": order.attributes.get("extension_months", "N/A"),
        "old_end_date": order.attributes.get("old_end_date", "N/A"),
        "new_end_date": order.attributes.get("new_end_date", "N/A"),
        "cost": f"{order.cost:.2f}" if order.cost is not None else "N/A",
        "volume_discount": _renewal_volume_discount(order),
        "request_comment": order.request_comment or "",
        "resource_slug": getattr(resource, "slug", ""),
        "project_slug": getattr(order.project, "slug", "") if order.project else "",
        "customer_slug": getattr(order.project.customer, "slug", "")
        if order.project and order.project.customer
        else "",
    }
    return format_description("renewal_template", context)


def format_delete_description(order):
    request_url = get_request_link(order.resource)
    return format_description(
        "terminate_resource_template",
        {"order": order, "request_url": request_url},
    )


def create_issue_about_project_team_changes(project, created_by, summary, description):
    logger.info(
        "Creating issue about project team changes. Project: %s, Created by: %s",
        project.name,
        created_by.username,
    )

    active_backend = support_backend.get_active_backend()
    logger.debug("Using support backend: %s", active_backend.backend_name)

    issue_details = active_backend.get_issue_details()
    logger.debug("Got issue details from backend: %s", issue_details)

    issue_details.update(
        dict(
            caller=created_by,
            project=project,
            customer=project.customer,
            description=description,
            summary=summary,
        )
    )

    if (
        support_backend.get_active_backend().message_format
        == support_backend.SupportedFormat.HTML
    ):
        issue_details["description"] = text2html(issue_details["description"])
        logger.debug("Converted description to HTML format")

    try:
        logger.info(
            "Creating issue with details: %s",
            {k: v for k, v in issue_details.items() if k != "description"},
        )
        issue = support_models.Issue.objects.create(**issue_details)
        logger.info("Created issue object in database with ID: %s", issue.id)

        try:
            active_backend.create_issue(issue)
            logger.info("Successfully created issue in backend system")
            issue.refresh_from_db()
        except support_exceptions.SupportUserInactive:
            logger.error(
                "Failed to create issue - caller %s is inactive in support system",
                created_by.username,
            )
            issue.delete()
            raise rf_exceptions.ValidationError(
                _(
                    "Delete resource process is canceled and issue not created "
                    "because a caller is inactive."
                )
            )
        except ServiceBackendError as e:
            logger.error(
                "Service backend error while creating issue: %s. User: %s, Project: %s",
                str(e),
                created_by.username,
                project.name,
            )
            issue.delete()
            raise rf_exceptions.ValidationError(e)
    except Exception as e:
        logger.exception(
            "Unexpected error while creating issue. User: %s, Project: %s. Error: %s",
            created_by.username,
            project.name,
            str(e),
        )
        raise

    return issue
