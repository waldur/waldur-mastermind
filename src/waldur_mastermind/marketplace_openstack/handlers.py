import logging
from typing import cast

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction

from waldur_core.core import utils as core_utils
from waldur_core.core.enums import CoreStates
from waldur_core.quotas.models import QuotaUsage
from waldur_core.structure import events as structure_events
from waldur_mastermind.marketplace import enums as marketplace_enums
from waldur_mastermind.marketplace.catalog import events as catalog_events
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import services as catalog_services
from waldur_mastermind.marketplace.catalog.models import Offering
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
    OPENSTACK_VOLUME_OFFERING,
    BillingTypes,
    LimitPeriods,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.resources.models import Resource
from waldur_openstack import events as openstack_events
from waldur_openstack import handlers as openstack_handlers
from waldur_openstack import models as openstack_models
from waldur_openstack.models import (
    FloatingIP,
    Instance,
    Network,
    Port,
    Router,
    Tenant,
    Volume,
    VolumeType,
)
from waldur_openstack.utils import volume_type_name_to_quota_name

from . import (
    STORAGE_MODE_FIXED,
    metrics,
    tasks,
    utils,
)
from .options import OpenStackPluginOptions, OpenStackSecretOptions

logger = logging.getLogger(__name__)


def create_offering_from_tenant(
    sender, instance: openstack_models.Tenant, created=False, **kwargs
):
    if created:
        return

    if not instance.tracker.has_changed("state"):
        return

    if instance.tracker.previous("state") != CoreStates.CREATING:
        return

    if instance.state != CoreStates.OK:
        return

    utils.create_offerings_for_volume_and_instance(instance)


def archive_offering(sender, instance: Tenant, **kwargs):
    """Archive marketplace offerings when OpenStack tenant is deleted."""
    catalog_services.archive_mirrored_offerings(
        catalog_models.Offering.objects.filter(scope=instance)
    )


def synchronize_volume_metadata_on_save(
    sender, instance: Volume, created=False, **kwargs
):
    volume = instance
    if not created and not set(volume.tracker.changed()) & {
        "size",
        "instance_id",
        "type_id",
    }:
        return

    try:
        resource = resources_models.Resource.objects.get(scope=volume)
    except ObjectDoesNotExist:
        logger.debug(
            "Skipping resource synchronization for OpenStack volume "
            "because marketplace resource does not exist. "
            "Resource ID: %s",
            instance.id,
        )
        return

    utils.import_volume_metadata(resource)


def synchronize_volume_metadata_on_pull(event: openstack_events.VolumePulled):
    volume = event.volume

    try:
        resource = resources_models.Resource.objects.get(scope=volume)
    except ObjectDoesNotExist:
        logger.debug(
            "Skipping resource synchronization for OpenStack volume "
            "because marketplace resource does not exist. "
            "Resource ID: %s",
            volume.id,
        )
        return

    utils.import_volume_metadata(resource)


def synchronize_instance_hypervisor_hostname(
    sender, instance: Instance, created=False, **kwargs
):
    if created:
        return

    if not created and not set(instance.tracker.changed()) & {
        "hypervisor_hostname",
    }:
        return

    try:
        resource = resources_models.Resource.objects.get(scope=instance)
    except ObjectDoesNotExist:
        logger.debug(
            "Skipping resource synchronization for OpenStack instance "
            "because marketplace resource does not exist. "
            "Resource ID: %s",
            instance.id,
        )
        return

    resources_services.sync_resource_from_backend(
        resource=resource,
        merge={
            "backend_metadata": {"hypervisor_hostname": instance.hypervisor_hostname}
        },
    )


def synchronize_instance_name(sender, instance: Instance, created=False, **kwargs):
    if not created and not set(instance.tracker.changed()) & {"name"}:
        return

    for volume in instance.volumes.all():
        try:
            resource = resources_models.Resource.objects.get(scope=volume)
        except ObjectDoesNotExist:
            logger.debug(
                "Skipping resource synchronization for OpenStack volume "
                "because marketplace resource does not exist. "
                "Resource ID: %s",
                instance.id,
            )
            continue

        resources_services.sync_resource_from_backend(
            resource=resource,
            merge={"backend_metadata": {"instance_name": volume.instance.name}},
        )


def synchronize_instance_after_pull(sender, instance: Instance, **kwargs):
    if (
        instance.tracker.has_changed("action")
        and instance.tracker.previous("action") == "Pull"
    ):
        try:
            resource = resources_models.Resource.objects.get(scope=instance)
            utils.import_instance_metadata(resource)
        except ObjectDoesNotExist:
            pass


def synchronize_directly_connected_ips(
    sender, instance: Instance, created=False, **kwargs
):
    if not created and not set(instance.tracker.changed()) & {
        "directly_connected_ips",
    }:
        return

    try:
        resource = resources_models.Resource.objects.get(scope=instance)
    except ObjectDoesNotExist:
        logger.debug(
            "Skipping resource synchronization for OpenStack instance "
            "because marketplace resource does not exist. "
            "Resource ID: %s",
            instance,
        )
        return

    utils.import_instance_metadata(resource)


def synchronize_ports(sender, instance: Port, created=False, **kwargs):
    port = instance
    # backend_id is watched too: a port requested with a fixed IP already
    # carries that address, so Neutron echoes it back and fixed_ips never changes.
    if not created and not set(port.tracker.changed()) & {
        "fixed_ips",
        "instance_id",
        "backend_id",
    }:
        return

    vms = {vm for vm in (port.instance_id, port.tracker.previous("instance_id")) if vm}

    for vm in vms:
        try:
            scope = openstack_models.Instance.objects.get(id=vm)
            resource = resources_models.Resource.objects.get(scope=scope)
        except ObjectDoesNotExist:
            logger.debug(
                "Skipping resource synchronization for OpenStack instance "
                "because marketplace resource does not exist. "
                "Resource ID: %s",
                vm,
            )
            continue

        utils.import_instance_metadata(resource)


def synchronize_floating_ips(
    sender, instance: openstack_models.FloatingIP, created=False, **kwargs
):
    floating_ip = instance
    if not created and not set(instance.tracker.changed()) & {
        "address",
        "port_id",
    }:
        return

    ports = {
        ip
        for ip in (
            floating_ip.port_id,
            floating_ip.tracker.previous("port_id"),
        )
        if ip
    }
    for ip_id in ports:
        try:
            scope = openstack_models.Instance.objects.get(ports__id=ip_id)
            resource = resources_models.Resource.objects.get(scope=scope)
        except ObjectDoesNotExist:
            logger.debug(
                "Skipping resource synchronization for OpenStack instance "
                "because marketplace resource does not exist. "
                "Resource ID: %s",
                ip_id,
            )
            continue

        utils.import_instance_metadata(resource)


def import_instance_metadata(vm):
    if not vm:
        return
    try:
        resource = resources_models.Resource.objects.get(scope=vm)
    # AttributeError can be raised by generic foreign key, WAL-2662
    except (ObjectDoesNotExist, AttributeError):
        logger.debug(
            "Skipping resource synchronization for OpenStack instance "
            "because marketplace resource does not exist. "
            "Virtual machine ID: %s",
            vm.id,
        )
    else:
        utils.import_instance_metadata(resource)


def synchronize_ports_on_delete(sender, instance: Port, **kwargs):
    try:
        vm = instance.instance
    except ObjectDoesNotExist:
        pass
    else:
        import_instance_metadata(vm)


def synchronize_floating_ips_on_delete(sender, instance: FloatingIP, **kwargs):
    if instance.port:
        import_instance_metadata(instance.port.instance)


def create_resource_of_volume_if_instance_created(
    sender, instance: Resource, created=False, **kwargs
):
    resource = instance

    scope_just_set = (
        created
        or resource.tracker.has_changed("content_type_id")
        or resource.tracker.has_changed("object_id")
    )
    if not scope_just_set:
        return

    if not resource.scope or not getattr(resource.offering, "scope", None):
        return

    if resource.offering.type != OPENSTACK_INSTANCE_OFFERING:
        return

    vm = cast(Instance, resource.scope)

    volume_offering = utils.get_offering(
        OPENSTACK_VOLUME_OFFERING, getattr(resource.offering, "scope", None)
    )
    if not volume_offering:
        return

    for volume in vm.volumes.all():
        if resources_models.Resource.objects.filter(scope=volume).exists():
            continue

        # The resource follows the volume's state only on a transition, so it
        # starts from the volume's current state: the volume of an imported
        # instance is already OK and may never transition again.
        volume_resource = resources_services.create_resource(
            project=resource.project,
            offering=volume_offering,
            created=resource.created,
            name=volume.name,
            scope=volume,
            state=resources_utils.get_resource_state(volume.state),
            backend_id=volume.backend_id or "",
        )
        utils.import_volume_metadata(volume_resource)


def create_marketplace_resource_for_imported_resources(
    event: structure_events.ResourceImported,
):
    if isinstance(event.resource, Instance | Volume | Tenant):
        utils.create_marketplace_resource_for_imported_resources(
            event.resource, event.offering, event.plan
        )


def import_resource_metadata_when_resource_is_created(
    sender, instance: resources_models.Resource, created=False, **kwargs
):
    """Import OpenStack resource metadata when marketplace resource is created
    or linked to its OpenStack scope.

    Order processing creates the resource first and links the instance later,
    so importing only on creation left internal_ips empty for ports whose
    requested fixed IP never changes afterwards.
    """
    update_fields = kwargs.get("update_fields")
    scope_fields = {"content_type", "content_type_id", "object_id"}
    # The metadata import saves the resource again with update_fields that
    # never include the scope, which keeps this handler from recursing.
    scope_just_set = (
        update_fields is None or bool(scope_fields & set(update_fields))
    ) and (
        instance.tracker.has_changed("content_type_id")
        or instance.tracker.has_changed("object_id")
    )
    if not created and not scope_just_set:
        return

    #  If the resource has just been created and the save_base method has not yet completed,
    #  then the resource.tracker.__exit__ method has not yet been called
    #  and the tracker includes the fields set when the resource was created.
    instance.tracker.set_saved_fields(fields=instance.tracker.changed())

    if isinstance(instance.scope, openstack_models.Volume):
        utils.import_volume_metadata(instance)

    if isinstance(instance.scope, openstack_models.Instance):
        utils.import_instance_metadata(instance)


def update_openstack_tenant_usages(
    sender, instance: QuotaUsage, created=False, **kwargs
):
    if not created:
        return

    if not isinstance(instance.scope, openstack_models.Tenant):
        return

    tenant = instance.scope

    try:
        resource = resources_models.Resource.objects.get(scope=tenant)
    except ObjectDoesNotExist:
        logger.debug(
            "Skipping usages synchronization for tenant because "
            "resource does not exist. OpenStack tenant ID: %s",
            tenant.id,
        )
        return

    transaction.on_commit(lambda: utils.import_usage(resource))


def import_usage_on_tenant_quotas_pulled(event: openstack_events.TenantQuotasPulled):
    tenant = event.tenant
    try:
        resource = resources_models.Resource.objects.get(scope=tenant)
    except ObjectDoesNotExist:
        logger.debug(
            "Skipping usages synchronization for tenant because "
            "resource does not exist. OpenStack tenant ID: %s",
            tenant.id,
        )
        return

    utils.import_usage(resource)


def create_offering_component_for_volume_type(
    sender, instance: VolumeType, created=False, **kwargs
):
    """Create marketplace offering component when OpenStack volume type is created."""
    volume_type = instance

    try:
        offering = catalog_models.Offering.objects.get(scope=volume_type.settings)
    except catalog_models.Offering.DoesNotExist:
        logger.warning(
            "Skipping synchronization of volume type with "
            "marketplace because offering for service settings is not have found. "
            "Settings ID: %s",
            volume_type.settings.id,
        )
        return

    storage_mode = OpenStackPluginOptions.of(offering).storage_mode
    if storage_mode == STORAGE_MODE_FIXED:
        logger.debug(
            "Skipping synchronization of volume type with "
            "marketplace because offering has fixed storage mode enabled. "
            "Offering ID: %s",
            offering.id,
        )
        return

    # Fields that mirror the volume type, refreshed on every sync.
    synced = dict(
        offering=offering,
        name="Storage (%s)" % volume_type.name,
        # It is expected that internal name of offering component related to volume type
        # matches storage quota name generated in OpenStack
        type=volume_type_name_to_quota_name(volume_type.name),
        description=volume_type.description,
        # Created by the volume type sync, not by the provider, so it
        # follows the plan like the other builtin components.
        billed_per_plan=True,
    )
    # It is assumed that article code and product code are filled manually via UI.
    # Accounting is the provider's to change as well, so it is set only when the
    # component is created: every sync re-saves each volume type, and writing it
    # here on update would revert whatever the provider chose.
    catalog_services.upsert_mirrored_scope_component(
        scope=volume_type,
        fields=synced,
        create_fields=dict(
            synced,
            measured_unit="GB",
            billing_type=BillingTypes.LIMIT,
            limit_period=LimitPeriods.MONTH,
        ),
    )


def delete_offering_component_for_volume_type(sender, instance: VolumeType, **kwargs):
    catalog_services.remove_mirrored_scope_components(scope=instance)


def synchronize_limits_when_storage_mode_is_switched(
    event: catalog_events.OfferingPluginOptionsChanged,
):
    """Subscribed in the transaction to
    ``catalog.events.OfferingPluginOptionsChanged``: a tenant offering whose
    storage mode is switched re-imports its resources' limits and usage."""
    offering = event.offering

    if offering.type != OPENSTACK_TENANT_OFFERING:
        return

    old_mode = event.previous_plugin_options.get("storage_mode")
    new_mode = (offering.plugin_options or {}).get("storage_mode")

    if not new_mode:
        logger.debug(
            "Skipping OpenStack tenant synchronization because new storage mode is not defined"
        )
        return

    if old_mode == new_mode:
        logger.debug(
            "Skipping OpenStack tenant synchronization because storage mode is not changed."
        )
        return

    logger.info(
        "Synchronizing OpenStack tenant limits because storage mode is switched "
        "from %s to %s",
        old_mode,
        new_mode,
    )

    resources = resources_models.Resource.objects.filter(offering=offering).exclude(
        state__in=(ResourceStates.TERMINATED, ResourceStates.TERMINATING)
    )

    for resource in resources:
        utils.import_limits_when_storage_mode_is_switched(resource)
        utils.import_usage(resource)

        serialized_resource = core_utils.serialize_instance(resource)
        transaction.on_commit(
            lambda: tasks.push_tenant_limits.delay(serialized_resource)
        )


def import_instances_and_volumes_if_tenant_has_been_imported(
    event: structure_events.ResourceImported,
):
    if isinstance(event.resource, Tenant):
        import_instances_and_volumes_of_tenant(event.resource)


def import_instances_and_volumes_when_tenant_is_pulled(
    event: openstack_events.TenantPulled,
):
    import_instances_and_volumes_of_tenant(event.tenant)


def import_instances_and_volumes_of_tenant(tenant: Tenant):
    # Ensure default categories exist before importing
    utils.get_offering_category_for_instance()
    utils.get_offering_category_for_volume()

    serialized_resource = core_utils.serialize_instance(tenant)
    transaction.on_commit(
        lambda: tasks.sync_instances_and_volumes_of_tenant.delay(serialized_resource)
    )


def import_new_instances_and_volumes_on_tenant_resources_pulled(
    event: openstack_events.TenantResourcesPulled,
):
    tasks.import_new_instances_and_volumes_of_tenant.delay(
        core_utils.serialize_instance(event.tenant)
    )


def synchronize_tenant_name(
    sender, instance: Tenant, offering=None, plan=None, **kwargs
):
    tenant = instance

    if not instance.tracker.has_changed("name"):
        return

    offerings = catalog_models.Offering.objects.filter(
        object_id=tenant.id, content_type=ContentType.objects.get_for_model(tenant)
    )

    for offering in offerings.filter(type=OPENSTACK_INSTANCE_OFFERING):
        catalog_services.write_mirrored_fields(
            row=offering, values={"name": utils.get_offering_name_for_instance(tenant)}
        )

    for offering in offerings.filter(type=OPENSTACK_VOLUME_OFFERING):
        catalog_services.write_mirrored_fields(
            row=offering, values={"name": utils.get_offering_name_for_volume(tenant)}
        )


def move_tenant_offerings_with_it(
    sender, instance: Tenant, created=False, update_fields=None, **kwargs
):
    """A tenant's own instance and volume offerings go where it goes.

    They are private to the tenant's project and organization. Left behind,
    the old project could keep ordering instances and volumes into the moved
    tenant, and the new one could not.
    """
    tenant = instance
    if not openstack_handlers.tenant_project_changed(tenant, created, update_fields):
        return
    offerings = catalog_models.Offering.objects.filter(
        object_id=tenant.id,
        content_type=ContentType.objects.get_for_model(tenant),
        type__in=(OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING),
    )
    for offering in offerings:
        catalog_services.write_mirrored_fields(
            row=offering,
            values={"project": tenant.project, "customer": tenant.project.customer},
        )


def synchronize_router_backend_metadata(
    sender, instance: Router, created=False, **kwargs
):
    router = instance

    if not created and not set(router.tracker.changed()) & {
        "fixed_ips",
    }:
        return

    try:
        resource: resources_models.Resource = resources_models.Resource.objects.get(
            scope=router.tenant
        )
    except ObjectDoesNotExist:
        logger.debug(
            "Skipping resource synchronization for OpenStack router "
            "because marketplace resource does not exist. "
            "Resource ID: %s",
            router.id,
        )
        return

    routers = dict(resource.backend_metadata.get("routers", {}))
    metadata_router_ips = set(routers.get(router.uuid.hex, []))
    metadata_all_ips = set(resource.backend_metadata.get("router_fixed_ips", []))
    new_ips = (metadata_all_ips - metadata_router_ips) | set(router.fixed_ips)
    routers[router.uuid.hex] = router.fixed_ips

    resources_services.sync_resource_from_backend(
        resource=resource,
        merge={
            "backend_metadata": {
                "router_fixed_ips": list(new_ips),
                "routers": routers,
            }
        },
    )


def tenant_does_not_exist_in_backend(event: openstack_events.TenantMissingInBackend):
    tenant = event.tenant

    for resource in resources_models.Resource.objects.filter(scope=tenant):
        try:
            resources_utils.terminate_resource(
                resource, core_utils.get_system_robot(), "Does not exist in backend."
            )
        except resources_utils.TerminationRefused as exc:
            logger.warning(
                "Resource %s of a tenant missing in the backend was not "
                "terminated: HTTP %s. %s",
                resource.uuid.hex,
                exc.status_code,
                exc.rendered,
            )


def set_mtu_when_network_has_been_created(
    sender, instance: Network, created=False, **kwargs
):
    if not created:
        return

    network = instance
    # this won't catch the situation when network is created on tenant creation
    resource = resources_models.Resource.objects.filter(scope=network.tenant).first()
    if not resource:
        return

    mtu = OpenStackPluginOptions.of(resource.offering).default_internal_network_mtu

    if mtu:
        network.mtu = mtu
        network.save()


def update_floating_ip_external_addresses(
    sender, instance: FloatingIP, created=False, **kwargs
):
    # Recompute when the address OR the port association changes. A floating IP
    # is often attached to an instance port in a later save that leaves the
    # address untouched, so triggering on address alone leaves external_address
    # (the 1:1 NAT public IP) unset and the VM looks like it has no public IP.
    if not (
        instance.tracker.has_changed("address")
        or instance.tracker.has_changed("port_id")
        or (created and instance.address)
    ):
        # The tenant's address index names the floating IP.
        if not created and instance.tracker.has_changed("name"):
            utils.schedule_tenant_ip_addresses_update(instance.tenant_id)
        return

    # Detaching refreshes the VM the floating IP was attached to as well, so the
    # VM is no longer found by an address it does not have any more.
    previous_port_id = (
        instance.tracker.previous("port_id")
        if not created and instance.tracker.has_changed("port_id")
        else None
    )
    utils.update_external_addresses_of_floating_ip(instance, previous_port_id)


def update_ip_addresses_on_floating_ip_delete(sender, instance: FloatingIP, **kwargs):
    port = openstack_models.Port.objects.filter(
        id=instance.port_id, instance__isnull=False
    ).first()
    if port:
        utils.update_external_addresses_of_instances({port.instance_id})
    utils.schedule_tenant_ip_addresses_update(instance.tenant_id)


def update_ip_addresses_on_port_change(
    sender, instance: openstack_models.Port, created=False, **kwargs
):
    changed = set(instance.tracker.changed())
    if not created and not changed & {"fixed_ips", "instance_id", "name"}:
        return
    if not created and "instance_id" in changed:
        # The port's floating IPs moved with it: the VM it left must stop
        # being found by them and the VM it joined must start.
        utils.update_external_addresses_of_instances(
            {instance.tracker.previous("instance_id"), instance.instance_id} - {None}
        )
    utils.schedule_tenant_ip_addresses_update(instance.tenant_id)


def update_ip_addresses_on_port_delete(
    sender, instance: openstack_models.Port, **kwargs
):
    if instance.instance_id:
        utils.update_external_addresses_of_instances({instance.instance_id})
    utils.schedule_tenant_ip_addresses_update(instance.tenant_id)


def update_ip_addresses_on_router_change(
    sender, instance: Router, created=False, **kwargs
):
    if not created and not set(instance.tracker.changed()) & {"fixed_ips", "name"}:
        return
    utils.schedule_tenant_ip_addresses_update(instance.tenant_id)


def update_ip_addresses_on_router_delete(sender, instance: Router, **kwargs):
    utils.schedule_tenant_ip_addresses_update(instance.tenant_id)


def update_ip_addresses_on_load_balancer_change(
    sender, instance: openstack_models.LoadBalancer, created=False, **kwargs
):
    # vip_port decides which floating IPs the index shows as attached to it.
    if not created and not set(instance.tracker.changed()) & {
        "vip_address",
        "vip_port_id",
        "name",
    }:
        return
    utils.schedule_tenant_ip_addresses_update(instance.tenant_id)


def update_ip_addresses_on_load_balancer_delete(
    sender, instance: openstack_models.LoadBalancer, **kwargs
):
    utils.schedule_tenant_ip_addresses_update(instance.tenant_id)


def _update_external_addresses_of_external_network(network_id):
    network = openstack_models.ExternalNetwork.objects.filter(id=network_id).first()
    if network:
        utils.update_external_addresses_of_service_settings(network.settings)


def update_external_addresses_on_external_subnet_change(
    sender, instance: openstack_models.ExternalSubnet, created=False, **kwargs
):
    # cidr matters even without a public range: an IPv6 address on an
    # external subnet is its own external address.
    if created:
        if not (instance.cidr or instance.public_ip_range):
            return
    elif not set(instance.tracker.changed()) & {"cidr", "public_ip_range"}:
        return
    _update_external_addresses_of_external_network(instance.network_id)


def update_external_addresses_on_external_subnet_delete(
    sender, instance: openstack_models.ExternalSubnet, **kwargs
):
    if not (instance.cidr or instance.public_ip_range):
        return
    _update_external_addresses_of_external_network(instance.network_id)


def update_instances_ip_external_addresses(
    event: catalog_events.OfferingCreated | catalog_events.OfferingSecretOptionsChanged,
):
    """Subscribed in the transaction to ``catalog.events.OfferingCreated`` and
    ``catalog.events.OfferingSecretOptionsChanged``: a tenant offering's
    floating IPs follow its external IP mapping."""
    offering = event.offering

    if offering.type != OPENSTACK_TENANT_OFFERING:
        return

    previous_mapping = OpenStackSecretOptions.from_dict(
        None
        if isinstance(event, catalog_events.OfferingCreated)
        else event.previous_secret_options
    ).ipv4_external_ip_mapping
    current_mapping = OpenStackSecretOptions.of(offering).ipv4_external_ip_mapping

    if previous_mapping == current_mapping:
        return

    utils.update_external_addresses_of_offering_floating_ips(offering)


def handle_openstack_tenant_order_creation(
    sender, instance: orders_models.Order, created, **kwargs
):
    order = instance

    if (
        created
        and order.type == OrderTypes.CREATE
        and order.offering.type == OPENSTACK_INSTANCE_OFFERING
    ):
        utils.set_ports_status_for_order(order, "BOOKED")


def handle_openstack_tenant_order_termination(
    sender, instance: orders_models.Order, created, **kwargs
):
    order = instance

    if created:
        return

    if (
        order.offering.type == OPENSTACK_INSTANCE_OFFERING
        and order.tracker.has_changed("state")
        and order.state
        in (
            marketplace_enums.OrderStates.ERRED,
            marketplace_enums.OrderStates.CANCELED,
            marketplace_enums.OrderStates.REJECTED,
        )
    ):
        utils.set_ports_status_for_order(order, "DOWN")


def synchronize_volume_metadata_on_resource_post_save(
    sender, instance: resources_models.Resource, created=False, **kwargs
):
    if created:
        return

    update_fields = kwargs.get("update_fields")
    if update_fields is not None and "object_id" not in update_fields:
        return

    if not instance.tracker.has_changed("object_id"):
        return

    if isinstance(instance.scope, openstack_models.Volume):
        utils.import_volume_metadata(instance)


def populate_volume_metadata_on_resource_creation(
    sender, instance: resources_models.Resource, created=False, **kwargs
):
    if not created:
        return

    if instance.offering.type != OPENSTACK_VOLUME_OFFERING:
        return

    size = instance.attributes.get("size")
    if not size:
        return

    instance.backend_metadata["size"] = size
    instance.save(update_fields=["backend_metadata"])


def sync_instance_metrics(
    event: catalog_events.OfferingCreated | catalog_events.OfferingPluginOptionsChanged,
):
    """Keep the tenants' instance and volume offerings in step with the provider.

    Subscribed in the transaction to ``catalog.events.OfferingCreated`` and
    ``catalog.events.OfferingPluginOptionsChanged``.
    """
    instance = event.offering
    created = isinstance(event, catalog_events.OfferingCreated)
    if instance.type in (OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING):
        # An aggregate never holds resources, so it has no metrics to show.
        if created and instance.parent_id and not utils.is_aggregate_offering(instance):
            metrics.sync_tenant_offering(instance)
        return
    if instance.type != OPENSTACK_TENANT_OFFERING:
        return
    transaction.on_commit(
        lambda: tasks.sync_instance_metric_offerings.delay(instance.id)
    )


def sync_aggregate_offerings_of_tenant_offering(
    sender, instance: Offering, created=False, raw=False, **kwargs
):
    """A tenant offering's VM and volume catalog entries follow it."""
    if raw or instance.type != OPENSTACK_TENANT_OFFERING:
        return
    utils.sync_aggregate_offerings(instance)


def sync_aggregate_offerings_of_organization_groups(
    sender, instance, action, reverse=False, **kwargs
):
    """Organization groups are saved after the offering, so follow them too."""
    if action not in ("post_add", "post_remove", "post_clear"):
        return
    if reverse:
        # A group's offerings changed: sync every tenant offering among them.
        pk_set = kwargs.get("pk_set")
        parents = Offering.objects.filter(type=OPENSTACK_TENANT_OFFERING)
        parents = (
            parents.filter(pk__in=pk_set)
            if pk_set
            else parents.filter(organization_groups=instance)
        )
        for parent in parents:
            utils.sync_aggregate_offerings(parent)
    elif instance.type == OPENSTACK_TENANT_OFFERING:
        utils.sync_aggregate_offerings(instance)
