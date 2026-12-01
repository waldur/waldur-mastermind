import html
import logging
import textwrap
from decimal import Decimal

import yaml
from django.contrib.contenttypes.models import ContentType
from django.template import Context
from django.template.loader import get_template
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions

from waldur_core.configuration import config
from waldur_core.core.utils import format_homeport_link, text2html
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import get_users
from waldur_core.structure.exceptions import ServiceBackendError
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
    OrderTypes,
)
from waldur_mastermind.marketplace.orders.utils import format_limits_list, get_order_url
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


def get_request_link(resource: marketplace_models.Resource):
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


# The OpenStack pickers submit bare backend IDs. Providers often act on the
# ticket from a machine without copy-paste, so the ticket names each resource
# rather than leaving them to retype and cross-check UUIDs.
OPENSTACK_PICKER_OFFERING_TYPES = {
    "select_openstack_tenant": OPENSTACK_TENANT_OFFERING,
    "select_multiple_openstack_tenants": OPENSTACK_TENANT_OFFERING,
    "select_openstack_instance": OPENSTACK_INSTANCE_OFFERING,
    "select_multiple_openstack_instances": OPENSTACK_INSTANCE_OFFERING,
}


def format_openstack_picker_option(order, label, option_type, value):
    backend_ids = value if isinstance(value, list) else [value]
    # Scoped to the ordering customer, as the picker is, so a colliding or
    # crafted ID cannot put another organization's resource name in the ticket.
    names = dict(
        marketplace_models.Resource.objects.filter(
            project__customer_id=order.project.customer_id,
            offering__type=OPENSTACK_PICKER_OFFERING_TYPES[option_type],
            backend_id__in=[backend_id for backend_id in backend_ids if backend_id],
        ).values_list("backend_id", "name")
    )
    entries = [
        f"{backend_id} ({names[backend_id]})" if backend_id in names else backend_id
        for backend_id in backend_ids
    ]
    if isinstance(value, list):
        return f"{label}:\n" + "\n".join(f"- {entry}" for entry in entries)
    return f"{label}: '{entries[0]}'"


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
    dumped = yaml.dump(
        value,
        Dumper=TicketYamlDumper,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=float("inf"),
    ).rstrip("\n")
    markup = get_desk_markup()
    if markup == DeskMarkup.HTML:
        escaped = html.escape(dumped, quote=False)
        return f"{label}:\n\nnotextile. <pre>\n{escaped}\n</pre>\n"
    if markup == DeskMarkup.ATLASSIAN:
        return f"{label}:\n{{noformat}}\n{dumped}\n{{noformat}}"
    return f"{label}:\n" + textwrap.indent(dumped, "  ")


def format_create_description(order):
    result = []

    if order.type == OrderTypes.RESTORE:
        result.append(
            "This is a restoration request for a previously terminated resource."
        )

    for key in order.offering.options.get("order") or []:
        if key not in order.attributes:
            continue

        label = order.offering.options["options"].get(key, {})
        label_value = label.get("label", key)
        option_type = label.get("type")
        if option_type in OPENSTACK_PICKER_OFFERING_TYPES:
            result.append(
                format_openstack_picker_option(
                    order, label_value, option_type, order.attributes[key]
                )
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
        order.resource.set_state_erred()
        order.resource.save(update_fields=["state"])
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
        order.resource.set_state_erred()
        order.resource.save(update_fields=["state"])
        raise rf_exceptions.ValidationError(
            _(
                "Delete resource process is canceled and issue not created "
                "because a caller is inactive."
            )
        )
    except ServiceBackendError as e:
        issue.delete()
        order.resource.set_state_erred()
        order.resource.save(update_fields=["state"])
        raise rf_exceptions.ValidationError(e)

    ids = marketplace_models.Order.objects.filter(resource=order.resource).values_list(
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
    if plan and plan.unit != marketplace_models.Plan.Units.QUANTITY:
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
