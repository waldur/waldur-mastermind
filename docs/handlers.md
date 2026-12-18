# Registered Handlers

This document lists all registered signal handlers found in the system.

<style>
table {
  table-layout: fixed;
  width: 100%;
}
td:nth-child(1), td:nth-child(2), td:nth-child(3) {
  width: 20%;
  word-wrap: break-word;
}
td:nth-child(4) {
  width: 40%;
  word-wrap: break-word;
}
</style>

## Application: `waldur_auth_saml2`

| Handler Name | Signal Type | Sender | Description |
|--------------|-------------|--------|-------------|
| `update_registration_method` | `Unknown Signal` | `core.User` | Update user's registration method to SAML2. |

## Application: `waldur_auth_social`

| Handler Name | Signal Type | Sender | Description |
|--------------|-------------|--------|-------------|
| `forget_oauth_tokens_on_deactivation` | `Django Signal (pre_save)` | `core.User` | Revoke the identity provider tokens of a user being deactivated. |
| `forget_oauth_tokens_on_deletion` | `Django Signal (pre_delete)` | `core.User` | Revoke them before the row goes; the cascade would only delete them. |

## Application: `waldur_autoprovisioning`

| Handler Name | Signal Type | Sender | Description |
|--------------|-------------|--------|-------------|
| `handle_identity_synced` | `Custom Signal (user_identity_synced)` | `—` | Apply the rules to an existing account after identity data is refreshed. |
| `handle_new_user` | `Django Signal (post_save)` | `core.User` | Provision projects and orders when an account first appears. |

## Application: `waldur_core`

| Handler Name | Signal Type | Sender | Description |
|--------------|-------------|--------|-------------|
| `_bind_user_uuid` | `Custom Signal (bind_extra_request_metadata)` | `—` | Bind user_uuid and override user_id for consistency with request_id, task_id (UUIDs). |
| `_bind_user_uuid` | `Custom Signal (bind_extra_request_finished_metadata)` | `—` | Bind user_uuid and override user_id for consistency with request_id, task_id (UUIDs). |
| `_bind_user_uuid` | `Custom Signal (bind_extra_request_failed_metadata)` | `—` | Bind user_uuid and override user_id for consistency with request_id, task_id (UUIDs). |
| `add_template_to_cache` | `Django Signal (post_save)` | `core.NotificationTemplate` | Refresh the cache entry for *instance* after its content was created or changed. |
| `apply_email_change` | `Django Signal (post_save)` | `core.User` | Persist the date of a change of the email, forget what the user read |
| `cancel_invitations_on_project_deletion` | `Django Signal (pre_delete)` | `structure.Project` | Cancel open invitations scoped to a project when it is deleted (incl. soft delete). |
| `change_email_has_been_requested` | `Django Signal (post_save)` | `core.ChangeEmailRequest` | Send a notification when a user requests to change their email. |
| `change_users_quota` | `Custom Signal (role_granted)` | `—` | Update the user count quota for a customer when a user's role is changed. |
| `change_users_quota` | `Custom Signal (role_revoked)` | `—` | Update the user count quota for a customer when a user's role is changed. |
| `cleanup_event_consumer_queue` | `Django Signal (pre_delete)` | `logging.EventConsumer` | Tear down the RabbitMQ queue + user when an EventConsumer is deleted. |
| `cleanup_rabbitmq_queue_on_delete` | `Django Signal (pre_delete)` | `logging.EventSubscriptionQueue` | Delete the corresponding RabbitMQ queue when an EventSubscriptionQueue record is deleted. |
| `create_auth_token` | `Django Signal (post_save)` | `core.User` | Create a token for a new user. |
| `create_existing_projects_completions` | `Django Signal (post_save)` | `structure.Customer` | Create ChecklistCompletion for existing projects when customer checklist is updated. |
| `create_initial_revision` | `Django Signal (post_save)` | `core.User` | Create an initial reversion snapshot when an object is first created. |
| `create_initial_revision` | `Django Signal (post_save)` | `core.SshPublicKey` | Create an initial reversion snapshot when an object is first created. |
| `create_initial_revision` | `Django Signal (post_save)` | `core.NotificationTemplate` | Create an initial reversion snapshot when an object is first created. |
| `create_initial_revision` | `Django Signal (post_save)` | `structure.Customer` | Create an initial reversion snapshot when an object is first created. |
| `create_initial_revision` | `Django Signal (post_save)` | `structure.Project` | Create an initial reversion snapshot when an object is first created. |
| `create_initial_revision` | `Django Signal (post_save)` | `invoices.Invoice` | Create an initial reversion snapshot when an object is first created. |
| `create_initial_revision` | `Django Signal (post_save)` | `marketplace.Resource` | Create an initial reversion snapshot when an object is first created. |
| `create_initial_revision` | `Django Signal (post_save)` | `marketplace.Offering` | Create an initial reversion snapshot when an object is first created. |
| `create_initial_revision` | `Django Signal (post_save)` | `marketplace.Plan` | Create an initial reversion snapshot when an object is first created. |
| `create_notification_about_permission_request_has_been_rejected` | `Django Signal (post_save)` | `users.PermissionRequest` | Notify the requester when their permission request has been rejected. |
| `create_notification_about_permission_request_has_been_submitted` | `Django Signal (post_save)` | `users.PermissionRequest` | Send a notification when a permission request has been submitted. |
| `create_project_metadata_completion` | `Django Signal (post_save)` | `structure.Project` | Create ChecklistCompletion for project metadata when a project is created. |
| `create_project_revision_on_update` | `Django Signal (post_save)` | `structure.Project` | Snapshot a project whenever a field other than the ignored ones changes. |
| `create_revision_on_update` | `Django Signal (post_save)` | `core.User` | Snapshot a user whenever an audited field actually changes. See |
| `deactivate_user_if_no_roles` | `Custom Signal (role_revoked)` | `—` | Deactivate a user if they no longer have any active roles. |
| `delete_error_message` | `Custom Signal (post_transition)` | `structure.ServiceSettings` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `structure.SharedServiceSettings` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `structure.PrivateServiceSettings` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `waldur_aws.Instance` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `waldur_aws.Volume` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `waldur_digitalocean.Droplet` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `waldur_openportal.Allocation` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `waldur_openportal.RemoteAllocation` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.Tenant` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.ServerGroup` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.SecurityGroup` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.FloatingIP` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.Router` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.LoadBalancer` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.Pool` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.Listener` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.PoolMember` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.HealthMonitor` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.Network` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.SubNet` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.Port` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.Volume` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.Snapshot` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.Instance` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `openstack.Backup` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `waldur_openstack_replication.Migration` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `waldur_rancher.Cluster` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `waldur_rancher.Node` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `waldur_rancher.HPA` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `waldur_rancher.Application` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `waldur_rancher.Ingress` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `waldur_rancher.Service` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `waldur_vmware.VirtualMachine` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `waldur_vmware.Port` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `waldur_vmware.Disk` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `support.Issue` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `support.Comment` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `support.Attachment` | Delete error message if instance state changed from erred |
| `delete_error_message` | `Custom Signal (post_transition)` | `support.Feedback` | Delete error message if instance state changed from erred |
| `delete_project_metadata_completions` | `Django Signal (post_save)` | `structure.Customer` | Delete ChecklistCompletions when customer's project metadata checklist is removed. |
| `delete_quotas_when_model_is_deleted` | `Django Signal (pre_delete)` | `structure.Customer` | Delete all quotas related to a model when it is deleted. |
| `delete_quotas_when_model_is_deleted` | `Django Signal (pre_delete)` | `structure.Project` | Delete all quotas related to a model when it is deleted. |
| `delete_quotas_when_model_is_deleted` | `Django Signal (pre_delete)` | `structure.ServiceSettings` | Delete all quotas related to a model when it is deleted. |
| `delete_quotas_when_model_is_deleted` | `Django Signal (pre_delete)` | `structure.SharedServiceSettings` | Delete all quotas related to a model when it is deleted. |
| `delete_quotas_when_model_is_deleted` | `Django Signal (pre_delete)` | `structure.PrivateServiceSettings` | Delete all quotas related to a model when it is deleted. |
| `delete_quotas_when_model_is_deleted` | `Django Signal (pre_delete)` | `openstack.Tenant` | Delete all quotas related to a model when it is deleted. |
| `delete_quotas_when_model_is_deleted` | `Django Signal (pre_delete)` | `marketplace.Category` | Delete all quotas related to a model when it is deleted. |
| `delete_quotas_when_model_is_deleted` | `Django Signal (pre_delete)` | `marketplace.Offering` | Delete all quotas related to a model when it is deleted. |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `waldur_aws.Instance` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `waldur_aws.Volume` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `waldur_digitalocean.Droplet` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `waldur_openportal.Allocation` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `waldur_openportal.RemoteAllocation` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.Tenant` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.ServerGroup` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.SecurityGroup` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.FloatingIP` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.Router` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.LoadBalancer` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.Pool` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.Listener` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.PoolMember` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.HealthMonitor` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.Network` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.SubNet` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.Port` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.Volume` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.Snapshot` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.Instance` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `openstack.Backup` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `waldur_rancher.Cluster` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `waldur_rancher.Application` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `waldur_rancher.Ingress` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `waldur_rancher.Service` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `waldur_vmware.VirtualMachine` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `waldur_vmware.Port` | If VM that contains service settings were deleted - all settings |
| `delete_service_settings_on_scope_delete` | `Django Signal (pre_delete)` | `waldur_vmware.Disk` | If VM that contains service settings were deleted - all settings |
| `delete_stale_event_subscriptions` | `Django Signal (post_delete)` | `authtoken.Token` | Delete stale event subscriptions for a user when their token is deleted. |
| `drop_conditions_on_question_delete` | `Django Signal (pre_delete)` | `checklist.Question` | The questions required by the answer to a deleted question become |
| `emit_user_lifecycle` | `Django Signal (post_save)` | `core.User` | No description |
| `emit_user_lifecycle_delete` | `Django Signal (pre_delete)` | `core.User` | No description |
| `emit_user_profile` | `Django Signal (post_save)` | `core.User` | No description |
| `emit_user_ssh_key_delete` | `Django Signal (post_delete)` | `core.SshPublicKey` | No description |
| `emit_user_ssh_key_save` | `Django Signal (post_save)` | `core.SshPublicKey` | No description |
| `end_request` | `Unknown Signal` | `—` | No description |
| `forget_all_matched_reads` | `Custom Signal (setting_updated)` | `—` | Delete every user's read state of matched rows once matching is off. |
| `handle_aggregated_quotas` | `Django Signal (post_save)` | `quotas.QuotaUsage` | Call aggregated quotas fields update methods |
| `handle_aggregated_quotas` | `Django Signal (pre_delete)` | `quotas.QuotaUsage` | Call aggregated quotas fields update methods |
| `invalidate_cache_on_commit` | `Django Signal (post_save)` | `core.Feature` | Signal receiver that defers the drop until the transaction commits. |
| `invalidate_cache_on_commit` | `Django Signal (post_save)` | `marketplace.Offering` | Signal receiver that defers the drop until the transaction commits. |
| `invalidate_cache_on_commit` | `Django Signal (post_delete)` | `core.Feature` | Signal receiver that defers the drop until the transaction commits. |
| `invalidate_cache_on_commit` | `Django Signal (post_delete)` | `marketplace.Offering` | Signal receiver that defers the drop until the transaction commits. |
| `lock_checklist_on_delete` | `Django Signal (pre_delete)` | `checklist.Checklist` | No description |
| `log_access_subnet_deletion_succeeded` | `Django Signal (post_delete)` | `structure.AccessSubnet` | Log successful access subnet deletion. |
| `log_access_subnet_save` | `Django Signal (post_save)` | `structure.AccessSubnet` | Log access subnet creation and updates. |
| `log_admin_action` | `Django Signal (post_save)` | `admin.LogEntry` | No description |
| `log_customer_delete` | `Django Signal (post_delete)` | `structure.Customer` | Log customer deletion. |
| `log_customer_save` | `Django Signal (post_save)` | `structure.Customer` | Log customer creation and updates. |
| `log_project_delete` | `Django Signal (post_delete)` | `structure.Project` | Log project deletion. |
| `log_project_end_date_change_request_events` | `Django Signal (post_save)` | `structure.ProjectEndDateChangeRequest` | Log events when project end date change request is created or reviewed. |
| `log_project_save` | `Django Signal (post_save)` | `structure.Project` | Log project creation and updates. |
| `log_resource_action` | `Custom Signal (post_transition)` | `waldur_aws.Instance` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `waldur_aws.Volume` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `waldur_digitalocean.Droplet` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `waldur_openportal.Allocation` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `waldur_openportal.RemoteAllocation` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.Tenant` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.ServerGroup` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.SecurityGroup` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.FloatingIP` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.Router` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.LoadBalancer` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.Pool` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.Listener` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.PoolMember` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.HealthMonitor` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.Network` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.SubNet` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.Port` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.Volume` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.Snapshot` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.Instance` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `openstack.Backup` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `waldur_rancher.Cluster` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `waldur_rancher.Application` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `waldur_rancher.Ingress` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `waldur_rancher.Service` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `waldur_vmware.VirtualMachine` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `waldur_vmware.Port` | Log resource state transitions. |
| `log_resource_action` | `Custom Signal (post_transition)` | `waldur_vmware.Disk` | Log resource state transitions. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `waldur_aws.Instance` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `waldur_aws.Volume` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `waldur_digitalocean.Droplet` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `waldur_openportal.Allocation` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `waldur_openportal.RemoteAllocation` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.Tenant` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.ServerGroup` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.SecurityGroup` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.FloatingIP` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.Router` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.LoadBalancer` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.Pool` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.Listener` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.PoolMember` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.HealthMonitor` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.Network` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.SubNet` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.Port` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.Volume` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.Snapshot` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.Instance` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `openstack.Backup` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `waldur_rancher.Cluster` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `waldur_rancher.Application` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `waldur_rancher.Ingress` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `waldur_rancher.Service` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `waldur_vmware.VirtualMachine` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `waldur_vmware.Port` | Log scheduled resource creation. |
| `log_resource_creation_scheduled` | `Django Signal (post_save)` | `waldur_vmware.Disk` | Log scheduled resource creation. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `waldur_aws.Instance` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `waldur_aws.Volume` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `waldur_digitalocean.Droplet` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `waldur_openportal.Allocation` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `waldur_openportal.RemoteAllocation` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.Tenant` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.ServerGroup` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.SecurityGroup` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.FloatingIP` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.Router` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.LoadBalancer` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.Pool` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.Listener` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.PoolMember` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.HealthMonitor` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.Network` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.SubNet` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.Port` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.Volume` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.Snapshot` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.Instance` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `openstack.Backup` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `waldur_rancher.Cluster` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `waldur_rancher.Application` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `waldur_rancher.Ingress` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `waldur_rancher.Service` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `waldur_vmware.VirtualMachine` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `waldur_vmware.Port` | Log resource deletion. |
| `log_resource_deleted` | `Django Signal (pre_delete)` | `waldur_vmware.Disk` | Log resource deletion. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `waldur_aws.Instance` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `waldur_aws.Volume` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `waldur_digitalocean.Droplet` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `waldur_openportal.Allocation` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `waldur_openportal.RemoteAllocation` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.Tenant` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.ServerGroup` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.SecurityGroup` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.FloatingIP` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.Router` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.LoadBalancer` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.Pool` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.Listener` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.PoolMember` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.HealthMonitor` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.Network` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.SubNet` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.Port` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.Volume` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.Snapshot` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.Instance` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `openstack.Backup` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `waldur_rancher.Cluster` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `waldur_rancher.Application` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `waldur_rancher.Ingress` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `waldur_rancher.Service` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `waldur_vmware.VirtualMachine` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `waldur_vmware.Port` | Log resource import. |
| `log_resource_imported` | `Custom Signal (resource_imported)` | `waldur_vmware.Disk` | Log resource import. |
| `log_role_concealed` | `Django Signal (post_save)` | `permissions.CustomerRoleConcealment` | Log that a role was hidden for an organization. |
| `log_role_granted` | `Custom Signal (role_granted)` | `—` | Log the event of a user being granted a role. |
| `log_role_revealed` | `Django Signal (post_delete)` | `permissions.CustomerRoleConcealment` | Log that a concealed role was made available to an organization again. |
| `log_role_revoked` | `Custom Signal (role_revoked)` | `—` | Log the event of a user having a role revoked. |
| `log_role_updated` | `Custom Signal (role_updated)` | `—` | Log the event of a user's role being updated. |
| `log_ssh_key_delete` | `Django Signal (post_delete)` | `core.SshPublicKey` | Log SSH key deletion events. |
| `log_ssh_key_save` | `Django Signal (post_save)` | `core.SshPublicKey` | Log SSH key creation events. |
| `log_token_create` | `Django Signal (post_save)` | `authtoken.Token` | Log token creation events. |
| `log_user_delete` | `Django Signal (post_delete)` | `core.User` | Log user deletion events. |
| `log_user_locked_out` | `Custom Signal (user_locked_out)` | `—` | Emit a user_blocked event when django-axes locks out a username/IP. |
| `log_user_save` | `Django Signal (post_save)` | `core.User` | Log user creation, update, and activation/deactivation events. |
| `log_verification_deleted` | `Django Signal (pre_delete)` | `onboarding.OnboardingVerification` | Log when an onboarding verification is deleted. |
| `mark_table_exists` | `Unknown Signal` | `—` | No description |
| `on_role_granted` | `Custom Signal (role_granted)` | `—` | No description |
| `on_role_revoked` | `Custom Signal (role_revoked)` | `—` | No description |
| `on_scope_saved` | `Django Signal (post_save)` | `permissions.GlobalRoleScope` | No description |
| `on_user_role_changed` | `Django Signal (post_save)` | `permissions.UserRole` | No description |
| `on_user_role_changed` | `Django Signal (post_delete)` | `permissions.UserRole` | No description |
| `permissions_request_approved` | `Custom Signal (permissions_request_approved)` | `users.PermissionRequest` | Send a notification when a permission request has been approved. |
| `preserve_fields_before_update` | `Django Signal (pre_save)` | `core.User` | Preserve fields of a user instance before it is updated. |
| `process_hook` | `Unknown Signal` | `—` | Process a hook for a given event. |
| `projects_customer_has_been_changed` | `Custom Signal (project_moved)` | `structure.Project` | Recalculate quotas when a project's customer has been changed. |
| `reactivate_user_if_gaining_roles` | `Custom Signal (role_granted)` | `—` | Reactivate a user if they were previously deactivated and are now gaining roles. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `structure.Project` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `waldur_aws.Instance` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `waldur_aws.Volume` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `waldur_digitalocean.Droplet` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `waldur_openportal.Allocation` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `waldur_openportal.RemoteAllocation` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.Tenant` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.ServerGroup` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.SecurityGroup` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.FloatingIP` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.Router` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.LoadBalancer` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.Pool` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.Listener` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.PoolMember` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.HealthMonitor` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.Network` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.SubNet` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.Port` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.Volume` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.Snapshot` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.Instance` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `openstack.Backup` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `waldur_rancher.Cluster` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `waldur_rancher.Application` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `waldur_rancher.Ingress` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `waldur_rancher.Service` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `waldur_vmware.VirtualMachine` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `waldur_vmware.Port` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `waldur_vmware.Disk` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_save)` | `marketplace.Order` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `structure.Project` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `waldur_aws.Instance` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `waldur_aws.Volume` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `waldur_digitalocean.Droplet` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `waldur_openportal.Allocation` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `waldur_openportal.RemoteAllocation` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.Tenant` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.ServerGroup` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.SecurityGroup` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.FloatingIP` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.Router` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.LoadBalancer` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.Pool` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.Listener` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.PoolMember` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.HealthMonitor` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.Network` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.SubNet` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.Port` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.Volume` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.Snapshot` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.Instance` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `openstack.Backup` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `waldur_rancher.Cluster` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `waldur_rancher.Application` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `waldur_rancher.Ingress` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `waldur_rancher.Service` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `waldur_vmware.VirtualMachine` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `waldur_vmware.Port` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `waldur_vmware.Disk` | Recalculate count quota when an instance is created or deleted. |
| `recalculate_count_quota` | `Django Signal (post_delete)` | `marketplace.Order` | Recalculate count quota when an instance is created or deleted. |
| `recompute_completions_on_dependency_change` | `Django Signal (post_save)` | `checklist.QuestionDependency` | Adding, changing or removing a dependency changes which questions are shown. |
| `recompute_completions_on_dependency_change` | `Django Signal (post_delete)` | `checklist.QuestionDependency` | Adding, changing or removing a dependency changes which questions are shown. |
| `recompute_completions_on_question_change` | `Django Signal (post_save)` | `checklist.Question` | A question that becomes required, whose dependencies combine |
| `recompute_completions_on_question_delete` | `Django Signal (post_delete)` | `checklist.Question` | No description |
| `release_address_of_deleted_user` | `Django Signal (post_delete)` | `core.User` | A deleted account's notification records go with it, so the mail it |
| `release_held_invitations_when_early_acceptance_is_enabled` | `Django Signal (post_save)` | `structure.Customer` | Send invitations a future start date was holding, once the organisation allows it. |
| `remember_question_visibility_fields` | `Django Signal (pre_save)` | `checklist.Question` | Keep the fields completion depends on, to tell on save whether they changed. |
| `remove_cached_template` | `Django Signal (pre_delete)` | `core.NotificationTemplate` | Also wired as a pre_delete receiver on NotificationTemplate (see core/apps.py). |
| `rename_clones_on_customer_slug_change` | `Django Signal (post_save)` | `structure.Customer` | Keep an organization's cloned role names in sync with its slug. |
| `reset_secret_values` | `Unknown Signal` | `—` | No description |
| `revoke_roles_on_project_deletion` | `Django Signal (pre_delete)` | `structure.Project` | When project is deleted, capture user role snapshots before revoking them. |
| `revoke_user_pats_on_deactivation` | `Django Signal (pre_save)` | `core.User` | Revoke all active PATs when a user is deactivated. |
| `revoke_user_roles_on_availability_removal` | `Django Signal (post_delete)` | `permissions.RoleAvailability` | Schedule async revocation when a RoleAvailability row is removed. |
| `schedule_cleanup_for_deleted_object` | `Django Signal (post_delete)` | `marketplace.Order` | Signal handler to schedule cleanup of user actions for a deleted object. |
| `schedule_cleanup_for_deleted_object` | `Django Signal (post_delete)` | `marketplace.Offering` | Signal handler to schedule cleanup of user actions for a deleted object. |
| `schedule_cleanup_for_deleted_object` | `Django Signal (post_delete)` | `marketplace.Resource` | Signal handler to schedule cleanup of user actions for a deleted object. |
| `schedule_cleanup_for_deleted_object` | `Django Signal (post_delete)` | `marketplace.OfferingUser` | Signal handler to schedule cleanup of user actions for a deleted object. |
| `schedule_user_sync` | `Custom Signal (role_granted)` | `—` | No description |
| `schedule_user_sync` | `Custom Signal (role_revoked)` | `—` | No description |
| `scrub_logged_request` | `Custom Signal (bind_extra_request_metadata)` | `—` | Mask credentials in the query of the request django-structlog logs. |
| `scrub_logged_request` | `Custom Signal (bind_extra_request_finished_metadata)` | `—` | Mask credentials in the query of the request django-structlog logs. |
| `scrub_logged_request` | `Custom Signal (bind_extra_request_failed_metadata)` | `—` | Mask credentials in the query of the request django-structlog logs. |
| `set_default_token_lifetime` | `Django Signal (post_save)` | `core.User` | Set the default token lifetime for a new user. |
| `setting_updated` | `Custom Signal (setting_updated)` | `—` | Clear the API configuration cache and log the change of a setting. |
| `start_request` | `Unknown Signal` | `—` | No description |
| `stash_customer_slug` | `Django Signal (pre_save)` | `structure.Customer` | Remember the persisted slug before save so the change can be detected. |
| `track_email_change` | `Django Signal (pre_save)` | `core.User` | Date the user's taking of their email, whenever it differs from the |
| `update_customer_users_count` | `Custom Signal (recalculate_quotas)` | `—` | Update the user count for all customers. |
| `update_resource_start_time` | `Django Signal (post_save)` | `waldur_aws.Instance` | Update the start time of a resource when its runtime state changes. |
| `update_resource_start_time` | `Django Signal (post_save)` | `waldur_digitalocean.Droplet` | Update the start time of a resource when its runtime state changes. |
| `update_resource_start_time` | `Django Signal (post_save)` | `openstack.Instance` | Update the start time of a resource when its runtime state changes. |

## Application: `waldur_freeipa`

| Handler Name | Signal Type | Sender | Description |
|--------------|-------------|--------|-------------|
| `log_profile_deleted` | `Django Signal (pre_delete)` | `waldur_freeipa.Profile` | Log FreeIPA profile deletion events. |
| `log_profile_event` | `Django Signal (pre_save)` | `waldur_freeipa.Profile` | Log FreeIPA profile creation, enable, and disable events. |
| `schedule_ssh_key_sync_when_key_is_created` | `Django Signal (post_save)` | `core.SshPublicKey` | Schedule an SSH key synchronization task when a key is created. |
| `schedule_ssh_key_sync_when_key_is_deleted` | `Django Signal (pre_delete)` | `core.SshPublicKey` | Schedule an SSH key synchronization task when a key is deleted. |
| `schedule_sync` | `Django Signal (post_save)` | `structure.Customer` | Schedule a synchronization task, unless side effects are switched |
| `schedule_sync` | `Django Signal (post_save)` | `structure.Project` | Schedule a synchronization task, unless side effects are switched |
| `schedule_sync` | `Django Signal (pre_delete)` | `structure.Customer` | Schedule a synchronization task, unless side effects are switched |
| `schedule_sync` | `Django Signal (pre_delete)` | `structure.Project` | Schedule a synchronization task, unless side effects are switched |
| `schedule_sync` | `Custom Signal (role_granted)` | `—` | Schedule a synchronization task, unless side effects are switched |
| `schedule_sync` | `Custom Signal (role_revoked)` | `—` | Schedule a synchronization task, unless side effects are switched |
| `schedule_sync_on_quota_change` | `Django Signal (post_save)` | `quotas.QuotaLimit` | Schedule a synchronization task when a quota is changed. |
| `update_offering_user_username_after_freeipa_profile_update` | `Django Signal (post_save)` | `waldur_freeipa.Profile` | Update offering user usernames after FreeIPA profile creation/update. |
| `update_user` | `Django Signal (post_save)` | `core.User` | Update a user's FreeIPA profile when their user account is updated. |

## Application: `waldur_lexis`

| Handler Name | Signal Type | Sender | Description |
|--------------|-------------|--------|-------------|
| `request_ssh_key_for_heappe_robot_account` | `Django Signal (post_save)` | `marketplace.RobotAccount` | Request an SSH key for a HEAppE robot account. |

## Application: `waldur_mastermind`

| Handler Name | Signal Type | Sender | Description |
|--------------|-------------|--------|-------------|
| `_record` | `Django Signal (post_save)` | `logging.EmailLog` | No description |
| `add_award` | `Custom Signal (pre_serializer_fields)` | `OrderDetailsSerializer` | No description |
| `add_awarded_proposal` | `Custom Signal (pre_serializer_fields)` | `ProjectSerializer` | No description |
| `add_call_managing_organization_uuid` | `Custom Signal (pre_serializer_fields)` | `CustomerSerializer` | Add a call managing organization UUID field to the serializer. |
| `add_call_positions` | `Custom Signal (pre_serializer_fields)` | `UserMeSerializer` | No description |
| `add_customer_credit` | `Custom Signal (pre_serializer_fields)` | `CustomerSerializer` | Add a customer credit field to the serializer. |
| `add_customer_unallocated_credit` | `Custom Signal (pre_serializer_fields)` | `CustomerSerializer` | Add a customer unallocated credit field to the serializer. |
| `add_has_active_helpdesk` | `Custom Signal (pre_serializer_fields)` | `CustomerSerializer` | Add a flag telling whether the customer's provider has an active helpdesk. |
| `add_has_affiliate_links` | `Custom Signal (pre_serializer_fields)` | `CustomerSerializer` | Add a flag telling whether the organization is an affiliate on any link. |
| `add_has_metrics` | `Custom Signal (pre_serializer_fields)` | `ProjectSerializer` | The project Metrics tab is shown only where this is true. |
| `add_integration_status` | `Custom Signal (pre_serializer_fields)` | `ProviderOfferingDetailsSerializer` | Add an integration status field to the serializer. |
| `add_issue` | `Custom Signal (pre_serializer_fields)` | `OrderDetailsSerializer` | Add an issue field to the serializer. |
| `add_maintenance_fields_to_admin_announcement_serializer` | `Custom Signal (pre_serializer_fields)` | `AdminAnnouncementSerializer` | Add maintenance-related fields to AdminAnnouncementSerializer when maintenance is scheduled. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackFloatingIPSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackSecurityGroupSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackServerGroupSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackPortSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackNetworkSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackSubNetSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackSnapshotSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackBackupSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `AwsInstanceSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `DigitalOceanDropletSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackInstanceCreateSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackInstanceSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `AwsVolumeSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `AllocationSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `RemoteAllocationSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackTenantSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackRouterSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackLoadBalancerSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackPoolSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackListenerSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackPoolMemberSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackHealthMonitorSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `OpenStackVolumeSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `RancherClusterCreateSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `RancherClusterSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `RancherApplicationSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `RancherIngressSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `RancherServiceCreateSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `RancherServiceSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `VmwareVirtualMachineSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `VmwarePortSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_offering` | `Custom Signal (pre_serializer_fields)` | `VmwareDiskSerializer` | Add marketplace offering related fields to the serializer. |
| `add_marketplace_resource_count` | `Custom Signal (pre_serializer_fields)` | `ProjectSerializer` | Add a marketplace resource count field to the serializer. |
| `add_marketplace_resource_uuid` | `Custom Signal (pre_serializer_fields)` | `OpenStackNestedVolumeSerializer` | Add a marketplace resource UUID field to the serializer. |
| `add_offering_domain_fields` | `Custom Signal (pre_serializer_fields)` | `—` | No description |
| `add_offering_price_estimate` | `Custom Signal (pre_serializer_fields)` | `ProviderOfferingSerializer` | Add the billing price estimate of an offering's live resources. |
| `add_openstack_config_drive_default` | `Custom Signal (pre_serializer_fields)` | `PublicOfferingDetailsSerializer` | Expose the OpenStack-wide config_drive default on public offering details. |
| `add_payment_profile` | `Custom Signal (pre_serializer_fields)` | `CustomerSerializer` | Add a payment profile field to the serializer. |
| `add_payment_profile` | `Custom Signal (pre_serializer_fields)` | `MarketplaceProviderCustomerSerializer` | Add a payment profile field to the serializer. |
| `add_price_estimate` | `Custom Signal (pre_serializer_fields)` | `ProjectSerializer` | Add a billing price estimate field to the serializer. |
| `add_price_estimate` | `Custom Signal (pre_serializer_fields)` | `ProjectEstimatedCostPolicySerializer` | Add a billing price estimate field to the serializer. |
| `add_price_estimate` | `Custom Signal (pre_serializer_fields)` | `CustomerSerializer` | Add a billing price estimate field to the serializer. |
| `add_price_estimate` | `Custom Signal (pre_serializer_fields)` | `CustomerEstimatedCostPolicySerializer` | Add a billing price estimate field to the serializer. |
| `add_project_credit` | `Custom Signal (pre_serializer_fields)` | `ProjectSerializer` | Add a project credit field to the serializer. |
| `add_promotion_campaigns` | `Custom Signal (pre_serializer_fields)` | `PublicOfferingDetailsSerializer` | Add promotion campaigns to the serializer. |
| `add_resources_price_estimate` | `Custom Signal (pre_serializer_fields)` | `MarketplaceProviderCustomerProjectSerializer` | Add a resource-scoped billing price estimate field to provider serializers. |
| `add_resources_price_estimate` | `Custom Signal (pre_serializer_fields)` | `MarketplaceProviderCustomerSerializer` | Add a resource-scoped billing price estimate field to provider serializers. |
| `add_router_external_ips` | `Custom Signal (pre_serializer_fields)` | `OpenStackRouterSerializer` | Add router external IPs to the serializer. |
| `add_service_provider` | `Custom Signal (pre_serializer_fields)` | `CustomerSerializer` | Add a service provider field to the serializer. |
| `add_service_provider_url` | `Custom Signal (pre_serializer_fields)` | `CustomerSerializer` | Add a service provider URL field to the serializer. |
| `add_service_provider_uuid` | `Custom Signal (pre_serializer_fields)` | `CustomerSerializer` | Add a service provider UUID field to the serializer. |
| `apply_campaign_to_pending_invoices` | `Django Signal (post_save)` | `promotions.Campaign` | Apply campaign discounts to pending invoices and create discounted resources. |
| `archive_offering` | `Django Signal (pre_delete)` | `openstack.Tenant` | Archive marketplace offerings when OpenStack tenant is deleted. |
| `attach_assignment_contribution` | `Django Signal (post_save)` | `proposal.AssignmentItem` | Link an accepted assignment to its review's contribution. |
| `attach_review_contribution` | `Django Signal (post_save)` | `proposal.Review` | Give every review a contribution on the step that collects reviews. |
| `backfill_project_groups_when_enabled` | `Django Signal (post_save)` | `marketplace.ServiceProvider` | Create the groups of projects already using the provider when switched on. |
| `backfill_project_groups_when_pool_saved` | `Django Signal (post_save)` | `marketplace.PosixIdPool` | Number the provider's groups whenever the pool may be able to. |
| `change_order_state` | `Django Signal (post_save)` | `waldur_openportal.Allocation` | Change the state of an order based on resource state changes. |
| `change_order_state` | `Django Signal (post_save)` | `waldur_openportal.RemoteAllocation` | Change the state of an order based on resource state changes. |
| `change_order_state` | `Django Signal (post_save)` | `openstack.Instance` | Change the state of an order based on resource state changes. |
| `change_order_state` | `Django Signal (post_save)` | `openstack.Volume` | Change the state of an order based on resource state changes. |
| `change_order_state` | `Django Signal (post_save)` | `openstack.Tenant` | Change the state of an order based on resource state changes. |
| `change_order_state` | `Django Signal (post_save)` | `waldur_rancher.Cluster` | Change the state of an order based on resource state changes. |
| `change_order_state` | `Django Signal (post_save)` | `waldur_vmware.VirtualMachine` | Change the state of an order based on resource state changes. |
| `cleanup_admin_announcement_on_maintenance_deletion` | `Django Signal (pre_delete)` | `marketplace.MaintenanceAnnouncement` | Ensure AdminAnnouncement is cleaned up when MaintenanceAnnouncement is deleted. |
| `cleanup_agent_identity_queue` | `Django Signal (pre_delete)` | `marketplace_site_agent.AgentIdentity` | Delete the linked EventConsumer when an AgentIdentity is deleted. |
| `clear_account_creation_failure` | `Django Signal (post_save)` | `marketplace.OfferingUser` | An account that exists is no longer missing: drop why it was. |
| `clear_panel_chair_on_role_revoked` | `Custom Signal (role_revoked)` | `—` | Drop the panel chair or vice-chair seat of the call, or of the round, |
| `close_assignments_on_leaving_pool` | `Django Signal (post_save)` | `proposal.CallReviewerPool` | A pool entry that stops being accepted, by whatever path, ends the |
| `close_course_accounts_after_project_removal` | `Django Signal (pre_delete)` | `structure.Project` | No description |
| `close_customer_service_accounts_on_customer_deletion` | `Django Signal (pre_delete)` | `structure.Customer` | Close service accounts associated with a customer when the customer is deleted. |
| `close_deleted_scope_room` | `Django Signal (pre_delete)` | `proposal.StepDiscussion` | Close the room of a registered scope that is being deleted: kick its |
| `close_open_reviews_on_decision` | `Django Signal (post_save)` | `proposal.Proposal` | A proposal accepted, rejected or canceled, by whichever path, needs |
| `close_service_accounts_on_project_deletion` | `Django Signal (pre_delete)` | `structure.Project` | Close service accounts associated with a project when the project is deleted. |
| `create_carried_over_usage_if_invoice_has_been_created` | `Django Signal (post_save)` | `invoices.Invoice` | Materialize usage for the new billing period from the previous one. |
| `create_checklist_completion` | `Django Signal (post_save)` | `proposal.Proposal` | Create checklist completion tracking when proposal is created. |
| `create_checklist_completions_for_existing_users` | `Django Signal (post_save)` | `marketplace.Offering` | Manage checklist completions for existing OfferingUsers when compliance changes. |
| `create_default_retention_policy` | `Unknown Signal` | `—` | The policy definitions without one fall back to. |
| `create_feedback_if_issue_has_been_resolved` | `Django Signal (post_save)` | `support.Issue` | Create feedback request when support issue transitions to resolved state. |
| `create_issue_for_pending_support_order` | `Django Signal (post_save)` | `marketplace.Order` | Create a support ticket in the background when a support offering order |
| `create_issue_if_membership_changed` | `Django Signal (post_save)` | `permissions.UserRole` | Create support issue when user role membership changes in organization. |
| `create_issue_if_ssh_key_added` | `Django Signal (post_save)` | `core.SshPublicKey` | No description |
| `create_issue_if_ssh_key_removed` | `Django Signal (post_delete)` | `core.SshPublicKey` | No description |
| `create_marketplace_resource_for_imported_cluster` | `Custom Signal (resource_imported)` | `waldur_rancher.Cluster` | Create marketplace resource when Rancher cluster is imported from external system. |
| `create_marketplace_resource_for_imported_resources` | `Custom Signal (resource_imported)` | `openstack.Instance` | No description |
| `create_marketplace_resource_for_imported_resources` | `Custom Signal (resource_imported)` | `openstack.Volume` | No description |
| `create_marketplace_resource_for_imported_resources` | `Custom Signal (resource_imported)` | `openstack.Tenant` | No description |
| `create_offering_component_for_volume_type` | `Django Signal (post_save)` | `openstack.VolumeType` | Create marketplace offering component when OpenStack volume type is created. |
| `create_offering_from_tenant` | `Django Signal (post_save)` | `openstack.Tenant` | No description |
| `create_offering_user_checklist_completions` | `Django Signal (post_save)` | `marketplace.OfferingUser` | Create checklist completions for OfferingUser when created. |
| `create_offering_user_for_openportal_remote_user` | `Custom Signal (openportal_remote_association_created)` | `waldur_openportal.RemoteAllocation` | No description |
| `create_offering_user_for_openportal_user` | `Custom Signal (openportal_association_created)` | `waldur_openportal.Allocation` | No description |
| `create_offering_user_for_rancher_user` | `Django Signal (post_save)` | `waldur_rancher.RancherUser` | No description |
| `create_offering_users_if_order_is_valid` | `Django Signal (post_save)` | `marketplace.Order` | Create offering users for all project members when order reaches PENDING_PROVIDER or EXECUTING. |
| `create_offering_users_when_allowed` | `Django Signal (post_save)` | `marketplace.Offering` | Create the accounts an offering could not create until now. |
| `create_offering_users_when_project_role_granted` | `Custom Signal (role_granted)` | `—` | Schedule task to create or restore offering users when project role is granted. |
| `create_offering_users_when_resource_recovers` | `Django Signal (post_save)` | `marketplace.Resource` | Create the accounts of members added while the resource was not OK. |
| `create_price_estimate` | `Django Signal (post_save)` | `structure.Project` | Create price estimate when customer or project is created. |
| `create_price_estimate` | `Django Signal (post_save)` | `structure.Customer` | Create price estimate when customer or project is created. |
| `create_provider_project_group_for_resource` | `Django Signal (post_save)` | `marketplace.Resource` | Give the resource's project its POSIX group at the provider on first use. |
| `create_provider_project_group_on_order_approval` | `Django Signal (post_save)` | `marketplace.Order` | A resource starts to count once its create order has been approved. |
| `create_public_cluster_ip_for_floating_ip` | `Django Signal (post_save)` | `openstack.FloatingIP` | No description |
| `create_request_checklist_completion` | `Django Signal (post_save)` | `proposal.RequestedResource` | Give a new resource request its own completion of the call offering's |
| `create_request_when_project_is_updated` | `Django Signal (post_save)` | `structure.Project` | No description |
| `create_resource_of_volume_if_instance_created` | `Django Signal (post_save)` | `marketplace.Resource` | No description |
| `create_screenshot_thumbnail` | `Django Signal (post_save)` | `marketplace.Screenshot` | Create a thumbnail for a screenshot. |
| `customer_credit_changed_handler` | `Django Signal (post_save)` | `invoices.CustomerCredit` | Handle customer credit value changes and evaluate related policies. |
| `customer_credit_offerings_list_changed_handler` | `Django Signal (m2m_changed)` | `CustomerCredit_offerings` | Re-evaluate the cost policies of the organizations owning the credits |
| `customer_estimated_cost_policy_trigger_handler` | `Django Signal (post_save)` | `invoices.InvoiceItem` | Evaluate customer cost policies when invoice items are updated. |
| `delete_checklist_completion` | `Django Signal (pre_delete)` | `proposal.Proposal` | Remove checklist completion tracking when proposal is deleted. |
| `delete_contribution_completions` | `Django Signal (pre_delete)` | `proposal.StepContribution` | Remove the answers kept for a contribution along with it. |
| `delete_expired_project_if_every_resource_has_been_terminated` | `Django Signal (post_save)` | `marketplace.Resource` | Schedule deletion of an expired project once its last resource is terminated. |
| `delete_offering_component_for_volume_type` | `Django Signal (post_delete)` | `openstack.VolumeType` | No description |
| `delete_offering_user_checklist_completions` | `Django Signal (pre_delete)` | `marketplace.OfferingUser` | Delete related checklist completions when OfferingUser is deleted. |
| `delete_project_credits_with_customer_credit` | `Django Signal (pre_delete)` | `invoices.CustomerCredit` | Remove the project credits funded by an organization credit with it. |
| `delete_remote_project` | `Django Signal (post_delete)` | `structure.Project` | No description |
| `delete_report_screenshot` | `Django Signal (post_delete)` | `feedback.FeedbackReport` | No description |
| `delete_service_setting_when_offering_is_deleted` | `Django Signal (post_delete)` | `marketplace.Offering` | Delete service settings when an offering is deleted. |
| `delete_stale_price_estimate` | `Django Signal (pre_delete)` | `structure.Project` | Delete price estimates when customer or project is deleted. |
| `delete_stale_price_estimate` | `Django Signal (pre_delete)` | `structure.Customer` | Delete price estimates when customer or project is deleted. |
| `disable_archived_service_settings_without_existing_resource` | `Django Signal (post_save)` | `marketplace.Resource` | Disable archived service settings if there are no existing resources. |
| `disable_service_settings_without_existing_resource_when_archived` | `Django Signal (post_save)` | `marketplace.Offering` | Disable service settings without existing resources when an offering is archived. |
| `dispatch_routing_on_issue_create` | `Django Signal (post_save)` | `support.Issue` | Dispatch routing task when an issue is created or a resource is attached. |
| `drop_offering_user_for_openportal_remote_user` | `Custom Signal (openportal_remote_association_deleted)` | `waldur_openportal.RemoteAllocation` | No description |
| `drop_offering_user_for_openportal_user` | `Custom Signal (openportal_association_deleted)` | `waldur_openportal.Allocation` | No description |
| `drop_offering_user_for_rancher_user` | `Django Signal (pre_delete)` | `waldur_rancher.RancherUser` | No description |
| `emit_call_state_changed` | `Django Signal (post_save)` | `proposal.Call` | No description |
| `emit_invoice_created_event` | `Django Signal (post_save)` | `invoices.Invoice` | Emit invoice created signal when invoice state changes to CREATED. |
| `emit_proposal_state_changed` | `Django Signal (post_save)` | `proposal.Proposal` | No description |
| `enable_service_settings_when_not_archived` | `Django Signal (post_save)` | `marketplace.Offering` | Enable service settings when an offering is not archived. |
| `enable_service_settings_with_existing_resource` | `Django Signal (post_save)` | `marketplace.Resource` | Enable service settings if there are existing resources. |
| `encrypt_secret_options_on_raw_save` | `Django Signal (pre_save)` | `marketplace.Offering` | Encrypt secret_options on a raw save (django-reversion revert, loaddata). |
| `end_evaluation_on_joining_team` | `Custom Signal (role_granted)` | `—` | Whoever joins a proposal's applicant team stops evaluating it. |
| `end_evaluator_roles_on_call_role_revoked` | `Custom Signal (role_revoked)` | `—` | Whoever loses a role on a call -- taken away, or lapsed and swept by |
| `end_evaluator_roles_on_chair_change` | `Django Signal (post_save)` | `proposal.CallPanel` | A panel's chair replaced, or cleared, loses the roles held as its |
| `end_evaluator_roles_on_leaving_panel` | `Django Signal (m2m_changed)` | `CallPanel_members` | Whoever is taken off a call's panel loses the evaluator roles they |
| `evaluate_usage_limit_on_action_change` | `Django Signal (post_save)` | `marketplace.Offering` | Re-evaluate an offering's resources when its action on usage limit changes. |
| `evaluate_usage_limit_on_component_change` | `Django Signal (post_save)` | `marketplace.OfferingComponent` | Re-evaluate an offering's resources when a component's limit_amount changes. |
| `evaluate_usage_limit_on_daily_usage_report` | `Django Signal (post_save)` | `marketplace.ComponentDailyUsage` | Re-evaluate a resource with spending limits when a day's usage changes. |
| `evaluate_usage_limit_on_resource_limit_change` | `Django Signal (post_save)` | `marketplace.Resource` | Re-evaluate a resource's usage-limit restriction when its limits change. |
| `evaluate_usage_limit_on_usage_report` | `Django Signal (post_save)` | `marketplace.ComponentUsage` | Pause or downscale a resource when reported usage reaches a component limit. |
| `evaluate_usage_policies_when_usage_billed` | `Custom Signal (component_usage_billed)` | `marketplace.ComponentUsage` | Listens to ``invoices.signals.component_usage_billed``: the handlers |
| `follow_call_chairs_for_discussions` | `Django Signal (post_save)` | `proposal.Call` | The call's panel chair or vice-chair changed. |
| `follow_discussion_settings` | `Django Signal (post_save)` | `proposal.CallWorkflowStep` | A step whose discussion is switched off closes its open discussions, |
| `follow_grace_windows_when_offering_grace_changes` | `Django Signal (post_save)` | `marketplace.Offering` | Apply a changed offering grace length now, not on the next daily run. |
| `follow_panel_for_discussions` | `Django Signal (post_save)` | `proposal.CallPanel` | A panel added to the call, or its chair changed (as |
| `follow_proposal_for_discussions` | `Django Signal (post_save)` | `proposal.Proposal` | A proposal rejected or withdrawn closes its discussions; one moved to |
| `follow_step_for_discussions` | `Django Signal (post_save)` | `proposal.ProposalWorkflowStepInstance` | A proposal's step that is no longer active closes its discussion, and |
| `forget_ended_connection` | `Django Signal (pre_save)` | `oauth2_provider.Grant` | Before a new code, drop the record of the client's connection if it has |
| `forward_attachment_to_children` | `Django Signal (post_save)` | `support.Attachment` | Forward new attachments from parent issues to child issues. |
| `forward_comment_to_children` | `Django Signal (post_save)` | `support.Comment` | Forward new public comments from parent issues to child issues. |
| `grant_role_on_acceptance` | `Django Signal (post_save)` | `proposal.CallReviewerPool` | An accepted pool entry gives its reviewer the reviewer role on the call, |
| `handle_openstack_tenant_order_creation` | `Django Signal (post_save)` | `marketplace.Order` | No description |
| `handle_openstack_tenant_order_termination` | `Django Signal (post_save)` | `marketplace.Order` | No description |
| `handle_user_role_revoked` | `Custom Signal (role_revoked)` | `—` | Handle user role revocation by removing users from robot accounts |
| `handler` | `Django Signal (post_save)` | `marketplace.Resource` | No description |
| `handler` | `Django Signal (post_save)` | `invoices.InvoiceItem` | No description |
| `import_instances_and_volumes_if_tenant_has_been_imported` | `Custom Signal (resource_imported)` | `openstack.Tenant` | No description |
| `import_instances_and_volumes_if_tenant_has_been_imported` | `Custom Signal (tenant_pull_succeeded)` | `openstack.Tenant` | No description |
| `import_new_instances_and_volumes_on_tenant_resources_pulled` | `Custom Signal (tenant_resources_pulled)` | `openstack.Tenant` | No description |
| `import_resource_metadata_when_resource_is_created` | `Django Signal (post_save)` | `marketplace.Resource` | Import OpenStack resource metadata when marketplace resource is created |
| `import_usage_on_tenant_quotas_pulled` | `Custom Signal (tenant_quotas_pulled)` | `openstack.Tenant` | No description |
| `init_resource_parent` | `Django Signal (post_save)` | `marketplace.Resource` | Initialize the parent resource for a newly created resource. |
| `join_pool_on_role_grant` | `Custom Signal (role_granted)` | `—` | Whoever is given the reviewer role on the call, or on a round of it, |
| `leave_pool_on_role_revoke` | `Custom Signal (role_revoked)` | `—` | Whoever loses the reviewer role on the call, or on a round of it, is |
| `lift_slurm_actions_upon_policy_deletion` | `Django Signal (post_delete)` | `policy.SlurmPeriodicUsagePolicy` | Lift the pause and downscale a deleted SLURM policy held. |
| `log_access_subnet_offering_scope_deletion` | `Django Signal (post_delete)` | `marketplace.AccessSubnetOfferingScope` | Log an access subnet losing an offering scope. |
| `log_access_subnet_offering_scope_save` | `Django Signal (post_save)` | `marketplace.AccessSubnetOfferingScope` | Log an access subnet gaining an offering scope. |
| `log_affiliate` | `Django Signal (post_save)` | `invoices.CustomerAffiliate` | Audit staff changes of affiliate terms. Scoped to the affiliate |
| `log_attachment_delete` | `Django Signal (post_delete)` | `support.Attachment` | No description |
| `log_attachment_save` | `Django Signal (post_save)` | `support.Attachment` | No description |
| `log_credit` | `Django Signal (post_save)` | `invoices.CustomerCredit` | No description |
| `log_invoice_item_delete` | `Django Signal (post_delete)` | `invoices.InvoiceItem` | No description |
| `log_invoice_item_save` | `Django Signal (post_save)` | `invoices.InvoiceItem` | No description |
| `log_invoice_state_transition` | `Django Signal (post_save)` | `invoices.Invoice` | No description |
| `log_issue_delete` | `Django Signal (post_delete)` | `support.Issue` | No description |
| `log_issue_save` | `Django Signal (post_save)` | `support.Issue` | No description |
| `log_maintenance_announcement_deleted` | `Django Signal (pre_delete)` | `marketplace.MaintenanceAnnouncement` | Log audit event when a MaintenanceAnnouncement is deleted. |
| `log_maintenance_announcement_events` | `Django Signal (post_save)` | `marketplace.MaintenanceAnnouncement` | Log audit events for MaintenanceAnnouncement CRUD and state transitions. |
| `log_offering_access_subnet_deletion` | `Django Signal (post_delete)` | `marketplace.OfferingAccessSubnet` | Log successful offering default access subnet deletion. |
| `log_offering_access_subnet_save` | `Django Signal (post_save)` | `marketplace.OfferingAccessSubnet` | Log offering default access subnet creation and updates. |
| `log_offering_user_created` | `Django Signal (post_save)` | `marketplace.OfferingUser` | Log offering user creation. |
| `log_offering_user_deleted` | `Django Signal (post_delete)` | `marketplace.OfferingUser` | Log offering user deletion. |
| `log_offering_user_fields_updated` | `Django Signal (post_save)` | `marketplace.OfferingUser` | No description |
| `log_order_events` | `Django Signal (post_save)` | `marketplace.Order` | Log order creation and state transition events. |
| `log_project_credit` | `Django Signal (post_save)` | `invoices.ProjectCredit` | No description |
| `log_request_events` | `Django Signal (post_save)` | `marketplace_remote.ProjectUpdateRequest` | No description |
| `log_resource_end_date_change_request_events` | `Django Signal (post_save)` | `marketplace.ResourceEndDateChangeRequest` | Record who asked for an end date and what was decided. |
| `log_resource_events` | `Django Signal (post_save)` | `marketplace.Resource` | Log resource creation request events. |
| `log_resource_limit_change_request_events` | `Django Signal (post_save)` | `marketplace.ResourceLimitChangeRequest` | Log events when resource limit change request is created or reviewed. |
| `log_resource_robot_account_created_or_updated` | `Django Signal (post_save)` | `marketplace.RobotAccount` | Log resource robot account creation and updates. |
| `log_resource_robot_account_deleted` | `Django Signal (post_delete)` | `marketplace.RobotAccount` | Log resource robot account deletion. |
| `log_service_account_created_or_updated` | `Django Signal (post_save)` | `ScopedServiceAccount` | Log service account creation and updates. |
| `log_service_account_deleted` | `Django Signal (post_delete)` | `ScopedServiceAccount` | Log service account deletion. |
| `log_terms_of_service_consent_granted` | `Django Signal (post_save)` | `marketplace.UserOfferingConsent` | Log when a user grants consent to Terms of Service. |
| `log_terms_of_service_consent_revoked` | `Django Signal (post_save)` | `marketplace.UserOfferingConsent` | Log when a user revokes consent to Terms of Service. |
| `manage_maintenance_admin_announcements` | `Django Signal (post_save)` | `marketplace.MaintenanceAnnouncement` | Manage AdminAnnouncement lifecycle based on MaintenanceAnnouncement state changes. |
| `mark_synced_fields_as_read_only` | `Custom Signal (pre_serializer_fields)` | `OfferingOptionsUpdateSerializer` | No description |
| `mark_synced_fields_as_read_only` | `Custom Signal (pre_serializer_fields)` | `OfferingOverviewUpdateSerializer` | No description |
| `maybe_auto_approve_order_for_project` | `Django Signal (post_save)` | `marketplace.Order` | Auto-approve a newly created PENDING_CONSUMER order if the project has |
| `move_tenant_offerings_with_it` | `Django Signal (post_save)` | `openstack.Tenant` | A tenant's own instance and volume offerings go where it goes. |
| `notify_about_project_details_update` | `Django Signal (post_save)` | `marketplace_remote.ProjectUpdateRequest` | No description |
| `notify_about_request_based_item_creation` | `Django Signal (post_save)` | `support.Issue` | No description |
| `notify_about_resource_end_date_change_request` | `Django Signal (post_save)` | `marketplace.ResourceEndDateChangeRequest` | Email approvers about a new request, and the requester about the verdict. |
| `notify_approvers_when_order_is_created` | `Django Signal (post_save)` | `marketplace.Order` | Notify approvers when an order is created. |
| `notify_offering_user_about_tos_requirement` | `Django Signal (post_save)` | `marketplace.OfferingUser` | Notify user about ToS requirement when OfferingUser is created. |
| `notify_owners_about_invoice_emails_change` | `Django Signal (post_save)` | `structure.Customer` | Owners stop getting invoices once invoice emails are set, so tell them. |
| `notify_provider_about_changed_terms` | `Django Signal (post_save)` | `proposal.CallOfferingComponent` | The call changed a limit or a pool of an offering its provider has |
| `notify_provider_about_changed_terms` | `Django Signal (post_save)` | `proposal.CallResourcePool` | The call changed a limit or a pool of an offering its provider has |
| `notify_provider_about_changed_terms` | `Django Signal (post_delete)` | `proposal.CallOfferingComponent` | The call changed a limit or a pool of an offering its provider has |
| `notify_provider_about_changed_terms` | `Django Signal (post_delete)` | `proposal.CallResourcePool` | The call changed a limit or a pool of an offering its provider has |
| `notify_provider_about_offering_request` | `Django Signal (post_save)` | `proposal.RequestedOffering` | A call asks to include an offering: tell its provider side, once the |
| `notify_recipients_when_order_needs_no_consumer_approval` | `Django Signal (post_save)` | `marketplace.Order` | Notify the offering's configured recipients about an order needing no consumer review. |
| `notify_user_about_rejected_order` | `Django Signal (post_save)` | `marketplace.Order` | Notify user about rejected order. |
| `notify_users_about_tos_update_signal` | `Django Signal (post_save)` | `marketplace.OfferingTermsOfService` | Notify users when ToS is updated and requires re-consent. |
| `offering_component_has_been_created_or_updated` | `Django Signal (post_save)` | `marketplace.OfferingComponent` | Log offering component creation and updates. |
| `offering_component_has_been_deleted` | `Django Signal (post_delete)` | `marketplace.OfferingComponent` | Log offering component deletion. |
| `offering_has_been_created_or_updated` | `Django Signal (post_save)` | `marketplace.Offering` | Log offering creation and updates. |
| `on_history_export_deleted` | `Django Signal (post_delete)` | `matrix_chat.MatrixHistoryExport` | No description |
| `on_order_state_changed` | `Django Signal (post_save)` | `marketplace.Order` | Notify the project's Matrix room when an order is approved, completed, or rejected. |
| `on_project_created` | `Django Signal (post_save)` | `structure.Project` | Provision a Matrix room for a newly created project, when opted in. |
| `on_project_pre_delete` | `Django Signal (pre_delete)` | `structure.Project` | When a project is about to be deleted, disable room (kick members, export, archive). |
| `on_room_permission_changed` | `Django Signal (post_save)` | `permissions.RolePermission` | Sync the project rooms of a role that gains or loses MATRIX_ROOM.CREATE. |
| `on_room_permission_changed` | `Django Signal (post_delete)` | `permissions.RolePermission` | Sync the project rooms of a role that gains or loses MATRIX_ROOM.CREATE. |
| `on_user_deactivated` | `Django Signal (post_save)` | `core.User` | Sign out, remove from rooms and lock the Matrix account of a deactivated user. |
| `on_user_demoted` | `Django Signal (post_save)` | `core.User` | Take former staff and support out of the rooms they joined with Join. |
| `on_user_pre_delete` | `Django Signal (pre_delete)` | `core.User` | Sign out, remove from rooms and lock the Matrix account of a deleted user. |
| `on_user_reactivated` | `Django Signal (post_save)` | `core.User` | Unlock a reactivated user's Matrix account and bring them back to their rooms. |
| `on_user_signs_in_through_sso` | `Django Signal (post_save)` | `core.User` | Bring a user into their rooms once they sign in through the homeserver's |
| `plan_component_has_been_updated` | `Django Signal (post_save)` | `marketplace.PlanComponent` | Log plan component updates. |
| `plan_has_been_created_or_updated` | `Django Signal (post_save)` | `marketplace.Plan` | Log plan creation, update, and archiving events. |
| `populate_volume_metadata_on_resource_creation` | `Django Signal (post_save)` | `marketplace.Resource` | No description |
| `process_affiliate_fees` | `Custom Signal (invoice_created)` | `invoices.Invoice` | Accrue affiliate fees when an invoice is finalized. |
| `process_invitations_and_orders_when_project_start_date_is_unset` | `Django Signal (post_save)` | `structure.Project` | Process pending invitations and orders when a project's start date is unset. |
| `process_invoice_item` | `Django Signal (post_save)` | `invoices.InvoiceItem` | Process invoice item changes and update related price estimates. |
| `project_credit_changed_handler` | `Django Signal (post_save)` | `invoices.ProjectCredit` | No description |
| `project_estimated_cost_policy_trigger_handler` | `Django Signal (post_save)` | `invoices.InvoiceItem` | Evaluate project cost policies when invoice items are updated. |
| `propagate_attachment_to_parent` | `Django Signal (post_save)` | `support.Attachment` | Propagate new attachments from child issues back to parent issues. |
| `propagate_comment_to_parent` | `Django Signal (post_save)` | `support.Comment` | Propagate new public comments from child issues back to parent issues. |
| `protect_pool_holding_project_group_gids` | `Django Signal (pre_delete)` | `marketplace.PosixIdPool` | Refuse to delete a pool on its own while project groups hold GIDs from it. |
| `publish_after_save` | `Django Signal (post_save)` | `marketplace.Resource` | ``post_save`` receiver: publish what this save of ``instance`` was, |
| `purge_offering_role_groups_on_scope_delete` | `Django Signal (post_delete)` | `marketplace.Resource` | Drop OfferingRoleGroup rows that pointed at a now-deleted scope. |
| `purge_offering_role_groups_on_scope_delete` | `Django Signal (post_delete)` | `marketplace.ResourceProject` | Drop OfferingRoleGroup rows that pointed at a now-deleted scope. |
| `reconcile_offering_profile_on_offering_changed` | `Django Signal (post_save)` | `marketplace.Offering` | When an Offering is saved, schedule a reconciliation task. Cheap |
| `reconcile_offering_profile_on_roles_changed` | `Django Signal (m2m_changed)` | `OfferingProfile_roles` | When OfferingProfile.roles M2M changes, schedule reconciliation |
| `record_connected_app` | `Django Signal (post_save)` | `oauth2_provider.Grant` | Remember when the user first authorised the client, which DOT doesn't. |
| `record_connected_app` | `Django Signal (post_save)` | `oauth2_provider.AccessToken` | Remember when the user first authorised the client, which DOT doesn't. |
| `record_credit_transaction` | `Django Signal (post_save)` | `invoices.CustomerCredit` | Write ledger rows for every credit value change, organization or project. |
| `record_credit_transaction` | `Django Signal (post_save)` | `invoices.ProjectCredit` | Write ledger rows for every credit value change, organization or project. |
| `record_integration_poll` | `Custom Signal (integration_polled)` | `—` | Record a polled endpoint against the offering's integration status. |
| `redetect_on_group_deletion` | `Django Signal (post_delete)` | `openstack.SecurityGroup` | No description |
| `redetect_on_held_groups_change` | `Django Signal (m2m_changed)` | `Instance_security_groups` | The groups an instance or a port holds changed. From the group's side |
| `redetect_on_held_groups_change` | `Django Signal (m2m_changed)` | `Port_security_groups` | The groups an instance or a port holds changed. From the group's side |
| `redetect_on_rule_change` | `Django Signal (post_save)` | `openstack.SecurityGroupRule` | No description |
| `redetect_on_rule_change` | `Django Signal (post_delete)` | `openstack.SecurityGroupRule` | No description |
| `refresh_vat_rates_when_enabled` | `Custom Signal (setting_updated)` | `—` | Without rates, pending invoices cannot get VAT until the next month. |
| `refund_project_credit_on_project_removal` | `Django Signal (pre_delete)` | `structure.Project` | No description |
| `release_end_date_pause_when_resource_end_date_changes` | `Django Signal (post_save)` | `marketplace.Resource` | Lift the end-date pause once a resource's own end date is moved past today. |
| `release_grace_pauses_when_project_end_date_changes` | `Django Signal (post_save)` | `structure.Project` | Lift grace-period pauses once a project's end date moves it out of the grace period. |
| `release_posix_allocations_on_consumer_deletion` | `Django Signal (post_delete)` | `marketplace.OfferingUser` | Mark the deleted POSIX id consumer's identity as released. |
| `release_posix_allocations_on_consumer_deletion` | `Django Signal (post_delete)` | `marketplace.ServiceProviderAccount` | Mark the deleted POSIX id consumer's identity as released. |
| `release_posix_allocations_on_consumer_deletion` | `Django Signal (post_delete)` | `marketplace.RobotAccount` | Mark the deleted POSIX id consumer's identity as released. |
| `release_posix_allocations_on_consumer_deletion` | `Django Signal (post_delete)` | `marketplace.OfferingUserGroup` | Mark the deleted POSIX id consumer's identity as released. |
| `release_posix_allocations_on_consumer_deletion` | `Django Signal (post_delete)` | `marketplace.OfferingRoleGroup` | Mark the deleted POSIX id consumer's identity as released. |
| `release_provider_project_group_gid` | `Django Signal (post_delete)` | `marketplace.ServiceProviderProjectGroup` | Release a deleted project group's GID, never to be recycled. |
| `release_slurm_flags_upon_customer_groups_change` | `Django Signal (m2m_changed)` | `Customer_organization_groups` | An organisation leaving a group can leave SLURM policies that named the |
| `release_slurm_flags_upon_organization_group_deletion` | `Django Signal (pre_delete)` | `structure.OrganizationGroup` | Deleting a group drops it from the policies naming it, which then cover |
| `remember_discussion_settings` | `Django Signal (pre_save)` | `proposal.CallWorkflowStep` | Note a call step's discussion settings before it is saved, for |
| `remember_panel_chair` | `Django Signal (pre_save)` | `proposal.CallPanel` | Note the chair a panel had before it is saved, for |
| `request_offering_user_deletion_when_project_access_lost` | `Custom Signal (role_revoked)` | `—` | Schedule task to request offering user deletion when project access is lost. |
| `resource_has_been_changed` | `Django Signal (post_save)` | `marketplace.Resource` | Log resource changes. |
| `resource_options_have_been_changed` | `Django Signal (post_save)` | `marketplace.Resource` | Handle script execution when marketplace resource options are changed. |
| `resource_state_has_been_changed` | `Django Signal (post_save)` | `marketplace.Resource` | Handle resource state changes. |
| `resync_discussions_on_assignment` | `Django Signal (post_save)` | `proposal.ProposalRoleAssignment` | An evaluator role assigned, revoked or its lead moved. |
| `resync_discussions_on_conflict` | `Django Signal (post_save)` | `proposal.ConflictOfInterest` | A conflict of interest recorded, recused for, dismissed or waived. |
| `resync_discussions_on_contribution` | `Django Signal (post_save)` | `proposal.StepContribution` | A contribution given, taken, handed on, declined or withdrawn. |
| `resync_discussions_on_contribution` | `Django Signal (post_delete)` | `proposal.StepContribution` | A contribution given, taken, handed on, declined or withdrawn. |
| `resync_discussions_on_panel_members` | `Django Signal (m2m_changed)` | `CallPanel_members` | Members joined or left a panel: its discussions that take in the |
| `resync_discussions_on_requested_offering` | `Django Signal (post_save)` | `proposal.RequestedOffering` | A requested offering accepted, or no longer: the offering managers of |
| `resync_discussions_on_requested_resource` | `Django Signal (post_save)` | `proposal.RequestedResource` | A proposal requested an offering, or dropped one: its offering teams |
| `resync_discussions_on_requested_resource` | `Django Signal (post_delete)` | `proposal.RequestedResource` | A proposal requested an offering, or dropped one: its offering teams |
| `resync_discussions_on_role_change` | `Custom Signal (role_granted)` | `—` | A role on a call -- its managers, panel members, reviewers -- on a |
| `resync_discussions_on_role_change` | `Custom Signal (role_revoked)` | `—` | A role on a call -- its managers, panel members, reviewers -- on a |
| `retire_environments_of_moved_project` | `Custom Signal (project_moved)` | `structure.Project` | An infosystem limited to a project that moves to another organisation |
| `revoke_api_keys_of_deleted_user` | `Django Signal (pre_delete)` | `core.User` | Withdraw the API keys assigned to a user before the account is deleted. |
| `revoke_oauth_tokens_on_deactivation` | `Django Signal (post_save)` | `core.User` | Delete a user's OAuth sessions when the user is deactivated. |
| `revoke_roles_on_environment_deletion` | `Django Signal (pre_delete)` | `infosystem.InfosystemEnvironment` | Revoke the roles of the infosystem's team before it is deleted: a |
| `revoke_roles_on_offering_deletion` | `Django Signal (pre_delete)` | `marketplace.Offering` | Revoke active user roles bound to an offering before it is deleted. |
| `run_reset_actions_upon_cost_policy_deletion` | `Django Signal (post_delete)` | `policy.ProjectEstimatedCostPolicy` | Execute reset actions when a project or organisation policy is deleted. |
| `run_reset_actions_upon_cost_policy_deletion` | `Django Signal (post_delete)` | `policy.CustomerEstimatedCostPolicy` | Execute reset actions when a project or organisation policy is deleted. |
| `run_reset_actions_upon_cost_policy_deletion` | `Django Signal (post_delete)` | `policy.CustomerComponentUsagePolicy` | Execute reset actions when a project or organisation policy is deleted. |
| `schedule_component_usage_billing` | `Django Signal (post_save)` | `marketplace.ComponentUsage` | Thin post_save handler — schedules the async billing+policy task on commit. |
| `seed_project_role_mappings` | `Django Signal (post_save)` | `proposal.Call` | Give a new call the default proposal-to-project role mappings. |
| `seed_proposal_field_config` | `Django Signal (post_save)` | `proposal.Call` | Materialise a call's Project details field configuration at creation. |
| `seed_workflow_steps` | `Django Signal (post_save)` | `proposal.Call` | Seed the default workflow steps on call creation, in order. |
| `send_comment_added_notification` | `Django Signal (post_save)` | `support.Comment` | No description |
| `send_course_account_deletion_info` | `Django Signal (post_save)` | `marketplace.CourseAccount` | No description |
| `send_course_account_info` | `Django Signal (post_save)` | `marketplace.CourseAccount` | No description |
| `send_end_date_change_request_to_message_queue` | `Django Signal (post_save)` | `marketplace.ResourceEndDateChangeRequest` | Emit an end date change request event on creation and every state change. |
| `send_issue_created_notification` | `Django Signal (post_save)` | `support.Issue` | Tell helpdesk personnel that a new support request has arrived. |
| `send_issue_updated_notification` | `Django Signal (post_save)` | `support.Issue` | No description |
| `send_offering_user_created_message` | `Django Signal (post_save)` | `marketplace.OfferingUser` | Send OfferingUser creation message to message queue for external systems. |
| `send_offering_user_deleted_message` | `Django Signal (post_delete)` | `marketplace.OfferingUser` | Send OfferingUser deletion message to message queue for external systems. |
| `send_offering_user_updated_message` | `Django Signal (post_save)` | `marketplace.OfferingUser` | Send OfferingUser update message to message queue for external systems. |
| `send_offering_user_username_message` | `Django Signal (post_save)` | `marketplace.OfferingUser` | No description |
| `send_order_state_change_to_message_queue` | `Django Signal (post_save)` | `marketplace.Order` | Emit an order event on every state transition, for any offering type. |
| `send_project_group_deleted_message` | `Django Signal (post_delete)` | `marketplace.ServiceProviderProjectGroup` | Announce a deleted project group that a directory could have written. |
| `send_project_group_saved_message` | `Django Signal (post_save)` | `marketplace.ServiceProviderProjectGroup` | Announce a project group a directory can write, or a change to one. |
| `send_project_groups_switch_message` | `Django Signal (post_save)` | `marketplace.ServiceProvider` | Announce project groups being switched on or off for the provider. |
| `send_project_service_account_deletion_info` | `Django Signal (post_save)` | `marketplace.ProjectServiceAccount` | No description |
| `send_project_service_account_info` | `Django Signal (post_save)` | `marketplace.ProjectServiceAccount` | No description |
| `send_provider_account_created_message` | `Django Signal (post_save)` | `marketplace.ServiceProviderAccount` | Announce a new provider-level account. |
| `send_provider_account_deleted_message` | `Django Signal (post_delete)` | `marketplace.ServiceProviderAccount` | Announce a provider-level account going away. |
| `send_provider_account_updated_message` | `Django Signal (post_save)` | `marketplace.ServiceProviderAccount` | Announce a change to a provider-level account. |
| `send_resource_messages_on_project_move` | `Custom Signal (project_moved)` | `—` | Push a RESOURCE message for every active site-agent resource in a moved project. |
| `send_resource_state_change_to_message_queue` | `Django Signal (post_save)` | `marketplace.Resource` | Emit a resource event on creation and every state transition. |
| `send_resource_update_message_to_queue` | `Django Signal (post_save)` | `marketplace.Resource` | No description |
| `send_role_granted_message_to_queue` | `Custom Signal (role_granted)` | `—` | No description |
| `send_role_revoked_message_to_queue` | `Custom Signal (role_revoked)` | `—` | No description |
| `send_user_account_status_message` | `Django Signal (post_save)` | `core.User` | Publish OFFERING_USER events when a Waldur account is activated or deactivated. |
| `send_user_attribute_update_message` | `Django Signal (post_save)` | `core.User` | Publish OFFERING_USER events when User profile attributes change. |
| `set_mtu_when_network_has_been_created` | `Django Signal (post_save)` | `openstack.Network` | No description |
| `set_project_name_on_invoice_item_creation` | `Django Signal (post_save)` | `invoices.InvoiceItem` | No description |
| `set_tax_percent_on_invoice_creation` | `Django Signal (pre_save)` | `invoices.Invoice` | No description |
| `settle_slots_on_call_role_revoked` | `Custom Signal (role_revoked)` | `—` | Whoever loses a role on a call -- taken away, or lapsed and swept by |
| `settle_slots_on_conflict` | `Django Signal (post_save)` | `proposal.ConflictOfInterest` | Settle the conflicted person's slots on the proposal's steps of an |
| `soft_delete_resource_projects_when_resource_is_terminated` | `Django Signal (post_save)` | `marketplace.Resource` | Cascade Resource → TERMINATED into a soft-delete of its child ResourceProjects. |
| `sync_aggregate_offerings_of_organization_groups` | `Django Signal (m2m_changed)` | `Offering_organization_groups` | Organization groups are saved after the offering, so follow them too. |
| `sync_aggregate_offerings_of_tenant_offering` | `Django Signal (post_save)` | `marketplace.Offering` | A tenant offering's VM and volume catalog entries follow it. |
| `sync_component_user_usage_when_allocation_user_usage_is_submitted` | `Django Signal (post_save)` | `waldur_openportal.AllocationUserUsage` | No description |
| `sync_current_usages_from_component_usage` | `Django Signal (post_save)` | `marketplace.ComponentUsage` | Update resource.current_usages for the saved component. |
| `sync_instance_metrics` | `Django Signal (post_save)` | `marketplace.Offering` | Keep the tenants' instance and volume offerings in step with the provider. |
| `sync_limits` | `Django Signal (post_save)` | `marketplace.Resource` | Synchronize resource limits. |
| `sync_offering_resource_options` | `Django Signal (post_save)` | `marketplace.Offering` | No description |
| `sync_permission_with_remote` | `Custom Signal (role_granted)` | `—` | No description |
| `sync_permission_with_remote` | `Custom Signal (role_revoked)` | `—` | No description |
| `sync_permission_with_remote` | `Custom Signal (role_updated)` | `—` | No description |
| `sync_remote_project_when_request_is_approved` | `Django Signal (post_save)` | `marketplace_remote.ProjectUpdateRequest` | No description |
| `sync_resource_limit_when_order` | `Django Signal (post_save)` | `marketplace.Order` | Synchronize resource limits when an order is created. |
| `synchronize_directly_connected_ips` | `Django Signal (post_save)` | `openstack.Instance` | No description |
| `synchronize_floating_ips` | `Django Signal (post_save)` | `openstack.FloatingIP` | No description |
| `synchronize_floating_ips_on_delete` | `Django Signal (post_delete)` | `openstack.FloatingIP` | No description |
| `synchronize_instance_after_pull` | `Django Signal (post_save)` | `openstack.Instance` | No description |
| `synchronize_instance_hypervisor_hostname` | `Django Signal (post_save)` | `openstack.Instance` | No description |
| `synchronize_instance_name` | `Django Signal (post_save)` | `openstack.Instance` | No description |
| `synchronize_limits_when_storage_mode_is_switched` | `Django Signal (post_save)` | `marketplace.Offering` | No description |
| `synchronize_ports` | `Django Signal (post_save)` | `openstack.Port` | No description |
| `synchronize_ports_on_delete` | `Django Signal (post_delete)` | `openstack.Port` | No description |
| `synchronize_resource_metadata_on_delete` | `Django Signal (post_delete)` | `waldur_openportal.Allocation` | Synchronize resource metadata on delete. |
| `synchronize_resource_metadata_on_delete` | `Django Signal (post_delete)` | `waldur_openportal.RemoteAllocation` | Synchronize resource metadata on delete. |
| `synchronize_resource_metadata_on_delete` | `Django Signal (post_delete)` | `openstack.Instance` | Synchronize resource metadata on delete. |
| `synchronize_resource_metadata_on_delete` | `Django Signal (post_delete)` | `openstack.Volume` | Synchronize resource metadata on delete. |
| `synchronize_resource_metadata_on_delete` | `Django Signal (post_delete)` | `openstack.Tenant` | Synchronize resource metadata on delete. |
| `synchronize_resource_metadata_on_delete` | `Django Signal (post_delete)` | `waldur_rancher.Cluster` | Synchronize resource metadata on delete. |
| `synchronize_resource_metadata_on_delete` | `Django Signal (post_delete)` | `waldur_vmware.VirtualMachine` | Synchronize resource metadata on delete. |
| `synchronize_resource_metadata_on_save` | `Django Signal (post_save)` | `waldur_openportal.Allocation` | Synchronize resource metadata on save. |
| `synchronize_resource_metadata_on_save` | `Django Signal (post_save)` | `waldur_openportal.RemoteAllocation` | Synchronize resource metadata on save. |
| `synchronize_resource_metadata_on_save` | `Django Signal (post_save)` | `openstack.Instance` | Synchronize resource metadata on save. |
| `synchronize_resource_metadata_on_save` | `Django Signal (post_save)` | `openstack.Volume` | Synchronize resource metadata on save. |
| `synchronize_resource_metadata_on_save` | `Django Signal (post_save)` | `openstack.Tenant` | Synchronize resource metadata on save. |
| `synchronize_resource_metadata_on_save` | `Django Signal (post_save)` | `waldur_rancher.Cluster` | Synchronize resource metadata on save. |
| `synchronize_resource_metadata_on_save` | `Django Signal (post_save)` | `waldur_vmware.VirtualMachine` | Synchronize resource metadata on save. |
| `synchronize_router_backend_metadata` | `Django Signal (post_save)` | `openstack.Router` | No description |
| `synchronize_tenant_name` | `Django Signal (post_save)` | `openstack.Tenant` | No description |
| `synchronize_volume_metadata_on_pull` | `Custom Signal (resource_pulled)` | `openstack.Volume` | No description |
| `synchronize_volume_metadata_on_resource_post_save` | `Django Signal (post_save)` | `marketplace.Resource` | No description |
| `synchronize_volume_metadata_on_save` | `Django Signal (post_save)` | `openstack.Volume` | No description |
| `tenant_does_not_exist_in_backend` | `Custom Signal (tenant_does_not_exist_in_backend)` | `openstack.Tenant` | No description |
| `terminate_resource` | `Django Signal (pre_delete)` | `waldur_openportal.Allocation` | Terminate a resource. |
| `terminate_resource` | `Django Signal (pre_delete)` | `waldur_openportal.RemoteAllocation` | Terminate a resource. |
| `terminate_resource` | `Django Signal (pre_delete)` | `openstack.Instance` | Terminate a resource. |
| `terminate_resource` | `Django Signal (pre_delete)` | `openstack.Volume` | Terminate a resource. |
| `terminate_resource` | `Django Signal (pre_delete)` | `openstack.Tenant` | Terminate a resource. |
| `terminate_resource` | `Django Signal (pre_delete)` | `waldur_rancher.Cluster` | Terminate a resource. |
| `terminate_resource` | `Django Signal (pre_delete)` | `waldur_vmware.VirtualMachine` | Terminate a resource. |
| `trigger_order_callback` | `Django Signal (post_save)` | `marketplace.Order` | Trigger HTTP callback when marketplace order state changes. |
| `trigger_scim_sync_on_login_nodes_change` | `Django Signal (post_save)` | `marketplace.Offering` | Sync SCIM entitlements when an offering's login-node list changes. |
| `trigger_scim_sync_on_offering_user_ok` | `Django Signal (post_save)` | `marketplace.OfferingUser` | Trigger SCIM entitlements synchronization when OfferingUser transitions to OK with username. |
| `trigger_scim_sync_on_resource_ok` | `Django Signal (post_save)` | `marketplace.Resource` | Trigger SCIM entitlements synchronization when resource transitions to OK. |
| `trigger_user_action_recalculation_on_order_state_change` | `Django Signal (post_save)` | `marketplace.Order` | Trigger immediate UserAction recalculation when Order state changes. |
| `update_api_keys_on_resource_models_change` | `Django Signal (post_save)` | `marketplace.Resource` | Send a resource's keys the models its changed selection leaves them. |
| `update_api_keys_when_offering_models_change` | `Django Signal (post_save)` | `marketplace.Offering` | Schedule an update of the offering's API keys when its settings change their models. |
| `update_argocd_secret_when_resource_options_changed` | `Django Signal (post_save)` | `marketplace.Resource` | No description |
| `update_cache_when_invoice_item_is_deleted` | `Django Signal (post_delete)` | `invoices.InvoiceItem` | No description |
| `update_cache_when_invoice_item_is_updated` | `Django Signal (post_save)` | `invoices.InvoiceItem` | No description |
| `update_category_offerings_count` | `Custom Signal (recalculate_quotas)` | `—` | Update the count of offerings for each category. |
| `update_category_quota_when_offering_is_created` | `Django Signal (post_save)` | `marketplace.Offering` | Update category quota when an offering is created or its state changes. |
| `update_category_quota_when_offering_is_deleted` | `Django Signal (post_delete)` | `marketplace.Offering` | Update category quota when an offering is deleted. |
| `update_component_quota` | `Django Signal (post_save)` | `waldur_openportal.Allocation` | No description |
| `update_component_quota` | `Django Signal (post_save)` | `waldur_openportal.RemoteAllocation` | No description |
| `update_customer_of_offering_if_project_has_been_moved` | `Custom Signal (project_moved)` | `structure.Project` | Update the customer of an offering if the project has been moved. |
| `update_daily_quotas` | `Django Signal (post_save)` | `quotas.QuotaUsage` | No description |
| `update_estimate_when_invoice_is_created` | `Django Signal (post_save)` | `invoices.Invoice` | Update price estimates when new invoice is created for customer. |
| `update_external_addresses_on_external_subnet_change` | `Django Signal (post_save)` | `openstack.ExternalSubnet` | No description |
| `update_external_addresses_on_external_subnet_delete` | `Django Signal (post_delete)` | `openstack.ExternalSubnet` | No description |
| `update_floating_ip_external_addresses` | `Django Signal (post_save)` | `openstack.FloatingIP` | No description |
| `update_instances_ip_external_addresses` | `Django Signal (post_save)` | `marketplace.Offering` | No description |
| `update_invoice_item_on_project_name_update` | `Django Signal (post_save)` | `structure.Project` | No description |
| `update_ip_addresses_on_floating_ip_delete` | `Django Signal (post_delete)` | `openstack.FloatingIP` | No description |
| `update_ip_addresses_on_load_balancer_change` | `Django Signal (post_save)` | `openstack.LoadBalancer` | No description |
| `update_ip_addresses_on_load_balancer_delete` | `Django Signal (post_delete)` | `openstack.LoadBalancer` | No description |
| `update_ip_addresses_on_port_change` | `Django Signal (post_save)` | `openstack.Port` | No description |
| `update_ip_addresses_on_port_delete` | `Django Signal (post_delete)` | `openstack.Port` | No description |
| `update_ip_addresses_on_router_change` | `Django Signal (post_save)` | `openstack.Router` | No description |
| `update_ip_addresses_on_router_delete` | `Django Signal (post_delete)` | `openstack.Router` | No description |
| `update_maintenance_announcement_on_offering_change` | `Django Signal (post_save)` | `marketplace.MaintenanceAnnouncementOffering` | Update AdminAnnouncement when affected offerings change. |
| `update_maintenance_announcement_on_offering_change` | `Django Signal (post_delete)` | `marketplace.MaintenanceAnnouncementOffering` | Update AdminAnnouncement when affected offerings change. |
| `update_marketplace_resource_limits_when_vm_is_updated` | `Custom Signal (vm_updated)` | `—` | No description |
| `update_offering_user_username_after_offering_settings_change` | `Django Signal (post_save)` | `marketplace.Offering` | Update offering user usernames after offering settings change. |
| `update_offering_user_username_after_provider_settings_change` | `Django Signal (post_save)` | `marketplace.ServiceProvider` | Regenerate usernames on the provider's offerings that inherit a changed setting. |
| `update_offering_user_username_after_user_change` | `Django Signal (post_save)` | `core.User` | Set new username for offering users after site_username in user details has been changed. |
| `update_openstack_tenant_usages` | `Django Signal (post_save)` | `quotas.QuotaUsage` | No description |
| `update_order_if_issue_was_complete` | `Django Signal (post_save)` | `support.Issue` | No description |
| `update_remote_resource_end_date` | `Django Signal (post_save)` | `marketplace.Resource` | No description |
| `update_remote_resource_options` | `Django Signal (post_save)` | `marketplace.Resource` | No description |
| `update_resource_scope_availability_on_offering_state_change` | `Django Signal (post_save)` | `marketplace.Offering` | No description |
| `update_resource_state_on_order_creation` | `Django Signal (post_save)` | `marketplace.Order` | Update resource state when an order is created. |
| `update_resource_state_on_order_rejection_error_or_cancellation` | `Django Signal (post_save)` | `marketplace.Order` | Update resource state when an order is rejected, erred or canceled. |
| `validate_resource_creation_against_cost_policies` | `Custom Signal (resource_creation_validation)` | `—` | Proactively validate that creating a resource won't violate any cost policy |

## Application: `waldur_openportal`

| Handler Name | Signal Type | Sender | Description |
|--------------|-------------|--------|-------------|
| `delete_project` | `Django Signal (pre_delete)` | `structure.Project` | Make sure to remote the project in the remote portal if it is |
| `delete_user` | `Django Signal (pre_delete)` | `core.User` | Completely delete the user from all OpenPortal allocations to which |
| `role_granted` | `Custom Signal (role_granted)` | `—` | This function is called when a user is granted a role in a project. |
| `role_revoked` | `Custom Signal (role_revoked)` | `—` | Revoke a role from the passed user. Note that this will trigger a full |
| `sync_project_credits_on_remote_allocation_change` | `Django Signal (post_save)` | `waldur_openportal.RemoteAllocation` | Synchronize ProjectCredit when a RemoteAllocation is created or updated. |
| `update_allocation_credits` | `Django Signal (post_save)` | `marketplace.Resource` | Update the allocation credits for the given resource. This is called |
| `update_offering_agents` | `Django Signal (post_save)` | `waldur_openportal.ProjectTemplate` | No description |
| `update_project` | `Django Signal (post_save)` | `structure.Project` | Update the project (passed as "instance") in OpenPortal. If this |
| `update_quotas_on_allocation_usage_update` | `Django Signal (post_save)` | `waldur_openportal.Allocation` | No description |
| `update_quotas_on_remote_allocation_usage_update` | `Django Signal (post_save)` | `waldur_openportal.RemoteAllocation` | No description |

## Application: `waldur_openstack`

| Handler Name | Signal Type | Sender | Description |
|--------------|-------------|--------|-------------|
| `add_instance_fields` | `Custom Signal (pre_serializer_fields)` | `OpenStackFloatingIPSerializer` | Add instance-related fields to the serializer. |
| `delete_state_service_properties` | `Django Signal (post_delete)` | `openstack.Tenant` | Delete state service properties. |
| `drop_networks_of_unmanaged_owner_when_unshared` | `Django Signal (post_delete)` | `openstack.NetworkRBACPolicy` | Sweep an unmanaged owner's networks once a share of theirs is gone. |
| `log_action` | `Django Signal (post_save)` | `openstack.Instance` | Log any resource action. |
| `log_action` | `Django Signal (post_save)` | `openstack.Volume` | Log any resource action. |
| `log_action` | `Django Signal (post_save)` | `openstack.Snapshot` | Log any resource action. |
| `log_network_cleaned` | `Django Signal (post_delete)` | `openstack.Network` | Log network cleanup. |
| `log_security_group_cleaned` | `Django Signal (post_delete)` | `openstack.SecurityGroup` | Log security group cleanup. |
| `log_security_group_rule_cleaned` | `Django Signal (post_delete)` | `openstack.SecurityGroupRule` | Per-rule cleanup events are intentionally not emitted. |
| `log_server_group_cleaned` | `Django Signal (post_delete)` | `openstack.ServerGroup` | Log server group cleanup. |
| `log_subnet_cleaned` | `Django Signal (post_delete)` | `openstack.SubNet` | Log subnet cleanup. |
| `log_tenant_quota_update` | `Django Signal (post_save)` | `quotas.QuotaLimit` | Log tenant quota updates. |
| `move_tenant_objects_with_it` | `Django Signal (post_save)` | `openstack.Tenant` | A tenant's networks, ports, routers and the rest go where it goes. |
| `reconcile_federated_tenant_access_on_settings_change` | `Django Signal (post_save)` | `structure.ServiceSettings` | Changed federated access options change which roles Waldur manages, so |
| `remove_ssh_key_from_all_tenants_on_it_deletion` | `Django Signal (pre_delete)` | `core.SshPublicKey` | Delete key from all tenants that are accessible for user on key deletion. |
| `remove_ssh_key_from_tenants` | `Custom Signal (role_revoked)` | `—` | Delete user ssh keys from tenants that he does not have access now. |
| `sync_federated_tenant_access_on_identity_sync` | `Custom Signal (user_identity_synced)` | `—` | A login can change the user field that maps the user to Keystone (e.g. |
| `sync_federated_tenant_access_on_project_change` | `Django Signal (post_save)` | `openstack.Tenant` | A tenant moved to another project changes who should have access to it: |
| `sync_federated_tenant_access_on_role_change` | `Custom Signal (role_granted)` | `—` | Mirror a project role change to the project's OpenStack tenants, so the |
| `sync_federated_tenant_access_on_role_change` | `Custom Signal (role_revoked)` | `—` | Mirror a project role change to the project's OpenStack tenants, so the |
| `sync_federated_tenant_access_on_role_change` | `Custom Signal (role_updated)` | `—` | Mirror a project role change to the project's OpenStack tenants, so the |
| `sync_federated_tenant_access_on_user_activation` | `Django Signal (post_save)` | `core.User` | A deactivated user loses access to their tenants straight away, rather |

## Application: `waldur_openstack_replication`

| Handler Name | Signal Type | Sender | Description |
|--------------|-------------|--------|-------------|
| `handle_migration_post_save` | `Django Signal (post_save)` | `waldur_openstack_replication.Migration` | Handle migration post-save events. |

## Application: `waldur_rancher`

| Handler Name | Signal Type | Sender | Description |
|--------------|-------------|--------|-------------|
| `add_group_to_rancher_scope` | `Django Signal (post_save)` | `waldur_rancher.KeycloakGroup` | Add a Keycloak group to Rancher scope. |
| `add_rancher_cluster_to_openstack_instance` | `Custom Signal (pre_serializer_fields)` | `OpenStackInstanceSerializer` | Add Rancher cluster information to OpenStack instance serializer. |
| `delete_catalog_if_scope_has_been_deleted` | `Django Signal (post_delete)` | `waldur_rancher.Project` | Delete a catalog if its scope has been deleted. |
| `delete_catalog_if_scope_has_been_deleted` | `Django Signal (post_delete)` | `waldur_rancher.Cluster` | Delete a catalog if its scope has been deleted. |
| `delete_catalog_if_scope_has_been_deleted` | `Django Signal (post_delete)` | `structure.ServiceSettings` | Delete a catalog if its scope has been deleted. |
| `delete_cluster_if_all_related_nodes_have_been_deleted` | `Django Signal (post_delete)` | `waldur_rancher.Node` | Delete a Rancher cluster if all its related nodes have been deleted. |
| `delete_keycloak_group_from_backend` | `Django Signal (post_delete)` | `waldur_rancher.KeycloakGroup` | Delete a Keycloak group from the backend. |
| `delete_keycloak_user_group_membership_from_backend` | `Django Signal (post_delete)` | `waldur_rancher.KeycloakUserGroupMembership` | Delete a Keycloak user group membership from the backend. |
| `delete_node_if_related_instance_has_been_deleted` | `Django Signal (post_delete)` | `openstack.Instance` | Delete a Rancher node if its related OpenStack instance has been deleted. |
| `remove_group_from_rancher_scope` | `Django Signal (post_delete)` | `waldur_rancher.KeycloakGroup` | Remove a Keycloak group from Rancher scope. |
| `set_error_state_for_cluster_if_related_node_deleting_is_failed` | `Django Signal (post_save)` | `waldur_rancher.Node` | Set error state for a Rancher cluster if a related node deletion fails. |
| `set_error_state_for_node_if_related_instance_deleting_is_failed` | `Django Signal (post_save)` | `openstack.Instance` | Set error state for a Rancher node if its related OpenStack instance deletion fails. |

## Application: `waldur_sram`

| Handler Name | Signal Type | Sender | Description |
|--------------|-------------|--------|-------------|
| `reconcile_rule_on_save` | `Django Signal (post_save)` | `waldur_sram.SramProjectRule` | Applies to existing holders too; runs for the API and the admin alike. |
| `reconcile_rules_on_placeholder_change` | `Custom Signal (role_granted)` | `—` | A hand-made placeholder grant or revocation changes who rules apply to. |
| `reconcile_rules_on_placeholder_change` | `Custom Signal (role_revoked)` | `—` | A hand-made placeholder grant or revocation changes who rules apply to. |
| `reconcile_rules_on_project_change` | `Django Signal (post_save)` | `structure.Project` | Rules select projects by backend_id or slug, so a new or changed project |
| `rename_placeholder_roles_on_slug_change` | `Django Signal (post_save)` | `structure.Customer` | Placeholder role names embed the organization slug; keep them in step. |
| `revoke_rule_on_delete` | `Django Signal (post_delete)` | `waldur_sram.SramProjectRule` | No description |

## Application: `waldur_vmware`

| Handler Name | Signal Type | Sender | Description |
|--------------|-------------|--------|-------------|
| `update_vm_total_disk_when_disk_is_created_or_updated` | `Django Signal (post_save)` | `waldur_vmware.Disk` | Update VM total disk size when a disk is created or updated. |
| `update_vm_total_disk_when_disk_is_deleted` | `Django Signal (post_delete)` | `waldur_vmware.Disk` | Update VM total disk size when a disk is deleted. |

## Summary

Total unique handlers found: 865

- **waldur_auth_saml2**: 1 handlers
- **waldur_auth_social**: 2 handlers
- **waldur_autoprovisioning**: 2 handlers
- **waldur_core**: 361 handlers
- **waldur_freeipa**: 13 handlers
- **waldur_lexis**: 1 handlers
- **waldur_mastermind**: 432 handlers
- **waldur_openportal**: 10 handlers
- **waldur_openstack**: 22 handlers
- **waldur_openstack_replication**: 1 handlers
- **waldur_rancher**: 12 handlers
- **waldur_sram**: 6 handlers
- **waldur_vmware**: 2 handlers
