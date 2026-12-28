from datetime import timedelta

from waldur_core.configuration.groups import declared_in
from waldur_core.core import WaldurExtension
from waldur_mastermind.marketplace import settings_groups
from waldur_mastermind.marketplace.accounts import settings_groups as accounts_groups
from waldur_mastermind.marketplace.catalog import settings_groups as catalog_groups
from waldur_mastermind.marketplace.orders import settings_groups as orders_groups
from waldur_mastermind.marketplace.posix import settings_groups as posix_groups
from waldur_mastermind.marketplace.resources import settings_groups as resources_groups
from waldur_mastermind.marketplace.software_catalog import (
    settings_groups as software_catalog_groups,
)
from waldur_mastermind.marketplace.usage import settings_groups as usage_groups


class MarketplaceExtension(WaldurExtension):
    @staticmethod
    def settings_groups():
        return declared_in(
            settings_groups,
            accounts_groups,
            catalog_groups,
            orders_groups,
            posix_groups,
            resources_groups,
            software_catalog_groups,
            usage_groups,
        )

    @staticmethod
    def django_app():
        return "waldur_mastermind.marketplace"

    @staticmethod
    def is_assembly():
        return True

    @staticmethod
    def django_urls():
        from .urls import urlpatterns

        return urlpatterns

    @staticmethod
    def rest_urls():
        from .urls import register_in

        return register_in

    @staticmethod
    def celery_tasks():
        from celery.schedules import crontab

        return {
            "pull-service-properties": {
                "task": "waldur_mastermind.marketplace.ServicePropertiesListPullTask",
                "schedule": timedelta(hours=24),
                "args": (),
            },
            "pull-service-resources": {
                "task": "waldur_mastermind.marketplace.ServiceResourcesListPullTask",
                # Pull resources strictly at the beginning of an hour
                "schedule": crontab(minute=0),
                "args": (),
            },
            "waldur-marketplace-calculate-usage": {
                "task": "waldur_mastermind.marketplace.calculate_usage_for_current_month",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "waldur-marketplace-re-evaluate-usage-limit-restrictions": {
                "task": "waldur_mastermind.marketplace.re_evaluate_usage_limit_restrictions",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "waldur-marketplace-lift-reset-spending-limit-restrictions": {
                "task": "waldur_mastermind.marketplace.lift_reset_spending_limit_restrictions",
                "schedule": timedelta(minutes=5),
                "args": (),
            },
            "waldur-marketplace-resume-api-keys-under-limit": {
                "task": "waldur_mastermind.marketplace.resume_api_keys_under_limit",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "waldur-marketplace-resume-api-keys-after-limit-reset": {
                "task": "waldur_mastermind.marketplace.resume_api_keys_after_limit_reset",
                "schedule": timedelta(minutes=5),
                "args": (),
            },
            "waldur-marketplace-retry-failed-api-key-limit-pauses": {
                "task": "waldur_mastermind.marketplace.retry_failed_api_key_limit_pauses",
                "schedule": timedelta(minutes=5),
                "args": (),
            },
            "waldur-marketplace-prune-api-key-daily-usage": {
                "task": "waldur_mastermind.marketplace.prune_api_key_daily_usage",
                "schedule": crontab(minute=20, hour=2),
                "args": (),
            },
            "waldur-marketplace-rotate-due-api-keys": {
                "task": "waldur_mastermind.marketplace.rotate_due_api_keys",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "waldur-marketplace-send-outdated-api-key-models": {
                "task": "waldur_mastermind.marketplace.send_outdated_api_key_models",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "waldur-marketplace-sync-component-usage-summaries": {
                "task": "waldur_mastermind.marketplace.sync_component_usage_summaries",
                "schedule": timedelta(days=1),
                "args": (),
            },
            "terminate_resources_if_project_end_date_has_been_reached": {
                "task": "waldur_mastermind.marketplace.terminate_resources_if_project_end_date_has_been_reached",
                # Set specific time 1:40 to avoid conflicts with regular pulls
                # and with the task terminate_expired_resources
                "schedule": crontab(minute=40, hour=1),
                "args": (),
            },
            "terminate_resources_in_state_erred_without_backend_id_and_failed_terminate_order": {
                "task": "waldur_mastermind.marketplace.terminate_resources_in_state_erred_without_backend_id_and_failed_terminate_order",
                "schedule": timedelta(days=1),
                "args": (),
            },
            "process_pending_start_date_orders": {
                "task": "waldur_mastermind.marketplace.process_pending_start_date_orders",
                "schedule": timedelta(hours=2),
                "args": (),
            },
            "process_pending_project_orders": {
                "task": "waldur_mastermind.marketplace.process_pending_project_orders",
                "schedule": timedelta(hours=2),
                "args": (),
            },
            "notification_about_project_ending": {
                "task": "waldur_mastermind.marketplace.notification_about_project_ending",
                "schedule": crontab(minute=0, hour=10),
                "args": (),
            },
            "notification_about_resource_ending": {
                "task": "waldur_mastermind.marketplace.notification_about_resource_ending",
                "schedule": crontab(minute=0, hour=10),
                "args": (),
            },
            "notify_about_stale_resource": {
                "task": "waldur_mastermind.marketplace.notify_about_stale_resource",
                "schedule": crontab(minute=0, hour=15, day_of_month="5"),
                "args": (),
            },
            "terminate_expired_resources": {
                "task": "waldur_mastermind.marketplace.terminate_expired_resources",
                # Set specific time 1:20 to avoid conflicts with regular pulls
                # and with the task terminate_resources_if_project_end_date_has_been_reached
                "schedule": crontab(minute=20, hour=1),
                "args": (),
            },
            "process_maintenance_announcement_transitions": {
                "task": "waldur_mastermind.marketplace.process_maintenance_announcement_transitions",
                # Auto start/complete maintenance announcements when their
                # scheduled window is reached; every 5 minutes keeps the lag low.
                "schedule": crontab(minute="*/5"),
                "args": (),
            },
            "send_telemetry": {
                "task": "waldur_mastermind.marketplace.send_metrics",
                "schedule": timedelta(days=1),
                "args": (),
            },
            "mark_resources_as_erred_after_timeout": {
                "task": "waldur_mastermind.marketplace.mark_resources_as_erred_after_timeout",
                "schedule": timedelta(hours=2),
                "args": (),
            },
            "remove_deleted_robot_accounts": {
                "task": "waldur_mastermind.marketplace.remove_deleted_robot_accounts",
                "schedule": timedelta(days=1),
                "args": (),
            },
            "update_daily_consent_history": {
                "task": "waldur_mastermind.marketplace.update_daily_consent_history",
                "schedule": timedelta(days=1),
                "args": (),
            },
            "revoke_outdated_consents": {
                "task": "waldur_mastermind.marketplace.revoke_outdated_consents",
                "schedule": timedelta(days=1),
                "args": (),
            },
            "cleanup_stale_offering_users": {
                "task": "waldur_mastermind.marketplace.cleanup_stale_offering_users",
                "schedule": timedelta(days=1),
                "args": (),
            },
            "reconcile_robot_account_access": {
                "task": "waldur_mastermind.marketplace.reconcile_robot_account_access",
                "schedule": crontab(minute=30, hour=2),  # Run daily at 2:30 AM
                "args": (),
            },
            "reconcile_removed_project_accounts": {
                "task": "waldur_mastermind.marketplace.reconcile_removed_project_accounts",
                # After terminate_resources_if_project_end_date_has_been_reached
                # (1:40), so a project it removes gets its own close first.
                "schedule": crontab(minute=10, hour=3),
                "args": (),
            },
            "cleanup_usage_poll_records": {
                "task": "waldur_mastermind.marketplace.cleanup_usage_poll_records",
                "schedule": timedelta(days=1),
                "args": (),
            },
        }
