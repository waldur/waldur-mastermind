import ipaddress
import logging
from decimal import Decimal
from typing import Any, cast

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import MultipleObjectsReturned, ObjectDoesNotExist
from django.db import DataError, IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from novaclient import exceptions as nova_exceptions
from rest_framework import exceptions

from waldur_core.core import validators as core_validators
from waldur_core.core.enums import CoreStates
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.models import NAME_LENGTH
from waldur_core.structure.backend import ServiceBackend
from waldur_mastermind.marketplace import billing_mode, offering_merge
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import services as catalog_services
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
    OPENSTACK_VOLUME_OFFERING,
    OfferingStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.offering_merge import log as offering_merge_log
from waldur_mastermind.marketplace.offering_merge import models as offering_merge_models
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.resources.utils import (
    get_resource_state,
    import_resource_metadata,
)
from waldur_mastermind.marketplace.usage.models import ComponentUsagePollRecord
from waldur_mastermind.marketplace.usage.utils import import_current_usages
from waldur_mastermind.marketplace_openstack import (
    CORES_TYPE,
    INACTIVE_INSTANCE_STATES,
    RAM_TYPE,
    STORAGE_MODE_DYNAMIC,
    STORAGE_MODE_FIXED,
    STORAGE_TYPE,
)
from waldur_mastermind.marketplace_openstack import models as openstack_billing_models
from waldur_mastermind.marketplace_openstack.options import (
    BillingSource,
    OpenStackPluginOptions,
    OpenStackSecretOptions,
)
from waldur_openstack import (
    executors as openstack_executors,
)
from waldur_openstack import (
    models as openstack_models,
)
from waldur_openstack.backend import OpenStackBackend, OpenStackBackendError
from waldur_openstack.exceptions import (
    OpenStackAuthorizationFailed,
    OpenStackRateLimited,
    OpenStackSessionExpired,
    OpenStackTenantNotFound,
)
from waldur_openstack.session import get_placement_client
from waldur_openstack.utils import (
    is_valid_volume_type_name,
    volume_type_name_to_quota_name,
)

logger = logging.getLogger(__name__)
TenantQuotas = openstack_models.Tenant.Quotas


def get_offering_name_for_instance(tenant):
    return "Virtual machine in %s" % tenant.name


def _get_default_category(flag, title):
    # filter().first(), not get_or_create: a second category flagged as the
    # default must not stop every tenant from getting its offerings.
    category = (
        catalog_models.Category.objects.filter(**{flag: True}).order_by("id").first()
    )
    if category is None:
        category = catalog_models.Category.objects.create(title=title, **{flag: True})
        logger.info("Created default category: %s", category)
    return category


def get_offering_category_for_instance():
    return _get_default_category("default_vm_category", "Virtual machines")


def get_offering_name_for_volume(tenant):
    return "Volume in %s" % tenant.name


def get_offering_category_for_volume():
    return _get_default_category("default_volume_category", "Volumes")


def get_category_and_name_for_offering_type(offering_type, tenant):
    if offering_type == OPENSTACK_INSTANCE_OFFERING:
        category = get_offering_category_for_instance()
        name = get_offering_name_for_instance(tenant)
        return category, name
    elif offering_type == OPENSTACK_VOLUME_OFFERING:
        category = get_offering_category_for_volume()
        name = get_offering_name_for_volume(tenant)
        return category, name


def import_volume_metadata(resource: resources_models.Resource):
    import_resource_metadata(resource)
    volume = cast(openstack_models.Volume, resource.scope)
    metadata = {
        "size": volume.size,
        "instance_uuid": volume.instance.uuid.hex if volume.instance else None,
        "instance_name": volume.instance.name if volume.instance else None,
        "type_name": volume.type.name if volume.type else None,
    }
    resources_services.sync_resource_from_backend(
        resource=resource, merge={"backend_metadata": metadata}
    )


def import_instance_metadata(resource: resources_models.Resource):
    import_resource_metadata(resource)
    instance = cast(openstack_models.Instance, resource.scope)
    metadata = {
        "internal_ips": instance.internal_ips,
        "external_ips": instance.external_ips,
        "flavor_name": instance.flavor_name,
        "image_name": instance.image_name,
    }
    bootable_volume = instance.volumes.filter(bootable=True).first()
    if bootable_volume:
        image = bootable_volume.image
        if bootable_volume.image_name:
            metadata["system_volume_image_name"] = bootable_volume.image_name
        elif image:
            metadata["system_volume_image_name"] = image.name
    resources_services.sync_resource_from_backend(
        resource=resource, merge={"backend_metadata": metadata}
    )


def get_offering(offering_type, scope):
    try:
        return tenant_offerings(offering_type, scope).get()
    except ObjectDoesNotExist:
        logger.warning(
            "Marketplace offering is not found. Scope: %s",
            scope,
        )
    except MultipleObjectsReturned:
        logger.warning(
            "Multiple marketplace offerings are found. Scope: %s",
            scope,
        )


def import_quotas(offering: catalog_models.Offering, source_values):
    storage_mode = OpenStackPluginOptions.of(offering).storage_mode

    result_values = {
        CORES_TYPE: source_values.get(TenantQuotas.vcpu.name, 0),
        RAM_TYPE: source_values.get(TenantQuotas.ram.name, 0),
    }

    if storage_mode == STORAGE_MODE_FIXED:
        result_values[STORAGE_TYPE] = source_values.get(TenantQuotas.storage.name, 0)
    elif storage_mode == STORAGE_MODE_DYNAMIC:
        volume_type_values = {
            k: v for (k, v) in source_values.items() if is_valid_volume_type_name(k)
        }
        result_values.update(volume_type_values)

    return result_values


def _apply_quotas(target: openstack_models.Tenant, quotas: dict[str, int]):
    for name, limit in quotas.items():
        target.set_quota_limit(name, limit)


def compute_usage_values(
    resource: resources_models.Resource, tenant
) -> tuple[dict, list[dict] | None]:
    """Build the ``{component_type: usage}`` dict for a tenant resource.

    Default (``billing_source`` unset or ``"quota"``) sources cores/ram/storage
    from the tenant's flavor-derived Nova quota and Cinder quota usage. With
    ``plugin_options["billing_source"] == "placement"``, cores/ram and
    specialty resource classes (VGPU, PCI_DEVICE, custom) come from Placement
    allocations instead; storage stays on Cinder quota (Placement ``DISK_GB`` is
    ephemeral disk, not Cinder volumes — see ``PLACEMENT_CLASSES_IGNORED``).
    With ``plugin_options["bill_flavor_gpus"]``, the devices server flavors
    request through ``pci_passthrough:alias`` are added, by alias name. A stopped
    server keeps its devices, so they are billed whatever
    ``bill_inactive_instances`` says (see ``released_server_ids``).

    With ``plugin_options["bill_inactive_instances"]`` false, the compute of
    servers that stayed stopped for the whole interval since the previous poll
    is left out in either mode (see ``idle_server_ids``). The servers read are
    returned too, for ``import_usage`` to store once the usage is recorded:
    stored before, a failed recording would let the next poll treat the
    interval as idle.
    """
    quota_usages = import_quotas(resource.offering, tenant.quota_usages)
    options = OpenStackPluginOptions.of(resource.offering)
    billing_source = options.billing_source
    # Only an explicit false turns billing of stopped servers off; unset or a
    # null written outside the API keeps the default of billing everything.
    bill_inactive = options.bill_inactive_instances
    bill_flavor_gpus = options.bill_flavor_gpus

    servers = None
    if not bill_inactive or bill_flavor_gpus:
        try:
            servers = tenant.get_backend().get_tenant_server_compute(tenant)
        except OpenStackBackendError as e:
            # Not knowing which servers run must not cut the bill: charge
            # every server for this tick, as if the option were on.
            logger.warning(
                "Cannot list servers of tenant %s; billing all of them, "
                "without counting their PCI devices: %s",
                tenant,
                e,
            )

    idle_ids: set[str] = set()
    usages = quota_usages
    snapshot = load_server_snapshot(tenant) if servers is not None else {}
    if servers is not None and not bill_inactive:
        idle_ids = idle_server_ids(servers, snapshot)
        # Recomputed from the server list rather than subtracted from Nova's
        # quota usage: a Nova counting usage from Placement already leaves
        # shelved-offloaded servers out of it, and they would be taken off twice.
        usages = {
            **quota_usages,
            **active_server_compute(servers, idle_ids),
        }

    # Zeros are reported only when every source of this poll was read.
    fill_zeros = servers is not None and (
        billing_source == BillingSource.PLACEMENT or bill_flavor_gpus
    )
    if billing_source == BillingSource.PLACEMENT:
        try:
            placement_totals = collect_placement_allocations(
                tenant, excluded_backend_ids=idle_ids
            )
        except OpenStackBackendError as e:
            # A transient Placement outage must not zero the bill: fall back to
            # the quota-derived numbers for this tick. The high-watermark in
            # import_current_usages keeps the monthly peak intact regardless.
            logger.warning(
                "Placement billing source unavailable for tenant %s; "
                "falling back to quota usage: %s",
                tenant,
                e,
            )
            fill_zeros = False
        else:
            usages = merge_placement_usages(quota_usages, placement_totals)

    if bill_flavor_gpus and servers is not None:
        alias_usages = pci_alias_usages(servers, released_server_ids(servers, snapshot))
        if alias_usages is None:
            # Unknown is not zero: leave the devices out so the next poll bills the gap.
            logger.warning(
                "PCI alias requests of servers in tenant %s are unknown; "
                "their PCI devices are not billed in this poll.",
                tenant,
            )
            fill_zeros = False
        else:
            usages = {**usages, **alias_usages}

    if fill_zeros:
        # A component no server holds now (a vGPU only idle servers hold, an
        # unused GPU alias) drops out. Its poll would then stop advancing, and
        # the next one would bill the whole gap: report it as zero.
        zero_types = billing_mode.resolve_for_resource(resource).usage_types
        if billing_source != BillingSource.PLACEMENT or bill_inactive:
            # A component never polled has no gap, and may be one the provider
            # reports by hand. Placement offerings that leave stopped servers
            # out zero those too: a class that appears after an empty poll is
            # then billed from that poll, not for a full first hour.
            zero_types = ComponentUsagePollRecord.objects.filter(
                resource=resource, component__type__in=zero_types
            ).values_list("component__type", flat=True)
        for component_type in zero_types:
            usages.setdefault(component_type, 0)
    return usages, servers


def import_usage(resource: resources_models.Resource):
    tenant = cast(openstack_models.Tenant, resource.scope)

    if not tenant:
        return

    usages, servers = compute_usage_values(resource, tenant)
    has_usage_billing = billing_mode.resolve_for_resource(resource).is_usage_based
    # Update ComponentUsage for billing (monthly peak for LIMIT components,
    # hourly accumulator for USAGE components, both resolved per plan).
    with transaction.atomic():
        accumulated = import_current_usages(
            resource, usages, hourly_accumulation=has_usage_billing
        )
        if (
            servers is not None
            and OpenStackPluginOptions.of(resource.offering).bill_flavor_gpus
        ):
            released_ids = released_server_ids(servers, load_server_snapshot(tenant))
            save_server_usages(servers, released_ids, accumulated)
    if servers is not None:
        save_server_snapshot(tenant, servers)
    # current_usages drives the UI's "right-now consumption" widget. Write
    # the fresh values directly — the ComponentUsage mirror would otherwise
    # latch at the monthly peak or grow with cumulative core-hours, neither
    # of which is the at-a-glance number the user expects.
    resources_services.sync_resource_from_backend(
        resource=resource,
        last_sync=timezone.now(),
        merge={"current_usages": {k: float(v) for k, v in usages.items()}},
    )


def import_limits(resource: resources_models.Resource):
    """
    Import resource quotas as marketplace limits.
    :param resource: Marketplace resource
    """
    tenant = cast(openstack_models.Tenant, resource.scope)

    if not tenant:
        return

    resources_services.sync_resource_from_backend(
        resource=resource,
        limits=import_quotas(resource.offering, tenant.quota_limits),
    )


def tenant_limit_plan_validator(limits: dict):
    """A limit plan bills the tenant quotas, so each one has to be known.

    A tenant ordered under a usage plan may have no limits and run on the
    backend default quotas, which a limit plan would bill as zero. A limit
    of 0 is a real quota and is accepted.
    """
    if limits.get(CORES_TYPE) is None:
        raise exceptions.ValidationError("CPU limit is mandatory.")

    if limits.get(RAM_TYPE) is None:
        raise exceptions.ValidationError("RAM limit is mandatory.")

    if not any(
        value is not None
        for key, value in limits.items()
        if is_valid_volume_type_name(key) or key == STORAGE_TYPE
    ):
        raise exceptions.ValidationError("Storage limit is mandatory.")


def fill_omitted_tenant_limits(
    limits: dict, offering: catalog_models.Offering, limit_types: set[str]
) -> dict:
    """Return limits with omitted limit-billed cores, RAM and storage set to 0.

    An omitted quota is otherwise created with the backend default, which is
    usable but not billed under a limit plan. A component billed by usage
    keeps the backend default. Empty limits are returned as is: a tenant
    ordered without limits keeps the backend default quotas.
    """
    if not limits:
        return limits
    keys = {CORES_TYPE, RAM_TYPE}
    storage_mode = OpenStackPluginOptions.of(offering).storage_mode
    if storage_mode == STORAGE_MODE_FIXED:
        keys.add(STORAGE_TYPE)
    omitted = {key: 0 for key in sorted(keys & limit_types) if limits.get(key) is None}
    return {**limits, **omitted}


def map_limits_to_quotas(limits, offering: catalog_models.Offering, is_create=True):
    options = OpenStackPluginOptions.of(offering)
    quotas = {
        TenantQuotas.vcpu.name: limits.get(CORES_TYPE),
        TenantQuotas.ram.name: limits.get(RAM_TYPE),
    }

    if is_create:
        quotas.update(
            {
                TenantQuotas.instances.name: options.max_instances,
                TenantQuotas.volumes.name: options.max_volumes,
                TenantQuotas.security_group_count.name: options.max_security_groups,
            }
        )

    quotas = {k: v for k, v in quotas.items() if v is not None}

    storage_mode = options.storage_mode
    if storage_mode == STORAGE_MODE_FIXED:
        quotas[TenantQuotas.storage.name] = limits.get(STORAGE_TYPE)
    else:
        # Filter volume-type quotas.
        volume_type_quotas = dict(
            (key, value)
            for (key, value) in limits.items()
            if is_valid_volume_type_name(key) and value is not None
        )

        # Initialize volume type quotas as zero, otherwise they are treated as unlimited
        for volume_type in openstack_models.VolumeType.objects.filter(
            settings=offering.scope
        ):
            volume_type_quotas.setdefault(
                volume_type_name_to_quota_name(volume_type.name), 0
            )
        quotas.update(volume_type_quotas)

        # Common storage quota should be equal to sum of all volume-type quotas.
        quotas["storage"] = ServiceBackend.gb2mb(sum(list(volume_type_quotas.values())))

    # Convert quota value from float to integer because OpenStack API fails otherwise
    return {k: int(v) for k, v in quotas.items() if v is not None}


def update_limits(order: orders_models.Order):
    tenant = cast(openstack_models.Tenant, order.resource.scope)
    backend = tenant.get_backend()
    quotas = map_limits_to_quotas(order.limits, order.offering, is_create=False)
    backend.push_tenant_quotas(tenant, quotas)
    with transaction.atomic():
        _apply_quotas(tenant, quotas)


def import_limits_when_storage_mode_is_switched(resource: resources_models.Resource):
    tenant = cast(openstack_models.Tenant, resource.scope)

    if not tenant:
        return

    storage_mode = OpenStackPluginOptions.of(resource.offering).storage_mode

    raw_limits = tenant.quota_limits
    raw_usages = tenant.quota_usages

    limits = {
        CORES_TYPE: raw_limits.get(TenantQuotas.vcpu.name, 0),
        RAM_TYPE: raw_limits.get(TenantQuotas.ram.name, 0),
    }

    if storage_mode == STORAGE_MODE_FIXED:
        limits[STORAGE_TYPE] = raw_usages.get(TenantQuotas.storage.name, 0)
    elif storage_mode == STORAGE_MODE_DYNAMIC:
        volume_type_limits = {
            k: v for (k, v) in raw_usages.items() if is_valid_volume_type_name(k)
        }
        limits.update(volume_type_limits)

    resources_services.sync_resource_from_backend(resource=resource, limits=limits)


def push_tenant_limits(resource: resources_models.Resource):
    tenant = cast(openstack_models.Tenant, resource.scope)
    backend = tenant.get_backend()
    quotas = map_limits_to_quotas(resource.limits, resource.offering, is_create=False)
    backend.push_tenant_quotas(tenant, quotas)
    with transaction.atomic():
        _apply_quotas(tenant, quotas)


def restore_limits(resource: resources_models.Resource):
    order = (
        orders_models.Order.objects.filter(
            resource=resource,
            type__in=[
                OrderTypes.CREATE,
                OrderTypes.UPDATE,
            ],
        )
        .order_by("-created")
        .first()
    )

    if not order:
        return

    if not isinstance(order.resource.scope, openstack_models.Tenant):
        return

    update_limits(order)


def count_active_resources(offering: catalog_models.Offering) -> int:
    """Number of non-terminated marketplace Resources attached to an offering."""
    return (
        resources_models.Resource.objects.filter(offering=offering)
        .exclude(state=resources_models.Resource.States.TERMINATED)
        .count()
    )


def describe_offering_candidates(
    offerings: list[catalog_models.Offering],
) -> str:
    """Human-readable, operator-facing breakdown of duplicate offerings.

    Emits ``id``, ``name``, lifecycle ``state`` and the count of non-terminated
    resources for each candidate so an operator can tell at a glance which
    offering is in use and which are safe to drop. Used in the self-heal ERROR
    log.
    """
    parts = []
    for offering in sorted(offerings, key=lambda o: o.id):
        parts.append(
            "id=%s name=%r state=%s active_resources=%d total_resources=%d"
            % (
                offering.id,
                offering.name,
                offering.get_state_display(),
                count_active_resources(offering),
                resources_models.Resource.objects.filter(offering=offering).count(),
            )
        )
    return "; ".join(parts)


# Per-tenant offering types that self-heal expects exactly one of per tenant.
PER_TENANT_OFFERING_TYPES = (OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING)

# Maps each per-tenant offering type to the OpenStack resource class it governs,
# so orphan resources (rows with no marketplace Resource) can be counted per type.
_OFFERING_TYPE_TO_RESOURCE_CLASS = {
    OPENSTACK_INSTANCE_OFFERING: openstack_models.Instance,
    OPENSTACK_VOLUME_OFFERING: openstack_models.Volume,
}


def merged_away_offerings():
    """Offerings archived as a source of a completed offering merge.

    The merge engine archives its sources and never deletes them, so they stay
    scoped to their tenant. They no longer stand for it, though: per-tenant
    lookups skip them, so a resolved duplicate is neither reported again nor
    picked or unarchived by self-heal. An undone merge restores the source's
    state and its merge leaves ``done``, so the source counts again; so does a
    source that staff unarchive by hand.
    """
    through = offering_merge_models.OfferingMerge.sources.through
    merged_ids = through.objects.filter(
        offeringmerge__state=offering_merge_models.OfferingMerge.States.DONE
    ).values("offering_id")
    return catalog_models.Offering.objects.filter(
        id__in=merged_ids, state=OfferingStates.ARCHIVED
    )


def tenant_offerings(offering_type, scope):
    """The per-tenant offerings of ``offering_type`` for ``scope``.

    Every offering scoped to the tenant, archived ones included (a deleted
    tenant archives its offerings, and self-heal unarchives them), except the
    duplicates an offering merge has already folded into another one.
    """
    return catalog_models.Offering.objects.filter(
        type=offering_type, scope=scope
    ).exclude(id__in=merged_away_offerings().values("id"))


def collect_duplicate_offering_groups(tenant_id: int | None = None) -> dict:
    """Return ``{(tenant_object_id, offering_type): [offerings]}`` for groups > 1.

    Per-tenant Instance/Volume offerings are always scoped to a Tenant, so the
    ScopeMixin ``object_id`` is the tenant primary key (equal to the ``tenant.id``
    printed by self-heal). Grouping on it avoids loading each generic-FK scope.
    Offerings already merged away are not counted (see
    ``merged_away_offerings``), so a resolved group disappears.
    """
    qs = catalog_models.Offering.objects.filter(
        type__in=PER_TENANT_OFFERING_TYPES,
        object_id__isnull=False,
    ).exclude(id__in=merged_away_offerings().values("id"))
    if tenant_id is not None:
        qs = qs.filter(object_id=tenant_id)
    groups: dict = {}
    for offering in qs:
        key = (offering.object_id, offering.type)
        groups.setdefault(key, []).append(offering)
    return {key: value for key, value in groups.items() if len(value) > 1}


def pick_keeper_offering(
    offerings: list[catalog_models.Offering],
) -> catalog_models.Offering:
    """Choose which offering in a duplicate group to keep.

    Preference order: most non-terminated resources, then an active lifecycle
    state, then the oldest (lowest id) — i.e. the original offering.
    """
    return max(
        offerings,
        key=lambda o: (
            count_active_resources(o),
            o.state == catalog_models.Offering.States.ACTIVE,
            -o.id,
        ),
    )


def count_tenant_orphan_resources(tenant: openstack_models.Tenant, klass) -> int:
    """Number of ``klass`` rows in ``tenant`` with no marketplace Resource.

    These are exactly the orphans self-heal cannot link while the per-tenant
    offering is ambiguous — the user-visible symptom (VMs/volumes missing from
    the marketplace). Same query as ``self_heal_tenant_orphan_resources``.
    """
    content_type = ContentType.objects.get_for_model(klass)
    linked_ids = set(
        resources_models.Resource.objects.filter(content_type=content_type).values_list(
            "object_id", flat=True
        )
    )
    return klass.objects.filter(tenant=tenant).exclude(id__in=linked_ids).count()


def build_duplicate_offering_report(tenant_id: int | None = None) -> list[dict]:
    """Structured, read-only report of tenants with duplicate per-tenant offerings.

    One row per (tenant, offering type) group, each carrying the candidate
    offerings (with the recommended keeper flagged), the tenant/customer
    identity, and the count of orphaned resources of that type. Consumed by the
    staff diagnostics API; mirrors the fields ``describe_offering_candidates``
    formats into a log string.

    A group is resolved with one offering merge (``marketplace.offering_merge``)
    whose target is the keeper and whose sources are all the other offerings of
    the group. Each row therefore also carries what a merge form needs to open
    pre-filled: the keeper and duplicate UUIDs, the mapping suggested by plan
    name and component type, and the blockers and warnings the engine reports
    for that merge. Nothing is written.

    Empty duplicates are sources of the same merge rather than a separate
    clean-up: the engine archives every source and never deletes one, and it
    recomputes the preview under lock before it writes, so a duplicate that
    gained a resource or an order since the preview is refused, not dropped.
    Deleting them is not needed — a merged-away offering is ignored by the
    per-tenant lookups (``merged_away_offerings``) — and could fail on a
    protected reference.
    """
    report = []
    groups = collect_duplicate_offering_groups(tenant_id)
    for (object_id, offering_type), offerings in sorted(groups.items()):
        keeper = pick_keeper_offering(offerings)
        duplicates = sorted(
            (offering for offering in offerings if offering.id != keeper.id),
            key=lambda o: o.id,
        )
        suggested_mapping = offering_merge.suggest_mapping(duplicates, keeper)
        merge_preview = offering_merge.preview_selection(
            duplicates,
            keeper,
            plan_mapping=suggested_mapping["plan_mapping"],
            component_mapping=suggested_mapping["component_mapping"],
        )
        tenant = offerings[0].scope
        tenant_uuid = tenant_name = customer_name = customer_uuid = None
        orphan_count = 0
        if tenant is not None:
            tenant_uuid = getattr(tenant, "uuid", None)
            tenant_name = tenant.name
            project = getattr(tenant, "project", None)
            if project is not None:
                customer_name = project.customer.name
                customer_uuid = project.customer.uuid
            klass = _OFFERING_TYPE_TO_RESOURCE_CLASS.get(offering_type)
            if klass is not None:
                orphan_count = count_tenant_orphan_resources(tenant, klass)
        candidates = [
            {
                "id": offering.id,
                "uuid": offering.uuid,
                "name": offering.name,
                "state": offering.get_state_display(),
                "active_resources": count_active_resources(offering),
                "total_resources": resources_models.Resource.objects.filter(
                    offering=offering
                ).count(),
                "is_recommended_keeper": offering.id == keeper.id,
            }
            for offering in sorted(offerings, key=lambda o: o.id)
        ]
        report.append(
            {
                "tenant_id": object_id,
                "tenant_uuid": tenant_uuid,
                "tenant_name": tenant_name,
                "customer_name": customer_name,
                "customer_uuid": customer_uuid,
                "offering_type": offering_type,
                "recommended_keeper_id": keeper.id,
                "keeper_uuid": keeper.uuid.hex,
                "duplicate_uuids": [duplicate.uuid.hex for duplicate in duplicates],
                "suggested_mapping": suggested_mapping,
                "blockers": merge_preview["blockers"],
                "warnings": merge_preview["warnings"],
                "orphan_count": orphan_count,
                "candidates": candidates,
            }
        )
    return report


# Preview counts that make a duplicate "in use": a merge would move these rows,
# which is a decision for staff, not for self-heal.
_IN_USE_MERGE_COUNTS = (
    f"{resources_models.Resource._meta.label}.offering",
    f"{orders_models.Order._meta.label}.offering",
)


# A merge in one of these states is still being prepared or carried out.
_IN_FLIGHT_MERGE_STATES = (
    offering_merge_models.OfferingMerge.States.DRAFT,
    offering_merge_models.OfferingMerge.States.PREVIEWED,
    offering_merge_models.OfferingMerge.States.QUEUED,
    offering_merge_models.OfferingMerge.States.RUNNING,
    offering_merge_models.OfferingMerge.States.UNDOING,
)


def _merges_naming(offerings):
    """Merges that name any of ``offerings`` as a source or as the target."""
    return offering_merge_models.OfferingMerge.objects.filter(
        Q(sources__in=offerings) | Q(target__in=offerings)
    )


def _is_auto_mergeable(offering: catalog_models.Offering) -> bool:
    """Whether self-heal may merge ``offering`` away on its own.

    Not if it owns a resource or an order of any state (moving them, even
    terminated ones, rewrites billing history), and not if any merge already
    names it, as a source or as the target: staff undid it, the engine
    refused it, or staff are preparing one. Self-heal then leaves the
    offering to staff instead of redoing, retrying or second-guessing it on
    every run.
    """
    return not (
        resources_models.Resource.objects.filter(offering=offering).exists()
        or orders_models.Order.objects.filter(offering=offering).exists()
        or _merges_naming([offering]).exists()
    )


def merge_empty_duplicate_offerings(
    offerings: list[catalog_models.Offering],
) -> list[catalog_models.Offering]:
    """Merge the unused duplicates of a group into its keeper.

    Returns the offerings of the group that are left: the keeper alone when
    every duplicate was merged, the whole group when none was. Duplicates in
    use stay for staff (see :func:`_is_auto_mergeable`), but they do not stop
    the unused ones from being merged.

    The merge is the one staff would run from the duplicate-offerings report
    (keeper, suggested mapping), so it is archived, journalled and can be
    undone the same way. The engine recomputes the preview under lock before
    writing, so a duplicate that gains a resource meanwhile is refused rather
    than merged. Any failure leaves the group as it was; self-heal goes on to
    link orphans either way.
    """
    keeper = pick_keeper_offering(offerings)
    # A duplicate under another customer or project would hand whatever it
    # still carries (offering users, configuration) to another provider:
    # staff decide that.
    sources = sorted(
        (
            o
            for o in offerings
            if o.id != keeper.id
            # The engine merges siblings only; checking here spares a full
            # preview of a group it would refuse on every run.
            and o.parent_id == keeper.parent_id
            and o.customer_id == keeper.customer_id
            and o.project_id == keeper.project_id
            and _is_auto_mergeable(o)
        ),
        key=lambda o: o.id,
    )
    if not sources:
        return offerings

    mapping = offering_merge.suggest_mapping(sources, keeper)
    candidate = offering_merge.preview_selection(
        sources,
        keeper,
        plan_mapping=mapping["plan_mapping"],
        component_mapping=mapping["component_mapping"],
    )
    # Self-heal unarchives a tenant's offering anyway (a deleted tenant
    # archives all of them), so an archived keeper is unarchived rather than
    # blocking the merge.
    blockers = [
        blocker
        for blocker in candidate["blockers"]
        if blocker["code"] != "target_archived"
    ]
    # Warnings are what staff must acknowledge before a merge runs; self-heal
    # cannot acknowledge them on anyone's behalf.
    issues = blockers + candidate["warnings"]
    if issues:
        logger.warning(
            "Self-heal did not merge unused duplicate offerings %s into %s: %s",
            [o.id for o in sources],
            keeper.id,
            [issue["message"] for issue in issues],
        )
        return offerings

    if keeper.state == OfferingStates.ARCHIVED:
        keeper.state = OfferingStates.ACTIVE
        keeper.save(update_fields=["state"])

    with transaction.atomic():
        # The periodic sweep and a tenant pull may heal one tenant at once.
        # Under the tenant lock, the first to record its merge claims the
        # sources; the other finds that merge and leaves them alone.
        list(
            openstack_models.Tenant.objects.select_for_update()
            .filter(pk=keeper.object_id)
            .values_list("pk", flat=True)
        )
        if _merges_naming(sources).exists():
            # The other run may have resolved the group already.
            return list(tenant_offerings(keeper.type, keeper.scope))
        merge = offering_merge_models.OfferingMerge.objects.create(
            target=keeper,
            plan_mapping=mapping["plan_mapping"],
            component_mapping=mapping["component_mapping"],
        )
        merge.sources.set(sources)
    try:
        merge = offering_merge.preview(merge)
        if any(merge.preview["counts"].get(label) for label in _IN_USE_MERGE_COUNTS):
            # A resource or order arrived since the check: not ours to move.
            merge.delete()
            return offerings
        offering_merge_log.log_offering_merge_created(merge)
        merge = offering_merge.execute(merge)
    except offering_merge.OfferingMergeError as error:
        merge.refresh_from_db()
        if merge.state == offering_merge_models.OfferingMerge.States.FAILED:
            offering_merge_log.log_offering_merge_failed(merge, "execution")
        logger.warning(
            "Self-heal could not merge unused duplicate offerings %s into %s: %s",
            [o.id for o in sources],
            keeper.id,
            error,
        )
        return offerings
    except Exception as error:
        logger.exception(
            "Self-heal failed to merge unused duplicate offerings %s into %s.",
            [o.id for o in sources],
            keeper.id,
        )
        # The engine marks a merge failed on its own errors; anything that
        # escaped before that would leave the merge looking in progress, and
        # every later run would wait on it.
        merge.refresh_from_db()
        if merge.state in (
            offering_merge_models.OfferingMerge.States.PREVIEWED,
            offering_merge_models.OfferingMerge.States.QUEUED,
            offering_merge_models.OfferingMerge.States.RUNNING,
        ):
            merge.set_failed()
            merge.error_message = str(error)
            merge.save(update_fields=["state", "error_message", "modified"])
            offering_merge_log.log_offering_merge_failed(merge, "execution")
        return offerings
    offering_merge_log.log_offering_merge_executed(merge)
    if merge.verification and not merge.verification.get("passed", True):
        offering_merge_log.log_offering_merge_verification_failed(merge)
    logger.info(
        "Self-heal merged unused duplicate per-tenant %s offerings %s into %s "
        "(merge %s).",
        keeper.type,
        [o.id for o in sources],
        keeper.id,
        merge.uuid.hex,
    )
    merged_ids = {o.id for o in sources}
    return [o for o in offerings if o.id not in merged_ids]


def self_heal_tenant_offerings(tenant: openstack_models.Tenant) -> dict:
    """Ensure per-tenant Instance/Volume offerings exist and are usable.

    Returns a dict mapping offering type to the action taken: one of
    "ok", "unarchived", "recreated", "merged", "merging",
    "skipped_no_parent", "skipped_multiple", "skipped_disabled".

    Duplicates that own no resources and no orders are merged into the keeper
    (``merged``). Duplicates that a merge in progress already covers are left
    to it (``merging``); any others are left to staff (``skipped_multiple``).
    Either way the orphan pass links orphans to the keeper.
    """
    result: dict = {
        OPENSTACK_INSTANCE_OFFERING: "ok",
        OPENSTACK_VOLUME_OFFERING: "ok",
    }

    auto_create = settings.WALDUR_MARKETPLACE_OPENSTACK[
        "AUTOMATICALLY_CREATE_PRIVATE_OFFERING"
    ]

    needs_creation = []
    for offering_type in (OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING):
        offerings = list(tenant_offerings(offering_type, tenant))
        if len(offerings) == 0:
            if not auto_create:
                result[offering_type] = "skipped_disabled"
                logger.info(
                    "Skipping per-tenant %s offering recreation: "
                    "AUTOMATICALLY_CREATE_PRIVATE_OFFERING is False. "
                    "OpenStack tenant ID: %s",
                    offering_type,
                    tenant.id,
                )
                continue
            needs_creation.append(offering_type)
        elif len(offerings) == 1:
            offering = offerings[0]
            if offering.state == OfferingStates.ARCHIVED:
                catalog_services.write_mirrored_fields(
                    row=offering, values={"state": OfferingStates.ACTIVE}
                )
                result[offering_type] = "unarchived"
                logger.info(
                    "Self-heal unarchived per-tenant %s offering for tenant %s",
                    offering_type,
                    tenant.id,
                )
        else:
            offerings = merge_empty_duplicate_offerings(offerings)
            if len(offerings) == 1:
                result[offering_type] = "merged"
                continue
            # Orphans are linked to the keeper, so it must be usable.
            keeper = pick_keeper_offering(offerings)
            if keeper.state == OfferingStates.ARCHIVED:
                keeper.state = OfferingStates.ACTIVE
                keeper.save(update_fields=["state"])
            duplicates = [o for o in offerings if o.id != keeper.id]
            in_flight = _merges_naming(duplicates).filter(
                state__in=_IN_FLIGHT_MERGE_STATES
            )
            if all(
                in_flight.filter(Q(sources=o) | Q(target=o)).exists()
                for o in duplicates
            ):
                # Another self-heal run or staff are merging these right now.
                result[offering_type] = "merging"
                logger.info(
                    "Self-heal left per-tenant %s offerings %s of tenant %s to "
                    "the merge in progress; orphans go to keeper id=%s.",
                    offering_type,
                    [o.id for o in duplicates],
                    tenant.id,
                    keeper.id,
                )
                continue
            result[offering_type] = "skipped_multiple"
            logger.error(
                "Self-heal found %d per-tenant %s offerings for tenant %s "
                "(expected exactly 1) and links orphans to the recommended "
                "keeper id=%s. Candidates: %s. The duplicates own resources or "
                "orders, or an earlier merge involves them, so they are left to "
                "staff: "
                "/api/marketplace-openstack-duplicate-offerings/ lists the group "
                "with a suggested mapping for /api/marketplace-offering-merges/.",
                len(offerings),
                offering_type,
                tenant.id,
                keeper.id,
                describe_offering_candidates(offerings),
            )

    if needs_creation:
        try:
            resource = resources_models.Resource.objects.get(scope=tenant)
        except ObjectDoesNotExist:
            for offering_type in needs_creation:
                result[offering_type] = "skipped_no_parent"
            logger.error(
                "Self-heal skipped: tenant %s has no marketplace Resource — "
                "cannot derive parent offering for per-tenant Instance/Volume "
                "offerings. Operator action required.",
                tenant.id,
            )
            return result

        if resource.offering is None:
            for offering_type in needs_creation:
                result[offering_type] = "skipped_no_parent"
            logger.error(
                "Self-heal skipped: tenant %s marketplace Resource has no "
                "parent offering. Operator action required.",
                tenant.id,
            )
            return result

        create_offerings_for_volume_and_instance(tenant)
        for offering_type in needs_creation:
            if catalog_models.Offering.objects.filter(
                type=offering_type, scope=tenant
            ).exists():
                result[offering_type] = "recreated"
                logger.info(
                    "Self-heal recreated per-tenant %s offering for tenant %s",
                    offering_type,
                    tenant.id,
                )

    return result


_BROKEN_OFFERING_ACTIONS = frozenset({"skipped_no_parent", "skipped_disabled"})


def self_heal_tenant_orphan_resources(
    tenant: openstack_models.Tenant,
    offering_actions: dict | None = None,
) -> dict:
    """Backfill marketplace Resource rows for orphan Instance/Volume rows in tenant.

    Returns counters: healed (created) and skipped_no_offering (silent-skip case
    where create_marketplace_resource_for_imported_resources returned without
    creating because the per-tenant offering was still missing).

    ``offering_actions`` is the output of :func:`self_heal_tenant_offerings`.
    When the per-tenant offering for a resource class is missing and cannot be
    created (no parent, auto-create disabled), the per-orphan loop is collapsed
    into a single summary ERROR per class — the diagnosis is tenant-level, not
    resource-level, and the per-resource lines dominated the error log without
    adding information.

    When duplicates remain (``skipped_multiple`` or ``merging``), orphans are linked to the
    keeper :func:`pick_keeper_offering` recommends, the target of the merge
    staff would run. A merge into another offering moves them with the rest.
    """
    offering_actions = offering_actions or {}
    counters = {
        "instances_healed": 0,
        "volumes_healed": 0,
        "instances_skipped_no_offering": 0,
        "volumes_skipped_no_offering": 0,
    }

    for klass, healed_key, skipped_key, offering_type in (
        (
            openstack_models.Instance,
            "instances_healed",
            "instances_skipped_no_offering",
            OPENSTACK_INSTANCE_OFFERING,
        ),
        (
            openstack_models.Volume,
            "volumes_healed",
            "volumes_skipped_no_offering",
            OPENSTACK_VOLUME_OFFERING,
        ),
    ):
        content_type = ContentType.objects.get_for_model(klass)
        linked_ids = set(
            resources_models.Resource.objects.filter(
                content_type=content_type
            ).values_list("object_id", flat=True)
        )
        orphans_qs = klass.objects.filter(tenant=tenant).exclude(id__in=linked_ids)

        action = offering_actions.get(offering_type)
        if action in _BROKEN_OFFERING_ACTIONS:
            orphan_count = orphans_qs.count()
            counters[skipped_key] = orphan_count
            if orphan_count:
                logger.error(
                    "Self-heal could not link %d %s orphan(s) to marketplace "
                    "Resources: per-tenant offering is %s. Tenant: %s. "
                    "Operator action required.",
                    orphan_count,
                    klass.__name__,
                    action,
                    tenant.id,
                )
            continue

        offering = None
        if action in ("skipped_multiple", "merging"):
            offering = pick_keeper_offering(
                list(tenant_offerings(offering_type, tenant))
            )

        for orphan in orphans_qs:
            try:
                create_marketplace_resource_for_imported_resources(
                    orphan, offering=offering
                )
            except (ObjectDoesNotExist, MultipleObjectsReturned):
                logger.exception(
                    "Self-heal failed to create marketplace Resource for "
                    "%s %s in tenant %s",
                    klass.__name__,
                    orphan.id,
                    tenant.id,
                )
                continue
            if resources_models.Resource.objects.filter(scope=orphan).exists():
                counters[healed_key] += 1
            else:
                counters[skipped_key] += 1
                logger.error(
                    "Self-heal could not link %s %s to a marketplace Resource: "
                    "per-tenant offering missing. Tenant: %s",
                    klass.__name__,
                    orphan.id,
                    tenant.id,
                )

    if counters["instances_healed"] or counters["volumes_healed"]:
        logger.info(
            "Self-heal created %d instance and %d volume marketplace Resource(s) "
            "for tenant %s",
            counters["instances_healed"],
            counters["volumes_healed"],
            tenant.id,
        )

    return counters


def self_heal_tenant_marketplace_model(tenant: openstack_models.Tenant) -> dict:
    """Top-level entrypoint: heal per-tenant offerings, then orphan resources.

    Order matters: offerings must be present before orphan creation can succeed.
    """
    offering_actions = self_heal_tenant_offerings(tenant)
    orphan_counters = self_heal_tenant_orphan_resources(tenant, offering_actions)
    return {**offering_actions, **orphan_counters}


# Errors that concern the whole tenant or cloud rather than one server or
# volume: importing the next one would fail the same way.
TENANT_WIDE_IMPORT_ERRORS = (
    OpenStackSessionExpired,
    OpenStackAuthorizationFailed,
    OpenStackTenantNotFound,
    OpenStackRateLimited,
)


def _import_resource_of_tenant(
    tenant: openstack_models.Tenant, import_method, kind: str, backend_id: str
):
    try:
        # One savepoint per item: a row the database rejects (a name longer
        # than the marketplace resource allows, say) rolls back only that item.
        with transaction.atomic():
            created = import_method(tenant, backend_id, tenant.project)
            create_marketplace_resource_for_imported_resources(created)
            return created
    except TENANT_WIDE_IMPORT_ERRORS:
        raise
    except (
        OpenStackBackendError,
        # import_instance re-raises NotFound as is and wraps every other
        # Nova error into OpenStackBackendError.
        nova_exceptions.ClientException,
        DataError,
        IntegrityError,
    ) as e:
        logger.warning(
            "Failed to import %s %s of tenant %s (PK: %s): %s",
            kind,
            backend_id,
            tenant,
            tenant.pk,
            e,
        )


# What InstancePullExecutor pulls after the instance itself, in its order:
# floating IPs are matched through the ports pulled before them.
INSTANCE_SUB_OBJECT_PULLS = (
    "pull_instance_security_groups",
    "pull_instance_ports",
    "pull_instance_floating_ips",
    "pull_instance_server_group",
)


def _pull_sub_objects_of_imported_instance(
    backend: OpenStackBackend, instance: openstack_models.Instance
):
    """Pull what import_instance leaves out: security groups, ports, floating IPs.

    Runs outside the import savepoint, so a failure leaves the instance
    imported; its next pull fills in the rest. Each pull gets its own
    savepoint: a row the database rejects (a Neutron port name longer than
    Waldur allows, say) must not stop the rest of the tenant's import.
    """
    try:
        for method in INSTANCE_SUB_OBJECT_PULLS:
            with transaction.atomic():
                getattr(backend, method)(instance)
    except TENANT_WIDE_IMPORT_ERRORS:
        raise
    except (
        OpenStackBackendError,
        nova_exceptions.ClientException,
        DataError,
        IntegrityError,
    ) as e:
        logger.warning(
            "Failed to pull security groups, ports or floating IPs of imported "
            "instance %s (PK: %s): %s",
            instance,
            instance.pk,
            e,
        )


def import_instances_and_volumes_of_tenant(tenant: openstack_models.Tenant):
    """Import the tenant's servers and volumes that Waldur does not know yet.

    One that fails to import is skipped, so it cannot hold back the rest of the
    tenant. Errors that concern the whole tenant still propagate.
    """
    backend = OpenStackBackend(tenant.service_settings)

    for instance in backend.get_importable_instances(tenant):
        imported = _import_resource_of_tenant(
            tenant, backend.import_instance, "instance", instance["backend_id"]
        )
        if imported is not None:
            _pull_sub_objects_of_imported_instance(backend, imported)

    for volume in backend.get_importable_volumes(tenant):
        _import_resource_of_tenant(
            tenant, backend.import_volume, "volume", volume["backend_id"]
        )


def terminate_expired_instances_and_volumes_of_tenant(tenant: openstack_models.Tenant):
    backend = OpenStackBackend(tenant.service_settings)

    for instance in backend.get_expired_instances(tenant):
        try:
            resource = resources_models.Resource.objects.get(
                project=instance.project, scope=instance
            )
            resources_services.sync_resource_from_backend(
                resource=resource, state=ResourceStates.TERMINATED
            )
        except resources_models.Resource.DoesNotExist:
            pass
        instance.delete()

    for volume in backend.get_expired_volumes(tenant):
        try:
            resource = resources_models.Resource.objects.get(
                project=volume.project, scope=volume
            )
            resources_services.sync_resource_from_backend(
                resource=resource, state=ResourceStates.TERMINATED
            )
        except resources_models.Resource.DoesNotExist:
            pass
        volume.delete()


def create_offerings_for_volume_and_instance(tenant: openstack_models.Tenant):
    if not settings.WALDUR_MARKETPLACE_OPENSTACK[
        "AUTOMATICALLY_CREATE_PRIVATE_OFFERING"
    ]:
        return

    try:
        resource = resources_models.Resource.objects.get(scope=tenant)
    except ObjectDoesNotExist:
        logger.debug(
            "Skipping offering creation for tenant because its marketplace resource "
            "does not exist. OpenStack tenant ID: %s",
            tenant.id,
        )
        return

    parent_offering = resource.offering
    if parent_offering is None:
        logger.error(
            "Skipping per-tenant offering creation: tenant marketplace resource "
            "has no parent offering. OpenStack tenant ID: %s",
            tenant.id,
        )
        return

    for offering_type in (OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING):
        category, offering_name = get_category_and_name_for_offering_type(
            offering_type, tenant
        )
        actual_customer = tenant.project.customer
        payload = dict(
            type=offering_type,
            name=offering_name,
            scope=tenant,
            shared=False,
            category=category,
            billable=False,
            parent=parent_offering,
            customer=actual_customer,
            project=tenant.project,
        )

        fields = (
            "state",
            "attributes",
            "thumbnail",
            "vendor_details",
            "getting_started",
            "integration_guide",
            "latitude",
            "longitude",
        )
        for field in fields:
            payload[field] = getattr(parent_offering, field)

        with transaction.atomic():
            # Two callers (the tenant state handler, tenant import, self-heal)
            # must not both find no offering and create one each.
            list(
                openstack_models.Tenant.objects.select_for_update()
                .filter(pk=tenant.pk)
                .values_list("pk", flat=True)
            )
            # The same lookup self-heal counts with: an archived offering, or
            # one left on the tenant's previous project or customer, is still
            # the tenant's offering. It is brought back rather than
            # duplicated.
            existing = list(tenant_offerings(offering_type, tenant))
            if not existing:
                catalog_services.create_mirrored_offering(fields=payload)
            elif all(o.state == OfferingStates.ARCHIVED for o in existing):
                offering = pick_keeper_offering(existing)
                catalog_services.write_mirrored_fields(
                    row=offering, values={"state": OfferingStates.ACTIVE}
                )


AGGREGATE_OFFERING_NAMES = {
    OPENSTACK_INSTANCE_OFFERING: _("Virtual machine in %s"),
    OPENSTACK_VOLUME_OFFERING: _("Volume in %s"),
}

AGGREGATE_OFFERING_DESCRIPTIONS = {
    OPENSTACK_INSTANCE_OFFERING: _(
        "Create a virtual machine in one of your project's private clouds in %s."
    ),
    OPENSTACK_VOLUME_OFFERING: _(
        "Create a volume in one of your project's private clouds in %s."
    ),
}

# Presentation copied from the tenant offering when an aggregate is created,
# as create_offerings_for_volume_and_instance copies it to a tenant's own ones.
AGGREGATE_COPIED_FIELDS = (
    "attributes",
    "thumbnail",
    "vendor_details",
    "getting_started",
    "integration_guide",
    "latitude",
    "longitude",
)


def aggregate_offerings(parent: catalog_models.Offering):
    """The catalog entries that stand for every tenant of ``parent``.

    One per per-tenant offering type. Unlike a tenant's own offering an
    aggregate has no scope, which keeps it out of tenant_offerings, the
    duplicate self-heal and offering_for_subresources. Ordering one is refused
    (TenantMixin); the order form picks the tenant's own offering instead.
    """
    return catalog_models.Offering.objects.filter(
        parent=parent, type__in=PER_TENANT_OFFERING_TYPES, object_id__isnull=True
    )


def is_aggregate_offering(offering: catalog_models.Offering) -> bool:
    return (
        offering.type in PER_TENANT_OFFERING_TYPES
        and offering.parent_id is not None
        and offering.object_id is None
    )


def refuse_order_of_aggregate(offering: catalog_models.Offering) -> str | None:
    """An aggregate stands for many tenants; an order goes to one of them."""
    if not is_aggregate_offering(offering):
        return None
    return str(
        _(
            "Choose the private cloud to create this in. This offering stands "
            "for every private cloud in %(cloud)s and cannot be ordered itself."
        )
        % {"cloud": offering.parent.name if offering.parent else ""}
    )


def sync_aggregate_offerings(parent: catalog_models.Offering):
    """Keep one VM and one volume catalog entry for an OpenStack tenant offering.

    Their name, state, visibility and organization groups follow the parent's,
    so an entry is shown to exactly those who see the cloud it stands for.
    """
    if parent.type != OPENSTACK_TENANT_OFFERING:
        return

    with transaction.atomic():
        # A save of the parent and its organization groups' change can both
        # get here; neither may find no entry and create one each.
        list(
            catalog_models.Offering.objects.select_for_update()
            .filter(pk=parent.pk)
            .values_list("pk", flat=True)
        )
        existing = {offering.type: offering for offering in aggregate_offerings(parent)}
        group_ids = set(parent.organization_groups.values_list("id", flat=True))
        for offering_type in PER_TENANT_OFFERING_TYPES:
            wanted = dict(
                name=str(AGGREGATE_OFFERING_NAMES[offering_type] % parent.name)[
                    :NAME_LENGTH
                ],
                state=parent.state,
                shared=parent.shared,
                customer_id=parent.customer_id,
            )
            offering = existing.get(offering_type)
            if offering is None:
                # A draft cloud is not in the catalog, so neither are its
                # entries; they appear when it is published.
                if parent.state == OfferingStates.DRAFT:
                    continue
                if offering_type == OPENSTACK_INSTANCE_OFFERING:
                    category = get_offering_category_for_instance()
                else:
                    category = get_offering_category_for_volume()
                offering = catalog_services.create_mirrored_offering(
                    fields=dict(
                        type=offering_type,
                        parent=parent,
                        category=category,
                        billable=False,
                        description=str(
                            AGGREGATE_OFFERING_DESCRIPTIONS[offering_type] % parent.name
                        ),
                        **wanted,
                        **{
                            field: getattr(parent, field)
                            for field in AGGREGATE_COPIED_FIELDS
                        },
                    )
                )
            else:
                changed = [
                    field
                    for field, value in wanted.items()
                    if getattr(offering, field) != value
                ]
                catalog_services.write_mirrored_fields(
                    row=offering, values={field: wanted[field] for field in changed}
                )
            if set(offering.organization_groups.values_list("id", flat=True)) != (
                group_ids
            ):
                catalog_services.set_mirrored_organization_groups(
                    offering=offering, group_ids=group_ids
                )


type ImportableResource = (
    openstack_models.Instance | openstack_models.Volume | openstack_models.Tenant
)


def create_marketplace_resource_for_imported_resources(
    instance: ImportableResource,
    offering: catalog_models.Offering | None = None,
    plan: catalog_models.Plan | None = None,
) -> resources_models.Resource | None:
    """Create the marketplace resource of an OpenStack instance, volume or
    tenant that was taken in from the backend or restored, and return it.

    Without ``offering`` it goes to the tenant's own instance or volume
    offering, or to the service settings' tenant offering; when there is none,
    nothing is created and None is returned.
    """
    if offering is None:
        if isinstance(instance, openstack_models.Instance):
            offering = get_offering(OPENSTACK_INSTANCE_OFFERING, instance.tenant)
        elif isinstance(instance, openstack_models.Volume):
            offering = get_offering(OPENSTACK_VOLUME_OFFERING, instance.tenant)
        else:
            offering = get_offering(
                OPENSTACK_TENANT_OFFERING, instance.service_settings
            )
        if not offering:
            return None
    return create_marketplace_resource(instance, offering, plan)


def create_marketplace_resource(
    instance: ImportableResource,
    offering: catalog_models.Offering,
    plan: catalog_models.Plan | None = None,
) -> resources_models.Resource:
    """Create the marketplace resource of ``instance`` in ``offering`` and
    return it, or return the one it already has.

    The marketplace importers call this for the resource they took in.
    """
    existing = resources_models.Resource.objects.filter(scope=instance).first()
    if existing:
        logger.warning(
            "Skipping creation of marketplace resource "
            "for OpenStack instance with ID %s because it already exists.",
            instance.pk,
        )
        return existing

    common_kwargs: dict[str, Any] = {
        # backend_id is None if instance is being restored from backup because
        # on database level there's uniqueness constraint enforced for backend_id
        # but in marketplace resource backend_is not nullable
        "backend_id": instance.backend_id or "",
        "project": instance.project,
        "state": get_resource_state(instance.state),
        "name": instance.name,
        "scope": instance,
        "created": instance.created,
        "plan": plan,
        "offering": offering,
    }

    if isinstance(instance, openstack_models.Instance):
        resource = resources_services.create_resource(**common_kwargs)
        import_instance_metadata(resource)
        update_external_addresses_of_resource(resource)
        return resource

    if isinstance(instance, openstack_models.Volume):
        resource = resources_services.create_resource(**common_kwargs)
        import_volume_metadata(resource)
        return resource

    backend = instance.get_backend()
    storage_mode = OpenStackPluginOptions.of(offering).storage_mode
    limits = backend.get_tenant_limits(instance, storage_mode == STORAGE_MODE_FIXED)
    resource = resources_services.create_resource(limits=limits, **common_kwargs)
    import_resource_metadata(resource)
    create_offerings_for_volume_and_instance(instance)
    return resource


def _map_ipv4_via_cidr(ip_addr: ipaddress.IPv4Address, public_cidr: str):
    """Translate an IPv4 address into the public range, keeping its last octet."""
    public_ip = ipaddress.ip_interface(public_cidr).ip
    if public_ip.version != 4:
        return None
    return str(ipaddress.IPv4Address(public_ip.packed[:3] + ip_addr.packed[3:]))


def get_external_ip(offering, floating_ip_address):
    return external_ip_mapper(offering)(floating_ip_address)


def external_ip_mapper(offering):
    """``get_external_ip`` for many addresses of one offering: its external
    subnets and IPv4 mapping are read once, on the first address."""
    tables = []

    def map_ip(floating_ip_address):
        try:
            ip_addr = ipaddress.ip_address(floating_ip_address)
            if not tables:
                tables.append(_external_ip_tables(offering))
            return _map_external_ip(ip_addr, *tables[0])
        except (ValueError, KeyError, TypeError) as e:
            # A malformed CIDR in an external subnet or in the offering's
            # ipv4_external_ip_mapping must not abort the pull that saved the
            # router, port or floating IP this is computed for.
            logger.warning(
                "Unable to map %s through the external IP mapping of offering %s: %s",
                floating_ip_address,
                offering.uuid,
                e,
            )
            return None

    return map_ip


def _external_ip_tables(offering):
    external_subnets = (
        list(
            openstack_models.ExternalSubnet.objects.filter(
                network__settings=offering.scope,
            ).exclude(cidr="")
        )
        if offering.scope
        else []
    )
    # (private CIDR, public CIDR) pairs, ExternalSubnet.public_ip_range first.
    mappings = [
        (subnet.cidr, subnet.public_ip_range)
        for subnet in external_subnets
        if subnet.public_ip_range
    ]
    mappings.extend(
        (entry.floating_ip, entry.external_ip)
        for entry in OpenStackSecretOptions.of(offering).ipv4_external_ip_mapping
    )
    return external_subnets, mappings


def _map_external_ip(ip_addr, external_subnets, mappings):
    if not mappings:
        return None

    if ip_addr.version != 4:
        # Only IPv4 is NATed into a public range. IPv6 is routed as it is: an
        # address on the provider's external network is its own external
        # address, while one on a tenant subnet (e.g. a router's internal
        # interface) is not external at all.
        if any(
            ip_addr in ipaddress.ip_network(subnet.cidr, strict=False)
            for subnet in external_subnets
        ):
            return str(ip_addr)
        return None

    for private_cidr, public_cidr in mappings:
        if ip_addr in ipaddress.ip_network(private_cidr):
            return _map_ipv4_via_cidr(ip_addr, public_cidr)
    return None


def _get_scope_resource(scope) -> resources_models.Resource | None:
    return (
        resources_models.Resource.objects.filter(
            content_type=ContentType.objects.get_for_model(scope), object_id=scope.id
        )
        .select_related("offering__parent")
        .order_by("-created")
        .first()
    )


def _get_external_ip_mapping_offering(
    tenant: openstack_models.Tenant, instance_resource=None
) -> catalog_models.Offering | None:
    """The tenant offering whose external subnets and secret options map
    the tenant's addresses into the public range: the parent of the VM's
    offering for a VM's floating IP, otherwise the tenant resource's offering."""
    if instance_resource and instance_resource.offering.parent:
        return instance_resource.offering.parent
    tenant_resource = _get_scope_resource(tenant)
    if tenant_resource:
        return tenant_resource.offering
    return None


def _get_floating_ip_mapping_offering(floating_ip, tenant_offering=None):
    port = floating_ip.port
    if port and port.instance_id:
        instance_resource = _get_scope_resource(port.instance)
        if instance_resource and instance_resource.offering.parent:
            return instance_resource.offering.parent
    if tenant_offering:
        return tenant_offering
    return _get_external_ip_mapping_offering(floating_ip.tenant)


def _update_floating_ip_external_address(floating_ip, tenant_offering=None):
    """Recompute a floating IP's mapped address. Without an offering to map
    it through (e.g. a tenant imported before its marketplace resource) the
    stored value is kept rather than cleared."""
    if floating_ip.address:
        offering = _get_floating_ip_mapping_offering(floating_ip, tenant_offering)
        if not offering:
            return
        external_address = get_external_ip(offering, floating_ip.address)
    else:
        # Without an address there is nothing to map, whatever the offering.
        external_address = None
    if floating_ip.external_address == external_address:
        return
    # update() rather than save(): the floating IP's post_save handler is what
    # calls this, and only external_address changes here.
    openstack_models.FloatingIP.objects.filter(pk=floating_ip.pk).update(
        external_address=external_address
    )
    floating_ip.external_address = external_address


def update_external_addresses_of_resource(resource: resources_models.Resource):
    """Recompute the mapped addresses of a VM's floating IPs and store them on
    its resource, where the resource search finds them."""
    instance = cast(openstack_models.Instance, resource.scope)

    if not instance:
        return

    offering = _get_external_ip_mapping_offering(instance.tenant, resource)
    external_addresses = []
    for floating_ip in instance.floating_ips.exclude(address__isnull=True).order_by(
        "address"
    ):
        if offering:
            _update_floating_ip_external_address(floating_ip, offering)
        if floating_ip.external_address:
            external_addresses.append(floating_ip.external_address)

    resources_services.sync_resource_from_backend(
        resource=resource,
        merge={"backend_metadata": {"external_address": external_addresses}},
    )


def _ips_of_port(port: openstack_models.Port) -> list[str]:
    return [
        fixed_ip["ip_address"]
        for fixed_ip in port.fixed_ips or []
        if isinstance(fixed_ip, dict) and fixed_ip.get("ip_address")
    ]


# When an address belongs to several objects, the most specific one names it:
# a router's or load balancer's address is also a fixed IP of one of its ports.
_IP_INDEX_PRIORITY = {"floating_ip": 0, "router": 1, "load_balancer": 1, "port": 2}


def update_tenant_ip_addresses(tenant: openstack_models.Tenant):
    """Store on the tenant's resource every address of the tenant that does
    not belong to a VM: floating IPs that are unattached or attached to a
    router, load balancer or other port, their mapped public addresses, router
    addresses and their mapped public addresses, load balancer VIPs and the
    fixed IPs of ports without a VM. A VM's own addresses stay on the VM's
    resource, so the search finds the VM itself.

    backend_metadata["ip_addresses"] is the flat list the search matches;
    backend_metadata["ip_index"] says which object each address belongs to,
    so a search result can name it and link to it."""
    resource = _get_scope_resource(tenant)
    if not resource:
        return

    offering = resource.offering
    entries: dict[str, dict] = {}

    def add(address, obj, obj_type, mapped_from=None, attached_to=None):
        if not address:
            return
        entry = {
            "address": address,
            "type": obj_type,
            "uuid": obj.uuid.hex,
            "name": obj.name,
        }
        if mapped_from:
            entry["mapped_from"] = mapped_from
        if attached_to:
            entry["attached_to"] = attached_to
        current = entries.get(address)
        if (
            current is None
            or _IP_INDEX_PRIORITY[obj_type] < _IP_INDEX_PRIORITY[current["type"]]
        ):
            entries[address] = entry

    routers = list(tenant.routers.prefetch_related("ports"))
    load_balancers = list(tenant.load_balancers.all())
    port_owners = {}
    for router in routers:
        for port in router.ports.all():
            port_owners[port.id] = {"type": "router", "name": router.name}
    for load_balancer in load_balancers:
        if load_balancer.vip_port_id:
            port_owners[load_balancer.vip_port_id] = {
                "type": "load_balancer",
                "name": load_balancer.name,
            }

    for floating_ip in tenant.floating_ips.select_related("port"):
        port = floating_ip.port
        if port and port.instance_id:
            continue
        attached_to = None
        if port:
            attached_to = port_owners.get(port.id) or {
                "type": "port",
                "name": port.name,
            }
        add(floating_ip.address, floating_ip, "floating_ip", attached_to=attached_to)
        add(
            floating_ip.external_address,
            floating_ip,
            "floating_ip",
            mapped_from=floating_ip.address,
            attached_to=attached_to,
        )

    for router in routers:
        for fixed_ip in router.fixed_ips or []:
            add(fixed_ip, router, "router")
            external_ip = get_external_ip(offering, fixed_ip)
            if external_ip != fixed_ip:
                add(external_ip, router, "router", mapped_from=fixed_ip)

    for load_balancer in load_balancers:
        add(load_balancer.vip_address, load_balancer, "load_balancer")

    for port in tenant.ports.filter(instance__isnull=True):
        for address in _ips_of_port(port):
            add(address, port, "port")

    ip_index = [entries[address] for address in sorted(entries)]
    ip_addresses = [entry["address"] for entry in ip_index]
    resources_services.sync_resource_from_backend(
        resource=resource,
        merge={
            "backend_metadata": {
                "ip_addresses": ip_addresses,
                "ip_index": ip_index,
            }
        },
    )


class _TenantIpAddressesUpdate:
    """An on_commit callback that recognises its duplicates by tenant."""

    def __init__(self, tenant_id):
        self.tenant_id = tenant_id

    def __call__(self):
        # Looked up again: the tenant is gone when its own deletion cascaded
        # to the object whose change scheduled this.
        tenant = openstack_models.Tenant.objects.filter(id=self.tenant_id).first()
        if tenant:
            update_tenant_ip_addresses(tenant)


def schedule_tenant_ip_addresses_update(tenant_id):
    """Rebuild the tenant's searchable addresses once the transaction commits,
    and only once per transaction: a pull or a tenant deletion changes many
    of its ports and floating IPs in one transaction, and each change would
    otherwise rescan the whole tenant. Outside a transaction it runs at once."""
    connection = transaction.get_connection()
    # Pending callbacks are (savepoint ids, callback, robust); Django drops
    # those of a rolled-back savepoint, so a duplicate found here will run.
    if connection.in_atomic_block and any(
        isinstance(callback, _TenantIpAddressesUpdate)
        and callback.tenant_id == tenant_id
        for _, callback, _ in connection.run_on_commit
    ):
        return
    transaction.on_commit(_TenantIpAddressesUpdate(tenant_id))


def update_external_addresses_of_instances(instance_ids):
    for instance in openstack_models.Instance.objects.filter(id__in=instance_ids):
        resource = _get_scope_resource(instance)
        if resource:
            update_external_addresses_of_resource(resource)


def update_external_addresses_of_floating_ip(
    floating_ip: openstack_models.FloatingIP, previous_port_id=None
):
    """Recompute a floating IP's mapped address, whatever its port is attached
    to, and refresh the searchable addresses of the VMs it was and is attached
    to and of its tenant."""
    _update_floating_ip_external_address(floating_ip)

    port_ids = {floating_ip.port_id, previous_port_id} - {None}
    instance_ids = set(
        openstack_models.Port.objects.filter(
            id__in=port_ids, instance__isnull=False
        ).values_list("instance_id", flat=True)
    )
    update_external_addresses_of_instances(instance_ids)
    schedule_tenant_ip_addresses_update(floating_ip.tenant_id)


def update_external_addresses_of_tenant(tenant: openstack_models.Tenant):
    """Recompute the mapped addresses of all floating IPs of a tenant."""
    tenant_offering = _get_external_ip_mapping_offering(tenant)
    instance_ids = set()
    for floating_ip in tenant.floating_ips.select_related("port"):
        _update_floating_ip_external_address(floating_ip, tenant_offering)
        if floating_ip.port and floating_ip.port.instance_id:
            instance_ids.add(floating_ip.port.instance_id)

    update_external_addresses_of_instances(instance_ids)
    schedule_tenant_ip_addresses_update(tenant.id)


def _tenants_of_offering(parent_offering: catalog_models.Offering):
    tenant_ct = ContentType.objects.get_for_model(openstack_models.Tenant)
    tenant_ids = set(
        resources_models.Resource.objects.filter(
            offering=parent_offering, content_type=tenant_ct
        )
        .exclude(object_id__isnull=True)
        .values_list("object_id", flat=True)
    )
    instance_ids = (
        resources_models.Resource.objects.filter(
            offering__parent=parent_offering,
            offering__type=OPENSTACK_INSTANCE_OFFERING,
            content_type=ContentType.objects.get_for_model(openstack_models.Instance),
        )
        .exclude(object_id__isnull=True)
        .values_list("object_id", flat=True)
    )
    tenant_ids.update(
        openstack_models.Instance.objects.filter(id__in=instance_ids).values_list(
            "tenant_id", flat=True
        )
    )
    return openstack_models.Tenant.objects.filter(id__in=tenant_ids)


def update_external_addresses_of_offering_floating_ips(
    parent_offering: catalog_models.Offering,
):
    for tenant in _tenants_of_offering(parent_offering):
        update_external_addresses_of_tenant(tenant)


def update_external_addresses_of_service_settings(service_settings):
    """Recompute mapped addresses of every tenant offered from these settings,
    e.g. after an external subnet's public range has changed."""
    offerings = catalog_models.Offering.objects.filter(
        type=OPENSTACK_TENANT_OFFERING,
        content_type=ContentType.objects.get_for_model(service_settings),
        object_id=service_settings.id,
    )
    for offering in offerings:
        update_external_addresses_of_offering_floating_ips(offering)


def set_ports_status_for_order(order, status):
    for port_attribute in order.attributes.get("ports", []):
        port_url = port_attribute.get("port")
        if port_url:
            port_uuid = port_url.rstrip("/").split("/")[-1]
            port = openstack_models.Port.objects.filter(uuid=port_uuid).first()
            if port:
                port.status = status
                port.save()


def delete_instance(instance, attributes=None, is_async=True):
    if not attributes:
        attributes = {}

    delete_volumes = attributes.get("delete_volumes", True)
    release_floating_ips = attributes.get("release_floating_ips", True)

    logger.info(
        "Scheduling deletion of instance %s (delete_volumes=%s, release_floating_ips=%s)",
        instance.uuid,
        delete_volumes,
        release_floating_ips,
    )

    force = instance.state == CoreStates.ERRED
    transaction.on_commit(
        lambda: openstack_executors.InstanceDeleteExecutor.execute(
            instance,
            force=force,
            delete_volumes=delete_volumes,
            release_floating_ips=release_floating_ips,
            is_async=is_async,
        )
    )


def delete_volume(volume, attributes=None, is_async=True):
    """
    Delete an OpenStack volume, bypassing viewset permission filtering.

    This function is similar to delete_instance and is used by VolumeDeleteProcessor
    to avoid permission filtering issues when deleting volumes through the marketplace.
    """
    if not attributes:
        attributes = {}

    # Validate volume state (same as MarketplaceVolumeViewSet._can_destroy_volume)
    if volume.state == CoreStates.ERRED:
        pass  # Allow deletion of errored volumes
    elif volume.state != CoreStates.OK:
        raise IncorrectStateException(_("Volume should be in OK state."))
    else:
        core_validators.RuntimeStateValidator(
            "available", "error", "error_restoring", "error_extending", ""
        )(volume)

    # Check for dependent snapshots (same as MarketplaceVolumeViewSet._volume_snapshots_exist)
    if volume.snapshots.exists():
        raise IncorrectStateException(_("Volume has dependent snapshots."))

    force = volume.state == CoreStates.ERRED
    transaction.on_commit(
        lambda: openstack_executors.VolumeDeleteExecutor.execute(
            volume,
            force=force,
            is_async=is_async,
        )
    )


# --- Placement billing reconciliation ----------------------------------------
#
# Read-only audit comparing the flavor-derived billing of an OpenStack instance
# (cores/ram/disk, which feed the tenant ComponentUsage via quota) against what
# Placement actually allocated to the same consumer. Surfaces drift — in
# particular specialty resource classes (VGPU, PCI_DEVICE, custom) that Placement
# reports but no OfferingComponent bills for, i.e. silent under-billing.


class DriftSeverity:
    # Billed amount differs from actual usage and the customer is under-billed,
    # or a resource in use has no OfferingComponent at all.
    HIGH = "HIGH"
    # Billed amount exceeds actual usage: customer over-billed. Not revenue loss.
    MEDIUM = "MEDIUM"


# Placement resource class -> marketplace component type. Both VCPU and
# MEMORY_MB come straight from the flavor, which is exactly what drives the
# tenant ComponentUsage, so they reconcile 1:1 (RAM is MiB on both sides).
PLACEMENT_CLASS_TO_COMPONENT = {
    "VCPU": CORES_TYPE,
    "MEMORY_MB": RAM_TYPE,
}

# Placement resource classes that are deliberately not reconciled. DISK_GB is
# the hypervisor-local/ephemeral disk Nova reserves; instance storage in Waldur
# is the sum of attached Cinder volumes (see backend._import_instance), a
# different subsystem Placement knows nothing about. Boot-from-volume instances
# report DISK_GB=0 against a multi-GB volume, so a quantity comparison here only
# produces false drift. Cinder storage under-billing is detected separately by
# ``detect_untracked_volume_types``.
PLACEMENT_CLASSES_IGNORED = {"DISK_GB"}


def aggregate_placement_allocations(allocations: dict | None) -> dict:
    """Sum Placement resources across all resource providers for one consumer.

    ``allocations`` is the raw shape returned by ``PlacementClient.get_allocations``::

        {"<rp_uuid>": {"resources": {"VCPU": 2, ...}, "generation": N}, ...}

    Returns a flat ``{resource_class: total}`` dict.
    """
    totals: dict[str, int] = {}
    for record in (allocations or {}).values():
        for resource_class, amount in (record or {}).get("resources", {}).items():
            totals[resource_class] = totals.get(resource_class, 0) + amount
    return totals


def placement_to_component_values(placement_resources: dict) -> tuple[dict, dict]:
    """Split aggregated Placement resources into mapped and unmapped buckets.

    ``mapped`` maps a marketplace component type to a value in that component's
    stored unit. ``unmapped`` keeps the raw resource classes Placement reports
    that have no component mapping at all (VGPU, PCI_DEVICE, custom). Ignored
    classes (see ``PLACEMENT_CLASSES_IGNORED``) appear in neither bucket.
    """
    mapped: dict[str, int] = {}
    unmapped: dict[str, int] = {}
    for resource_class, amount in placement_resources.items():
        if resource_class in PLACEMENT_CLASSES_IGNORED:
            continue
        component_type = PLACEMENT_CLASS_TO_COMPONENT.get(resource_class)
        if component_type is None:
            unmapped[resource_class] = unmapped.get(resource_class, 0) + amount
            continue
        mapped[component_type] = mapped.get(component_type, 0) + amount
    return mapped, unmapped


def reconcile_instance_allocation(
    flavor_values: dict,
    placement_resources: dict,
    tracked_types: set,
    flag_untracked: bool,
) -> list[dict]:
    """Compare one instance's flavor-derived billing against Placement.

    :param flavor_values: ``{component_type: value}`` in component units
        (cores/ram only — storage is reconciled against Cinder, not Placement).
    :param placement_resources: aggregated ``{resource_class: amount}`` from
        ``aggregate_placement_allocations``.
    :param tracked_types: component types the plan bills for.
    :param flag_untracked: also report Placement resource classes with no
        matching OfferingComponent (the VGPU under-billing case).
    :return: list of drift dicts ``{resource_class, billed, actual, severity, tag}``.
    """
    drifts: list[dict] = []
    mapped, unmapped = placement_to_component_values(placement_resources)

    # Drift on components the plan tracks: billed vs Placement.
    for component_type in sorted(tracked_types):
        billed = flavor_values.get(component_type, 0)
        allocated = mapped.get(component_type, 0)
        if billed == allocated:
            continue
        under_billed = billed < allocated
        drifts.append(
            {
                "resource_class": component_type,
                "billed": billed,
                "actual": allocated,
                "severity": DriftSeverity.HIGH
                if under_billed
                else DriftSeverity.MEDIUM,
                "tag": "under-billed" if under_billed else "over-billed",
            }
        )

    # Placement resources the plan does not bill for at all.
    if flag_untracked:
        untracked = dict(unmapped)
        for component_type, amount in mapped.items():
            if component_type not in tracked_types:
                untracked[component_type] = amount
        for resource_class, amount in sorted(untracked.items()):
            if amount <= 0:
                continue
            drifts.append(
                {
                    "resource_class": resource_class,
                    "billed": 0,
                    "actual": amount,
                    "severity": DriftSeverity.HIGH,
                    "tag": "no matching OfferingComponent",
                }
            )

    return drifts


def detect_untracked_volume_types(
    volume_type_usages: dict,
    tracked_types: set,
) -> list[dict]:
    """Flag Cinder volume types in use that have no matching ``gigabytes_<type>``
    OfferingComponent — the storage twin of the VGPU under-billing case.

    Only meaningful in dynamic storage mode; in fixed mode every volume type
    rolls into the single ``storage`` component, so there is no per-type gap and
    the caller should not invoke this.

    :param volume_type_usages: ``{quota_name: gigabytes_in_use}``, typically the
        ``gigabytes_*`` entries of ``tenant.quota_usages``.
    :param tracked_types: component types the plan bills for.
    """
    drifts: list[dict] = []
    for quota_name, amount in sorted(volume_type_usages.items()):
        if not is_valid_volume_type_name(quota_name):
            continue
        if amount <= 0 or quota_name in tracked_types:
            continue
        drifts.append(
            {
                "resource_class": quota_name,
                "billed": 0,
                "actual": amount,
                "severity": DriftSeverity.HIGH,
                "tag": "no matching OfferingComponent",
            }
        )
    return drifts


# --- Placement-sourced ComponentUsage ----------------------------------------
#
# Opt-in alternative to flavor-derived billing: source compute usage straight
# from Placement allocations. Reuses the reconciliation pure functions
# (aggregate_placement_allocations, placement_to_component_values). Enabled per
# offering via plugin_options["billing_source"] == "placement".


def idle_server_ids(servers: list[dict], previous: dict) -> set[str]:
    """Servers that stayed stopped for the whole interval being billed.

    A poll bills the interval since the previous one at the values it reads,
    so a server read as stopped now may have run for most of that interval. It
    is left out only if it is stopped now (``INACTIVE_INSTANCE_STATES``) and
    its ``updated`` is exactly what the previous poll read (``previous``, by
    server ID). Every start, stop, suspend or resume moves ``updated``, and the
    tenant cannot set it, so an unchanged value means the server did not run.
    Both values are Nova's, so no clock is compared and skew between Nova and
    Waldur cannot matter. A server the previous poll did not see, or without
    an ``updated``, is billed.
    """
    return {
        server["id"]
        for server in servers
        if server["status"] in INACTIVE_INSTANCE_STATES
        and server.get("updated")
        and previous.get(server["id"]) == server["updated"]
    }


def load_server_snapshot(tenant) -> dict:
    """Each server's ``updated`` as the previous poll stored it, by server ID."""
    snapshot = openstack_billing_models.TenantServerSnapshot.objects.filter(
        tenant=tenant
    ).first()
    return dict(snapshot.servers) if snapshot else {}


def save_server_snapshot(tenant, servers: list[dict]):
    """Store each server's ``updated`` for the next poll to compare against.

    A poll that cannot list the servers, or fails to record usage, stores
    nothing, and the next poll compares against an older snapshot: an
    ``updated`` unchanged across the longer span is unchanged across the
    interval inside it too.
    """
    openstack_billing_models.TenantServerSnapshot.objects.update_or_create(
        tenant=tenant,
        defaults={
            "taken_at": timezone.now(),
            "servers": {s["id"]: s.get("updated") for s in servers},
        },
    )


def active_server_compute(servers: list[dict], idle_ids: set[str]) -> dict:
    """Cores and RAM (MiB) of every server not in ``idle_ids``.

    ``servers`` is the shape ``OpenStackBackend.get_tenant_server_compute``
    returns.
    """
    cores = ram = 0
    for server in servers:
        if server["id"] in idle_ids:
            continue
        cores += server["vcpus"]
        ram += server["ram"]
    return {CORES_TYPE: cores, RAM_TYPE: ram}


def released_server_ids(servers: list[dict], previous: dict) -> set[str]:
    """Servers that held no PCI device for the whole interval being billed.

    Nova keeps the devices of a stopped, suspended or shelved server assigned
    to it, and frees them once the server is on no compute host: it was
    offloaded, or never found a host at all. An offloaded server is left out
    only if its ``updated`` is what the previous poll read (``previous``, by
    server ID), so the interval it is offloaded in is still billed.
    """
    return {
        server["id"]
        for server in servers
        if not server["has_host"]
        and (
            not server["launched"]
            or (
                server.get("updated")
                and previous.get(server["id"]) == server["updated"]
            )
        )
    }


def pci_alias_usages(servers: list[dict], released_ids: set[str]) -> dict | None:
    """PCI devices requested by every server not in ``released_ids``, by alias name.

    None when a server's flavor extra specs are unknown.
    """
    totals: dict[str, int] = {}
    for server in servers:
        if server["id"] in released_ids:
            continue
        if server["pci_aliases"] is None:
            return None
        for alias, count in server["pci_aliases"].items():
            totals[alias] = totals.get(alias, 0) + count
    return totals


def save_server_usages(servers: list[dict], released_ids: set[str], accumulated: dict):
    """Split what a poll added to each PCI device component between the servers.

    ``accumulated`` is what ``import_current_usages`` returns. The last server
    takes the rounding remainder, so that the servers add up to the bill.
    """
    ServerUsage = openstack_billing_models.ServerComponentUsage
    holders = [s for s in servers if s["id"] not in released_ids]
    if any(s["pci_aliases"] is None for s in holders):
        # This poll billed no devices.
        return
    for alias, (component_usage, added) in accumulated.items():
        counts = [
            (s, s["pci_aliases"][alias]) for s in holders if s["pci_aliases"].get(alias)
        ]
        total = sum(count for _, count in counts)
        if not total or not added:
            continue
        usages = dict(
            ServerUsage.objects.filter(component_usage=component_usage).values_list(
                "server_id", "usage"
            )
        )
        remaining = added
        rows = []
        for index, (server, count) in enumerate(counts, start=1):
            share = (
                remaining
                if index == len(counts)
                else (added * count / total).quantize(Decimal("0.000001"))
            )
            remaining -= share
            rows.append(
                ServerUsage(
                    component_usage=component_usage,
                    server_id=server["id"],
                    server_name=server["name"],
                    usage=usages.get(server["id"], Decimal(0)) + share,
                )
            )
        ServerUsage.objects.bulk_create(
            rows,
            update_conflicts=True,
            unique_fields=["component_usage", "server_id"],
            update_fields=["server_name", "usage"],
        )


def collect_placement_allocations(
    tenant, excluded_backend_ids: set[str] | frozenset[str] = frozenset()
) -> dict:
    """Sum Placement allocations across all of a tenant's instances.

    One ``PlacementClient`` per tenant. Instances with no ``backend_id`` or no
    Placement record contribute nothing — transient (just created) or never
    scheduled — mirroring the reconciliation audit. Instances whose backend id
    is in ``excluded_backend_ids`` are skipped without asking Placement.
    Returns a flat ``{resource_class: total}`` dict.
    """
    backend = tenant.get_backend()
    placement = get_placement_client(backend.admin_session)
    instances = (
        openstack_models.Instance.objects.filter(tenant=tenant)
        .exclude(backend_id="")
        .exclude(backend_id__isnull=True)
        .exclude(backend_id__in=excluded_backend_ids)
    )
    totals: dict[str, int] = {}
    for instance in instances:
        allocations = placement.get_allocations(instance.backend_id)
        for resource_class, amount in aggregate_placement_allocations(
            allocations
        ).items():
            totals[resource_class] = totals.get(resource_class, 0) + amount
    return totals


def merge_placement_usages(quota_usages: dict, placement_totals: dict) -> dict:
    """Overlay Placement-derived compute usage onto quota-derived usage.

    cores/ram are replaced with the Placement-aggregated values; specialty
    resource classes (VGPU, PCI_DEVICE, custom) become one component each,
    matched to an ``OfferingComponent`` by lowercased class name (``VGPU`` ->
    ``vgpu``). A class with no matching component is logged and skipped by
    ``import_current_usages``, so it is surfaced but never billed.

    Storage and every other quota-sourced component are left untouched —
    Placement ``DISK_GB`` is deliberately ignored (see
    ``PLACEMENT_CLASSES_IGNORED``): instance storage is Cinder volumes, a
    subsystem Placement does not track.
    """
    mapped, unmapped = placement_to_component_values(placement_totals)
    result = dict(quota_usages)
    result[CORES_TYPE] = mapped.get(CORES_TYPE, 0)
    result[RAM_TYPE] = mapped.get(RAM_TYPE, 0)
    for resource_class, amount in unmapped.items():
        if amount > 0:
            result[resource_class.lower()] = amount
    return result
