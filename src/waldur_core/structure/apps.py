import importlib
import logging

from django.apps import AppConfig
from django.db.models import signals
from django_fsm import signals as fsm_signals

logger = logging.getLogger(__name__)


class StructureConfig(AppConfig):
    name = "waldur_core.structure"
    verbose_name = "Structure"

    def ready(self):
        from django.core import checks

        self._register_digest_providers()

        from waldur_core.core import events as domain_events
        from waldur_core.core import hooks as core_hooks
        from waldur_core.core.models import ChangeEmailRequest
        from waldur_core.permissions import handlers as permission_handlers
        from waldur_core.permissions import signals as permission_signals
        from waldur_core.permissions.pat_filtering import register_pat_filter
        from waldur_core.quotas import signals as quota_signals
        from waldur_core.structure import events as structure_events
        from waldur_core.structure import handlers, kernel_hooks, managers
        from waldur_core.structure import signals as structure_signals
        from waldur_core.structure.executors import check_cleanup_executors
        from waldur_core.structure.models import (
            AccessSubnet,
            BaseResource,
            ProjectEndDateChangeRequest,
            VirtualMachine,
        )
        from waldur_core.structure.notifications import NOTIFICATIONS
        from waldur_core.users.models import PermissionRequest

        checks.register(check_cleanup_executors)
        core_hooks.register_tenancy_provider(kernel_hooks.build_tenancy_provider())
        core_hooks.register_notifications(NOTIFICATIONS)

        Customer = self.get_model("Customer")
        Project = self.get_model("Project")

        permission_signals.role_granted.connect(
            handlers.change_users_quota,
            dispatch_uid="waldur_core.structure.increase_users_quota_when_role_is_granted",
        )

        permission_signals.role_revoked.connect(
            handlers.change_users_quota,
            dispatch_uid="waldur_core.structure.increase_users_quota_when_role_is_granted",
        )

        signals.post_save.connect(
            handlers.log_customer_save,
            sender=Customer,
            dispatch_uid="waldur_core.structure.handlers.log_customer_save",
        )

        signals.post_delete.connect(
            handlers.log_customer_delete,
            sender=Customer,
            dispatch_uid="waldur_core.structure.handlers.log_customer_delete",
        )

        from waldur_core.core.handlers import create_initial_revision

        signals.post_save.connect(
            create_initial_revision,
            sender=Customer,
            dispatch_uid="waldur_core.structure.create_initial_revision_Customer",
        )

        signals.post_save.connect(
            handlers.log_project_save,
            sender=Project,
            dispatch_uid="waldur_core.structure.handlers.log_project_save",
        )

        signals.post_save.connect(
            create_initial_revision,
            sender=Project,
            dispatch_uid="waldur_core.structure.create_initial_revision_Project",
        )

        signals.post_save.connect(
            handlers.create_project_revision_on_update,
            sender=Project,
            dispatch_uid="waldur_core.structure.handlers.create_project_revision_on_update",
        )

        signals.post_delete.connect(
            handlers.log_project_delete,
            sender=Project,
            dispatch_uid="waldur_core.structure.handlers.log_project_delete",
        )

        signals.pre_delete.connect(
            handlers.revoke_roles_on_project_deletion,
            sender=Project,
            dispatch_uid="waldur_core.structure.handlers.revoke_roles_on_project_deletion",
        )

        # In the transaction, like the audit log of the other resource events:
        # the log row is written with the import and rolls back with it.
        domain_events.subscribe_in_transaction(
            structure_events.ResourceImported,
            handlers.log_resource_imported,
            dispatch_uid="waldur_core.structure.handlers.log_resource_imported",
        )

        for index, model in enumerate(BaseResource.get_all_models()):
            signals.pre_delete.connect(
                handlers.log_resource_deleted,
                sender=model,
                dispatch_uid=f"waldur_core.structure.handlers.log_resource_deleted_{model.__name__}_{index}",
            )

            fsm_signals.post_transition.connect(
                handlers.log_resource_action,
                sender=model,
                dispatch_uid=f"waldur_core.structure.handlers.log_resource_action_{model.__name__}_{index}",
            )

            signals.post_save.connect(
                handlers.log_resource_creation_scheduled,
                sender=model,
                dispatch_uid=f"waldur_core.structure.handlers.log_resource_creation_scheduled_{model.__name__}_{index}",
            )

            signals.pre_delete.connect(
                handlers.delete_service_settings_on_scope_delete,
                sender=model,
                dispatch_uid=f"waldur_core.structure.handlers.delete_service_settings_on_scope_delete_{model.__name__}_{index}",
            )

        for index, model in enumerate(VirtualMachine.get_all_models()):
            signals.post_save.connect(
                handlers.update_resource_start_time,
                sender=model,
                dispatch_uid=f"waldur_core.structure.handlers.update_resource_start_time_{model.__name__}_{index}",
            )

        permission_signals.role_granted.connect(
            handlers.change_users_quota,
            dispatch_uid="waldur_core.structure.increase_users_quota_when_role_is_granted",
        )

        quota_signals.recalculate_quotas.connect(
            handlers.update_customer_users_count,
            dispatch_uid="waldur_core.structure.handlers.update_customer_users_count",
        )

        signals.post_save.connect(
            handlers.change_email_has_been_requested,
            sender=ChangeEmailRequest,
            dispatch_uid="waldur_core.structure.handlers.change_email_has_been_requested",
        )

        structure_signals.permissions_request_approved.connect(
            handlers.permissions_request_approved,
            sender=PermissionRequest,
            dispatch_uid="waldur_core.structure.handlers.permissions_request_approved",
        )

        signals.post_save.connect(
            handlers.log_access_subnet_save,
            sender=AccessSubnet,
            dispatch_uid="waldur_core.structure.handlers.log_access_subnet_creation_succeeded",
        )

        signals.post_delete.connect(
            handlers.log_access_subnet_deletion_succeeded,
            sender=AccessSubnet,
            dispatch_uid="waldur_core.structure.handlers.log_access_subnet_deletion_succeeded",
        )

        # Project metadata signal handlers
        signals.post_save.connect(
            handlers.create_project_metadata_completion,
            sender=Project,
            dispatch_uid="waldur_core.structure.create_project_metadata_completion",
        )

        signals.post_save.connect(
            handlers.create_existing_projects_completions,
            sender=Customer,
            dispatch_uid="waldur_core.structure.create_existing_projects_completions",
        )

        signals.post_save.connect(
            handlers.delete_project_metadata_completions,
            sender=Customer,
            dispatch_uid="waldur_core.structure.delete_project_metadata_completions",
        )

        signals.post_save.connect(
            handlers.log_project_end_date_change_request_events,
            sender=ProjectEndDateChangeRequest,
            dispatch_uid="waldur_core.structure.log_project_end_date_change_request_events",
        )

        signals.pre_save.connect(
            permission_handlers.stash_customer_slug,
            sender=Customer,
            dispatch_uid="waldur_core.permissions.stash_customer_slug",
        )

        signals.post_save.connect(
            permission_handlers.rename_clones_on_customer_slug_change,
            sender=Customer,
            dispatch_uid="waldur_core.permissions.rename_clones_on_customer_slug_change",
        )

        register_pat_filter(Customer)(managers.pat_filter_customers)
        register_pat_filter(Project)(managers.pat_filter_projects)
        register_pat_filter(AccessSubnet)(managers.pat_filter_access_subnets)
        register_pat_filter(ProjectEndDateChangeRequest)(
            managers.pat_filter_end_date_change_requests
        )

        from waldur_core.core import contributions
        from waldur_core.passkeys import serializers as passkeys_serializers
        from waldur_core.structure import serializers as structure_serializers

        contributions.register(
            structure_serializers.UserSerializer,
            passkeys_serializers.USER_PASSKEYS,
        )

    def _register_digest_providers(self):
        """Auto-discover project digest providers and operator report sections."""
        from django.apps import apps

        for app_config in apps.get_app_configs():
            for module in ("project_digest", "operator_report"):
                module_name = f"{app_config.name}.{module}"
                try:
                    importlib.import_module(module_name)
                except ModuleNotFoundError as e:
                    # Only the app lacking the module is expected; a missing
                    # import inside an existing module must not be swallowed.
                    if e.name != module_name:
                        raise
                except Exception as e:
                    logger.warning("Error loading %s: %s", module_name, e)
