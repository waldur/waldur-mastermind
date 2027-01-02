from novaclient import exceptions as nova_exceptions

from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.resources.importers import (
    ensure_backend_resource_not_imported,
    get_offering_scope,
    import_backend_resource,
)
from waldur_mastermind.marketplace_openstack import utils
from waldur_openstack import executors as openstack_executors
from waldur_openstack import models as openstack_models
from waldur_openstack.exceptions import OpenStackBackendError


def import_tenant(offering, plan, project, backend_id, additional_details, request):
    service_settings = get_offering_scope(offering, structure_models.ServiceSettings)
    ensure_backend_resource_not_imported(
        openstack_models.Tenant.objects.filter(
            service_settings=service_settings, backend_id=backend_id
        )
    )
    backend = service_settings.get_backend()
    return import_backend_resource(
        offering,
        plan,
        lambda: backend.import_tenant(backend_id=backend_id, project=project),
        utils.create_marketplace_resource,
        executor=openstack_executors.TenantImportExecutor,
    )


def import_instance(offering, plan, project, backend_id, additional_details, request):
    tenant = get_offering_scope(offering, openstack_models.Tenant)
    ensure_backend_resource_not_imported(
        openstack_models.Instance.objects.filter(tenant=tenant, backend_id=backend_id)
    )
    backend = tenant.get_backend()

    def _import_instance():
        try:
            return backend.import_instance(
                tenant, backend_id=backend_id, project=project
            )
        except nova_exceptions.NotFound as e:
            # The backend leaves this one Nova error as it is: a periodic pull
            # tells an instance deleted in OpenStack by it.
            raise OpenStackBackendError(e)

    return import_backend_resource(
        offering,
        plan,
        _import_instance,
        utils.create_marketplace_resource,
        executor=openstack_executors.InstancePullExecutor,
    )


def import_volume(offering, plan, project, backend_id, additional_details, request):
    tenant = get_offering_scope(offering, openstack_models.Tenant)
    ensure_backend_resource_not_imported(
        openstack_models.Volume.objects.filter(tenant=tenant, backend_id=backend_id)
    )
    backend = tenant.get_backend()
    return import_backend_resource(
        offering,
        plan,
        lambda: backend.import_volume(tenant, backend_id=backend_id, project=project),
        utils.create_marketplace_resource,
    )
