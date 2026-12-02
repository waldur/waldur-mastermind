import datetime
import logging
import os
import re

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage as storage
from django.db import transaction
from django.db.models import (
    Count,
    Exists,
    F,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
)
from django.db.models.fields import FloatField
from django.db.models.functions import Coalesce
from django.db.models.functions.math import Ceil
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions

from waldur_core.configuration import config
from waldur_core.core import serializers as core_serializers
from waldur_core.core import utils as core_utils
from waldur_core.core.validators import is_potentially_dangerous_regex
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.media import downscale
from waldur_core.permissions import utils as permission_utils
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import (
    get_permissions,
)
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    get_connected_projects,
    get_organization_groups,
)
from waldur_mastermind.marketplace import attribute_types, plugins
from waldur_mastermind.marketplace import (
    signals as marketplace_signals,
)
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.utils import (
    validate_component_precision_is_supported,
)

logger = logging.getLogger(__name__)


def create_screenshot_thumbnail(screenshot):
    """Create a thumbnail for a screenshot, fitting THUMBNAIL_SIZE.

    When downscaling leaves the image as it is -- it fits and has no EXIF, or it is
    animated, above the decode limit or unreadable -- the thumbnail is a copy of the
    screenshot: the offering pages render the thumbnail alone, with no fallback.
    """
    width, height = map(int, config.THUMBNAIL_SIZE.split("x"))
    with storage.open(screenshot.image.name, "rb") as fh:
        content = fh.read()
    if not content:
        return

    name = os.path.basename(screenshot.image.name)
    thumbnail = downscale.downscale_image(content, max_size=(width, height))
    if thumbnail != content:
        # The output may be another format than the upload (a BMP becomes a PNG),
        # so the name takes the extension of what was written.
        extension = downscale.guess_image_extension(thumbnail)
        name = f"{os.path.splitext(name)[0]}.{extension}"
    screenshot.thumbnail.save(name, ContentFile(thumbnail), save=True)


def get_service_provider_info(source):
    try:
        resource = resources_models.Resource.objects.get(scope=source)
        customer = resource.offering.customer
        service_provider = getattr(customer, "serviceprovider", None)

        return {
            "service_provider_name": customer.name,
            "service_provider_uuid": (
                "" if not service_provider else service_provider.uuid.hex
            ),
        }
    except resources_models.Resource.DoesNotExist:
        return {}


def get_unique_options(options):
    """Names of the options whose values must be unique across the offering."""
    return [
        name
        for name, option in (options or {}).items()
        if isinstance(option, dict) and option.get("unique")
    ]


def _unique_option_candidates(option, value):
    """Stored forms of a value that count as the same value.

    Attributes are stored as submitted, so an integer option may hold 5 or "5".
    """
    if option.get("type") == "integer":
        try:
            number = int(value)
        except (TypeError, ValueError):
            return [value]
        return [number, str(number)]
    return [value]


# Update orders whose new_options have not been written to the resource yet.
PENDING_UPDATE_ORDER_STATES = (
    OrderStates.PENDING_CONSUMER,
    OrderStates.PENDING_PROVIDER,
    OrderStates.PENDING_PROJECT,
    OrderStates.PENDING_START_DATE,
    OrderStates.EXECUTING,
)


def validate_unique_options(
    offering, options, values, field, exclude_resource=None, exclude_order=None
):
    """Reject option values that another live resource of the offering holds.

    `field` is "attributes" for the order form options and "options" for the
    resource options. A resource counts until it is terminated. That includes
    an ERRED one, which may still exist in the backend; a create order that
    errs before the backend created anything, and a rejected or canceled one,
    terminates its resource and so frees the value.

    For "attributes" the create orders of live resources are checked as well:
    an edited create order copies its attributes onto its resource (see
    copy_order_attributes_to_resource), but orders edited before that did not.
    For "options" the pending update orders of live resources are checked too:
    their new_options are written only when they complete, and until then
    they must reserve the value.

    Callers that write the values must hold a lock on the offering row (see
    lock_offering_for_unique_options), or two requests can both pass.
    """
    if not isinstance(values, dict):
        return
    options = options or {}
    resources = resources_models.Resource.objects.filter(offering=offering).exclude(
        state=ResourceStates.TERMINATED
    )
    orders = orders_models.Order.objects.filter(
        offering=offering, type=OrderTypes.CREATE, resource__in=resources
    )
    update_orders = orders_models.Order.objects.filter(
        offering=offering,
        type=OrderTypes.UPDATE,
        state__in=PENDING_UPDATE_ORDER_STATES,
        resource__in=resources,
    )
    if exclude_resource is not None:
        resources = resources.exclude(pk=exclude_resource.pk)
        orders = orders.exclude(resource=exclude_resource)
        update_orders = update_orders.exclude(resource=exclude_resource)
    if exclude_order is not None:
        orders = orders.exclude(pk=exclude_order.pk)
        update_orders = update_orders.exclude(pk=exclude_order.pk)

    errors = {}
    for name in get_unique_options(options):
        value = values.get(name)
        if value is None or value == "":
            continue
        candidates = _unique_option_candidates(options[name], value)
        query = Q()
        for candidate in candidates:
            query |= Q(**{f"{field}__contains": {name: candidate}})
        taken = resources.filter(query).exists()
        if not taken and field == "attributes":
            taken = orders.filter(query).exists()
        if not taken and field == "options":
            pending = Q()
            for candidate in candidates:
                pending |= Q(attributes__new_options__contains={name: candidate})
            taken = update_orders.filter(pending).exists()
        if taken:
            errors[name] = _(
                "This value is already used by another resource of this offering."
            )
    if errors:
        raise rf_exceptions.ValidationError(errors)


def lock_offering_for_unique_options(offering, *option_sets):
    """Serialise writers of unique option values for one offering.

    Takes a row lock only when one of the option sets has a unique option, so
    offerings without them are not slowed down. Must run inside a transaction.
    """
    if any(get_unique_options(options) for options in option_sets):
        catalog_models.Offering.objects.select_for_update().filter(
            pk=offering.pk
        ).first()


def validate_attributes(attributes, category):
    category_attributes = catalog_models.Attribute.objects.filter(
        section__category=category
    )

    required_attributes = category_attributes.filter(required=True).values_list(
        "key", flat=True
    )

    missing_attributes = set(required_attributes) - set(attributes.keys())
    if missing_attributes:
        raise rf_exceptions.ValidationError(
            {
                "attributes": _(
                    "These attributes are required: %s"
                    % ", ".join(sorted(missing_attributes))
                )
            }
        )

    for attribute in category_attributes:
        value = attributes.get(attribute.key)
        if value is None:
            # Use default attribute value if it is defined
            if attribute.default is not None:
                attributes[attribute.key] = attribute.default
            continue

        validator = attribute_types.get_attribute_type(attribute.type)
        if not validator:
            continue

        try:
            validator.validate(
                value, list(attribute.options.values_list("key", flat=True))
            )
        except ValidationError as e:
            raise rf_exceptions.ValidationError({attribute.key: e.message})


def create_offering_components(offering, custom_components=None):
    fixed_components = plugins.manager.get_components(offering.type)
    category_components = {
        component.type: component
        for component in catalog_models.CategoryComponent.objects.filter(
            category=offering.category
        )
    }

    for component_data in fixed_components:
        catalog_models.OfferingComponent.objects.create(
            offering=offering,
            parent=category_components.get(component_data.type, None),
            # A component the plugin provides is billed the way the plan says.
            billed_per_plan=True,
            **component_data._asdict(),
        )

    if custom_components:
        for component_data in custom_components:
            validate_component_precision_is_supported(
                offering.type, component_data.get("limit_decimal_places")
            )
            catalog_models.OfferingComponent.objects.create(
                offering=offering, **component_data
            )


# Ten years. Dates far enough ahead overflow the calendar.
MAX_EXPIRATION_REMINDER_DAYS = 3650

# Each day on the schedule sends every project member a mail per resource.
MAX_EXPIRATION_REMINDERS = 10


def get_offering_expiration_reminders(plugin_options) -> list[int]:
    """Days before a resource's end date on which an offering with these plugin
    options reminds its users, longest first. Days over the limit are left out.
    Empty when resource_expiration_reminders is unset, invalid or longer than
    MAX_EXPIRATION_REMINDERS: the dashboard and the reminder email fall back to
    their own defaults."""
    reminders = (plugin_options or {}).get("resource_expiration_reminders")
    if not reminders or not isinstance(reminders, list):
        return []
    if len(reminders) > MAX_EXPIRATION_REMINDERS:
        return []
    try:
        days = [int(r) for r in reminders]
    except (TypeError, ValueError):
        return []
    return sorted((d for d in days if d <= MAX_EXPIRATION_REMINDER_DAYS), reverse=True)


def get_offering_costs(invoice_items):
    price = Ceil(F("quantity") * F("unit_price") * 100) / 100
    tax_rate = F("invoice__tax_percent") / 100
    return invoice_items.values("invoice__year", "invoice__month").annotate(
        computed_price=Sum(price, output_field=FloatField()),
        computed_tax=Sum(price * tax_rate, output_field=FloatField()),
    )


def get_offering_customers(offering, active_customers):
    resources = resources_models.Resource.objects.filter(
        offering=offering,
        project__customer__in=active_customers,
    )
    customers_ids = resources.values_list("project__customer_id", flat=True)
    return structure_models.Customer.objects.filter(id__in=customers_ids)


def get_offering_projects(offering):
    related_project_ids = (
        resources_models.Resource.objects.filter(offering=offering)
        .exclude(state=ResourceStates.TERMINATED)
        .values_list("project", flat=True)
        .distinct()
        .order_by()
    )
    related_projects = structure_models.Project.objects.filter(
        id__in=related_project_ids
    )
    return related_projects


def is_user_related_to_offering(offering, user):
    """Whether ``user`` has an offering account on ``offering``, that is,
    holds a role on a project with a non-terminated resource of it: the
    membership offering accounts are created from. A role held only on a
    resource or on one of its resource projects creates no offering account,
    so it does not count here."""
    connected_projects = get_connected_projects(user)
    return (
        resources_models.Resource.objects.filter(
            offering=offering, project__in=connected_projects
        )
        .exclude(state=ResourceStates.TERMINATED)
        .exists()
    )


def get_start_and_end_dates_from_request(request):
    serializer = core_serializers.DateRangeFilterSerializer(data=request.query_params)
    serializer.is_valid(raise_exception=True)
    today = datetime.date.today()
    default_start = datetime.date(year=today.year - 1, month=today.month, day=1)
    start_year, start_month = serializer.validated_data.get(
        "start", (default_start.year, default_start.month)
    )
    end_year, end_month = serializer.validated_data.get(
        "end", (today.year, today.month)
    )
    end = datetime.date(year=end_year, month=end_month, day=1)
    start = datetime.date(year=start_year, month=start_month, day=1)
    return start, end


def get_active_customers(request, view):
    customers = structure_models.Customer.objects.all()
    return structure_filters.AccountingStartDateFilter().filter_queryset(
        request, customers, view
    )


def get_service_provider_resources(service_provider):
    return resources_models.Resource.objects.filter(
        offering__customer=service_provider.customer, offering__shared=True
    ).exclude(state=ResourceStates.TERMINATED)


def get_service_provider_customer_ids(service_provider):
    return (
        get_service_provider_resources(service_provider)
        .values_list("project__customer_id", flat=True)
        .distinct()
    )


def get_service_provider_project_ids(service_provider, offering_ids=None):
    resources = get_service_provider_resources(service_provider)
    if offering_ids is not None:
        resources = resources.filter(offering_id__in=offering_ids)
    return resources.values_list("project_id", flat=True).distinct()


def get_service_provider_user_ids(
    user, service_provider, customer=None, offering_ids=None
):
    """Users with a role in a project that uses the provider's offerings, or
    only ``offering_ids`` among them when given."""
    project_ids = get_service_provider_project_ids(service_provider, offering_ids)
    if customer:
        customer_projects = structure_models.Project.available_objects.filter(
            customer=customer
        ).values_list("id", flat=True)
        project_ids = set(project_ids) & set(customer_projects)
    content_type = ContentType.objects.get_for_model(structure_models.Project)
    qs = UserRole.objects.filter(
        content_type=content_type, object_id__in=project_ids, is_active=True
    )
    if user.is_authenticated and not user.is_staff and not user.is_support:
        qs = qs.filter(user__is_active=True)
    return qs.order_by().values_list("user_id", flat=True).distinct()


def count_customers_number_change(service_provider):
    to_day = timezone.datetime.today().date()
    new_customers = []
    lost_customers = []

    for customer_id in (
        orders_models.Order.objects.filter(
            offering__customer=service_provider.customer,
            type=OrderTypes.CREATE,
            state=OrderStates.DONE,
            created__gte=core_utils.month_start(to_day),
        )
        .order_by()
        .values_list("project__customer_id", flat=True)
        .distinct()
    ):
        if (
            not resources_models.Resource.objects.filter(
                offering__customer=service_provider.customer,
                project__customer_id=customer_id,
                created__lt=core_utils.month_start(to_day),
            )
            .exclude(state=ResourceStates.TERMINATED)
            .exists()
        ):
            new_customers.append(customer_id)

    for customer_id in (
        orders_models.Order.objects.filter(
            offering__customer=service_provider.customer,
            type=OrderTypes.TERMINATE,
            state=OrderStates.DONE,
            created__gte=core_utils.month_start(to_day),
        )
        .order_by()
        .values_list("project__customer_id", flat=True)
        .distinct()
    ):
        if (
            not resources_models.Resource.objects.filter(
                offering__customer=service_provider.customer,
                project__customer=customer_id,
            )
            .exclude(state=ResourceStates.TERMINATED)
            .exists()
        ):
            lost_customers.append(customer_id)

    return len(new_customers) - len(lost_customers)


def count_resources_number_change(service_provider):
    to_day = timezone.datetime.today().date()

    created = (
        orders_models.Order.objects.filter(
            offering__customer=service_provider.customer,
            type=OrderTypes.CREATE,
            state=OrderStates.DONE,
            created__gte=core_utils.month_start(to_day),
        )
        .order_by()
        .values_list("resource", flat=True)
        .distinct()
        .count()
    )

    terminated = (
        orders_models.Order.objects.filter(
            offering__customer=service_provider.customer,
            type=OrderTypes.TERMINATE,
            state=OrderStates.DONE,
            created__gte=core_utils.month_start(to_day),
        )
        .order_by()
        .values_list("resource", flat=True)
        .distinct()
        .count()
    )

    return created - terminated


def offering_owns_pricing(offering: catalog_models.Offering) -> bool:
    """Whether plans and prices belong to this offering rather than to its parent.

    A child offering is an implementation detail of its parent — the OpenStack
    per-tenant Instance and Volume offerings are the case in point: they carry no
    components of their own, and both ordering and the API resolve the parent's
    plans anyway. Plans, prices, quotas and discounts have nothing to act on
    there, so the surfaces that manage them are refused rather than silently
    ignored.

    Being non-billable is a separate matter and deliberately not covered here: a
    top-level offering that is not invoiced still needs a plan of its own, since
    activation requires one (see offering_has_plans) and there is no parent to
    inherit it from.
    """
    return offering.parent_id is None


def get_plans_available_for_user(
    user, offering, allowed_customer_uuid=None, without_parents_plan=False
):
    if without_parents_plan:
        qs = offering.plans.all()
    else:
        qs = (offering.parent or offering).plans.all()

    if user.is_anonymous:
        qs = qs.filter(organization_groups__isnull=True)
    elif user.is_staff or user.is_support:
        pass
    elif allowed_customer_uuid:
        qs = qs.filter(
            Q(organization_groups__isnull=True)
            | Q(organization_groups__in=get_organization_groups(user))
        ).filter_for_customer(allowed_customer_uuid)
    else:
        qs = qs.filter(
            Q(organization_groups__isnull=True)
            | Q(organization_groups__in=get_organization_groups(user))
        )

    return _with_plan_serialization_hints(qs)


def _with_plan_serialization_hints(qs):
    """Preload what BasePlanSerializer reads for every plan.

    Six of its method fields iterate ``plan.components.all()`` and dereference
    ``component``, and ``get_resources_count`` counts resources per plan, so
    without this the cost grows with plans x components.

    This belongs on the plan queryset rather than on the offering queryset:
    callers reach plans through this helper, which applies its own
    ``.filter()`` for organization groups, and a filter discards any prefetch
    cache built further up.
    """
    resources_count = (
        resources_models.Resource.objects.filter(plan=OuterRef("pk"))
        .order_by()
        .values("plan")
        .annotate(total=Count("*"))
        .values("total")
    )
    return qs.prefetch_related(
        Prefetch(
            "components",
            queryset=catalog_models.PlanComponent.objects.select_related("component"),
        ),
        "organization_groups",
    ).annotate(
        # Subquery yields NULL when a plan has no resources; the .count() this
        # replaces yielded 0.
        resources_count=Coalesce(Subquery(resources_count), 0),
    )


# Who administers an offering: a role on the offering itself, its organization,
# or that organization's service provider. A customer without a service provider
# record fails that last path, which the traversal skips.
OFFERING_ADMIN_SOURCES = ["*", "customer", "customer.serviceprovider"]


def can_update_offering_in_any_scope(
    request, offering, binding_on_path: bool = False
) -> bool:
    """True if the caller holds UPDATE_OFFERING on the offering, its customer,
    or that customer's service provider.

    ``has_permission`` matches ``UserRole.scope`` exactly and never walks
    ancestors, so all three scopes have to be named: OFFERING.MANAGER holds the
    permission on the offering, CUSTOMER.OWNER on the customer, and
    SERVICE_PROVIDER.MANAGER on the service provider. This is the same set
    ``permission_factory(UPDATE_OFFERING, ["*", "customer",
    "customer.serviceprovider"])`` accepts on ProviderOfferingViewSet.

    Use this where a bool is wanted; ``views.can_update_offering`` is the
    permission_factory-style callable that raises and additionally applies the
    ALLOW_SERVICE_PROVIDER_OFFERING_MANAGEMENT config and a draft-state rule.
    """
    return permission_utils.has_permission_on_any_source(
        request,
        PermissionEnum.UPDATE_OFFERING,
        offering,
        OFFERING_ADMIN_SOURCES,
        binding_on_path=binding_on_path,
    )


@transaction.atomic
def move_offering(
    offering: catalog_models.Offering,
    target_customer: structure_models.Customer,
    current_user=None,
    preserve_permissions=False,
):
    if target_customer.blocked:
        raise rf_exceptions.ValidationError(
            _("Target provider's customer can not be blocked.")
        )

    if offering.customer == target_customer:
        raise rf_exceptions.ValidationError(
            _("Offering is already assigned to the target provider.")
        )

    offering.customer = target_customer
    offering.save(update_fields=["customer"])
    offering.__dict__.pop("service_provider", None)
    marketplace_signals.offering_moved.send(
        sender=catalog_models.Offering, offering=offering
    )

    if not preserve_permissions:
        for permission in get_permissions(offering):
            permission.revoke(
                current_user, reason="Offering moved to different provider"
            )
            logger.info(f"Permission {permission} has been revoked")

    logger.info("Offering %s has been moved to provider %s", offering, target_customer)


VALID_UNIQUENESS_SCOPES = {
    "offering",
    "offering_group",
    "service_provider",
    "service_provider_category",
}


def validate_backend_id_rules(rules):
    """Validate the JSON structure of backend_id_rules. Raises rest_framework ValidationError."""
    if not isinstance(rules, dict):
        raise rf_exceptions.ValidationError(
            {"backend_id_rules": "Must be a JSON object."}
        )

    allowed_keys = {"format", "uniqueness"}
    unknown_keys = set(rules.keys()) - allowed_keys
    if unknown_keys:
        raise rf_exceptions.ValidationError(
            {"backend_id_rules": f"Unknown keys: {', '.join(sorted(unknown_keys))}"}
        )

    if "format" in rules:
        fmt = rules["format"]
        if not isinstance(fmt, dict):
            raise rf_exceptions.ValidationError(
                {"backend_id_rules": "format must be a JSON object."}
            )
        fmt_allowed = {"regex", "description"}
        fmt_unknown = set(fmt.keys()) - fmt_allowed
        if fmt_unknown:
            raise rf_exceptions.ValidationError(
                {
                    "backend_id_rules": f"Unknown keys in format: {', '.join(sorted(fmt_unknown))}"
                }
            )
        regex = fmt.get("regex")
        if regex is not None:
            if not isinstance(regex, str):
                raise rf_exceptions.ValidationError(
                    {"backend_id_rules": "format.regex must be a string."}
                )
            if is_potentially_dangerous_regex(regex):
                raise rf_exceptions.ValidationError(
                    {
                        "backend_id_rules": "format.regex is potentially dangerous (too long or contains nested/adjacent quantifiers)."
                    }
                )
            try:
                re.compile(regex)
            except re.error as e:
                raise rf_exceptions.ValidationError(
                    {
                        "backend_id_rules": f"format.regex is not a valid regular expression: {e}"
                    }
                )

    if "uniqueness" in rules:
        uniq = rules["uniqueness"]
        if not isinstance(uniq, dict):
            raise rf_exceptions.ValidationError(
                {"backend_id_rules": "uniqueness must be a JSON object."}
            )
        uniq_allowed = {"scope", "include_terminated"}
        uniq_unknown = set(uniq.keys()) - uniq_allowed
        if uniq_unknown:
            raise rf_exceptions.ValidationError(
                {
                    "backend_id_rules": f"Unknown keys in uniqueness: {', '.join(sorted(uniq_unknown))}"
                }
            )
        scope = uniq.get("scope")
        if scope is not None and scope not in VALID_UNIQUENESS_SCOPES:
            raise rf_exceptions.ValidationError(
                {
                    "backend_id_rules": f"uniqueness.scope must be one of: {', '.join(sorted(VALID_UNIQUENESS_SCOPES))}"
                }
            )
        include_terminated = uniq.get("include_terminated")
        if include_terminated is not None and not isinstance(include_terminated, bool):
            raise rf_exceptions.ValidationError(
                {"backend_id_rules": "uniqueness.include_terminated must be a boolean."}
            )


def validate_backend_id_format(backend_id, offering):
    """Check backend_id against the offering's format regex. Raises ValidationError if invalid."""
    rules = offering.backend_id_rules or {}
    fmt = rules.get("format", {})
    regex = fmt.get("regex")
    if not regex:
        return

    if is_potentially_dangerous_regex(regex):
        # Skip validation for dangerous patterns
        return

    try:
        if not re.fullmatch(regex, backend_id):
            description = fmt.get("description", f"Must match pattern: {regex}")
            raise rf_exceptions.ValidationError(
                {"backend_id": f"Invalid format. {description}"}
            )
    except re.error:
        # Skip validation for invalid patterns
        return


def validate_backend_id_uniqueness(backend_id, offering, exclude_resource=None):
    """Check backend_id uniqueness per the offering's scope config. Raises ValidationError if not unique."""
    rules = offering.backend_id_rules or {}
    uniq = rules.get("uniqueness", {})
    scope = uniq.get("scope")
    if not scope:
        return

    include_terminated = uniq.get("include_terminated", True)

    queryset = resources_models.Resource.objects.filter(backend_id=backend_id)

    if not include_terminated:
        queryset = queryset.exclude(state=ResourceStates.TERMINATED)

    if scope == "offering":
        queryset = queryset.filter(offering=offering)
    elif scope == "offering_group":
        if offering.backend_id:
            queryset = queryset.filter(offering__backend_id=offering.backend_id)
        else:
            queryset = queryset.filter(offering=offering)
    elif scope == "service_provider":
        queryset = queryset.filter(offering__customer=offering.customer)
    elif scope == "service_provider_category":
        queryset = queryset.filter(
            offering__customer=offering.customer,
            offering__category=offering.category,
        )
    else:
        return

    if exclude_resource is not None:
        queryset = queryset.exclude(pk=exclude_resource.pk)

    if queryset.exists():
        raise rf_exceptions.ValidationError(
            {"backend_id": "This backend_id is already in use."}
        )


def validate_backend_id(backend_id, offering, exclude_resource=None):
    """Run all backend_id validations. Skips if backend_id is empty."""
    if not backend_id:
        return
    validate_backend_id_format(backend_id, offering)
    validate_backend_id_uniqueness(
        backend_id, offering, exclude_resource=exclude_resource
    )


def _live_resource_exists():
    """Scopes whose organization still runs something on the offering.

    A scope survives the termination of the last resource so that
    re-provisioning restores protection without reconfiguration. It must not
    keep reaching the exported allow-list though: an external firewall would go
    on trusting those addresses for a service the organization has stopped
    using.
    """
    return Q(
        Exists(
            resources_models.Resource.objects.filter(
                project__customer_id=OuterRef("access_subnet__customer_id"),
                offering_id=OuterRef("offering_id"),
            ).exclude(state=resources_models.Resource.States.TERMINATED)
        )
    )


def aggregate_access_subnets(offering_uuids=None, include_organization_subnets=False):
    """Collect the access-subnet allow-list for the given offerings.

    ``offering_uuids=None`` means all offerings. Returns a dict with the
    consumer (customer x offering) subnets, the provider-default offering
    subnets, the organization-level subnets of customers owning non-terminated
    resources of the offerings (empty unless ``include_organization_subnets``),
    and ``packed`` — all of the above collapsed into the minimal CIDR list.

    Consumer entries are reported per (customer, offering) pair rather than per
    resource: the list is defined at that grain, so expanding it across every
    resource would multiply the payload without adding information.
    """
    consumer_subnets = (
        catalog_models.AccessSubnetOfferingScope.objects.exclude(
            access_subnet__inet__isnull=True
        )
        .filter(_live_resource_exists())
        .select_related("access_subnet", "access_subnet__customer", "offering")
        .order_by("access_subnet__inet")
    )
    offering_defaults = (
        catalog_models.OfferingAccessSubnet.objects.exclude(inet__isnull=True)
        .select_related("offering")
        .order_by("inet")
    )
    if offering_uuids is not None:
        consumer_subnets = consumer_subnets.filter(offering__uuid__in=offering_uuids)
        offering_defaults = offering_defaults.filter(offering__uuid__in=offering_uuids)

    if include_organization_subnets:
        resources = resources_models.Resource.objects.exclude(
            state=resources_models.Resource.States.TERMINATED
        )
        if offering_uuids is not None:
            resources = resources.filter(offering__uuid__in=offering_uuids)
        customer_ids = resources.values_list(
            "project__customer_id", flat=True
        ).distinct()
        organization_subnets = (
            structure_models.AccessSubnet.objects.exclude(inet__isnull=True)
            # Portal-scoped only, preserving what this flag meant before the
            # two lists merged: "also trust the addresses this organization
            # signs in from". Offering scopes arrive through consumer_subnets.
            .filter(customer_id__in=customer_ids, applies_to_portal=True)
            .select_related("customer")
            .order_by("inet")
        )
    else:
        organization_subnets = structure_models.AccessSubnet.objects.none()

    inets = (
        [scope.access_subnet.inet for scope in consumer_subnets]
        + [subnet.inet for subnet in offering_defaults]
        + [subnet.inet for subnet in organization_subnets]
    )
    packed = [str(network) for network in core_utils.merge_access_subnets(inets)]
    return {
        "consumer_subnets": consumer_subnets,
        "offering_defaults": offering_defaults,
        "organization_subnets": organization_subnets,
        "packed": packed,
    }


def deactivate_active_terms_of_service(offering, exclude=None):
    """Deactivate the offering's currently active ToS so that another one can
    take its place, and return the deactivated configuration (or None).

    Only one ToS per offering may be active (``unique_active_terms_per_offering``),
    so this must run before the replacement is saved as active. The offering
    row is locked until the transaction ends, so concurrent activations on the
    same offering run one after another instead of hitting the constraint.
    """
    catalog_models.Offering.objects.select_for_update().get(pk=offering.pk)
    previous_qs = catalog_models.OfferingTermsOfService.objects.filter(
        offering=offering, is_active=True
    )
    if exclude is not None:
        previous_qs = previous_qs.exclude(pk=exclude.pk)
    previous = previous_qs.first()
    if previous is None:
        return None

    previous.is_active = False
    previous.save(update_fields=["is_active", "modified"])
    return previous


def log_terms_of_service_replaced(previous, new_tos):
    event_logger.emit(
        "Terms of Service version {old_version} of offering {offering_name} has been "
        "deactivated and replaced by version {new_version}.",
        event_type=EventType.TERMS_OF_SERVICE_REPLACED,
        event_context={
            "offering": new_tos.offering,
            "offering_name": new_tos.offering.name,
            "old_version": previous.version,
            "new_version": new_tos.version,
        },
        scopes=[new_tos.offering, new_tos.offering.customer],
    )


def annotate_scope_resource(queryset):
    """Annotate offerings with the marketplace resource sharing their scope.

    An offering may be scoped to an object which is itself backed by a
    marketplace resource: for example, per-tenant offerings for creation of
    instances and volumes are scoped to an OpenStack tenant, and the tenant is
    the scope of a marketplace resource too. Both models keep the scope in the
    same (content_type, object_id) pair, so the resource is resolved with a
    subquery instead of a per-object generic foreign key lookup.

    Offerings without a scope have content_type set to NULL, which never
    matches a scopeless resource, since NULL is not equal to NULL in SQL.
    """
    scope_resources = resources_models.Resource.objects.filter(
        content_type=OuterRef("content_type"), object_id=OuterRef("object_id")
    )
    return queryset.annotate(
        scope_resource_uuid=Subquery(scope_resources.values("uuid")[:1]),
        scope_resource_name=Subquery(scope_resources.values("name")[:1]),
    )
