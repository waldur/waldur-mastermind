from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers
from rest_framework.request import Request

from waldur_core.core.permissions import has_staff_access
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.resources.importers import (
    ensure_backend_resource_not_imported,
    get_offering_scope,
    import_backend_resource,
)
from waldur_mastermind.marketplace.resources.utils import get_resource_state
from waldur_mastermind.marketplace_rancher import executors
from waldur_openstack import models as openstack_models
from waldur_openstack.permissions import can_manage_project
from waldur_rancher import models as rancher_models
from waldur_rancher.exceptions import RancherException


def create_marketplace_resource(
    cluster: rancher_models.Cluster,
    offering: catalog_models.Offering,
    plan: catalog_models.Plan | None,
) -> resources_models.Resource:
    """The marketplace resource of a cluster imported through ``offering``.

    A cluster imported directly, without the marketplace, gets none.
    """
    return resources_services.create_resource(
        project=cluster.project,
        state=get_resource_state(cluster.state),
        created=cluster.created,
        plan=plan,
        offering=offering,
        name=cluster.name,
        scope=cluster,
    )


def get_tenant_of_imported_cluster(
    tenant_uuid, project: structure_models.Project, request: Request
) -> openstack_models.Tenant:
    """The OpenStack tenant the caller says the cluster runs in.

    The nodes of the cluster get linked to the instances of the tenant and are
    deleted together with them. So the caller has to manage the project of the
    tenant, seeing it is not enough, and the tenant has to belong to the
    organization the cluster is imported into. Staff also import managed
    clusters, whose tenant can belong to the provider.
    """
    tenant_uuid = serializers.UUIDField().run_validation(tenant_uuid)
    tenant = openstack_models.Tenant.objects.filter(uuid=tenant_uuid).first()
    if (
        not tenant
        or not can_manage_project(request, tenant.project)
        or (
            tenant.project.customer_id != project.customer_id
            and not has_staff_access(request)
        )
    ):
        raise rf_exceptions.ValidationError(_("OpenStack tenant is not found."))
    return tenant


def import_cluster(offering, plan, project, backend_id, additional_details, request):
    service_settings = get_offering_scope(offering, structure_models.ServiceSettings)
    if not isinstance(additional_details, dict):
        raise rf_exceptions.ValidationError(
            _("additional_details must be a dictionary.")
        )
    ensure_backend_resource_not_imported(
        rancher_models.Cluster.objects.filter(
            service_settings=service_settings, backend_id=backend_id
        )
    )
    backend = service_settings.get_backend()
    tenant_uuid = additional_details.get("tenant_uuid")
    tenant = (
        get_tenant_of_imported_cluster(tenant_uuid, project, request)
        if tenant_uuid
        else None
    )

    def _import_cluster():
        try:
            return backend.import_cluster(
                backend_id=backend_id,
                project=project,
                tenant=tenant,
            )
        except RancherException as e:
            raise rf_exceptions.ValidationError(str(e))

    return import_backend_resource(
        offering,
        plan,
        _import_cluster,
        create_marketplace_resource,
        executor=executors.ManagedRancherImportExecutor,
    )
