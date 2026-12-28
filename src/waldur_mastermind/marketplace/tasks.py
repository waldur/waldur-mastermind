import logging
import uuid as uuid_mod

import requests
from celery import shared_task
from django.conf import settings
from django.contrib.contenttypes.models import ContentType

from waldur_core import _get_version
from waldur_core.configuration.models import Source
from waldur_core.core import features as core_features
from waldur_core.core import models as core_models
from waldur_core.core import utils as core_utils
from waldur_core.logging import models as logging_models
from waldur_core.structure import tasks as structure_tasks
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
)
from waldur_mastermind.marketplace.settings_groups import (
    ServiceDeskSettings,
    TelemetrySettings,
)
from waldur_mastermind.marketplace.software_catalog.tasks import (  # noqa: F401
    NAME_TO_CATALOG_TYPE,
    catalog_config_for,
    cleanup_old_software_catalogs,
    import_software_catalog,
    update_single_software_catalog,
    update_software_catalogs,
)

logger = logging.getLogger(__name__)


@shared_task(name="waldur_mastermind.marketplace.send_metrics")
def send_metrics():
    """Send anonymous usage metrics and telemetry data to the Waldur team."""
    if not settings.TELEMETRY_ENABLED:
        return

    if not core_features.is_enabled("deployment.send_metrics"):
        return

    # skip sending if setting is unset
    telemetry_settings = TelemetrySettings.load()
    if not telemetry_settings.url:
        return

    deployment_id = telemetry_settings.deployment_id
    if not deployment_id:
        deployment_id = uuid_mod.uuid4().hex
        TelemetrySettings.change(
            {"deployment_id": deployment_id}, source=Source.APPLICATION
        )

    deployment_type = core_utils.get_deployment_type()
    first_event = logging_models.Event.objects.order_by("created").first()
    installation_date = (
        first_event.created.strftime("%Y-%m-%d %H:%M:%S.%f%z") if first_event else None
    )
    installation_date_str = str(installation_date) if installation_date else None
    service_desk_settings = ServiceDeskSettings.load()
    params = {
        "deployment_id": deployment_id,
        "deployment_type": deployment_type,
        "helpdesk_backend": service_desk_settings.active_backend_type,
        "helpdesk_integration_status": service_desk_settings.enabled,
        "number_of_users": core_models.User.objects.filter(is_active=True).count(),
        "number_of_offerings": catalog_models.Offering.objects.filter(
            state__in=(
                OfferingStates.ACTIVE,
                OfferingStates.PAUSED,
                OfferingStates.UNAVAILABLE,
            )
        ).count(),
        "types_of_offering": list(
            catalog_models.Offering.objects.filter(
                state__in=(
                    OfferingStates.ACTIVE,
                    OfferingStates.PAUSED,
                    OfferingStates.UNAVAILABLE,
                )
            )
            .order_by()
            .values_list("type", flat=True)
            .distinct()
        ),
        "version": _get_version(),
    }
    if installation_date_str:
        params["installation_date"] = installation_date_str
    url = telemetry_settings.url + f"v{telemetry_settings.version}/metrics/"
    try:
        response = requests.post(url, json=params, timeout=30)
    except requests.RequestException as e:
        # Telemetry is best-effort; network failures should not surface as
        # task errors.
        logger.warning("Failed to send telemetry metrics to %s: %s", url, e)
        return None

    if response.status_code != 200:
        logger.warning(
            "Error when sending telemetry metrics, status code: %s, text: %s",
            response.status_code,
            response.text,
        )

    return response


class _MarketplaceAwareServiceListPullTask(structure_tasks.ServiceListPullTask):
    """ServiceListPullTask narrowed to ServiceSettings that are the scope of
    at least one non-archived marketplace Offering."""

    def get_pulled_objects(self):
        qs = super().get_pulled_objects()
        settings_ct = ContentType.objects.get_for_model(self.model)
        referenced_ids = (
            catalog_models.Offering.objects.filter(content_type=settings_ct)
            .exclude(state=OfferingStates.ARCHIVED)
            .values_list("object_id", flat=True)
        )
        return qs.filter(id__in=referenced_ids)


class ServicePropertiesListPullTask(_MarketplaceAwareServiceListPullTask):
    """Pull service properties from settings tied to live marketplace offerings."""

    name = "waldur_mastermind.marketplace.ServicePropertiesListPullTask"
    pull_task = structure_tasks.ServicePropertiesPullTask


class ServiceResourcesListPullTask(_MarketplaceAwareServiceListPullTask):
    """Pull resources from settings tied to live marketplace offerings."""

    name = "waldur_mastermind.marketplace.ServiceResourcesListPullTask"
    pull_task = structure_tasks.ServiceResourcesPullTask


# Celery autodiscovery imports only this module, so it must import every
# domain tasks module for their tasks to be registered.
from waldur_mastermind.marketplace.accounts import (  # noqa: E402, F401
    tasks as accounts_tasks,
)
from waldur_mastermind.marketplace.api_keys.tasks import (  # noqa: E402, F401
    prune_api_key_daily_usage,
    resume_api_keys_after_limit_reset,
    resume_api_keys_under_limit,
    retry_failed_api_key_limit_pauses,
    rotate_due_api_keys,
    send_offering_api_key_models,
    send_outdated_api_key_models,
)
from waldur_mastermind.marketplace.catalog import (  # noqa: E402, F401
    tasks as catalog_tasks,
)
from waldur_mastermind.marketplace.maintenance.tasks import (  # noqa: E402, F401
    process_maintenance_announcement_transitions,
)
from waldur_mastermind.marketplace.offering_merge.tasks import (  # noqa: E402, F401
    execute_offering_merge,
    undo_offering_merge,
)
from waldur_mastermind.marketplace.orders import (  # noqa: E402, F401
    tasks as orders_tasks,
)
from waldur_mastermind.marketplace.posix.tasks import (  # noqa: E402, F401
    backfill_provider_project_groups,
)
from waldur_mastermind.marketplace.resources import (  # noqa: E402, F401
    tasks as resources_tasks,
)
from waldur_mastermind.marketplace.usage.tasks import (  # noqa: E402, F401
    MAX_USAGE_SUMMARY_DECIMAL,
    _bulk_aggregate_fixed_usage,
    _bulk_aggregate_reported_usage,
    calculate_allocated_for_month,
    calculate_consumed_for_month,
    calculate_usage_for_current_month,
    cleanup_usage_poll_records,
    evaluate_usage_limit_restriction_task,
    re_evaluate_usage_limit_restrictions,
    refresh_component_usage_summary,
    sync_component_usage_summaries,
)
