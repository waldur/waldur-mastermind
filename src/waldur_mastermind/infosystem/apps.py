from django.apps import AppConfig
from django.db.models import signals


class InfosystemConfig(AppConfig):
    name = "waldur_mastermind.infosystem"
    verbose_name = "Infosystems"

    def ready(self):
        from waldur_core.permissions.utils import (
            register_role_change_guard,
            register_role_event_describer,
        )
        from waldur_core.structure import models as structure_models
        from waldur_core.structure import signals as structure_signals
        from waldur_mastermind.marketplace import dependents as marketplace_dependents
        from waldur_mastermind.marketplace import models as marketplace_models

        from . import dependents, handlers, models, pat_templates

        marketplace_dependents.register_provider(dependents.provider)
        pat_templates.register_templates()
        register_role_event_describer(
            models.Infosystem, handlers.describe_infosystem_role_event
        )
        register_role_change_guard(handlers.guard_infosystem_role_escalation)
        signals.pre_delete.connect(
            handlers.revoke_roles_on_infosystem_deletion,
            sender=models.Infosystem,
            dispatch_uid="waldur_mastermind.infosystem.revoke_roles_on_infosystem_deletion",
        )

        signals.post_save.connect(
            handlers.update_bindings_on_resource_save,
            sender=marketplace_models.Resource,
            dispatch_uid="waldur_mastermind.infosystem.update_bindings_on_resource_save",
        )
        signals.pre_delete.connect(
            handlers.end_bindings_on_resource_delete,
            sender=marketplace_models.Resource,
            dispatch_uid="waldur_mastermind.infosystem.end_bindings_on_resource_delete",
        )
        structure_signals.project_moved.connect(
            handlers.retire_infosystems_of_moved_project,
            sender=structure_models.Project,
            dispatch_uid="waldur_mastermind.infosystem.retire_infosystems_of_moved_project",
        )
