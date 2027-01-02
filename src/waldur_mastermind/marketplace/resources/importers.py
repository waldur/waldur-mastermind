from collections.abc import Callable

from django.db import connection, transaction
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions
from rest_framework.request import Request

from waldur_core.core import events as domain_events
from waldur_core.structure import events as structure_events
from waldur_core.structure import models as structure_models
from waldur_core.structure.exceptions import ServiceBackendError
from waldur_mastermind.marketplace import plugins
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.resources import models as resources_models


def get_offering_scope[T](
    offering: catalog_models.Offering, expected_type: type[T]
) -> T:
    scope = offering.scope
    if not isinstance(scope, expected_type):
        raise rf_exceptions.ValidationError(
            _("Offering does not have a valid scope for resource import.")
        )
    return scope


def import_resource(
    offering: catalog_models.Offering,
    plan: catalog_models.Plan | None,
    project: structure_models.Project,
    backend_id: str,
    additional_details: dict | None = None,
    *,
    request: Request,
) -> resources_models.Resource:
    """Import a backend resource once, also when two requests arrive together."""
    with transaction.atomic():
        lock_import_of_backend_resource(offering, backend_id)
        return plugins.manager.import_resource(
            offering,
            plan,
            project,
            backend_id,
            additional_details,
            request=request,
        )


def lock_import_of_backend_resource(
    offering: catalog_models.Offering, backend_id: str
) -> None:
    """Make other imports of the same backend resource wait until the current
    transaction ends. Call it inside ``transaction.atomic()``, before the
    importer checks whether the resource has been imported already.

    There is no row to lock before the first import creates one. The key names
    the offering's scope and not the offering, as two offerings can share it.
    """
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            [
                "marketplace.import:"
                f"{offering.content_type_id}:{offering.object_id}:{backend_id}"
            ],
        )


def ensure_backend_resource_not_imported(queryset) -> None:
    if queryset.exists():
        raise rf_exceptions.ValidationError(_("Resource has been imported already."))


def import_backend_resource[T: structure_models.BaseResource](
    offering: catalog_models.Offering,
    plan: catalog_models.Plan | None,
    import_backend: Callable[[], T],
    create_marketplace_resource: Callable[
        [T, catalog_models.Offering, catalog_models.Plan | None],
        resources_models.Resource,
    ],
    executor=None,
) -> resources_models.Resource:
    """Shared tail of the plugin resource importers.

    ``import_backend`` creates the plugin's own resource from the backend, and
    ``create_marketplace_resource`` the marketplace resource for it, which is
    returned. Both are the plugin's: the importer depends on the second one's
    result, so it is a call and not a subscriber of ``ResourceImported``,
    which is published afterwards for what reacts to an import.

    An import is all or nothing: when a step fails or a cost policy refuses
    the resource, what the earlier steps saved is rolled back. The request's
    own transaction does not do that, as a 400 answer commits it, and a record
    left behind would make the next attempt fail as imported already.
    """
    try:
        with transaction.atomic():
            resource = import_backend()
            marketplace_resource = create_marketplace_resource(resource, offering, plan)

            domain_events.publish(
                structure_events.ResourceImported(
                    resource=resource, offering=offering, plan=plan
                )
            )

            if executor:
                transaction.on_commit(lambda: executor.execute(resource))
    except ServiceBackendError as e:
        raise rf_exceptions.ValidationError(str(e))

    return marketplace_resource
