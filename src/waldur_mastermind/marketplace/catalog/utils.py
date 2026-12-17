import datetime
import os

from django import forms
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage as storage
from django.db.models import (
    Case,
    Count,
    F,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
    When,
)
from django.db.models.fields import FloatField
from django.db.models.functions import Coalesce
from django.db.models.functions.math import Ceil

from waldur_core.configuration import config
from waldur_core.core import serializers as core_serializers
from waldur_core.core import utils as core_utils
from waldur_core.core.validators import parse_expiration_reminders
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.media import downscale
from waldur_core.permissions import utils as permission_utils
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    get_organization_groups,
)
from waldur_mastermind.marketplace import managers, plugins
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import offering_resources, provider_accounts
from waldur_mastermind.marketplace.catalog.limits import (
    validate_component_precision_is_supported,
)
from waldur_mastermind.marketplace.enums import REMOTE_OFFERING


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


def get_offering_expiration_reminders(plugin_options) -> list[int]:
    """The offering's resource_expiration_reminders, read by
    parse_expiration_reminders. Empty when unset or invalid: the dashboard and
    the reminder email then fall back to their own defaults."""
    return parse_expiration_reminders(
        (plugin_options or {}).get("resource_expiration_reminders")
    )


def get_offering_costs(invoice_items):
    price = Ceil(F("quantity") * F("unit_price") * 100) / 100
    tax_rate = F("invoice__tax_percent") / 100
    return invoice_items.values("invoice__year", "invoice__month").annotate(
        computed_price=Sum(price, output_field=FloatField()),
        computed_tax=Sum(price * tax_rate, output_field=FloatField()),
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
    user,
    offering,
    allowed_customer_uuid=None,
    without_parents_plan=False,
    organization_groups=None,
):
    """Plans of ``offering`` the user may see. ``organization_groups``, when
    given, replaces the user's own groups: a token bound to organizations sees
    only the plans of theirs (``pat_catalog.plan_organization_groups``)."""
    if without_parents_plan:
        qs = offering.plans.all()
    else:
        qs = (offering.parent or offering).plans.all()

    if user.is_anonymous:
        return _with_plan_serialization_hints(
            qs.filter(organization_groups__isnull=True)
        )
    if organization_groups is None:
        if user.is_staff or user.is_support:
            return _with_plan_serialization_hints(qs)
        organization_groups = get_organization_groups(user)
    qs = qs.filter(
        Q(organization_groups__isnull=True)
        | Q(organization_groups__in=organization_groups)
    )
    if allowed_customer_uuid:
        qs = qs.filter_for_customer(allowed_customer_uuid)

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
    resources_count = offering_resources.get().plan_resource_count_subquery()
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

    Use this where a bool is wanted; ``permissions.can_update_offering`` is the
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


def _live_resource_exists():
    """Scopes whose organization still runs something on the offering.

    A scope survives the termination of the last resource so that
    re-provisioning restores protection without reconfiguration. It must not
    keep reaching the exported allow-list though: an external firewall would go
    on trusting those addresses for a service the organization has stopped
    using.
    """
    return Q(
        offering_resources.get().live_use_exists(
            OuterRef("access_subnet__customer_id"), OuterRef("offering_id")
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
        customer_ids = offering_resources.get().live_consumer_customer_ids(
            offering_uuids
        )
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
    return offering_resources.get().annotate_scope_resource(queryset)


def collapse_child_offerings(offerings, value):
    """Offerings as a list shows them, given collapse_child_offerings.

    True: each aggregate instead of the child offerings it stands for, as the
    catalog shows them. Otherwise: the child offerings, and no aggregates, so
    a client that predates aggregates sees the offerings it always did.
    """
    if forms.NullBooleanField().to_python(value):
        return offerings.exclude_aggregated()
    return offerings.exclude_aggregates()


def list_child_offerings(view, queryset):
    """Apply collapse_child_offerings to a list; a retrieve finds any offering."""
    if getattr(view, "action", None) != "list":
        return queryset
    return collapse_child_offerings(
        queryset, view.request.query_params.get("collapse_child_offerings")
    )


def annotate_aggregated_offering_count(queryset, request):
    """How many child offerings each aggregate stands for, as the caller sees them.

    Counted among the offerings the caller could order, narrowed to the
    organization and project the catalog is showing (allowed_customer_uuid,
    project_uuid), so "3 tenants" on an entry means the three its order form
    will offer. Tenants in any state count, erred ones included, except
    terminated ones. Null for an offering that is not an aggregate.
    """
    visible = (
        catalog_models.Offering.objects.all().filter_by_ordering_availability_for_user(
            request.user
        )
    )
    customer_uuid = request.query_params.get("allowed_customer_uuid")
    if customer_uuid and core_utils.is_uuid_like(customer_uuid):
        visible = visible.filter_for_customer(customer_uuid)
    project_uuid = request.query_params.get("project_uuid")
    if project_uuid and core_utils.is_uuid_like(project_uuid):
        visible = visible.filter_for_project(project_uuid)

    children = (
        catalog_models.Offering.objects.filter(
            parent_id=OuterRef("parent_id"),
            type=OuterRef("type"),
            object_id__isnull=False,
            id__in=visible.values("id"),
        )
        # A terminated tenant is not one to create anything in, even while
        # its own offerings are still active (its resource was terminated but
        # the tenant itself not deleted, which is what archives them).
        .exclude(
            offering_resources.get().terminated_scope_exists(
                OuterRef("content_type_id"), OuterRef("object_id")
            )
        )
        .order_by()
        .values("parent_id")
        .annotate(count=Count("id"))
        .values("count")
    )
    return queryset.annotate(
        aggregated_offering_count=Case(
            When(
                managers.AGGREGATE,
                then=Coalesce(Subquery(children), 0),
            ),
            default=None,
            output_field=IntegerField(),
        )
    )


# Terms of Service are terms of use: they bind the people who use a resource,
# its project team, and are asked of them before they get access. Ordering or
# changing a resource is not use, so nothing refuses those for want of
# consent, to anyone.
#
# The offerings whose access waits on consent, where the terms are asked:
# - with service_provider_can_create_offering_user, Waldur creates the user's
#   account of the offering, and the provider sees the account
#   (accounts.utils.filter_offering_users_queryset_by_consent) only once the
#   user has accepted the terms;
# - a remote offering pushes a project member to the remote team only once
#   they have accepted them (marketplace_remote.utils.get_consent_gated_offerings).
ACCESS_WAITS_ON_CONSENT_Q = Q(
    plugin_options__service_provider_can_create_offering_user=True
) | Q(type=REMOTE_OFFERING)


def offering_access_waits_on_consent(offering) -> bool:
    """:data:`ACCESS_WAITS_ON_CONSENT_Q` for one offering."""
    return offering.type == REMOTE_OFFERING or bool(
        offering.plugin_options.get("service_provider_can_create_offering_user")
    )


def offerings_used_by_user_q(user) -> Q:
    """The offerings ``user`` holds an account of, or that have a live resource
    in a project the user holds a role on: those whose Terms of Service bind
    the user. Every project role counts; an organization role does not, as
    it manages the projects without using their resources.

    An account alone is not enough: the account of a remote offering, or of
    one whose provider creates accounts only for users who accepted the
    terms, appears only after the user accepted them.
    """
    return Q(id__in=provider_accounts.get().offering_ids_with_account_of(user)) | Q(
        id__in=offering_resources.get().offering_ids_used_in_projects_of(user)
    )
