from django.apps import AppConfig


class InfosystemConfig(AppConfig):
    name = "waldur_mastermind.infosystem"
    verbose_name = "Infosystems"

    def ready(self):
        from waldur_core.structure import models as structure_models
        from waldur_core.structure import signals as structure_signals
        from waldur_mastermind.marketplace import dependents as marketplace_dependents

        from . import dependents, handlers

        marketplace_dependents.register_provider(dependents.provider)

        structure_signals.project_moved.connect(
            handlers.retire_infosystems_of_moved_project,
            sender=structure_models.Project,
            dispatch_uid="waldur_mastermind.infosystem.retire_infosystems_of_moved_project",
        )
