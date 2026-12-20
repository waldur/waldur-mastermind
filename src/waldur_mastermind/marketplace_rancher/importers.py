from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions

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


def import_cluster(offering, plan, project, backend_id, additional_details):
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

    def _import_cluster():
        try:
            return backend.import_cluster(
                backend_id=backend_id,
                project=project,
                tenant_uuid=tenant_uuid,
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
