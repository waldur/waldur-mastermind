from waldur_mastermind.marketplace.api_keys.handlers import (  # noqa: F401
    revoke_api_keys_of_deleted_user,
    update_api_keys_on_resource_models_change,
    update_api_keys_when_offering_models_change,
)
from waldur_mastermind.marketplace.maintenance.handlers import (  # noqa: F401
    MAINTENANCE_STATE_HANDLERS,
    log_maintenance_announcement_deleted,
    log_maintenance_announcement_events,
)
from waldur_mastermind.marketplace.posix.handlers import (  # noqa: F401
    POOL_COUNTER_FIELDS,
    backfill_project_groups_when_enabled,
    backfill_project_groups_when_pool_saved,
    create_provider_project_group_for_resource,
    create_provider_project_group_on_order_approval,
    protect_pool_holding_project_group_gids,
    release_posix_allocations_on_consumer_deletion,
    release_provider_project_group_gid,
    send_project_group_deleted_message,
    send_project_group_saved_message,
    send_project_groups_switch_message,
)
from waldur_mastermind.marketplace.usage.handlers import (  # noqa: F401
    _schedule_usage_limit_evaluation,
    evaluate_usage_limit_on_action_change,
    evaluate_usage_limit_on_component_change,
    evaluate_usage_limit_on_daily_usage_report,
    evaluate_usage_limit_on_resource_limit_change,
    evaluate_usage_limit_on_usage_report,
    sync_current_usages_from_component_usage,
    update_category_quota_when_offering_is_created,
    update_category_quota_when_offering_is_deleted,
    update_or_create_quotas,
)
