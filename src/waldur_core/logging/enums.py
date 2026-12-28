from enum import StrEnum

from django.db import models


class EventType(StrEnum):
    ACCESS_SUBNET_CREATION_SUCCEEDED = "access_subnet_creation_succeeded"
    ACCESS_SUBNET_DELETION_SUCCEEDED = "access_subnet_deletion_succeeded"
    ACCESS_SUBNET_UPDATE_SUCCEEDED = "access_subnet_update_succeeded"
    OFFERING_ACCESS_SUBNET_CREATION_SUCCEEDED = (
        "offering_access_subnet_creation_succeeded"
    )
    OFFERING_ACCESS_SUBNET_DELETION_SUCCEEDED = (
        "offering_access_subnet_deletion_succeeded"
    )
    OFFERING_ACCESS_SUBNET_UPDATE_SUCCEEDED = "offering_access_subnet_update_succeeded"
    ALLOWED_OFFERINGS_HAVE_BEEN_UPDATED = "allowed_offerings_have_been_updated"
    ADMIN_OBJECT_CREATED = "admin_object_created"
    ADMIN_OBJECT_DELETED = "admin_object_deleted"
    ADMIN_OBJECT_UPDATED = "admin_object_updated"
    ATTACHMENT_CREATED = "attachment_created"
    ATTACHMENT_DELETED = "attachment_deleted"
    ATTACHMENT_UPDATED = "attachment_updated"
    AUTH_LOGGED_IN_WITH_SAML2 = "auth_logged_in_with_saml2"
    AUTH_LOGGED_IN_WITH_USERNAME = "auth_logged_in_with_username"
    AUTH_LOGGED_IN_WITH_OAUTH = "auth_logged_in_with_oauth"
    AUTH_LOGGED_IN_WITH_VALIMO = "auth_logged_in_with_valimo"
    AUTH_LOGGED_IN_TO_ADMIN_SITE = "auth_logged_in_to_admin_site"
    AUTH_LOGGED_OUT = "auth_logged_out"
    AUTH_LOGGED_OUT_WITH_SAML2 = "auth_logged_out_with_saml2"
    AUTH_LOGIN_FAILED_WITH_USERNAME = "auth_login_failed_with_username"
    AUTH_LOGIN_FAILED_WITH_OAUTH = "auth_login_failed_with_oauth"
    AUTH_LOGIN_FAILED_WITH_SAML2 = "auth_login_failed_with_saml2"
    AUTH_LOGIN_FAILED_WITH_VALIMO = "auth_login_failed_with_valimo"
    AUTH_LOGIN_FAILED_TO_ADMIN_SITE = "auth_login_failed_to_admin_site"
    BLOCK_CREATION_OF_NEW_RESOURCES = "block_creation_of_new_resources"
    BLOCK_MODIFICATION_OF_EXISTING_RESOURCES = (
        "block_modification_of_existing_resources"
    )
    CALL_CONTACT_CHANGED = "call_contact_changed"
    CALL_DOCUMENT_ADDED = "call_document_added"
    CALL_DOCUMENT_REMOVED = "call_document_removed"
    EXPERT_ASSIGNMENTS_ACTIVATED = "expert_assignments_activated"
    CREATE_OF_AFFILIATE_BY_STAFF = "create_of_affiliate_by_staff"
    CREATE_OF_CREDIT_BY_STAFF = "create_of_credit_by_staff"
    CREATE_OF_PROJECT_CREDIT_BY_STAFF = "create_of_project_credit_by_staff"
    CREDIT_RECLASSIFIED_AS_PAID = "credit_reclassified_as_paid"
    CREDIT_TOPPED_UP = "credit_topped_up"
    CUSTOM_NOTIFICATION = "custom_notification"
    CUSTOMER_CREATION_SUCCEEDED = "customer_creation_succeeded"
    CUSTOMER_DELETION_SUCCEEDED = "customer_deletion_succeeded"
    CUSTOMER_UPDATE_SUCCEEDED = "customer_update_succeeded"
    CUSTOMER_PERMISSION_REVIEW_CREATED = "customer_permission_review_created"
    CUSTOMER_PERMISSION_REVIEW_CLOSED = "customer_permission_review_closed"
    DROPLET_RESIZE_SCHEDULED = "droplet_resize_scheduled"
    DROPLET_RESIZE_SUCCEEDED = "droplet_resize_succeeded"
    FREEIPA_PROFILE_CREATED = "freeipa_profile_created"
    FREEIPA_PROFILE_DELETED = "freeipa_profile_deleted"
    FREEIPA_PROFILE_DISABLED = "freeipa_profile_disabled"
    FREEIPA_PROFILE_ENABLED = "freeipa_profile_enabled"
    GRANTED_CREDIT_EXPIRED = "granted_credit_expired"
    INVOICE_CANCELED = "invoice_canceled"
    INVOICE_CREATED = "invoice_created"
    INVOICE_ITEM_CREATED = "invoice_item_created"
    INVOICE_ITEM_DELETED = "invoice_item_deleted"
    INVOICE_ITEM_UPDATED = "invoice_item_updated"
    INVOICE_PAID = "invoice_paid"
    ISSUE_CREATION_SUCCEEDED = "issue_creation_succeeded"
    ISSUE_DELETION_SUCCEEDED = "issue_deletion_succeeded"
    ISSUE_UPDATE_SUCCEEDED = "issue_update_succeeded"
    MARKETPLACE_OFFERING_COMPONENT_CREATED = "marketplace_offering_component_created"
    MARKETPLACE_OFFERING_COMPONENT_DELETED = "marketplace_offering_component_deleted"
    MARKETPLACE_OFFERING_COMPONENT_UPDATED = "marketplace_offering_component_updated"
    MARKETPLACE_OFFERING_CREATED = "marketplace_offering_created"
    MARKETPLACE_OFFERING_DELETED = "marketplace_offering_deleted"
    MARKETPLACE_OFFERING_MERGE_CREATED = "marketplace_offering_merge_created"
    MARKETPLACE_OFFERING_MERGE_EXECUTED = "marketplace_offering_merge_executed"
    MARKETPLACE_OFFERING_MERGE_FAILED = "marketplace_offering_merge_failed"
    MARKETPLACE_OFFERING_MERGE_UNDONE = "marketplace_offering_merge_undone"
    MARKETPLACE_OFFERING_MERGE_VERIFICATION_FAILED = (
        "marketplace_offering_merge_verification_failed"
    )
    MARKETPLACE_OFFERING_UPDATED = "marketplace_offering_updated"
    MARKETPLACE_OFFERING_OPTIONS_UPDATED = "marketplace_offering_options_updated"
    MARKETPLACE_OFFERING_RESOURCE_OPTIONS_UPDATED = (
        "marketplace_offering_resource_options_updated"
    )
    MARKETPLACE_OFFERING_USER_CREATED = "marketplace_offering_user_created"
    MARKETPLACE_OFFERING_USER_CREATION_FAILED = (
        "marketplace_offering_user_creation_failed"
    )
    MARKETPLACE_OFFERING_USER_UPDATED = "marketplace_offering_user_updated"
    MARKETPLACE_OFFERING_USER_DELETED = "marketplace_offering_user_deleted"
    MARKETPLACE_OFFERING_USER_INITIAL_PASSWORD_SET = (
        "marketplace_offering_user_initial_password_set"
    )
    MARKETPLACE_OFFERING_USER_INITIAL_PASSWORD_REVEALED = (
        "marketplace_offering_user_initial_password_revealed"
    )
    MARKETPLACE_OFFERING_USER_INITIAL_PASSWORD_CLEARED = (
        "marketplace_offering_user_initial_password_cleared"
    )
    MARKETPLACE_OFFERING_USER_RESTRICTION_UPDATED = (
        "marketplace_offering_user_restriction_updated"
    )
    MARKETPLACE_PROVIDER_PROJECT_GROUP_GID_UPDATED = (
        "marketplace_provider_project_group_gid_updated"
    )
    MARKETPLACE_ORDER_APPROVED = "marketplace_order_approved"
    MARKETPLACE_ORDER_COMPLETED = "marketplace_order_completed"
    MARKETPLACE_ORDER_CREATED = "marketplace_order_created"
    MARKETPLACE_ORDER_FAILED = "marketplace_order_failed"
    MARKETPLACE_ORDER_REJECTED = "marketplace_order_rejected"
    MARKETPLACE_ORDER_TERMINATED = "marketplace_order_terminated"
    MARKETPLACE_ORDER_UNLINKED = "marketplace_order_unlinked"
    MARKETPLACE_PLAN_ARCHIVED = "marketplace_plan_archived"
    MARKETPLACE_PLAN_COMPONENT_CURRENT_PRICE_UPDATED = (
        "marketplace_plan_component_current_price_updated"
    )
    MARKETPLACE_PLAN_COMPONENT_FUTURE_PRICE_UPDATED = (
        "marketplace_plan_component_future_price_updated"
    )
    MARKETPLACE_PLAN_COMPONENT_QUOTA_UPDATED = (
        "marketplace_plan_component_quota_updated"
    )
    MARKETPLACE_PLAN_CREATED = "marketplace_plan_created"
    MARKETPLACE_PLAN_UPDATED = "marketplace_plan_updated"
    MARKETPLACE_PLAN_DELETED = "marketplace_plan_deleted"
    MARKETPLACE_RESOURCE_CREATE_CANCELED = "marketplace_resource_create_canceled"
    MARKETPLACE_RESOURCE_CREATE_FAILED = "marketplace_resource_create_failed"
    MARKETPLACE_RESOURCE_CREATE_REQUESTED = "marketplace_resource_create_requested"
    MARKETPLACE_RESOURCE_CREATE_SUCCEEDED = "marketplace_resource_create_succeeded"
    MARKETPLACE_RESOURCE_DOWNSCALED = "marketplace_resource_downscaled"
    MARKETPLACE_RESOURCE_ERRED_ON_BACKEND = "marketplace_resource_erred_on_backend"
    MARKETPLACE_RESOURCE_PAUSED = "marketplace_resource_paused"
    MARKETPLACE_RESOURCE_GRACE_PERIOD_STARTED = (
        "marketplace_resource_grace_period_started"
    )
    MARKETPLACE_RESOURCE_GRACE_PERIOD_ENDED = "marketplace_resource_grace_period_ended"
    MARKETPLACE_RESOURCE_GRACE_PERIOD_CANCELLED = (
        "marketplace_resource_grace_period_cancelled"
    )
    MARKETPLACE_RESOURCE_TERMINATE_CANCELED = "marketplace_resource_terminate_canceled"
    MARKETPLACE_RESOURCE_TERMINATE_FAILED = "marketplace_resource_terminate_failed"
    MARKETPLACE_RESOURCE_TERMINATE_REQUESTED = (
        "marketplace_resource_terminate_requested"
    )
    MARKETPLACE_RESOURCE_TERMINATE_SUCCEEDED = (
        "marketplace_resource_terminate_succeeded"
    )
    MARKETPLACE_RESOURCE_UNLINKED = "marketplace_resource_unlinked"
    MARKETPLACE_RESOURCE_UPDATE_CANCELED = "marketplace_resource_update_canceled"
    MARKETPLACE_RESOURCE_UPDATE_END_DATE_SUCCEEDED = (
        "marketplace_resource_update_end_date_succeeded"
    )
    MARKETPLACE_RESOURCE_API_KEY_REQUESTED = "marketplace_resource_api_key_requested"
    MARKETPLACE_RESOURCE_API_KEY_ROTATED = "marketplace_resource_api_key_rotated"
    MARKETPLACE_RESOURCE_API_KEY_PAUSED = "marketplace_resource_api_key_paused"
    MARKETPLACE_RESOURCE_API_KEY_RESUMED = "marketplace_resource_api_key_resumed"
    MARKETPLACE_RESOURCE_API_KEY_UPDATED = "marketplace_resource_api_key_updated"
    MARKETPLACE_RESOURCE_API_KEY_DELETED = "marketplace_resource_api_key_deleted"
    MARKETPLACE_RESOURCE_API_KEY_FAILED = "marketplace_resource_api_key_failed"
    MARKETPLACE_RESOURCE_API_KEY_REVEALED = "marketplace_resource_api_key_revealed"
    MARKETPLACE_RESOURCE_OPTION_SECRET_SET = "marketplace_resource_option_secret_set"
    MARKETPLACE_RESOURCE_OPTION_SECRET_REVEALED = (
        "marketplace_resource_option_secret_revealed"
    )
    MARKETPLACE_RESOURCE_S3_OBJECT_DOWNLOADED = (
        "marketplace_resource_s3_object_downloaded"
    )
    MARKETPLACE_RESOURCE_S3_STORAGE_CHANGED = "marketplace_resource_s3_storage_changed"
    MARKETPLACE_RESOURCE_UPDATE_FAILED = "marketplace_resource_update_failed"
    MARKETPLACE_RESOURCE_UPDATE_LIMITS_FAILED = (
        "marketplace_resource_update_limits_failed"
    )
    MARKETPLACE_RESOURCE_UPDATE_LIMITS_SUCCEEDED = (
        "marketplace_resource_update_limits_succeeded"
    )
    MARKETPLACE_RESOURCE_SPENDING_LIMITS_UPDATED = (
        "marketplace_resource_spending_limits_updated"
    )
    MARKETPLACE_RESOURCE_PLAN_SWITCHED = "marketplace_resource_plan_switched"
    MARKETPLACE_RESOURCE_PROJECT_CREATED = "marketplace_resource_project_created"
    MARKETPLACE_RESOURCE_PROJECT_RECOVERED = "marketplace_resource_project_recovered"
    MARKETPLACE_RESOURCE_PROJECT_REMOVED = "marketplace_resource_project_removed"
    MARKETPLACE_RESOURCE_UPDATE_REQUESTED = "marketplace_resource_update_requested"
    MARKETPLACE_RESOURCE_UPDATE_SUCCEEDED = "marketplace_resource_update_succeeded"
    MARKETPLACE_RESOURCE_LIMIT_CHANGE_REQUEST_CREATED = (
        "marketplace_resource_limit_change_request_created"
    )
    MARKETPLACE_RESOURCE_LIMIT_CHANGE_REQUEST_APPROVED = (
        "marketplace_resource_limit_change_request_approved"
    )
    MARKETPLACE_RESOURCE_LIMIT_CHANGE_REQUEST_REJECTED = (
        "marketplace_resource_limit_change_request_rejected"
    )
    MARKETPLACE_RESOURCE_END_DATE_CHANGE_REQUEST_CREATED = (
        "marketplace_resource_end_date_change_request_created"
    )
    MARKETPLACE_RESOURCE_END_DATE_CHANGE_REQUEST_APPROVED = (
        "marketplace_resource_end_date_change_request_approved"
    )
    MARKETPLACE_RESOURCE_END_DATE_CHANGE_REQUEST_REJECTED = (
        "marketplace_resource_end_date_change_request_rejected"
    )
    MARKETPLACE_RESOURCE_END_DATE_CHANGE_REQUEST_CANCELED = (
        "marketplace_resource_end_date_change_request_canceled"
    )
    MAINTENANCE_ANNOUNCEMENT_CANCELLED = "maintenance_announcement_cancelled"
    MAINTENANCE_ANNOUNCEMENT_COMPLETED = "maintenance_announcement_completed"
    MAINTENANCE_ANNOUNCEMENT_CREATED = "maintenance_announcement_created"
    MAINTENANCE_ANNOUNCEMENT_DELETED = "maintenance_announcement_deleted"
    MAINTENANCE_ANNOUNCEMENT_SCHEDULED = "maintenance_announcement_scheduled"
    MAINTENANCE_ANNOUNCEMENT_STARTED = "maintenance_announcement_started"
    MAINTENANCE_ANNOUNCEMENT_UNSCHEDULED = "maintenance_announcement_unscheduled"
    MAINTENANCE_ANNOUNCEMENT_UPDATED = "maintenance_announcement_updated"
    NOTIFY_EXTERNAL_USER = "notify_external_user"
    NOTIFY_ORGANIZATION_OWNERS = "notify_organization_owners"
    NOTIFY_PROJECT_TEAM = "notify_project_team"
    OPENSTACK_FLOATING_IP_ATTACHED = "openstack_floating_ip_attached"
    OPENSTACK_FLOATING_IP_CONNECTED = "openstack_floating_ip_connected"
    OPENSTACK_FLOATING_IP_DESCRIPTION_UPDATED = (
        "openstack_floating_ip_description_updated"
    )
    OPENSTACK_FLOATING_IP_DETACHED = "openstack_floating_ip_detached"
    OPENSTACK_FLOATING_IP_DISCONNECTED = "openstack_floating_ip_disconnected"
    OPENSTACK_INSTANCE_SECURITY_GROUPS_CHANGED = (
        "openstack_instance_security_groups_changed"
    )
    OPENSTACK_NETWORK_CLEANED = "openstack_network_cleaned"
    OPENSTACK_NETWORK_CREATED = "openstack_network_created"
    OPENSTACK_NETWORK_DELETED = "openstack_network_deleted"
    OPENSTACK_NETWORK_IMPORTED = "openstack_network_imported"
    OPENSTACK_NETWORK_PULLED = "openstack_network_pulled"
    OPENSTACK_NETWORK_UPDATED = "openstack_network_updated"
    OPENSTACK_LOAD_BALANCER_CREATED = "openstack_load_balancer_created"
    OPENSTACK_LOAD_BALANCER_UPDATED = "openstack_load_balancer_updated"
    OPENSTACK_LOAD_BALANCER_DELETED = "openstack_load_balancer_deleted"
    OPENSTACK_LOAD_BALANCER_SECURITY_GROUPS_CHANGED = (
        "openstack_load_balancer_security_groups_changed"
    )
    OPENSTACK_LISTENER_CREATED = "openstack_listener_created"
    OPENSTACK_LISTENER_UPDATED = "openstack_listener_updated"
    OPENSTACK_LISTENER_DELETED = "openstack_listener_deleted"
    OPENSTACK_POOL_CREATED = "openstack_pool_created"
    OPENSTACK_POOL_UPDATED = "openstack_pool_updated"
    OPENSTACK_POOL_DELETED = "openstack_pool_deleted"
    OPENSTACK_POOL_MEMBER_CREATED = "openstack_pool_member_created"
    OPENSTACK_POOL_MEMBER_UPDATED = "openstack_pool_member_updated"
    OPENSTACK_POOL_MEMBER_DELETED = "openstack_pool_member_deleted"
    OPENSTACK_PORT_CLEANED = "openstack_port_cleaned"
    OPENSTACK_PORT_CREATED = "openstack_port_created"
    OPENSTACK_PORT_DELETED = "openstack_port_deleted"
    OPENSTACK_PORT_IMPORTED = "openstack_port_imported"
    OPENSTACK_PORT_PULLED = "openstack_port_pulled"
    OPENSTACK_PORT_UPDATED = "openstack_port_updated"
    OPENSTACK_PORT_SECURITY_ENABLED = "openstack_port_security_enabled"
    OPENSTACK_PORT_SECURITY_DISABLED = "openstack_port_security_disabled"
    OPENSTACK_PORT_ALLOWED_ADDRESS_PAIRS_CHANGED = (
        "openstack_port_allowed_address_pairs_changed"
    )
    OPENSTACK_PORT_SECURITY_GROUPS_CHANGED = "openstack_port_security_groups_changed"
    OPENSTACK_RBAC_POLICY_CREATED = "openstack_rbac_policy_created"
    OPENSTACK_RBAC_POLICY_DELETED = "openstack_rbac_policy_deleted"
    OPENSTACK_ROUTER_INTERFACE_ADDED = "openstack_router_interface_added"
    OPENSTACK_ROUTER_INTERFACE_REMOVED = "openstack_router_interface_removed"
    OPENSTACK_ROUTER_UPDATED = "openstack_router_updated"
    OPENSTACK_SUBNET_HOST_ROUTES_CHANGED = "openstack_subnet_host_routes_changed"
    OPENSTACK_SECURITY_GROUP_CLEANED = "openstack_security_group_cleaned"
    OPENSTACK_SECURITY_GROUP_CREATED = "openstack_security_group_created"
    OPENSTACK_SECURITY_GROUP_DELETED = "openstack_security_group_deleted"
    OPENSTACK_SECURITY_GROUP_IMPORTED = "openstack_security_group_imported"
    OPENSTACK_SECURITY_GROUP_PULLED = "openstack_security_group_pulled"
    OPENSTACK_SECURITY_GROUP_RULE_CLEANED = "openstack_security_group_rule_cleaned"
    OPENSTACK_SECURITY_GROUP_RULE_CREATED = "openstack_security_group_rule_created"
    OPENSTACK_SECURITY_GROUP_RULE_DELETED = "openstack_security_group_rule_deleted"
    OPENSTACK_SECURITY_GROUP_RULE_IMPORTED = "openstack_security_group_rule_imported"
    OPENSTACK_SECURITY_GROUP_RULE_UPDATED = "openstack_security_group_rule_updated"
    OPENSTACK_SECURITY_GROUP_RULES_CHANGED = "openstack_security_group_rules_changed"
    OPENSTACK_SECURITY_GROUP_UPDATED = "openstack_security_group_updated"
    OPENSTACK_SECURITY_GROUP_ADDED_REMOTELY = "openstack_security_group_added_remotely"
    OPENSTACK_SECURITY_GROUP_REMOVED_REMOTELY = (
        "openstack_security_group_removed_remotely"
    )
    OPENSTACK_SECURITY_GROUP_ADDED_LOCALLY = "openstack_security_group_added_locally"
    OPENSTACK_SECURITY_GROUP_REMOVED_LOCALLY = (
        "openstack_security_group_removed_locally"
    )
    OPENSTACK_SERVER_GROUP_CLEANED = "openstack_server_group_cleaned"
    OPENSTACK_SERVER_GROUP_CREATED = "openstack_server_group_created"
    OPENSTACK_SERVER_GROUP_DELETED = "openstack_server_group_deleted"
    OPENSTACK_SERVER_GROUP_IMPORTED = "openstack_server_group_imported"
    OPENSTACK_SERVER_GROUP_PULLED = "openstack_server_group_pulled"
    OPENSTACK_SUBNET_CLEANED = "openstack_subnet_cleaned"
    OPENSTACK_SUBNET_CREATED = "openstack_subnet_created"
    OPENSTACK_SUBNET_DELETED = "openstack_subnet_deleted"
    OPENSTACK_SUBNET_IMPORTED = "openstack_subnet_imported"
    OPENSTACK_SUBNET_PULLED = "openstack_subnet_pulled"
    OPENSTACK_SUBNET_UPDATED = "openstack_subnet_updated"
    OPENSTACK_TENANT_FEDERATED_ROLE_GRANTED = "openstack_tenant_federated_role_granted"
    OPENSTACK_TENANT_FEDERATED_ROLE_REVOKED = "openstack_tenant_federated_role_revoked"
    OPENSTACK_TENANT_QUOTA_LIMIT_UPDATED = "openstack_tenant_quota_limit_updated"
    PAYMENT_ADDED = "payment_added"
    PAYMENT_CREATED = "payment_created"
    PAYMENT_REMOVED = "payment_removed"
    POLICY_ACTION_UNSUPPORTED = "policy_action_unsupported"
    POLICY_CREATED = "policy_created"
    POLICY_DELETED = "policy_deleted"
    POLICY_NOTIFICATION = "policy_notification"
    POLICY_UPDATED = "policy_updated"
    PROJECT_CREATION_SUCCEEDED = "project_creation_succeeded"
    PROJECT_DELETION_SUCCEEDED = "project_deletion_succeeded"
    PROJECT_DELETION_TRIGGERED = "project_deletion_triggered"
    PROJECT_UPDATE_REQUEST_APPROVED = "project_update_request_approved"
    PROJECT_UPDATE_REQUEST_CREATED = "project_update_request_created"
    PROJECT_UPDATE_REQUEST_REJECTED = "project_update_request_rejected"
    PROJECT_END_DATE_CHANGE_REQUEST_APPROVED = (
        "project_end_date_change_request_approved"
    )
    PROJECT_END_DATE_CHANGE_REQUEST_CREATED = "project_end_date_change_request_created"
    PROJECT_END_DATE_CHANGE_REQUEST_REJECTED = (
        "project_end_date_change_request_rejected"
    )
    PROJECT_UPDATE_SUCCEEDED = "project_update_succeeded"
    PROJECT_PERMISSION_REVIEW_CREATED = "project_permission_review_created"
    PROJECT_PERMISSION_REVIEW_CLOSED = "project_permission_review_closed"
    PROPOSAL_APPLICANT_RESPONDED = "proposal_applicant_responded"
    PROPOSAL_AWARD_CHANGED = "proposal_award_changed"
    PROPOSAL_EDITED_FOR_APPLICANT = "proposal_edited_for_applicant"
    PROPOSAL_AUTOMATIC_DECISION_DEFERRED = "proposal_automatic_decision_deferred"
    PROPOSAL_BUDGET_OVERRIDDEN = "proposal_budget_overridden"
    PROPOSAL_CANCELED = "proposal_canceled"
    PROPOSAL_CHANGE_REQUEST_CLOSED = "proposal_change_request_closed"
    PROPOSAL_CHANGES_REQUESTED = "proposal_changes_requested"
    PROPOSAL_CHANGES_SUBMITTED = "proposal_changes_submitted"
    PROPOSAL_ASSESSMENT_PICKED = "proposal_assessment_picked"
    PROPOSAL_CONTRIBUTION_APPROVAL_EXTENDED = "proposal_contribution_approval_extended"
    PROPOSAL_CONTRIBUTION_APPROVED = "proposal_contribution_approved"
    PROPOSAL_CONTRIBUTION_DEADLINE_EXTENDED = "proposal_contribution_deadline_extended"
    PROPOSAL_CONTRIBUTION_REOPENED = "proposal_contribution_reopened"
    PROPOSAL_CONTRIBUTION_RETURNED = "proposal_contribution_returned"
    PROPOSAL_CONTRIBUTION_SUBMITTED = "proposal_contribution_submitted"
    PROPOSAL_DOCUMENT_ADDED = "proposal_document_added"
    PROPOSAL_CREATED = "proposal_created"
    PROPOSAL_DRAFT_CARRIED_OVER = "proposal_draft_carried_over"
    PROPOSAL_DOCUMENT_REMOVED = "proposal_document_removed"
    PROPOSAL_DECISION_HELD = "proposal_decision_held"
    PROPOSAL_DECISION_PUBLISHED = "proposal_decision_published"
    PROPOSAL_DECISION_REOPENED = "proposal_decision_reopened"
    PROPOSAL_EVALUATION_TRACK_CHANGED = "proposal_evaluation_track_changed"
    PROPOSAL_EVALUATOR_ASSIGNED = "proposal_evaluator_assigned"
    PROPOSAL_EVALUATOR_REVOKED = "proposal_evaluator_revoked"
    PROPOSAL_MANAGER_CHANGED = "proposal_manager_changed"
    PROPOSAL_PANEL_CHANGED = "proposal_panel_changed"
    PROPOSAL_REJECTED_AT_ROUND_COMPLETION = "proposal_rejected_at_round_completion"
    PROPOSAL_REPORT_RELEASED = "proposal_report_released"
    PROPOSAL_RESUBMISSION_REVIEWED = "proposal_resubmission_reviewed"
    PROPOSAL_RUN_CLOSED = "proposal_run_closed"
    PROPOSAL_RUN_OPENED = "proposal_run_opened"
    PROPOSAL_STEP_COMPLETED = "proposal_step_completed"
    PROPOSAL_STEP_GATE_OVERRIDDEN = "proposal_step_gate_overridden"
    PROPOSAL_STEP_REVISED = "proposal_step_revised"
    PROPOSAL_STEP_SKIPPED = "proposal_step_skipped"
    PROPOSAL_STEP_STARTED = "proposal_step_started"
    PROPOSAL_STEP_WITHDRAWN = "proposal_step_withdrawn"
    PROPOSAL_STEPS_DECIDED_IN_BULK = "proposal_steps_decided_in_bulk"
    PROPOSAL_SUBMITTED = "proposal_submitted"
    PROPOSAL_WORKFLOW_ADVANCED = "proposal_workflow_advanced"
    PROPOSAL_WORKFLOW_NOTIFICATION_SENT = "proposal_workflow_notification_sent"
    PROPOSAL_NOTIFICATION_SENT = "proposal_notification_sent"
    PROPOSAL_REVIEWERS_NOTIFIED = "proposal_reviewers_notified"
    ROUND_CLOSED = "round_closed"
    ROUND_DECISION_STARTED = "round_decision_started"
    ROUND_EVALUATION_STARTED = "round_evaluation_started"
    ROUND_RESULTS_ADOPTED = "round_results_adopted"
    ROUND_REPORT_REOPENED = "round_report_reopened"
    ROUND_REPORT_SUBMITTED = "round_report_submitted"
    ROUND_RESULTS_PUBLISHED = "round_results_published"
    ROUND_STEP_OPENED = "round_step_opened"
    ROUND_ALLOCATED_IN_SUBMISSION_ORDER = "round_allocated_in_submission_order"
    ROUND_UNDECIDED_PROPOSALS_REJECTED = "round_undecided_proposals_rejected"
    QUERY_EXECUTED = "query_executed"
    INCREASE_OF_CUSTOMER_CREDIT_DUE_TO_AFFILIATE_FEE = (
        "increase_of_customer_credit_due_to_affiliate_fee"
    )
    REDUCTION_OF_CUSTOMER_CREDIT = "reduction_of_customer_credit"
    REDUCTION_OF_CUSTOMER_CREDIT_DUE_TO_MINIMAL_CONSUMPTION = (
        "reduction_of_customer_credit_due_to_minimal_consumption"
    )
    REDUCTION_OF_CUSTOMER_EXPECTED_CONSUMPTION = (
        "reduction_of_customer_expected_consumption"
    )
    REDUCTION_OF_PROJECT_CREDIT = "reduction_of_project_credit"
    REDUCTION_OF_PROJECT_CREDIT_DUE_TO_MINIMAL_CONSUMPTION = (
        "reduction_of_project_credit_due_to_minimal_consumption"
    )
    REDUCTION_OF_PROJECT_EXPECTED_CONSUMPTION = (
        "reduction_of_project_expected_consumption"
    )
    REQUEST_DOWNSCALING = "request_downscaling"
    REQUEST_PAUSING = "request_pausing"
    REQUEST_SLURM_RESOURCE_DOWNSCALING = "request_slurm_resource_downscaling"
    REQUEST_SLURM_RESOURCE_PAUSING = "request_slurm_resource_pausing"
    RESET_DOWNSCALING = "reset_downscaling"
    RESET_MEMBER_RESTRICTION = "reset_member_restriction"
    RESET_PAUSING = "reset_pausing"
    RESOURCE_ASSIGN_FLOATING_IP_FAILED = "resource_assign_floating_ip_failed"
    RESOURCE_ASSIGN_FLOATING_IP_SCHEDULED = "resource_assign_floating_ip_scheduled"
    RESOURCE_ASSIGN_FLOATING_IP_SUCCEEDED = "resource_assign_floating_ip_succeeded"
    RESOURCE_ATTACH_FAILED = "resource_attach_failed"
    RESOURCE_ATTACH_SCHEDULED = "resource_attach_scheduled"
    RESOURCE_ATTACH_SUCCEEDED = "resource_attach_succeeded"
    RESOURCE_BACKUP_CREATION_FAILED = "resource_backup_creation_failed"
    RESOURCE_BACKUP_CREATION_SCHEDULED = "resource_backup_creation_scheduled"
    RESOURCE_BACKUP_CREATION_SUCCEEDED = "resource_backup_creation_succeeded"
    RESOURCE_BACKUP_DELETION_FAILED = "resource_backup_deletion_failed"
    RESOURCE_BACKUP_DELETION_SCHEDULED = "resource_backup_deletion_scheduled"
    RESOURCE_BACKUP_DELETION_SUCCEEDED = "resource_backup_deletion_succeeded"
    RESOURCE_BACKUP_RESTORATION_FAILED = "resource_backup_restoration_failed"
    RESOURCE_BACKUP_RESTORATION_SCHEDULED = "resource_backup_restoration_scheduled"
    RESOURCE_BACKUP_RESTORATION_SUCCEEDED = "resource_backup_restoration_succeeded"
    RESOURCE_CHANGE_FLAVOR_FAILED = "resource_change_flavor_failed"
    RESOURCE_CHANGE_FLAVOR_SCHEDULED = "resource_change_flavor_scheduled"
    RESOURCE_CHANGE_FLAVOR_SUCCEEDED = "resource_change_flavor_succeeded"
    RESOURCE_CREATION_FAILED = "resource_creation_failed"
    RESOURCE_CREATION_SCHEDULED = "resource_creation_scheduled"
    RESOURCE_CREATION_SUCCEEDED = "resource_creation_succeeded"
    RESOURCE_DELETION_FAILED = "resource_deletion_failed"
    RESOURCE_DELETION_SCHEDULED = "resource_deletion_scheduled"
    RESOURCE_DELETION_SUCCEEDED = "resource_deletion_succeeded"
    RESOURCE_DETACH_FAILED = "resource_detach_failed"
    RESOURCE_DETACH_SCHEDULED = "resource_detach_scheduled"
    RESOURCE_DETACH_SUCCEEDED = "resource_detach_succeeded"
    RESOURCE_EXTEND_FAILED = "resource_extend_failed"
    RESOURCE_EXTEND_SCHEDULED = "resource_extend_scheduled"
    RESOURCE_EXTEND_SUCCEEDED = "resource_extend_succeeded"
    RESOURCE_EXTEND_VOLUME_FAILED = "resource_extend_volume_failed"
    RESOURCE_EXTEND_VOLUME_SCHEDULED = "resource_extend_volume_scheduled"
    RESOURCE_EXTEND_VOLUME_SUCCEEDED = "resource_extend_volume_succeeded"
    RESOURCE_HARD_REBOOT_FAILED = "resource_hard_reboot_failed"
    RESOURCE_HARD_REBOOT_SCHEDULED = "resource_hard_reboot_scheduled"
    RESOURCE_HARD_REBOOT_SUCCEEDED = "resource_hard_reboot_succeeded"
    RESOURCE_IMPORT_SUCCEEDED = "resource_import_succeeded"
    RESOURCE_PULL_FAILED = "resource_pull_failed"
    RESOURCE_PULL_SCHEDULED = "resource_pull_scheduled"
    RESOURCE_PULL_SUCCEEDED = "resource_pull_succeeded"
    RESOURCE_RESCUE_FAILED = "resource_rescue_failed"
    RESOURCE_RESCUE_SCHEDULED = "resource_rescue_scheduled"
    RESOURCE_RESCUE_SUCCEEDED = "resource_rescue_succeeded"
    RESOURCE_RESTART_FAILED = "resource_restart_failed"
    RESOURCE_RESTART_SCHEDULED = "resource_restart_scheduled"
    RESOURCE_RESTART_SUCCEEDED = "resource_restart_succeeded"
    RESOURCE_RETYPE_FAILED = "resource_retype_failed"
    RESOURCE_RETYPE_SCHEDULED = "resource_retype_scheduled"
    RESOURCE_RETYPE_SUCCEEDED = "resource_retype_succeeded"
    RESOURCE_ROBOT_ACCOUNT_CREATED = "resource_robot_account_created"
    RESOURCE_ROBOT_ACCOUNT_DELETED = "resource_robot_account_deleted"
    RESOURCE_ROBOT_ACCOUNT_STATE_CHANGED = "resource_robot_account_state_changed"
    RESOURCE_ROBOT_ACCOUNT_UPDATED = "resource_robot_account_updated"
    RESOURCE_START_FAILED = "resource_start_failed"
    RESOURCE_START_SCHEDULED = "resource_start_scheduled"
    RESOURCE_START_SUCCEEDED = "resource_start_succeeded"
    RESOURCE_STOP_FAILED = "resource_stop_failed"
    RESOURCE_STOP_SCHEDULED = "resource_stop_scheduled"
    RESOURCE_STOP_SUCCEEDED = "resource_stop_succeeded"
    RESOURCE_UNASSIGN_FLOATING_IP_FAILED = "resource_unassign_floating_ip_failed"
    RESOURCE_UNASSIGN_FLOATING_IP_SCHEDULED = "resource_unassign_floating_ip_scheduled"
    RESOURCE_UNASSIGN_FLOATING_IP_SUCCEEDED = "resource_unassign_floating_ip_succeeded"
    RESOURCE_UNRESCUE_FAILED = "resource_unrescue_failed"
    RESOURCE_UNRESCUE_SCHEDULED = "resource_unrescue_scheduled"
    RESOURCE_UNRESCUE_SUCCEEDED = "resource_unrescue_succeeded"
    RESOURCE_UPDATE_ALLOWED_ADDRESS_PAIRS_FAILED = (
        "resource_update_allowed_address_pairs_failed"
    )
    RESOURCE_UPDATE_ALLOWED_ADDRESS_PAIRS_SCHEDULED = (
        "resource_update_allowed_address_pairs_scheduled"
    )
    RESOURCE_UPDATE_ALLOWED_ADDRESS_PAIRS_SUCCEEDED = (
        "resource_update_allowed_address_pairs_succeeded"
    )
    RESOURCE_UPDATE_FLOATING_IPS_FAILED = "resource_update_floating_ips_failed"
    RESOURCE_UPDATE_FLOATING_IPS_SCHEDULED = "resource_update_floating_ips_scheduled"
    RESOURCE_UPDATE_FLOATING_IPS_SUCCEEDED = "resource_update_floating_ips_succeeded"
    RESOURCE_UPDATE_METADATA_FAILED = "resource_update_metadata_failed"
    RESOURCE_UPDATE_METADATA_SCHEDULED = "resource_update_metadata_scheduled"
    RESOURCE_UPDATE_METADATA_SUCCEEDED = "resource_update_metadata_succeeded"
    RESOURCE_UPDATE_PORTS_FAILED = "resource_update_ports_failed"
    RESOURCE_UPDATE_PORTS_SCHEDULED = "resource_update_ports_scheduled"
    RESOURCE_UPDATE_PORTS_SUCCEEDED = "resource_update_ports_succeeded"
    RESOURCE_UPDATE_SECURITY_GROUPS_FAILED = "resource_update_security_groups_failed"
    RESOURCE_UPDATE_SECURITY_GROUPS_SCHEDULED = (
        "resource_update_security_groups_scheduled"
    )
    RESOURCE_UPDATE_SECURITY_GROUPS_SUCCEEDED = (
        "resource_update_security_groups_succeeded"
    )
    RESOURCE_UPDATE_SUCCEEDED = "resource_update_succeeded"
    RESTRICT_MEMBERS = "restrict_members"
    REVIEW_ACCEPTED = "review_accepted"
    REVIEW_ASSIGNED = "review_assigned"
    REVIEW_CANCELED = "review_canceled"
    REVIEW_DECLINED = "review_declined"
    REVIEW_REJECTED = "review_rejected"
    REVIEW_SUBMITTED = "review_submitted"
    REVIEWER_WORKLOAD_LIMIT_OVERRIDDEN = "reviewer_workload_limit_overridden"
    REVIEWER_INVITATION_FORCE_ACCEPTED = "reviewer_invitation_force_accepted"
    REVIEW_ASSIGNMENT_FORCE_UNBLOCKED = "review_assignment_force_unblocked"
    REVIEW_ASSIGNMENTS_CLOSED_ON_LEAVING_POOL = (
        "review_assignments_closed_on_leaving_pool"
    )
    REVIEWER_STANDING_CHANGED = "reviewer_standing_changed"
    REVIEWER_PUBLICATION_REQUESTED = "reviewer_publication_requested"
    REVIEWER_PUBLICATION_APPROVED = "reviewer_publication_approved"
    REVIEWER_PUBLICATION_REJECTED = "reviewer_publication_rejected"
    ROLE_CLONED = "role_cloned"
    ROLE_CONCEALED = "role_concealed"
    ROLE_DEFINITION_CREATED = "role_definition_created"
    ROLE_DEFINITION_DELETED = "role_definition_deleted"
    ROLE_DEFINITION_UPDATED = "role_definition_updated"
    ROLE_DISABLED = "role_disabled"
    ROLE_ENABLED = "role_enabled"
    ROLE_GRANTED = "role_granted"
    ROLE_REVEALED = "role_revealed"
    ROLE_REVOKED = "role_revoked"
    ROLE_UPDATED = "role_updated"
    ROLL_BACK_CUSTOMER_CREDIT = "roll_back_customer_credit"
    ROLL_BACK_PROJECT_CREDIT = "roll_back_project_credit"
    SERVICE_ACCOUNT_API_KEY_ROTATED = "service_account_api_key_rotated"
    SERVICE_ACCOUNT_CREATED = "service_account_created"
    SERVICE_ACCOUNT_DELETED = "service_account_deleted"
    SERVICE_ACCOUNT_UPDATED = "service_account_updated"
    SET_TO_ZERO_OVERDUE_CREDIT = "set_to_zero_overdue_credit"
    SLURM_POLICY_EVALUATION = "slurm_policy_evaluation"
    SSH_KEY_CREATION_SUCCEEDED = "ssh_key_creation_succeeded"
    SSH_KEY_DELETION_SUCCEEDED = "ssh_key_deletion_succeeded"
    TERMINATE_RESOURCES = "terminate_resources"
    TOKEN_CREATED = "token_created"
    TOKEN_LIFETIME_UPDATED = "token_lifetime_updated"
    TOKEN_VIEWED = "token_viewed"
    UPDATE_OF_AFFILIATE_BY_STAFF = "update_of_affiliate_by_staff"
    UPDATE_OF_CREDIT_BY_STAFF = "update_of_credit_by_staff"
    UPDATE_OF_PROJECT_CREDIT_BY_STAFF = "update_of_project_credit_by_staff"
    AUTOMATIC_CREDIT_ADJUSTMENT = "automatic_credit_adjustment"
    USER_ACTIVATED = "user_activated"
    USER_BLOCKED = "user_blocked"
    USER_CREATION_SUCCEEDED = "user_creation_succeeded"
    USER_DATA_ACCESSED = "user_data_accessed"
    USER_DEACTIVATED = "user_deactivated"
    USER_DEACTIVATED_NO_ROLES = "user_deactivated_no_roles"
    USER_DELETION_SUCCEEDED = "user_deletion_succeeded"
    USER_DETAILS_UPDATE_SUCCEEDED = "user_details_update_succeeded"
    USER_HAS_BEEN_CREATED_BY_STAFF = "user_has_been_created_by_staff"
    USER_PASSWORD_UPDATED = "user_password_updated"
    USER_PASSWORD_UPDATED_BY_STAFF = "user_password_updated_by_staff"
    USER_PASSWORD_REMOVED_BY_STAFF = "user_password_removed_by_staff"
    MATRIX_PASSWORD_GENERATED = "matrix_password_generated"
    MATRIX_RECOVERY_KEY_ESCROWED = "matrix_recovery_key_escrowed"
    MATRIX_RECOVERY_KEY_VIEWED = "matrix_recovery_key_viewed"
    MATRIX_ENCRYPTION_RESET_STARTED = "matrix_encryption_reset_started"
    USER_UPDATE_SUCCEEDED = "user_update_succeeded"
    USER_GROUP_INVITATION_UPDATED = "user_group_invitation_updated"
    USER_INVITATION_CREATED = "user_invitation_created"
    USER_INVITATION_RESENT = "user_invitation_resent"
    USER_INVITATION_APPROVED = "user_invitation_approved"
    USER_INVITATION_REJECTED = "user_invitation_rejected"
    USER_INVITATION_CANCELED = "user_invitation_canceled"
    USER_INVITATION_ACCEPTED = "user_invitation_accepted"
    USER_INVITATION_UPDATED = "user_invitation_updated"
    USER_INVITATION_DELETED = "user_invitation_deleted"
    TERMS_OF_SERVICE_CONSENT_GRANTED = "terms_of_service_consent_granted"
    TERMS_OF_SERVICE_CONSENT_REVOKED = "terms_of_service_consent_revoked"
    TERMS_OF_SERVICE_REPLACED = "terms_of_service_replaced"
    USER_TERMS_OF_SERVICE_ACCEPTED = "user_terms_of_service_accepted"
    COOKIE_CONSENT_UPDATED = "cookie_consent_updated"
    CHAT_SESSION_ACCESSED = "chat_session_accessed"
    CHAT_THREAD_ACCESSED = "chat_thread_accessed"
    CHAT_INJECTION_DETECTED = "chat_injection_detected"
    CHAT_PII_DETECTED = "chat_pii_detected"
    CHAT_FEEDBACK_SUBMITTED = "chat_feedback_submitted"
    CHAT_USER_FOOTPRINT_VIEWED = "chat_user_footprint_viewed"
    CHAT_ACCESS_EXPLAINED = "chat_access_explained"
    MCP_TOOL_CALLED = "mcp_tool_called"
    FEEDBACK_SURVEY_ANSWERED = "feedback_survey_answered"
    FEEDBACK_REPORT_CREATED = "feedback_report_created"
    FEEDBACK_REPORT_DELETED = "feedback_report_deleted"
    FEEDBACK_REPORTS_EXPORTED = "feedback_reports_exported"
    FEEDBACK_REPORT_BACKEND_ID_SET = "feedback_report_backend_id_set"
    ONBOARDING_VERIFICATION_DELETED = "onboarding_verification_deleted"
    ONBOARDING_VERIFICATION_DELETED_BY_TASK = "onboarding_verification_deleted_by_task"
    PAT_CREATED = "pat_created"
    FEATURE_RULE_CREATED = "feature_rule_created"
    FEATURE_RULE_UPDATED = "feature_rule_updated"
    FEATURE_RULE_DELETED = "feature_rule_deleted"
    MICRO_APP_SETTING_UPDATED = "micro_app_setting_updated"
    PAT_REVOKED = "pat_revoked"
    PAT_ROTATED = "pat_rotated"
    PAT_EXPIRED = "pat_expired"
    PAT_USED_FROM_NEW_IP = "pat_used_from_new_ip"
    PAT_ACCESS_DENIED_FROM_IP = "pat_access_denied_from_ip"
    PAT_NETWORK_ACL_UPDATED = "pat_network_acl_updated"
    PAT_BINDINGS_UPDATED = "pat_bindings_updated"
    DEDICATED_USER_CREATED = "dedicated_user_created"
    SERVICE_ACCOUNT_SIGNED_IN = "service_account_signed_in"
    PAT_AUTHENTICATION_REJECTED = "pat_authentication_rejected"
    OAUTH_CONSENT_GRANTED = "oauth_consent_granted"
    OAUTH_CONSENT_DENIED = "oauth_consent_denied"
    OAUTH_CONNECTED_APP_REVOKED = "oauth_connected_app_revoked"
    OIDC_TOKEN_REVOKED = "oidc_token_revoked"
    OIDC_TOKEN_REFRESH_FAILED = "oidc_token_refresh_failed"
    PASSKEY_REGISTERED = "passkey_registered"
    PASSKEY_RENAMED = "passkey_renamed"
    PASSKEY_REVOKED = "passkey_revoked"
    PASSKEY_REVOKED_BY_STAFF = "passkey_revoked_by_staff"
    PASSKEY_AUTHENTICATION_SUCCEEDED = "passkey_authentication_succeeded"
    PASSKEY_AUTHENTICATION_FAILED = "passkey_authentication_failed"
    REAUTHENTICATION_GRANTED = "reauthentication_granted"
    REAUTHENTICATION_FAILED = "reauthentication_failed"
    REAUTHENTICATION_REFUSED = "reauthentication_refused"
    REAUTHENTICATION_GRANT_USED = "reauthentication_grant_used"
    REAUTHENTICATION_WAIVED = "reauthentication_waived"
    # A DR service fell silent on an operation for so long that the operation
    # was failed, freeing the infosystem for the next one.
    DR_OPERATION_TIMED_OUT = "dr_operation_timed_out"
    EVENT_CONSUMER_REGISTERED_WITH_BROAD_CREDENTIAL = (
        "event_consumer_registered_with_broad_credential"
    )
    EVENT_CONSUMER_WEBHOOK_UPDATED = "event_consumer_webhook_updated"
    EVENT_CONSUMER_RESYNC_REQUESTED = "event_consumer_resync_requested"
    # An infosystem's newest DR package grew older than its recovery point
    # objective, and a newer one arrived.
    DR_RPO_BREACHED = "dr_rpo_breached"
    DR_RPO_RESTORED = "dr_rpo_restored"
    # A validation run of an infosystem's DR package passed, or did not.
    DR_VALIDATION_COMPLETED = "dr_validation_completed"
    DR_VALIDATION_FAILED = "dr_validation_failed"
    # A recovery waits at one of its gates, the gate was cleared, or nobody
    # cleared it in time and the recovery failed.
    DR_GATE_WAITING = "dr_gate_waiting"
    DR_GATE_CLEARED = "dr_gate_cleared"
    DR_GATE_TIMED_OUT = "dr_gate_timed_out"
    # The infosystem audit log: changes to an infosystem, its components,
    # bindings and dependencies, and to its DR setup and operations.
    INFOSYSTEM_CREATED = "infosystem_created"
    INFOSYSTEM_UPDATED = "infosystem_updated"
    INFOSYSTEM_DELETED = "infosystem_deleted"
    INFOSYSTEM_COMPONENT_CREATED = "infosystem_component_created"
    INFOSYSTEM_COMPONENT_UPDATED = "infosystem_component_updated"
    INFOSYSTEM_COMPONENT_DELETED = "infosystem_component_deleted"
    INFOSYSTEM_RESOURCE_BOUND = "infosystem_resource_bound"
    INFOSYSTEM_RESOURCE_UNBOUND = "infosystem_resource_unbound"
    INFOSYSTEM_DEPENDENCY_CREATED = "infosystem_dependency_created"
    INFOSYSTEM_DEPENDENCY_DETECTED = "infosystem_dependency_detected"
    INFOSYSTEM_DEPENDENCY_CONFIRMED = "infosystem_dependency_confirmed"
    INFOSYSTEM_DEPENDENCY_DISMISSED = "infosystem_dependency_dismissed"
    INFOSYSTEM_DEPENDENCY_UPDATED = "infosystem_dependency_updated"
    INFOSYSTEM_DEPENDENCY_DELETED = "infosystem_dependency_deleted"
    INFOSYSTEM_DEPENDENCY_UNBACKED = "infosystem_dependency_unbacked"
    INFOSYSTEM_DEPENDENCY_BACKED = "infosystem_dependency_backed"
    # An offering's availability promise was set, changed or removed.
    INFOSYSTEM_OFFERING_PROMISE_UPDATED = "infosystem_offering_promise_updated"
    DR_POLICY_UPDATED = "dr_policy_updated"
    DR_STORE_CREATED = "dr_store_created"
    DR_STORE_UPDATED = "dr_store_updated"
    DR_STORE_DELETED = "dr_store_deleted"
    DR_PROFILE_CREATED = "dr_profile_created"
    DR_PROFILE_UPDATED = "dr_profile_updated"
    DR_PROFILE_DELETED = "dr_profile_deleted"
    DR_GATE_CREATED = "dr_gate_created"
    DR_GATE_UPDATED = "dr_gate_updated"
    DR_GATE_DELETED = "dr_gate_deleted"
    DR_OPERATION_REQUESTED = "dr_operation_requested"
    DR_OPERATION_CLAIMED = "dr_operation_claimed"
    DR_OPERATION_COMPLETED = "dr_operation_completed"
    DR_OPERATION_FAILED = "dr_operation_failed"
    DR_OPERATION_ABORT_REQUESTED = "dr_operation_abort_requested"
    DR_OPERATION_ABORTED = "dr_operation_aborted"
    DR_STATUS_LINK_CREATED = "dr_status_link_created"
    DR_STATUS_LINK_REVOKED = "dr_status_link_revoked"


class EventGroup(StrEnum):
    ACCESS_SUBNETS = "access_subnets"
    ADMIN = "admin"
    AUTH = "auth"
    CALL = "call"
    CHAT = "chat"
    CREDITS = "credits"
    CUSTOMERS = "customers"
    INVOICES = "invoices"
    MCP = "mcp"
    OFFERING_ACCOUNTING = "offering_accounting"
    ONBOARDING = "onboarding"
    # Per-category OpenStack network event chips. Consumed via the
    # existing /api/events/?feature=<group> filter — no dedicated
    # endpoint. Each maps to a discrete subset of OPENSTACK_*
    # event types in EVENT_GROUP_MAPPING below.
    OPENSTACK_FLOATING_IP = "openstack_floating_ip"
    OPENSTACK_NETWORK = "openstack_network"
    OPENSTACK_PORT = "openstack_port"
    OPENSTACK_RBAC = "openstack_rbac"
    # Every OpenStack-specific resource event, composed out of RESOURCES below.
    OPENSTACK_RESOURCES = "openstack_resources"
    OPENSTACK_ROUTER = "openstack_router"
    OPENSTACK_SECURITY_GROUP = "openstack_security_group"
    OPENSTACK_SUBNET = "openstack_subnet"
    PERMISSIONS = "permissions"
    POLICIES = "policies"
    PROJECTS = "projects"
    PROPOSAL = "proposal"
    PROVIDERS = "providers"
    RESOURCES = "resources"
    REVIEW = "review"
    SSH = "ssh"
    SUPPORT = "support"
    USERS = "users"
    TERMS_OF_SERVICE = "terms_of_service"


# Changes to what a role means. ROLE_UPDATED means an assignment's expiry
# changed, so a definition change gets its own type rather than silently
# redefining what existing audit queries match.
ROLE_DEFINITION_EVENTS = (
    EventType.ROLE_DEFINITION_CREATED,
    EventType.ROLE_DEFINITION_UPDATED,
    EventType.ROLE_DEFINITION_DELETED,
    EventType.ROLE_ENABLED,
    EventType.ROLE_DISABLED,
    EventType.ROLE_CLONED,
    EventType.ROLE_CONCEALED,
    EventType.ROLE_REVEALED,
)

EVENT_GROUP_MAPPING = {
    EventGroup.ACCESS_SUBNETS: [
        EventType.ACCESS_SUBNET_CREATION_SUCCEEDED,
        EventType.ACCESS_SUBNET_DELETION_SUCCEEDED,
        EventType.ACCESS_SUBNET_UPDATE_SUCCEEDED,
        EventType.OFFERING_ACCESS_SUBNET_CREATION_SUCCEEDED,
        EventType.OFFERING_ACCESS_SUBNET_DELETION_SUCCEEDED,
        EventType.OFFERING_ACCESS_SUBNET_UPDATE_SUCCEEDED,
    ],
    EventGroup.ADMIN: [
        EventType.ADMIN_OBJECT_CREATED,
        EventType.ADMIN_OBJECT_UPDATED,
        EventType.ADMIN_OBJECT_DELETED,
        EventType.FEATURE_RULE_CREATED,
        EventType.FEATURE_RULE_UPDATED,
        EventType.FEATURE_RULE_DELETED,
        EventType.MICRO_APP_SETTING_UPDATED,
    ],
    EventGroup.AUTH: [
        EventType.AUTH_LOGGED_IN_WITH_SAML2,
        EventType.AUTH_LOGGED_OUT_WITH_SAML2,
        EventType.AUTH_LOGGED_IN_WITH_USERNAME,
        EventType.AUTH_LOGGED_IN_WITH_OAUTH,
        EventType.AUTH_LOGGED_IN_WITH_VALIMO,
        EventType.AUTH_LOGGED_IN_TO_ADMIN_SITE,
        EventType.AUTH_LOGGED_OUT,
        EventType.AUTH_LOGIN_FAILED_WITH_USERNAME,
        EventType.AUTH_LOGIN_FAILED_WITH_OAUTH,
        EventType.AUTH_LOGIN_FAILED_WITH_SAML2,
        EventType.AUTH_LOGIN_FAILED_WITH_VALIMO,
        EventType.AUTH_LOGIN_FAILED_TO_ADMIN_SITE,
        EventType.USER_BLOCKED,
        EventType.TOKEN_CREATED,
        EventType.TOKEN_LIFETIME_UPDATED,
        EventType.TOKEN_VIEWED,
        EventType.PAT_CREATED,
        EventType.PAT_REVOKED,
        EventType.PAT_ROTATED,
        EventType.PAT_EXPIRED,
        EventType.PAT_USED_FROM_NEW_IP,
        EventType.PAT_ACCESS_DENIED_FROM_IP,
        EventType.PAT_NETWORK_ACL_UPDATED,
        EventType.PAT_BINDINGS_UPDATED,
        EventType.DEDICATED_USER_CREATED,
        EventType.SERVICE_ACCOUNT_SIGNED_IN,
        EventType.PAT_AUTHENTICATION_REJECTED,
        EventType.OAUTH_CONSENT_GRANTED,
        EventType.OAUTH_CONSENT_DENIED,
        EventType.OAUTH_CONNECTED_APP_REVOKED,
        EventType.OIDC_TOKEN_REVOKED,
        EventType.OIDC_TOKEN_REFRESH_FAILED,
        EventType.PASSKEY_REGISTERED,
        EventType.PASSKEY_RENAMED,
        EventType.PASSKEY_REVOKED,
        EventType.PASSKEY_REVOKED_BY_STAFF,
        EventType.PASSKEY_AUTHENTICATION_SUCCEEDED,
        EventType.PASSKEY_AUTHENTICATION_FAILED,
        EventType.REAUTHENTICATION_GRANTED,
        EventType.REAUTHENTICATION_FAILED,
        EventType.REAUTHENTICATION_REFUSED,
        EventType.REAUTHENTICATION_GRANT_USED,
        EventType.REAUTHENTICATION_WAIVED,
        EventType.EVENT_CONSUMER_REGISTERED_WITH_BROAD_CREDENTIAL,
        EventType.EVENT_CONSUMER_WEBHOOK_UPDATED,
        EventType.EVENT_CONSUMER_RESYNC_REQUESTED,
    ],
    EventGroup.CALL: [
        EventType.CALL_CONTACT_CHANGED,
        EventType.CALL_DOCUMENT_ADDED,
        EventType.CALL_DOCUMENT_REMOVED,
        EventType.EXPERT_ASSIGNMENTS_ACTIVATED,
        EventType.REVIEWER_WORKLOAD_LIMIT_OVERRIDDEN,
        EventType.REVIEWER_INVITATION_FORCE_ACCEPTED,
        EventType.REVIEW_ASSIGNMENT_FORCE_UNBLOCKED,
        EventType.REVIEW_ASSIGNMENTS_CLOSED_ON_LEAVING_POOL,
    ],
    EventGroup.CREDITS: [
        EventType.ALLOWED_OFFERINGS_HAVE_BEEN_UPDATED,
        EventType.AUTOMATIC_CREDIT_ADJUSTMENT,
        EventType.CREATE_OF_AFFILIATE_BY_STAFF,
        EventType.CREATE_OF_CREDIT_BY_STAFF,
        EventType.CREATE_OF_PROJECT_CREDIT_BY_STAFF,
        EventType.CREDIT_RECLASSIFIED_AS_PAID,
        EventType.CREDIT_TOPPED_UP,
        EventType.INCREASE_OF_CUSTOMER_CREDIT_DUE_TO_AFFILIATE_FEE,
        EventType.REDUCTION_OF_CUSTOMER_CREDIT,
        EventType.REDUCTION_OF_CUSTOMER_CREDIT_DUE_TO_MINIMAL_CONSUMPTION,
        EventType.REDUCTION_OF_CUSTOMER_EXPECTED_CONSUMPTION,
        EventType.REDUCTION_OF_PROJECT_CREDIT,
        EventType.REDUCTION_OF_PROJECT_CREDIT_DUE_TO_MINIMAL_CONSUMPTION,
        EventType.REDUCTION_OF_PROJECT_EXPECTED_CONSUMPTION,
        EventType.ROLL_BACK_CUSTOMER_CREDIT,
        EventType.ROLL_BACK_PROJECT_CREDIT,
        EventType.GRANTED_CREDIT_EXPIRED,
        EventType.SET_TO_ZERO_OVERDUE_CREDIT,
        EventType.UPDATE_OF_AFFILIATE_BY_STAFF,
        EventType.UPDATE_OF_CREDIT_BY_STAFF,
        EventType.UPDATE_OF_PROJECT_CREDIT_BY_STAFF,
    ],
    EventGroup.CUSTOMERS: [
        EventType.DR_RPO_BREACHED,
        EventType.DR_RPO_RESTORED,
        EventType.DR_VALIDATION_COMPLETED,
        EventType.DR_VALIDATION_FAILED,
        EventType.DR_GATE_WAITING,
        EventType.DR_GATE_CLEARED,
        EventType.DR_GATE_TIMED_OUT,
        EventType.INFOSYSTEM_CREATED,
        EventType.INFOSYSTEM_UPDATED,
        EventType.INFOSYSTEM_DELETED,
        EventType.INFOSYSTEM_COMPONENT_CREATED,
        EventType.INFOSYSTEM_COMPONENT_UPDATED,
        EventType.INFOSYSTEM_COMPONENT_DELETED,
        EventType.INFOSYSTEM_RESOURCE_BOUND,
        EventType.INFOSYSTEM_RESOURCE_UNBOUND,
        EventType.INFOSYSTEM_DEPENDENCY_CREATED,
        EventType.INFOSYSTEM_DEPENDENCY_DETECTED,
        EventType.INFOSYSTEM_DEPENDENCY_CONFIRMED,
        EventType.INFOSYSTEM_DEPENDENCY_DISMISSED,
        EventType.INFOSYSTEM_DEPENDENCY_UPDATED,
        EventType.INFOSYSTEM_DEPENDENCY_DELETED,
        EventType.INFOSYSTEM_DEPENDENCY_UNBACKED,
        EventType.INFOSYSTEM_DEPENDENCY_BACKED,
        EventType.INFOSYSTEM_OFFERING_PROMISE_UPDATED,
        EventType.DR_POLICY_UPDATED,
        EventType.DR_STORE_CREATED,
        EventType.DR_STORE_UPDATED,
        EventType.DR_STORE_DELETED,
        EventType.DR_PROFILE_CREATED,
        EventType.DR_PROFILE_UPDATED,
        EventType.DR_PROFILE_DELETED,
        EventType.DR_GATE_CREATED,
        EventType.DR_GATE_UPDATED,
        EventType.DR_GATE_DELETED,
        EventType.DR_OPERATION_REQUESTED,
        EventType.DR_OPERATION_CLAIMED,
        EventType.DR_OPERATION_COMPLETED,
        EventType.DR_OPERATION_FAILED,
        EventType.DR_OPERATION_ABORT_REQUESTED,
        EventType.DR_OPERATION_ABORTED,
        EventType.DR_STATUS_LINK_CREATED,
        EventType.DR_STATUS_LINK_REVOKED,
        EventType.ALLOWED_OFFERINGS_HAVE_BEEN_UPDATED,
        EventType.AUTOMATIC_CREDIT_ADJUSTMENT,
        EventType.CREATE_OF_AFFILIATE_BY_STAFF,
        EventType.CREATE_OF_CREDIT_BY_STAFF,
        EventType.CREATE_OF_PROJECT_CREDIT_BY_STAFF,
        EventType.CREDIT_RECLASSIFIED_AS_PAID,
        EventType.CREDIT_TOPPED_UP,
        EventType.CUSTOMER_CREATION_SUCCEEDED,
        EventType.CUSTOMER_DELETION_SUCCEEDED,
        EventType.CUSTOMER_UPDATE_SUCCEEDED,
        EventType.INCREASE_OF_CUSTOMER_CREDIT_DUE_TO_AFFILIATE_FEE,
        EventType.PAYMENT_ADDED,
        EventType.PAYMENT_REMOVED,
        EventType.REDUCTION_OF_CUSTOMER_CREDIT,
        EventType.REDUCTION_OF_CUSTOMER_CREDIT_DUE_TO_MINIMAL_CONSUMPTION,
        EventType.REDUCTION_OF_CUSTOMER_EXPECTED_CONSUMPTION,
        EventType.REDUCTION_OF_PROJECT_CREDIT,
        EventType.REDUCTION_OF_PROJECT_CREDIT_DUE_TO_MINIMAL_CONSUMPTION,
        EventType.REDUCTION_OF_PROJECT_EXPECTED_CONSUMPTION,
        EventType.ROLL_BACK_CUSTOMER_CREDIT,
        EventType.ROLL_BACK_PROJECT_CREDIT,
        EventType.GRANTED_CREDIT_EXPIRED,
        EventType.SET_TO_ZERO_OVERDUE_CREDIT,
        EventType.UPDATE_OF_AFFILIATE_BY_STAFF,
        EventType.UPDATE_OF_CREDIT_BY_STAFF,
        EventType.UPDATE_OF_PROJECT_CREDIT_BY_STAFF,
        EventType.CUSTOMER_PERMISSION_REVIEW_CREATED,
        EventType.CUSTOMER_PERMISSION_REVIEW_CLOSED,
        EventType.DR_OPERATION_TIMED_OUT,
        EventType.SERVICE_ACCOUNT_API_KEY_ROTATED,
        EventType.SERVICE_ACCOUNT_CREATED,
        EventType.SERVICE_ACCOUNT_DELETED,
        EventType.SERVICE_ACCOUNT_UPDATED,
    ],
    EventGroup.INVOICES: [
        EventType.ALLOWED_OFFERINGS_HAVE_BEEN_UPDATED,
        EventType.AUTOMATIC_CREDIT_ADJUSTMENT,
        EventType.CREATE_OF_CREDIT_BY_STAFF,
        EventType.CREATE_OF_PROJECT_CREDIT_BY_STAFF,
        EventType.CREDIT_RECLASSIFIED_AS_PAID,
        EventType.CREDIT_TOPPED_UP,
        EventType.INVOICE_CANCELED,
        EventType.INVOICE_CREATED,
        EventType.INVOICE_ITEM_CREATED,
        EventType.INVOICE_ITEM_DELETED,
        EventType.INVOICE_ITEM_UPDATED,
        EventType.INVOICE_PAID,
        EventType.PAYMENT_CREATED,
        EventType.PAYMENT_REMOVED,
        EventType.REDUCTION_OF_CUSTOMER_CREDIT,
        EventType.REDUCTION_OF_CUSTOMER_CREDIT_DUE_TO_MINIMAL_CONSUMPTION,
        EventType.REDUCTION_OF_CUSTOMER_EXPECTED_CONSUMPTION,
        EventType.REDUCTION_OF_PROJECT_CREDIT,
        EventType.REDUCTION_OF_PROJECT_CREDIT_DUE_TO_MINIMAL_CONSUMPTION,
        EventType.REDUCTION_OF_PROJECT_EXPECTED_CONSUMPTION,
        EventType.ROLL_BACK_CUSTOMER_CREDIT,
        EventType.ROLL_BACK_PROJECT_CREDIT,
        EventType.GRANTED_CREDIT_EXPIRED,
        EventType.SET_TO_ZERO_OVERDUE_CREDIT,
        EventType.UPDATE_OF_CREDIT_BY_STAFF,
        EventType.UPDATE_OF_PROJECT_CREDIT_BY_STAFF,
    ],
    EventGroup.OFFERING_ACCOUNTING: [
        EventType.MARKETPLACE_OFFERING_COMPONENT_CREATED,
        EventType.MARKETPLACE_OFFERING_COMPONENT_DELETED,
        EventType.MARKETPLACE_OFFERING_COMPONENT_UPDATED,
        EventType.MARKETPLACE_OFFERING_MERGE_CREATED,
        EventType.MARKETPLACE_OFFERING_MERGE_EXECUTED,
        EventType.MARKETPLACE_OFFERING_MERGE_FAILED,
        EventType.MARKETPLACE_OFFERING_MERGE_UNDONE,
        EventType.MARKETPLACE_OFFERING_MERGE_VERIFICATION_FAILED,
        EventType.MARKETPLACE_OFFERING_OPTIONS_UPDATED,
        EventType.MARKETPLACE_OFFERING_RESOURCE_OPTIONS_UPDATED,
        EventType.MARKETPLACE_PLAN_ARCHIVED,
        EventType.MARKETPLACE_PLAN_COMPONENT_CURRENT_PRICE_UPDATED,
        EventType.MARKETPLACE_PLAN_COMPONENT_FUTURE_PRICE_UPDATED,
        EventType.MARKETPLACE_PLAN_COMPONENT_QUOTA_UPDATED,
        EventType.MARKETPLACE_PLAN_CREATED,
        EventType.MARKETPLACE_PLAN_UPDATED,
        EventType.MARKETPLACE_PLAN_DELETED,
    ],
    EventGroup.PERMISSIONS: [
        EventType.ROLE_GRANTED,
        EventType.ROLE_REVOKED,
        EventType.ROLE_UPDATED,
        *ROLE_DEFINITION_EVENTS,
        # Project roles mirrored to OpenStack tenants for federated users.
        EventType.OPENSTACK_TENANT_FEDERATED_ROLE_GRANTED,
        EventType.OPENSTACK_TENANT_FEDERATED_ROLE_REVOKED,
    ],
    EventGroup.PROJECTS: [
        EventType.PROJECT_CREATION_SUCCEEDED,
        EventType.PROJECT_DELETION_SUCCEEDED,
        EventType.PROJECT_DELETION_TRIGGERED,
        EventType.PROJECT_UPDATE_REQUEST_APPROVED,
        EventType.PROJECT_UPDATE_REQUEST_CREATED,
        EventType.PROJECT_UPDATE_REQUEST_REJECTED,
        EventType.PROJECT_UPDATE_SUCCEEDED,
        EventType.PROJECT_PERMISSION_REVIEW_CREATED,
        EventType.PROJECT_PERMISSION_REVIEW_CLOSED,
        EventType.SERVICE_ACCOUNT_API_KEY_ROTATED,
        EventType.SERVICE_ACCOUNT_CREATED,
        EventType.SERVICE_ACCOUNT_DELETED,
        EventType.SERVICE_ACCOUNT_UPDATED,
    ],
    EventGroup.PROPOSAL: [
        EventType.PROPOSAL_APPLICANT_RESPONDED,
        EventType.PROPOSAL_AWARD_CHANGED,
        EventType.PROPOSAL_EDITED_FOR_APPLICANT,
        EventType.PROPOSAL_AUTOMATIC_DECISION_DEFERRED,
        EventType.PROPOSAL_BUDGET_OVERRIDDEN,
        EventType.PROPOSAL_CANCELED,
        EventType.PROPOSAL_CHANGE_REQUEST_CLOSED,
        EventType.PROPOSAL_CHANGES_REQUESTED,
        EventType.PROPOSAL_CHANGES_SUBMITTED,
        EventType.PROPOSAL_ASSESSMENT_PICKED,
        EventType.PROPOSAL_CONTRIBUTION_APPROVAL_EXTENDED,
        EventType.PROPOSAL_CONTRIBUTION_APPROVED,
        EventType.PROPOSAL_CONTRIBUTION_DEADLINE_EXTENDED,
        EventType.PROPOSAL_CONTRIBUTION_REOPENED,
        EventType.PROPOSAL_CONTRIBUTION_RETURNED,
        EventType.PROPOSAL_CONTRIBUTION_SUBMITTED,
        EventType.PROPOSAL_CREATED,
        EventType.PROPOSAL_DOCUMENT_ADDED,
        EventType.PROPOSAL_DOCUMENT_REMOVED,
        EventType.PROPOSAL_DRAFT_CARRIED_OVER,
        EventType.PROPOSAL_DECISION_HELD,
        EventType.PROPOSAL_DECISION_PUBLISHED,
        EventType.PROPOSAL_DECISION_REOPENED,
        EventType.PROPOSAL_EVALUATION_TRACK_CHANGED,
        EventType.PROPOSAL_EVALUATOR_ASSIGNED,
        EventType.PROPOSAL_EVALUATOR_REVOKED,
        EventType.PROPOSAL_MANAGER_CHANGED,
        EventType.PROPOSAL_PANEL_CHANGED,
        EventType.PROPOSAL_REJECTED_AT_ROUND_COMPLETION,
        EventType.PROPOSAL_REPORT_RELEASED,
        EventType.PROPOSAL_RESUBMISSION_REVIEWED,
        EventType.PROPOSAL_STEP_COMPLETED,
        EventType.PROPOSAL_STEP_GATE_OVERRIDDEN,
        EventType.PROPOSAL_STEP_REVISED,
        EventType.PROPOSAL_STEP_SKIPPED,
        EventType.PROPOSAL_STEP_STARTED,
        EventType.PROPOSAL_STEP_WITHDRAWN,
        EventType.PROPOSAL_STEPS_DECIDED_IN_BULK,
        EventType.PROPOSAL_SUBMITTED,
        EventType.PROPOSAL_RUN_OPENED,
        EventType.PROPOSAL_RUN_CLOSED,
        EventType.PROPOSAL_WORKFLOW_ADVANCED,
        EventType.PROPOSAL_WORKFLOW_NOTIFICATION_SENT,
        EventType.PROPOSAL_NOTIFICATION_SENT,
        EventType.PROPOSAL_REVIEWERS_NOTIFIED,
        EventType.ROUND_CLOSED,
        EventType.ROUND_DECISION_STARTED,
        EventType.ROUND_EVALUATION_STARTED,
        EventType.ROUND_RESULTS_ADOPTED,
        EventType.ROUND_REPORT_REOPENED,
        EventType.ROUND_REPORT_SUBMITTED,
        EventType.ROUND_RESULTS_PUBLISHED,
        EventType.ROUND_STEP_OPENED,
        EventType.ROUND_ALLOCATED_IN_SUBMISSION_ORDER,
        EventType.ROUND_UNDECIDED_PROPOSALS_REJECTED,
    ],
    EventGroup.POLICIES: [
        EventType.POLICY_CREATED,
        EventType.POLICY_UPDATED,
        EventType.POLICY_DELETED,
    ],
    EventGroup.PROVIDERS: [
        EventType.MARKETPLACE_OFFERING_DELETED,
        EventType.MARKETPLACE_PROVIDER_PROJECT_GROUP_GID_UPDATED,
        EventType.MARKETPLACE_RESOURCE_CREATE_CANCELED,
        EventType.MARKETPLACE_RESOURCE_CREATE_FAILED,
        EventType.MARKETPLACE_RESOURCE_CREATE_REQUESTED,
        EventType.MARKETPLACE_RESOURCE_CREATE_SUCCEEDED,
        EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_STARTED,
        EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_ENDED,
        EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_CANCELLED,
        EventType.MARKETPLACE_RESOURCE_TERMINATE_FAILED,
        EventType.MARKETPLACE_RESOURCE_TERMINATE_REQUESTED,
        EventType.MARKETPLACE_RESOURCE_TERMINATE_SUCCEEDED,
        EventType.MARKETPLACE_RESOURCE_UPDATE_FAILED,
        EventType.MARKETPLACE_RESOURCE_UPDATE_LIMITS_FAILED,
        EventType.MARKETPLACE_RESOURCE_UPDATE_LIMITS_SUCCEEDED,
        EventType.MARKETPLACE_RESOURCE_SPENDING_LIMITS_UPDATED,
        EventType.MARKETPLACE_RESOURCE_PROJECT_CREATED,
        EventType.MARKETPLACE_RESOURCE_PROJECT_RECOVERED,
        EventType.MARKETPLACE_RESOURCE_PROJECT_REMOVED,
        EventType.MARKETPLACE_RESOURCE_UPDATE_REQUESTED,
        EventType.MARKETPLACE_RESOURCE_LIMIT_CHANGE_REQUEST_CREATED,
        EventType.MARKETPLACE_RESOURCE_LIMIT_CHANGE_REQUEST_APPROVED,
        EventType.MARKETPLACE_RESOURCE_LIMIT_CHANGE_REQUEST_REJECTED,
        EventType.MARKETPLACE_RESOURCE_END_DATE_CHANGE_REQUEST_CREATED,
        EventType.MARKETPLACE_RESOURCE_END_DATE_CHANGE_REQUEST_APPROVED,
        EventType.MARKETPLACE_RESOURCE_END_DATE_CHANGE_REQUEST_REJECTED,
        EventType.MARKETPLACE_RESOURCE_END_DATE_CHANGE_REQUEST_CANCELED,
        EventType.RESOURCE_ROBOT_ACCOUNT_CREATED,
        EventType.RESOURCE_ROBOT_ACCOUNT_DELETED,
        EventType.RESOURCE_ROBOT_ACCOUNT_STATE_CHANGED,
        EventType.RESOURCE_ROBOT_ACCOUNT_UPDATED,
        EventType.MAINTENANCE_ANNOUNCEMENT_CREATED,
        EventType.MAINTENANCE_ANNOUNCEMENT_UPDATED,
        EventType.MAINTENANCE_ANNOUNCEMENT_DELETED,
        EventType.MAINTENANCE_ANNOUNCEMENT_SCHEDULED,
        EventType.MAINTENANCE_ANNOUNCEMENT_UNSCHEDULED,
        EventType.MAINTENANCE_ANNOUNCEMENT_STARTED,
        EventType.MAINTENANCE_ANNOUNCEMENT_COMPLETED,
        EventType.MAINTENANCE_ANNOUNCEMENT_CANCELLED,
    ],
    EventGroup.RESOURCES: [
        EventType.MARKETPLACE_ORDER_APPROVED,
        EventType.MARKETPLACE_ORDER_COMPLETED,
        EventType.MARKETPLACE_ORDER_CREATED,
        EventType.MARKETPLACE_ORDER_FAILED,
        EventType.MARKETPLACE_ORDER_REJECTED,
        EventType.MARKETPLACE_ORDER_TERMINATED,
        EventType.MARKETPLACE_ORDER_UNLINKED,
        EventType.MARKETPLACE_RESOURCE_CREATE_CANCELED,
        EventType.MARKETPLACE_RESOURCE_CREATE_FAILED,
        EventType.MARKETPLACE_RESOURCE_CREATE_REQUESTED,
        EventType.MARKETPLACE_RESOURCE_CREATE_SUCCEEDED,
        EventType.MARKETPLACE_RESOURCE_DOWNSCALED,
        EventType.MARKETPLACE_RESOURCE_ERRED_ON_BACKEND,
        EventType.MARKETPLACE_RESOURCE_PAUSED,
        EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_STARTED,
        EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_ENDED,
        EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_CANCELLED,
        EventType.POLICY_ACTION_UNSUPPORTED,
        EventType.REQUEST_DOWNSCALING,
        EventType.REQUEST_PAUSING,
        EventType.REQUEST_SLURM_RESOURCE_DOWNSCALING,
        EventType.REQUEST_SLURM_RESOURCE_PAUSING,
        EventType.RESET_DOWNSCALING,
        EventType.RESET_MEMBER_RESTRICTION,
        EventType.RESET_PAUSING,
        EventType.RESTRICT_MEMBERS,
        EventType.SLURM_POLICY_EVALUATION,
        EventType.MARKETPLACE_RESOURCE_TERMINATE_CANCELED,
        EventType.MARKETPLACE_RESOURCE_TERMINATE_FAILED,
        EventType.MARKETPLACE_RESOURCE_TERMINATE_REQUESTED,
        EventType.MARKETPLACE_RESOURCE_TERMINATE_SUCCEEDED,
        EventType.MARKETPLACE_RESOURCE_UNLINKED,
        EventType.MARKETPLACE_RESOURCE_API_KEY_DELETED,
        EventType.MARKETPLACE_RESOURCE_API_KEY_FAILED,
        EventType.MARKETPLACE_RESOURCE_API_KEY_PAUSED,
        EventType.MARKETPLACE_RESOURCE_API_KEY_REQUESTED,
        EventType.MARKETPLACE_RESOURCE_API_KEY_RESUMED,
        EventType.MARKETPLACE_RESOURCE_API_KEY_REVEALED,
        EventType.MARKETPLACE_RESOURCE_OPTION_SECRET_REVEALED,
        EventType.MARKETPLACE_RESOURCE_OPTION_SECRET_SET,
        EventType.MARKETPLACE_RESOURCE_S3_OBJECT_DOWNLOADED,
        EventType.MARKETPLACE_RESOURCE_S3_STORAGE_CHANGED,
        EventType.MARKETPLACE_RESOURCE_API_KEY_ROTATED,
        EventType.MARKETPLACE_RESOURCE_API_KEY_UPDATED,
        EventType.MARKETPLACE_RESOURCE_UPDATE_CANCELED,
        EventType.MARKETPLACE_RESOURCE_UPDATE_END_DATE_SUCCEEDED,
        EventType.MARKETPLACE_RESOURCE_UPDATE_FAILED,
        EventType.MARKETPLACE_RESOURCE_UPDATE_LIMITS_FAILED,
        EventType.MARKETPLACE_RESOURCE_UPDATE_LIMITS_SUCCEEDED,
        EventType.MARKETPLACE_RESOURCE_SPENDING_LIMITS_UPDATED,
        EventType.MARKETPLACE_RESOURCE_PROJECT_CREATED,
        EventType.MARKETPLACE_RESOURCE_PROJECT_RECOVERED,
        EventType.MARKETPLACE_RESOURCE_PROJECT_REMOVED,
        EventType.MARKETPLACE_RESOURCE_UPDATE_REQUESTED,
        EventType.MARKETPLACE_RESOURCE_UPDATE_SUCCEEDED,
        EventType.MARKETPLACE_RESOURCE_LIMIT_CHANGE_REQUEST_CREATED,
        EventType.MARKETPLACE_RESOURCE_LIMIT_CHANGE_REQUEST_APPROVED,
        EventType.MARKETPLACE_RESOURCE_LIMIT_CHANGE_REQUEST_REJECTED,
        EventType.MARKETPLACE_RESOURCE_END_DATE_CHANGE_REQUEST_CREATED,
        EventType.MARKETPLACE_RESOURCE_END_DATE_CHANGE_REQUEST_APPROVED,
        EventType.MARKETPLACE_RESOURCE_END_DATE_CHANGE_REQUEST_REJECTED,
        EventType.MARKETPLACE_RESOURCE_END_DATE_CHANGE_REQUEST_CANCELED,
        EventType.OPENSTACK_FLOATING_IP_ATTACHED,
        EventType.OPENSTACK_FLOATING_IP_CONNECTED,
        EventType.OPENSTACK_FLOATING_IP_DESCRIPTION_UPDATED,
        EventType.OPENSTACK_FLOATING_IP_DETACHED,
        EventType.OPENSTACK_FLOATING_IP_DISCONNECTED,
        EventType.OPENSTACK_INSTANCE_SECURITY_GROUPS_CHANGED,
        EventType.OPENSTACK_NETWORK_CLEANED,
        EventType.OPENSTACK_NETWORK_CREATED,
        EventType.OPENSTACK_NETWORK_DELETED,
        EventType.OPENSTACK_NETWORK_IMPORTED,
        EventType.OPENSTACK_NETWORK_PULLED,
        EventType.OPENSTACK_NETWORK_UPDATED,
        EventType.OPENSTACK_LOAD_BALANCER_CREATED,
        EventType.OPENSTACK_LOAD_BALANCER_UPDATED,
        EventType.OPENSTACK_LOAD_BALANCER_DELETED,
        EventType.OPENSTACK_LOAD_BALANCER_SECURITY_GROUPS_CHANGED,
        EventType.OPENSTACK_LISTENER_CREATED,
        EventType.OPENSTACK_LISTENER_UPDATED,
        EventType.OPENSTACK_LISTENER_DELETED,
        EventType.OPENSTACK_POOL_CREATED,
        EventType.OPENSTACK_POOL_UPDATED,
        EventType.OPENSTACK_POOL_DELETED,
        EventType.OPENSTACK_POOL_MEMBER_CREATED,
        EventType.OPENSTACK_POOL_MEMBER_UPDATED,
        EventType.OPENSTACK_POOL_MEMBER_DELETED,
        EventType.OPENSTACK_PORT_CLEANED,
        EventType.OPENSTACK_PORT_CREATED,
        EventType.OPENSTACK_PORT_DELETED,
        EventType.OPENSTACK_PORT_IMPORTED,
        EventType.OPENSTACK_PORT_PULLED,
        EventType.OPENSTACK_PORT_UPDATED,
        EventType.OPENSTACK_PORT_SECURITY_ENABLED,
        EventType.OPENSTACK_PORT_SECURITY_DISABLED,
        EventType.OPENSTACK_PORT_ALLOWED_ADDRESS_PAIRS_CHANGED,
        EventType.OPENSTACK_PORT_SECURITY_GROUPS_CHANGED,
        EventType.OPENSTACK_RBAC_POLICY_CREATED,
        EventType.OPENSTACK_RBAC_POLICY_DELETED,
        EventType.OPENSTACK_ROUTER_INTERFACE_ADDED,
        EventType.OPENSTACK_ROUTER_INTERFACE_REMOVED,
        EventType.OPENSTACK_ROUTER_UPDATED,
        EventType.OPENSTACK_SUBNET_HOST_ROUTES_CHANGED,
        EventType.OPENSTACK_SECURITY_GROUP_CLEANED,
        EventType.OPENSTACK_SECURITY_GROUP_CREATED,
        EventType.OPENSTACK_SECURITY_GROUP_DELETED,
        EventType.OPENSTACK_SECURITY_GROUP_IMPORTED,
        EventType.OPENSTACK_SECURITY_GROUP_PULLED,
        EventType.OPENSTACK_SECURITY_GROUP_RULE_CLEANED,
        EventType.OPENSTACK_SECURITY_GROUP_RULE_CREATED,
        EventType.OPENSTACK_SECURITY_GROUP_RULE_DELETED,
        EventType.OPENSTACK_SECURITY_GROUP_RULE_IMPORTED,
        EventType.OPENSTACK_SECURITY_GROUP_RULE_UPDATED,
        EventType.OPENSTACK_SECURITY_GROUP_RULES_CHANGED,
        EventType.OPENSTACK_SECURITY_GROUP_UPDATED,
        EventType.OPENSTACK_SERVER_GROUP_CLEANED,
        EventType.OPENSTACK_SERVER_GROUP_CREATED,
        EventType.OPENSTACK_SERVER_GROUP_DELETED,
        EventType.OPENSTACK_SERVER_GROUP_IMPORTED,
        EventType.OPENSTACK_SERVER_GROUP_PULLED,
        EventType.OPENSTACK_SUBNET_CLEANED,
        EventType.OPENSTACK_SUBNET_CREATED,
        EventType.OPENSTACK_SUBNET_DELETED,
        EventType.OPENSTACK_SUBNET_IMPORTED,
        EventType.OPENSTACK_SUBNET_PULLED,
        EventType.OPENSTACK_SUBNET_UPDATED,
        EventType.OPENSTACK_TENANT_FEDERATED_ROLE_GRANTED,
        EventType.OPENSTACK_TENANT_FEDERATED_ROLE_REVOKED,
        EventType.OPENSTACK_TENANT_QUOTA_LIMIT_UPDATED,
        EventType.RESOURCE_ASSIGN_FLOATING_IP_FAILED,
        EventType.RESOURCE_ASSIGN_FLOATING_IP_SCHEDULED,
        EventType.RESOURCE_ASSIGN_FLOATING_IP_SUCCEEDED,
        EventType.RESOURCE_ATTACH_FAILED,
        EventType.RESOURCE_ATTACH_SCHEDULED,
        EventType.RESOURCE_ATTACH_SUCCEEDED,
        EventType.RESOURCE_CHANGE_FLAVOR_FAILED,
        EventType.RESOURCE_CHANGE_FLAVOR_SCHEDULED,
        EventType.RESOURCE_CHANGE_FLAVOR_SUCCEEDED,
        EventType.RESOURCE_CREATION_FAILED,
        EventType.RESOURCE_CREATION_SCHEDULED,
        EventType.RESOURCE_CREATION_SUCCEEDED,
        EventType.RESOURCE_DELETION_FAILED,
        EventType.RESOURCE_DELETION_SCHEDULED,
        EventType.RESOURCE_DELETION_SUCCEEDED,
        EventType.RESOURCE_DETACH_FAILED,
        EventType.RESOURCE_DETACH_SCHEDULED,
        EventType.RESOURCE_DETACH_SUCCEEDED,
        EventType.RESOURCE_EXTEND_FAILED,
        EventType.RESOURCE_EXTEND_SCHEDULED,
        EventType.RESOURCE_EXTEND_SUCCEEDED,
        EventType.RESOURCE_EXTEND_VOLUME_FAILED,
        EventType.RESOURCE_EXTEND_VOLUME_SCHEDULED,
        EventType.RESOURCE_EXTEND_VOLUME_SUCCEEDED,
        EventType.RESOURCE_HARD_REBOOT_FAILED,
        EventType.RESOURCE_HARD_REBOOT_SCHEDULED,
        EventType.RESOURCE_HARD_REBOOT_SUCCEEDED,
        EventType.RESOURCE_IMPORT_SUCCEEDED,
        EventType.RESOURCE_PULL_FAILED,
        EventType.RESOURCE_PULL_SCHEDULED,
        EventType.RESOURCE_PULL_SUCCEEDED,
        EventType.RESOURCE_RESCUE_FAILED,
        EventType.RESOURCE_RESCUE_SCHEDULED,
        EventType.RESOURCE_RESCUE_SUCCEEDED,
        EventType.RESOURCE_RESTART_FAILED,
        EventType.RESOURCE_RESTART_SCHEDULED,
        EventType.RESOURCE_RESTART_SUCCEEDED,
        EventType.RESOURCE_RETYPE_FAILED,
        EventType.RESOURCE_RETYPE_SCHEDULED,
        EventType.RESOURCE_RETYPE_SUCCEEDED,
        EventType.RESOURCE_ROBOT_ACCOUNT_CREATED,
        EventType.RESOURCE_ROBOT_ACCOUNT_DELETED,
        EventType.RESOURCE_ROBOT_ACCOUNT_STATE_CHANGED,
        EventType.RESOURCE_ROBOT_ACCOUNT_UPDATED,
        EventType.RESOURCE_START_FAILED,
        EventType.RESOURCE_START_SCHEDULED,
        EventType.RESOURCE_START_SUCCEEDED,
        EventType.RESOURCE_STOP_FAILED,
        EventType.RESOURCE_STOP_SCHEDULED,
        EventType.RESOURCE_STOP_SUCCEEDED,
        EventType.RESOURCE_UNASSIGN_FLOATING_IP_FAILED,
        EventType.RESOURCE_UNASSIGN_FLOATING_IP_SCHEDULED,
        EventType.RESOURCE_UNASSIGN_FLOATING_IP_SUCCEEDED,
        EventType.RESOURCE_UNRESCUE_FAILED,
        EventType.RESOURCE_UNRESCUE_SCHEDULED,
        EventType.RESOURCE_UNRESCUE_SUCCEEDED,
        EventType.RESOURCE_UPDATE_ALLOWED_ADDRESS_PAIRS_FAILED,
        EventType.RESOURCE_UPDATE_ALLOWED_ADDRESS_PAIRS_SCHEDULED,
        EventType.RESOURCE_UPDATE_ALLOWED_ADDRESS_PAIRS_SUCCEEDED,
        EventType.RESOURCE_UPDATE_FLOATING_IPS_FAILED,
        EventType.RESOURCE_UPDATE_FLOATING_IPS_SCHEDULED,
        EventType.RESOURCE_UPDATE_FLOATING_IPS_SUCCEEDED,
        EventType.RESOURCE_UPDATE_METADATA_FAILED,
        EventType.RESOURCE_UPDATE_METADATA_SCHEDULED,
        EventType.RESOURCE_UPDATE_METADATA_SUCCEEDED,
        EventType.RESOURCE_UPDATE_PORTS_FAILED,
        EventType.RESOURCE_UPDATE_PORTS_SCHEDULED,
        EventType.RESOURCE_UPDATE_PORTS_SUCCEEDED,
        EventType.RESOURCE_UPDATE_SECURITY_GROUPS_FAILED,
        EventType.RESOURCE_UPDATE_SECURITY_GROUPS_SCHEDULED,
        EventType.RESOURCE_UPDATE_SECURITY_GROUPS_SUCCEEDED,
        EventType.RESOURCE_UPDATE_SUCCEEDED,
    ],
    EventGroup.REVIEW: [
        EventType.REVIEW_ACCEPTED,
        EventType.REVIEW_ASSIGNED,
        EventType.REVIEW_CANCELED,
        EventType.REVIEW_DECLINED,
        EventType.REVIEW_REJECTED,
        EventType.REVIEW_SUBMITTED,
        EventType.REVIEWER_STANDING_CHANGED,
        EventType.REVIEWER_PUBLICATION_REQUESTED,
        EventType.REVIEWER_PUBLICATION_APPROVED,
        EventType.REVIEWER_PUBLICATION_REJECTED,
    ],
    EventGroup.SSH: [
        EventType.SSH_KEY_CREATION_SUCCEEDED,
        EventType.SSH_KEY_DELETION_SUCCEEDED,
    ],
    EventGroup.SUPPORT: [
        EventType.ATTACHMENT_CREATED,
        EventType.ATTACHMENT_DELETED,
        EventType.ATTACHMENT_UPDATED,
        EventType.ISSUE_CREATION_SUCCEEDED,
        EventType.ISSUE_DELETION_SUCCEEDED,
        EventType.ISSUE_UPDATE_SUCCEEDED,
    ],
    EventGroup.USERS: [
        EventType.FREEIPA_PROFILE_CREATED,
        EventType.FREEIPA_PROFILE_DELETED,
        EventType.FREEIPA_PROFILE_DISABLED,
        EventType.FREEIPA_PROFILE_ENABLED,
        EventType.MARKETPLACE_OFFERING_USER_CREATED,
        EventType.MARKETPLACE_OFFERING_USER_CREATION_FAILED,
        EventType.MARKETPLACE_OFFERING_USER_DELETED,
        EventType.MARKETPLACE_OFFERING_USER_INITIAL_PASSWORD_CLEARED,
        EventType.MARKETPLACE_OFFERING_USER_INITIAL_PASSWORD_REVEALED,
        EventType.MARKETPLACE_OFFERING_USER_INITIAL_PASSWORD_SET,
        EventType.MARKETPLACE_OFFERING_USER_RESTRICTION_UPDATED,
        EventType.SSH_KEY_CREATION_SUCCEEDED,
        EventType.SSH_KEY_DELETION_SUCCEEDED,
        EventType.USER_ACTIVATED,
        EventType.USER_CREATION_SUCCEEDED,
        EventType.USER_DATA_ACCESSED,
        EventType.USER_DEACTIVATED,
        EventType.USER_DELETION_SUCCEEDED,
        EventType.USER_DETAILS_UPDATE_SUCCEEDED,
        EventType.USER_HAS_BEEN_CREATED_BY_STAFF,
        EventType.USER_PASSWORD_UPDATED,
        EventType.USER_PASSWORD_UPDATED_BY_STAFF,
        EventType.USER_PASSWORD_REMOVED_BY_STAFF,
        EventType.MATRIX_PASSWORD_GENERATED,
        EventType.MATRIX_RECOVERY_KEY_ESCROWED,
        EventType.MATRIX_RECOVERY_KEY_VIEWED,
        EventType.MATRIX_ENCRYPTION_RESET_STARTED,
        EventType.USER_UPDATE_SUCCEEDED,
        EventType.COOKIE_CONSENT_UPDATED,
        EventType.USER_GROUP_INVITATION_UPDATED,
        EventType.USER_INVITATION_CREATED,
        EventType.USER_INVITATION_RESENT,
        EventType.USER_INVITATION_APPROVED,
        EventType.USER_INVITATION_REJECTED,
        EventType.USER_INVITATION_CANCELED,
        EventType.USER_INVITATION_ACCEPTED,
        EventType.USER_INVITATION_UPDATED,
        EventType.USER_INVITATION_DELETED,
        EventType.FEEDBACK_SURVEY_ANSWERED,
        EventType.FEEDBACK_REPORT_CREATED,
        EventType.FEEDBACK_REPORT_DELETED,
        EventType.FEEDBACK_REPORTS_EXPORTED,
        EventType.FEEDBACK_REPORT_BACKEND_ID_SET,
    ],
    EventGroup.TERMS_OF_SERVICE: [
        EventType.TERMS_OF_SERVICE_CONSENT_GRANTED,
        EventType.TERMS_OF_SERVICE_CONSENT_REVOKED,
        EventType.TERMS_OF_SERVICE_REPLACED,
        EventType.USER_TERMS_OF_SERVICE_ACCEPTED,
    ],
    EventGroup.ONBOARDING: [
        EventType.ONBOARDING_VERIFICATION_DELETED,
        EventType.ONBOARDING_VERIFICATION_DELETED_BY_TASK,
    ],
    EventGroup.MCP: [EventType.MCP_TOOL_CALLED],
    EventGroup.CHAT: [
        EventType.CHAT_SESSION_ACCESSED,
        EventType.CHAT_THREAD_ACCESSED,
        EventType.CHAT_INJECTION_DETECTED,
        EventType.CHAT_PII_DETECTED,
        EventType.CHAT_FEEDBACK_SUBMITTED,
        EventType.CHAT_USER_FOOTPRINT_VIEWED,
        EventType.CHAT_ACCESS_EXPLAINED,
    ],
    # Per-category OpenStack networking chips for the tenant audit view.
    # Consumed via /api/events/?feature=openstack_router (multi-select)
    # alongside ?scope=<tenant-URL>&created_from=&created_to=.
    EventGroup.OPENSTACK_ROUTER: [
        EventType.OPENSTACK_ROUTER_UPDATED,
        EventType.OPENSTACK_ROUTER_INTERFACE_ADDED,
        EventType.OPENSTACK_ROUTER_INTERFACE_REMOVED,
    ],
    EventGroup.OPENSTACK_NETWORK: [
        EventType.OPENSTACK_NETWORK_CREATED,
        EventType.OPENSTACK_NETWORK_UPDATED,
        EventType.OPENSTACK_NETWORK_DELETED,
        EventType.OPENSTACK_NETWORK_IMPORTED,
        EventType.OPENSTACK_NETWORK_PULLED,
        EventType.OPENSTACK_NETWORK_CLEANED,
    ],
    EventGroup.OPENSTACK_SUBNET: [
        EventType.OPENSTACK_SUBNET_CREATED,
        EventType.OPENSTACK_SUBNET_UPDATED,
        EventType.OPENSTACK_SUBNET_DELETED,
        EventType.OPENSTACK_SUBNET_IMPORTED,
        EventType.OPENSTACK_SUBNET_PULLED,
        EventType.OPENSTACK_SUBNET_CLEANED,
        EventType.OPENSTACK_SUBNET_HOST_ROUTES_CHANGED,
    ],
    EventGroup.OPENSTACK_PORT: [
        EventType.OPENSTACK_PORT_CREATED,
        EventType.OPENSTACK_PORT_UPDATED,
        EventType.OPENSTACK_PORT_DELETED,
        EventType.OPENSTACK_PORT_IMPORTED,
        EventType.OPENSTACK_PORT_PULLED,
        EventType.OPENSTACK_PORT_CLEANED,
        EventType.OPENSTACK_PORT_SECURITY_ENABLED,
        EventType.OPENSTACK_PORT_SECURITY_DISABLED,
        EventType.OPENSTACK_PORT_SECURITY_GROUPS_CHANGED,
        EventType.OPENSTACK_PORT_ALLOWED_ADDRESS_PAIRS_CHANGED,
    ],
    EventGroup.OPENSTACK_FLOATING_IP: [
        EventType.OPENSTACK_FLOATING_IP_ATTACHED,
        EventType.OPENSTACK_FLOATING_IP_DETACHED,
        EventType.OPENSTACK_FLOATING_IP_CONNECTED,
        EventType.OPENSTACK_FLOATING_IP_DISCONNECTED,
        EventType.OPENSTACK_FLOATING_IP_DESCRIPTION_UPDATED,
    ],
    EventGroup.OPENSTACK_RBAC: [
        EventType.OPENSTACK_RBAC_POLICY_CREATED,
        EventType.OPENSTACK_RBAC_POLICY_DELETED,
    ],
    EventGroup.OPENSTACK_SECURITY_GROUP: [
        EventType.OPENSTACK_SECURITY_GROUP_CREATED,
        EventType.OPENSTACK_SECURITY_GROUP_UPDATED,
        EventType.OPENSTACK_SECURITY_GROUP_DELETED,
        EventType.OPENSTACK_SECURITY_GROUP_IMPORTED,
        EventType.OPENSTACK_SECURITY_GROUP_PULLED,
        EventType.OPENSTACK_SECURITY_GROUP_CLEANED,
        EventType.OPENSTACK_SECURITY_GROUP_RULE_CREATED,
        EventType.OPENSTACK_SECURITY_GROUP_RULE_UPDATED,
        EventType.OPENSTACK_SECURITY_GROUP_RULE_DELETED,
        EventType.OPENSTACK_SECURITY_GROUP_RULES_CHANGED,
    ],
}

# Every AUTH event concerns exactly one account, so it also belongs in that
# account's own audit log. The profile audit log queries
# /api/events/?feature=users, so without this a user cannot see their own
# logins, failed attempts, blocks, passkey activity or personal-access-token
# history — the events are written and scoped to them, but the one page they
# would look at filters them out.
#
# Composed rather than hand-copied so a newly added AUTH event is visible to
# the user it concerns by default. Duplicating the list is what let the
# passkey events, and OIDC logins before them, go unseen.
EVENT_GROUP_MAPPING[EventGroup.USERS] = list(
    dict.fromkeys(
        EVENT_GROUP_MAPPING[EventGroup.USERS] + EVENT_GROUP_MAPPING[EventGroup.AUTH]
    )
)

# RESOURCES is the generic marketplace resource lifecycle group, offered to every
# deployment. Two thirds of its entries used to be OpenStack-specific (load
# balancers, listeners, pools, ports, floating IPs), so a deployment running no
# OpenStack still advertised them - see waldur/waldur-mastermind#340.
#
# Composed rather than hand-split for the same reason USERS is composed above: an
# OPENSTACK_* event appended to the RESOURCES literal lands in the OpenStack group
# by itself, instead of quietly re-entering the generic one.
EVENT_GROUP_MAPPING[EventGroup.OPENSTACK_RESOURCES] = [
    event
    for event in EVENT_GROUP_MAPPING[EventGroup.RESOURCES]
    if event.name.startswith("OPENSTACK_")
]
EVENT_GROUP_MAPPING[EventGroup.RESOURCES] = [
    event
    for event in EVENT_GROUP_MAPPING[EventGroup.RESOURCES]
    if not event.name.startswith("OPENSTACK_")
]

RESOURCE_CHANGE_EVENTS = (
    EventType.MARKETPLACE_RESOURCE_CREATE_SUCCEEDED,
    EventType.MARKETPLACE_RESOURCE_CREATE_FAILED,
    EventType.MARKETPLACE_RESOURCE_CREATE_CANCELED,
    EventType.MARKETPLACE_RESOURCE_UPDATE_FAILED,
    EventType.MARKETPLACE_RESOURCE_TERMINATE_SUCCEEDED,
    EventType.MARKETPLACE_RESOURCE_TERMINATE_FAILED,
    EventType.MARKETPLACE_RESOURCE_UPDATE_LIMITS_FAILED,
)


class ObservableObjectType(models.TextChoices):
    ORDER = "order"
    USER_ROLE = "user_role"
    RESOURCE = "resource"
    OFFERING_USER = "offering_user"
    IMPORTABLE_RESOURCES = "importable_resources"
    SERVICE_ACCOUNT = "service_account"
    COURSE_ACCOUNT = "course_account"
    RESOURCE_PERIODIC_LIMITS = "resource_periodic_limits"
    OFFERING_RESOURCES_SYNC = "offering_resources_sync"
    RESOURCE_API_KEY_ROTATION = "resource_api_key_rotation"
    # Lets an external approval system pick up end date change requests and
    # report a verdict back through the request's approve/reject actions.
    RESOURCE_END_DATE_CHANGE_REQUEST = "resource_end_date_change_request"
    # User-centric events for global (empty-scope) consumers — IdM/IGA sync.
    USER_PROFILE = "user_profile"
    USER_SSH_KEY = "user_ssh_key"
    USER_LIFECYCLE = "user_lifecycle"
    # Provider-scoped account changes. Emitted alongside the per-offering
    # OFFERING_USER events rather than instead of them, so a consumer that only
    # knows the older type keeps working -- and one that does not recognise this
    # one drops it with a warning rather than mis-handling it.
    SERVICE_PROVIDER_ACCOUNT = "service_provider_account"
    # A provider project group created, numbered or deleted, or project groups
    # switched on or off for the provider. Delivered to every offering of the
    # provider, so the agent writing a shared directory hears it at once rather
    # than on its next periodic pass.
    SERVICE_PROVIDER_PROJECT_GROUP = "service_provider_project_group"
    # Proposal-domain state changes, scoped to the call and its organiser so
    # consumers bound to a call or a proposal receive them.
    CALL = "call"
    PROPOSAL = "proposal"


class QueueKind(models.TextChoices):
    """How Waldur uses a RabbitMQ queue, as opposed to RabbitMQ's own queue type.

    Derived from the queue name: ``consumer_{uuid}`` is a unified consumer
    queue, ``subscription_{uuid}_offering_{uuid}_{type}`` a legacy subscription
    one, and anything else is not ours to classify.
    """

    CONSUMER = "consumer"
    LEGACY = "legacy"
    UNKNOWN = "unknown"


class ConsumerAuthorization(models.TextChoices):
    """Which permission branch let a caller register an event consumer.

    Recorded on ``EventConsumer.authorized_via`` at every registration, so an
    operator can tell a site agent running on a staff session from one on a
    scoped credential of an offering manager. ``staff``, ``customer_owner``,
    ``offering_manager`` and ``identity_manager`` are the branches of
    ``_can_manage_offering_agent`` (the site-agent path); ``staff``,
    ``support``, ``scope_role`` and ``self`` are the standalone
    ``/api/event-consumers/register/`` path.
    """

    STAFF = "staff"
    SUPPORT = "support"
    CUSTOMER_OWNER = "customer_owner"
    OFFERING_MANAGER = "offering_manager"
    IDENTITY_MANAGER = "identity_manager"
    SCOPE_ROLE = "scope_role"
    SELF = "self"


# A row registered before the branch was recorded holds an empty string. A
# read-only serializer field must declare it, or the generated SDK enum rejects
# those rows.
CONSUMER_AUTHORIZATION_CHOICES_WITH_BLANK = [("", ""), *ConsumerAuthorization.choices]
