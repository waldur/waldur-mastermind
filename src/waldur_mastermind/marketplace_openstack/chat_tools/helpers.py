import logging
import math
import re
import uuid as uuid_module
from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db import models as django_models
from django.urls import reverse

from waldur_core.configuration import config
from waldur_core.core.enums import CoreStates
from waldur_core.core.models import SshPublicKey
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import check_pat_permission, get_scope_ids
from waldur_core.structure.models import Customer, Project
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.marketplace import billing_mode
from waldur_mastermind.marketplace.catalog.models import Offering, Plan
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    BillingTypes,
    OfferingStates,
)
from waldur_mastermind.marketplace.orders.models import Order
from waldur_mastermind.marketplace.orders.views import OrderViewSet
from waldur_mastermind.marketplace.permissions import has_project_permission
from waldur_openstack.models import Flavor, Image, SecurityGroup, SubNet, Tenant

logger = logging.getLogger(__name__)


def get_project(
    access: AccessContext, project_uuid: str = "", project_name: str = ""
) -> Project:
    """Resolve a Project the caller can access by UUID or name.

    Pass at least one of ``project_uuid`` or ``project_name``. UUID is
    preferred when both are given. Raises ``ValueError`` with a friendly
    message when nothing matches or the user has no access; the caller
    catches this and shapes a ``validation_error`` response.

    Splits the legacy hybrid behaviour (one ``project_uuid`` arg that
    quietly accepted UUID-or-name) into explicit args, matching the
    marketplace tool convention.
    """
    project_uuid = (project_uuid or "").strip()
    project_name = (project_name or "").strip()

    if not project_uuid and not project_name:
        raise ValueError("Pass at least one of project_uuid or project_name.")

    accessible = access.scope(Project.objects.all())

    if project_uuid:
        try:
            uuid_obj = uuid_module.UUID(project_uuid)
        except (ValueError, AttributeError, TypeError):
            raise ValueError(f"Invalid UUID: {project_uuid}") from None
        project = accessible.filter(uuid=uuid_obj).first()
    else:
        # name__iexact preserves the existing matching semantics — VM
        # creation demands an exact match (no fuzzy LLM-side fallback)
        # since wrong project means resources land in the wrong tenant.
        project = accessible.filter(name__iexact=project_name).first()

    if not project:
        ref = project_uuid or project_name
        raise ValueError(
            f"Project '{ref}' not found or you don't have access. "
            "Call plan_vm to see the projects you can deploy into."
        )

    # An early, friendlier refusal; submit_order applies the full order checks.
    if not has_project_permission(access.request, PermissionEnum.CREATE_ORDER, project):
        raise PermissionDenied(
            f"You don't have permission to create resources in project '{project.name}'. "
            "Contact your project administrator to request access."
        )

    return project


class MultipleOfferingsAvailable(Exception):
    """Raised when multiple valid offerings exist and the user must choose one."""

    def __init__(self, offerings):
        self.offerings = list(offerings)


def get_offerings(project: Project):
    """Return all valid OpenStack Instance offerings for a project, ordered by specificity.

    Specificity: project-scoped (0) > customer-scoped (1) > global shared (2).
    Only active offerings: the order endpoint refuses a paused one.

    Shared offerings must have at least one non-archived plan (mirrors
    _validate_plan_for_create in marketplace serializers); private offerings
    are accepted without plans, since auto-created per-tenant Instance
    offerings are shared=False, billable=False, and have no plan.
    """
    customer = project.customer
    has_active_plan = Plan.objects.filter(
        offering=django_models.OuterRef("pk"),
        archived=False,
    )
    return (
        Offering.objects.filter(
            type=OPENSTACK_INSTANCE_OFFERING,
            state=OfferingStates.ACTIVE,
            object_id__isnull=False,
            content_type__isnull=False,
        )
        .filter(
            django_models.Q(shared=True)
            | django_models.Q(customer=customer)
            | django_models.Q(project=project)
        )
        .filter(django_models.Q(shared=False) | django_models.Exists(has_active_plan))
        .annotate(
            _specificity=django_models.Case(
                django_models.When(project=project, then=0),
                django_models.When(customer=customer, then=1),
                default=2,
                output_field=django_models.IntegerField(),
            )
        )
        .order_by("_specificity", "name")
    )


def get_offering(user, project: Project, offering_uuid: str = None) -> Offering:
    """Resolve a single OpenStack Instance offering for the project.

    If offering_uuid is given, validates and returns that specific offering.
    If not given and exactly one offering is available, returns it automatically.
    If not given and multiple offerings are available, raises MultipleOfferingsAvailable.
    """
    customer = project.customer
    offerings = get_offerings(project)

    if offering_uuid:
        try:
            uuid_obj = uuid_module.UUID(offering_uuid)
        except (ValueError, AttributeError):
            raise ValueError(f"Invalid offering UUID: {offering_uuid}") from None
        offering = offerings.filter(uuid=uuid_obj).first()
        if not offering:
            raise ValueError(
                "The selected offering is not available for this project. "
                "Please choose a valid offering."
            )
    else:
        all_offerings = list(offerings)
        if not all_offerings:
            # Distinguish "no offering at all" from "shared offering exists
            # but has no plan" (an SP configuration bug) so admins can diagnose.
            shared_without_plan_exists = (
                Offering.objects.filter(
                    type=OPENSTACK_INSTANCE_OFFERING,
                    state=OfferingStates.ACTIVE,
                    object_id__isnull=False,
                    content_type__isnull=False,
                    shared=True,
                )
                .exclude(plans__archived=False)
                .exists()
            )
            if shared_without_plan_exists:
                raise ValueError(
                    "A shared OpenStack Instance offering exists, "
                    "but it has no active plan. Contact your administrator."
                )
            raise ValueError(
                "No OpenStack Instance offering is available for this project. "
                "Contact your administrator to set up an OpenStack offering."
            )
        if len(all_offerings) > 1:
            # Filter out shared offerings restricted by org groups before presenting
            # the list to the user, so they only see offerings they can actually use.
            if not user.is_staff:
                all_offerings = [
                    o
                    for o in all_offerings
                    if not (
                        o.shared
                        and o.organization_groups.exists()
                        and not customer.organization_groups.filter(
                            id__in=o.organization_groups.all()
                        ).exists()
                    )
                ]
            if not all_offerings:
                raise ValueError(
                    "No OpenStack Instance offering is available for this project. "
                    "Contact your administrator to set up an OpenStack offering."
                )
            if len(all_offerings) > 1:
                raise MultipleOfferingsAvailable(all_offerings)
        offering = all_offerings[0]

    # Shared offerings may be restricted by organization groups.
    # Staff users bypass this check (matches check_public_offering_permission logic).
    if offering.shared and not user.is_staff:
        if offering.organization_groups.exists():
            if not customer.organization_groups.filter(
                id__in=offering.organization_groups.all()
            ).exists():
                raise ValueError(
                    "This offering is not available for ordering "
                    "due to organization group restrictions."
                )

    return offering


def resolve_flavor(tenant: Tenant, flavor_query: str) -> Flavor:
    """Resolve flavor by exact or partial name match within the tenant.

    Strips parenthetical descriptions LLM might append, e.g.:
    - "m1.small (1 vCPU, 2GB RAM)" → "m1.small"
    - "tempest2 (small flavor)" → "tempest2"
    """
    # Strip parenthetical descriptions LLM might append
    if "(" in flavor_query:
        flavor_query = flavor_query[: flavor_query.index("(")].strip()

    # Try exact match first
    flavor = Flavor.objects.filter(tenants=tenant, name__iexact=flavor_query).first()
    if not flavor:
        # Try partial match, prefer shortest name (closest match)
        flavor = (
            Flavor.objects.filter(tenants=tenant, name__icontains=flavor_query)
            .order_by(django_models.functions.Length("name"))
            .first()
        )

    if not flavor:
        available = list(
            Flavor.objects.filter(tenants=tenant).values_list("name", flat=True)
        )
        raise ValueError(
            f"Flavor '{flavor_query}' not found. "
            f"Available flavors: {', '.join(available) or 'none'}"
        )
    return flavor


def resolve_image(tenant: Tenant, image_query: str) -> Image:
    """Resolve image by exact or partial name match within the tenant.

    Strips parenthetical descriptions or extra text LLM might append, e.g.:
    - "Ubuntu 22.04 (Long Term Support)" → "Ubuntu 22.04"
    - "ubuntu22.04 LTS" → "ubuntu22.04"
    """
    # Strip parenthetical descriptions LLM might append
    if "(" in image_query:
        image_query = image_query[: image_query.index("(")].strip()

    # Strip common suffixes LLM might append
    common_suffixes = [" LTS", " stable", " latest", " server", " desktop"]
    for suffix in common_suffixes:
        if image_query.endswith(suffix):
            image_query = image_query[: -len(suffix)].strip()
            break

    # Try exact match first
    image = Image.objects.filter(tenants=tenant, name__iexact=image_query).first()
    if not image:
        # Try partial match, prefer shortest name (closest match)
        image = (
            Image.objects.filter(tenants=tenant, name__icontains=image_query)
            .order_by(django_models.functions.Length("name"))
            .first()
        )

    if not image:
        available = list(
            Image.objects.filter(tenants=tenant).values_list("name", flat=True)
        )
        raise ValueError(
            f"Image '{image_query}' not found. "
            f"Available images: {', '.join(available) or 'none'}"
        )
    return image


def validate_flavor_image(flavor: Flavor, image: Image, arguments: dict):
    """Check RAM and disk compatibility between flavor, image, and volume size.

    Mirrors the checks performed by OpenStackInstanceCreateSerializer inside
    quotas_validate.  Tenant-level quota limits (cores / RAM / storage)
    are not checked here — they surface as provisioning errors if exceeded.
    """
    if image.min_ram and flavor.ram < image.min_ram:
        raise ValueError(
            f"Flavor '{flavor.name}' has {flavor.ram} MiB RAM, but image "
            f"'{image.name}' requires at least {image.min_ram} MiB."
        )

    system_volume_size = (
        arguments["system_volume_size"] * 1024
        if arguments.get("system_volume_size")
        else max(image.min_disk, 1024)
    )
    if image.min_disk and system_volume_size < image.min_disk:
        raise ValueError(
            f"System volume size ({system_volume_size} MiB) is smaller than "
            f"image '{image.name}' minimum disk requirement ({image.min_disk} MiB)."
        )


def resolve_subnet(tenant: Tenant, network_uuid=None) -> SubNet:
    """Resolve subnet by network UUID, or pick the first available in the tenant."""
    if network_uuid and network_uuid != "default":
        try:
            uuid_obj = uuid_module.UUID(network_uuid)
        except (ValueError, AttributeError):
            raise ValueError(f"Invalid network UUID: {network_uuid}") from None

        subnet = (
            SubNet.objects.filter(
                tenant=tenant, network__uuid=uuid_obj, state=CoreStates.OK
            )
            .order_by("created", "id")
            .first()
        )
        if not subnet:
            raise ValueError(f"Network '{network_uuid}' not found or has no subnets.")
        return subnet

    subnet = (
        SubNet.objects.filter(tenant=tenant, state=CoreStates.OK)
        .order_by("created", "id")
        .first()
    )
    if not subnet:
        raise ValueError("No available networks in this tenant.")
    return subnet


def resolve_ssh_key(user, key_name=None) -> SshPublicKey | None:
    """Resolve an SSH key owned by the current user, by name."""
    if not key_name:
        return None

    key = SshPublicKey.objects.filter(user=user, name=key_name).first()
    if not key:
        raise ValueError(
            f"SSH key '{key_name}' not found. Only your own SSH keys can be used."
        )
    return key


def resolve_security_groups(tenant: Tenant, group_names: list) -> list:
    """Resolve security groups by name within the tenant."""
    if not group_names:
        return []

    # Single query for all requested groups (case-insensitive)
    lower_names = {name.lower(): name for name in group_names}
    groups = list(
        SecurityGroup.objects.filter(
            tenant=tenant,
            name__iregex=r"^(%s)$" % "|".join(re.escape(n) for n in lower_names),
            state=CoreStates.OK,
        )
    )

    found = {sg.name.lower() for sg in groups}
    missing = [orig for lower, orig in lower_names.items() if lower not in found]
    if missing:
        raise ValueError(
            "Security group(s) not found in this tenant: %s" % ", ".join(missing)
        )

    # Return in the order requested
    by_lower = {sg.name.lower(): sg for sg in groups}
    return [by_lower[name.lower()] for name in group_names]


def build_order_attributes(
    arguments, flavor: Flavor, image: Image, subnet: SubNet, ssh_key, security_groups
) -> dict:
    """Assemble the order attributes dict with API URLs for the processor chain."""
    attributes = {
        "name": arguments["name"],
        "flavor": reverse("openstack-flavor-detail", kwargs={"uuid": flavor.uuid}),
        "image": reverse("openstack-image-detail", kwargs={"uuid": image.uuid}),
        "ports": [
            {"subnet": reverse("openstack-subnet-detail", kwargs={"uuid": subnet.uuid})}
        ],
        "system_volume_size": (
            arguments["system_volume_size"] * 1024
            if arguments.get("system_volume_size")
            else max(image.min_disk, 1024)
        ),
    }

    if ssh_key:
        attributes["ssh_public_key"] = reverse(
            "sshpublickey-detail", kwargs={"uuid": ssh_key.uuid}
        )

    if security_groups:
        attributes["security_groups"] = [
            {"url": reverse("openstack-sgp-detail", kwargs={"uuid": sg.uuid})}
            for sg in security_groups
        ]

    if arguments.get("user_data"):
        user_data = arguments["user_data"]
        if len(user_data) > 65535:
            raise ValueError("user_data exceeds maximum size of 65535 characters.")
        attributes["user_data"] = user_data

    return attributes


def get_plan(offering: Offering):
    """The first non-archived plan with room for another resource.

    The order endpoint refuses a plan whose limit is reached. When every plan
    is full, the first one is returned so that the order reports why.
    """
    plans = Plan.objects.filter(offering=offering, archived=False)
    return next((plan for plan in plans if plan.is_active), plans.first())


def submit_order(
    access: AccessContext,
    project: Project,
    offering: Offering,
    plan: Plan | None,
    attributes: dict,
) -> Order:
    """Order the VM through the order endpoint's checks and serializer.

    They apply CREATE_ORDER, the offering's role restriction, terms of
    service, organization groups and the tenant's quotas. Raises DRF
    ValidationError or PermissionDenied.
    """
    data = {
        "project": reverse("project-detail", kwargs={"uuid": project.uuid.hex}),
        "offering": reverse(
            "marketplace-public-offering-detail", kwargs={"uuid": offering.uuid.hex}
        ),
        "attributes": attributes,
    }
    if plan:
        data["plan"] = reverse(
            "marketplace-public-offering-plan-detail",
            kwargs={"uuid": offering.uuid.hex, "plan_uuid": plan.uuid.hex},
        )
    request = access.as_request("post", data)
    view = OrderViewSet()
    view.request = request
    view.format_kwarg = None
    view.action = "create"
    view.kwargs = {}
    view.check_permissions(request)
    serializer = view.get_serializer(data=data)
    serializer.is_valid(raise_exception=True)
    view.perform_create(serializer)
    order = serializer.instance

    logger.info(
        "VM creation order submitted",
        extra={
            "user_id": access.user.id,
            "order_uuid": str(order.uuid),
            "project_uuid": str(project.uuid),
            "offering_uuid": str(offering.uuid),
        },
    )
    return order


def format_vm_form(name: str, project: Project, tenant: Tenant) -> dict:
    """Format a VM configuration form with available options."""
    flavors = [
        {
            "name": f.name,
            "cores": f.cores,
            "ram": f.ram,
        }
        for f in Flavor.objects.filter(tenants=tenant).order_by("cores", "ram")
    ]

    images = [
        {
            "name": i.name,
            "min_disk": i.min_disk,
            "min_ram": i.min_ram,
        }
        for i in Image.objects.filter(tenants=tenant).order_by("name")
    ]

    return {
        "type": "success",
        "summary": "VM configuration form ready",
        "ui_component": "vm_order",
        "ui_data": {
            "name": name,
            "status": "form",
            "project": project.name,
            "organization": project.customer.name,
            "project_uuid": str(project.uuid),
            "flavors": flavors,
            "images": images,
        },
    }


def format_vm_offering_form(name: str, project: Project, offerings) -> dict:
    """Format an offering selection form when multiple offerings are available."""
    return {
        "type": "success",
        "summary": "Multiple offerings available — please select one",
        "ui_component": "vm_order",
        "ui_data": {
            "name": name,
            "status": "offering_form",
            "project": project.name,
            "organization": project.customer.name,
            "project_uuid": str(project.uuid),
            "offerings": [{"uuid": str(o.uuid), "name": o.name} for o in offerings],
        },
    }


def flavor_display(flavor: Flavor) -> str:
    ram_gb = flavor.ram / 1024  # Convert MiB to GB
    return f"{flavor.name} ({flavor.cores} vCPU, {ram_gb:.0f}GB RAM)"


# Every order attribute and the card field that shows it. A preview must
# show everything that gets ordered: an attribute missing here is a part of
# the order the user confirms without seeing it.
PREVIEWED_ATTRIBUTES = {
    "name": "name",
    "flavor": "flavor",
    "image": "image",
    "ports": "network",
    "system_volume_size": "system_volume_size",
    "ssh_public_key": "ssh_key_name",
    "security_groups": "security_groups",
    "user_data": "user_data",
}

USER_DATA_EXCERPT_LINES = 10
USER_DATA_EXCERPT_CHARS = 500


def user_data_excerpt(user_data: str) -> str:
    """The start of a cloud-init script, for the card to show folded."""
    lines = user_data.splitlines()
    excerpt = "\n".join(lines[:USER_DATA_EXCERPT_LINES])[:USER_DATA_EXCERPT_CHARS]
    return excerpt if excerpt == user_data else f"{excerpt}\n…"


def subnet_display(subnet: SubNet) -> str:
    name = f"{subnet.network.name} / {subnet.name}"
    return f"{name} ({subnet.cidr})" if subnet.cidr else name


def money(value) -> str:
    """A price in plain notation: two decimals, more only when it has them."""
    value = Decimal(value)
    cents = value.quantize(Decimal("0.01"))
    return f"{cents if cents == value else value.normalize():f}"


def component_price_display(
    plan_component, effective: billing_mode.EffectiveComponent, currency, period
) -> str:
    """What one plan component costs, as it is billed under the plan.

    A fixed component costs its amount times its unit price every period;
    the others cost their unit price per unit used, per unit of limit, once,
    or on a plan switch.
    """
    name = plan_component.component.name
    price = plan_component.price
    unit = effective.measured_unit or "unit"
    billing_type = effective.billing_type
    if billing_type == BillingTypes.FIXED:
        amount = plan_component.amount
        total = money(price * amount)
        return f"{name}: {amount} × {money(price)} = {total} {currency} {period}"
    if billing_type == BillingTypes.USAGE:
        return f"{name}: {money(price)} {currency} per {unit} used"
    if billing_type == BillingTypes.LIMIT:
        return f"{name}: {money(price)} {currency} per {unit} of limit"
    if billing_type == BillingTypes.ONE_TIME:
        return f"{name}: {money(price)} {currency} once"
    return f"{name}: {money(price)} {currency} on plan switch"


def price_display(plan: Plan | None) -> tuple[str, list[str]]:
    """The plan's price per period, and what each priced component costs."""
    currency = config.CURRENCY_NAME or "EUR"
    if plan is None:
        return "No charge", []
    period = plan.get_unit_display().lower()
    resolved = billing_mode.resolve_plan(plan)
    components = []
    for plan_component in plan.components.select_related("component"):
        if not plan_component.price:
            continue
        effective = resolved.get(
            plan_component.component.type
        ) or billing_mode.resolve_component(plan_component.component, plan)
        components.append(
            component_price_display(plan_component, effective, currency, period)
        )
    return f"{money(plan.unit_price)} {currency} {period}", components


def preview_fields(
    project: Project,
    offering: Offering,
    plan: Plan | None,
    flavor: Flavor,
    image: Image,
    subnet: SubNet,
    ssh_key: SshPublicKey | None,
    security_groups: list,
    attributes: dict,
    show_prices: bool = True,
) -> dict:
    """The vm_order card fields: everything the order will contain.

    Built from the resolved objects behind ``attributes``, one card field per
    attribute (PREVIEWED_ATTRIBUTES), plus where it is ordered and its price.
    """
    fields = {
        "name": attributes["name"],
        "flavor": flavor_display(flavor),
        "image": image.name,
        "network": subnet_display(subnet),
        # Stored in MiB; the card shows GB.
        "system_volume_size": math.ceil(attributes["system_volume_size"] / 1024),
        "project": project.name,
        "organization": project.customer.name,
        "project_uuid": str(project.uuid),
        "offering": offering.name,
        # Every field is present, empty when unset: each card is complete on
        # its own and never borrows a value from another preview.
        "ssh_key_name": ssh_key.name if ssh_key else None,
        "security_groups": [group.name for group in security_groups],
        "has_user_data": False,
        "user_data": None,
        "user_data_excerpt": None,
        "price": None,
        "price_components": [],
    }
    if attributes.get("user_data"):
        # A script that runs as root on the VM: shown in full, flagged.
        fields["has_user_data"] = True
        fields["user_data"] = attributes["user_data"]
        fields["user_data_excerpt"] = user_data_excerpt(attributes["user_data"])
    if show_prices:
        fields["price"], fields["price_components"] = price_display(plan)
    return fields


NOT_CONFIRMABLE = (
    "This preview can be confirmed only in an AI assistant chat conversation."
)


# The fields of a vm_order preview card, every one always present (empty
# when unset), besides confirmation_token, which only the live frame has.
PREVIEW_CARD_FIELDS = (
    "preview_id",
    "status",
    "name",
    "flavor",
    "image",
    "network",
    "system_volume_size",
    "project",
    "organization",
    "project_uuid",
    "offering",
    "ssh_key_name",
    "security_groups",
    "has_user_data",
    "user_data",
    "user_data_excerpt",
    "price",
    "price_components",
    "confirmation_expires_at",
    "message",
)


def format_vm_preview(
    fields: dict,
    preview_id: str,
    confirmation_token: str | None = None,
    expires_at=None,
) -> dict:
    """The preview card the user confirms.

    ``preview_id`` identifies the card (it is no secret: it is stored with
    the message). The token is for the client to send back with the user's
    confirmation; it travels in ui_data only, which the model never reads.
    Without one (outside a chat thread) the card says it can't be confirmed.
    """
    ui_data = {
        **fields,
        "preview_id": preview_id,
        "status": "preview",
        "confirmation_token": confirmation_token,
        "confirmation_expires_at": expires_at.isoformat() if expires_at else None,
        "message": None if confirmation_token else NOT_CONFIRMABLE,
    }
    return {
        "type": "success",
        "summary": (
            "VM preview rendered. STOP — the user confirms it with the "
            "preview's Create button; you cannot create the VM yourself."
        ),
        "ui_component": "vm_order",
        "ui_data": ui_data,
    }


def format_vm_success(order: Order, fields: dict) -> dict:
    """The card for the order placed from a confirmed preview."""
    name = order.attributes.get("name", "")
    return {
        "type": "success",
        "summary": f"VM creation order {order.uuid.hex} submitted successfully",
        "ui_component": "vm_order",
        "ui_data": {
            **fields,
            "order_id": str(order.uuid),
            "name": name,
            "status": "success",
            "message": f"VM '{name}' order created successfully. Your VM will be provisioned once approved.",
        },
    }


PLAN_CHANGED = (
    "The offering or its prices changed since the preview. "
    "Ask the assistant to prepare the preview again."
)


def plan_prices(plan: Plan | None) -> dict | None:
    """The plan's prices, compared at confirmation with those stored with
    the preview, so that an order is refused if they changed since."""
    if plan is None:
        return None
    return {
        "unit": plan.unit,
        "unit_price": str(plan.unit_price),
        "billing_mode": plan.billing_mode,
        "components": sorted(
            [component.component.type, str(component.price), component.amount]
            for component in plan.components.select_related("component")
        ),
    }


def planned_order(
    project: Project,
    offering: Offering,
    plan: Plan | None,
    attributes: dict,
    fields: dict,
) -> dict:
    """The order a preview shows, as stored until the user confirms it."""
    return {
        "project": project.uuid.hex,
        "offering": offering.uuid.hex,
        "plan": plan.uuid.hex if plan else None,
        "prices": plan_prices(plan),
        "attributes": attributes,
        "preview": fields,
    }


def place_planned_order(access: AccessContext, planned: dict) -> Order:
    """Place exactly the order the user confirmed.

    Rechecks what may have changed since the preview: the caller's access to
    the project and CREATE_ORDER there, that the offering is still available
    to it, and that the plan still exists at the same prices. submit_order
    then applies the order endpoint's checks to the stored attributes.
    Raises ValueError, PermissionDenied or DRF errors.
    """
    project = get_project(access, project_uuid=planned["project"])
    offering = get_offering(access.user, project, offering_uuid=planned["offering"])
    if planned["plan"]:
        plan = Plan.objects.filter(
            offering=offering, uuid=planned["plan"], archived=False
        ).first()
        if plan is None:
            raise ValueError(PLAN_CHANGED)
    else:
        plan = None
        # The offering was free at preview time; ordering under a plan now
        # would charge the user something the preview didn't show.
        if Plan.objects.filter(offering=offering, archived=False).exists():
            raise ValueError(PLAN_CHANGED)
    if plan_prices(plan) != planned["prices"]:
        raise ValueError(PLAN_CHANGED)
    return submit_order(access, project, offering, plan, planned["attributes"])


def format_vm_error(message: str) -> dict:
    """Format a VM creation validation error response.

    Uses type='validation_error' to distinguish user-facing validation
    errors (which should be displayed) from internal system errors
    (which should be hidden and only logged).
    """
    return {
        "type": "validation_error",
        "error": message,
        "summary": f"Failed to create VM: {message}",
        "ui_component": "vm_order",
        "ui_data": {
            "order_id": "",
            "name": "",
            "status": "error",
            "error": message,
        },
    }


_MAX_PLAN_VM_OPTIONS = 20


def list_compatible_projects(access: AccessContext, limit: int = 50) -> list[dict]:
    """Return projects where the caller can create a VM as plain data.

    The caller holds ORDER.CREATE on the project or its organization, and
    the project has at least one active OpenStack Instance offering whose
    tenant has flavors and images synced.
    """
    user = access.user
    if not check_pat_permission(access.request, PermissionEnum.CREATE_ORDER):
        return []
    accessible = access.scope(Project.objects.all())

    if not user.is_staff:
        project_ids = get_scope_ids(
            user,
            ContentType.objects.get_for_model(Project),
            permission=PermissionEnum.CREATE_ORDER,
        )
        customer_ids = get_scope_ids(
            user,
            ContentType.objects.get_for_model(Customer),
            permission=PermissionEnum.CREATE_ORDER,
        )
        accessible = accessible.filter(
            django_models.Q(id__in=project_ids)
            | django_models.Q(customer_id__in=customer_ids)
        )

    tenant_ct = ContentType.objects.get_for_model(Tenant)
    vm_offerings = (
        Offering.objects.filter(
            type=OPENSTACK_INSTANCE_OFFERING,
            state=OfferingStates.ACTIVE,
            content_type=tenant_ct,
        )
        .filter(
            django_models.Q(shared=True)
            | django_models.Q(customer_id=django_models.OuterRef("customer_id"))
            | django_models.Q(project_id=django_models.OuterRef("id"))
        )
        .filter(
            django_models.Exists(
                Flavor.objects.filter(tenants__id=django_models.OuterRef("object_id"))
            )
        )
        .filter(
            django_models.Exists(
                Image.objects.filter(tenants__id=django_models.OuterRef("object_id"))
            )
        )
    )
    accessible = accessible.annotate(
        _has_vm_offering=django_models.Exists(vm_offerings)
    ).filter(_has_vm_offering=True)

    queryset = (
        accessible.select_related("customer")
        .only("uuid", "name", "customer__name")
        .order_by("name")
    )

    return [
        {
            "uuid": str(p.uuid),
            "name": p.name,
            "organization": p.customer.name if p.customer else "",
        }
        for p in queryset[:limit]
    ]


def format_needs_project(projects: list[dict]) -> dict:
    """ask_user_form asking the user which project to deploy in."""
    if not projects:
        message = "No projects with a usable VM offering. Contact your administrator."
        return {
            "type": "validation_error",
            "summary": message,
            "ui_component": "markdown",
            "ui_data": {"c": message},
        }

    options = [
        {
            "id": f"q0o{i}",
            "label": p["name"],
            "description": p["organization"],
            "value": p["uuid"],
        }
        for i, p in enumerate(projects[:_MAX_PLAN_VM_OPTIONS])
    ]
    return {
        "type": "success",
        "summary": (
            "Project picker form rendered. STOP — wait for the user's "
            "reply. Do NOT call another tool (no ask_user, no plan_vm) "
            "until they respond."
        ),
        "ui_component": "ask_user_form",
        "ui_data": {
            "questions": [
                {
                    "id": "q0",
                    "header": "Project",
                    "question": "Which project should the VM be created in?",
                    "options": options,
                    "multiSelect": False,
                    "allowFreeText": False,
                }
            ],
        },
    }


def format_needs_offering(offerings: list[dict]) -> dict:
    """ask_user_form asking which offering (provider) to use."""
    options = [
        {"id": f"q0o{i}", "label": o["name"], "value": o["uuid"]}
        for i, o in enumerate(offerings[:_MAX_PLAN_VM_OPTIONS])
    ]
    return {
        "type": "success",
        "summary": (
            "Offering picker form rendered. STOP — wait for the user's "
            "reply. Do NOT call another tool until they respond."
        ),
        "ui_component": "ask_user_form",
        "ui_data": {
            "questions": [
                {
                    "id": "q0",
                    "header": "Offering",
                    "question": "Which offering (provider) should be used?",
                    "options": options,
                    "multiSelect": False,
                    "allowFreeText": False,
                }
            ],
        },
    }


def format_needs_config(
    flavors: list[dict], images: list[dict], missing: tuple[str, ...]
) -> dict:
    """ask_user_form for whichever of flavor/image is missing.

    `missing` is a subset of {"flavor", "image"}. If both are missing we
    ask both as a 2-question form; otherwise one question.
    """
    questions: list[dict] = []
    if "flavor" in missing:
        q_idx = len(questions)
        flavor_options = [
            {
                "id": f"q{q_idx}o{i}",
                "label": f["name"],
                "description": (
                    f"{f.get('cores', '?')} vCPU, {(f.get('ram', 0) / 1024):.0f}GB RAM"
                ),
                "value": f["name"],
            }
            for i, f in enumerate(flavors[:_MAX_PLAN_VM_OPTIONS])
        ]
        questions.append(
            {
                "id": f"q{q_idx}",
                "header": "Flavor",
                "question": "Which flavor (size) should the VM use?",
                "options": flavor_options,
                "multiSelect": False,
                "allowFreeText": False,
            }
        )
    if "image" in missing:
        q_idx = len(questions)
        image_options = [
            {"id": f"q{q_idx}o{i}", "label": img["name"], "value": img["name"]}
            for i, img in enumerate(images[:_MAX_PLAN_VM_OPTIONS])
        ]
        questions.append(
            {
                "id": f"q{q_idx}",
                "header": "Image",
                "question": "Which OS image should the VM use?",
                "options": image_options,
                "multiSelect": False,
                "allowFreeText": False,
            }
        )
    return {
        "type": "success",
        "summary": (
            "Configuration form rendered ("
            + " and ".join(missing)
            + "). STOP — wait for the user's reply. Do NOT call another "
            "tool until they respond."
        ),
        "ui_component": "ask_user_form",
        "ui_data": {"questions": questions},
    }


def format_needs_name() -> dict:
    """ask_user_form free-text question asking for the VM name."""
    return {
        "type": "success",
        "summary": (
            "Name input form rendered. STOP — wait for the user's reply. "
            "Do NOT call another tool until they respond."
        ),
        "ui_component": "ask_user_form",
        "ui_data": {
            "questions": [
                {
                    "id": "q0",
                    "header": "Name",
                    "question": "What should the VM be named?",
                    "multiSelect": False,
                }
            ],
        },
    }
