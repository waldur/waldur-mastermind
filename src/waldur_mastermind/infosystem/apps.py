from django.apps import AppConfig
from django.db.models import signals


class InfosystemConfig(AppConfig):
    name = "waldur_mastermind.infosystem"
    verbose_name = "Infosystems"

    def ready(self):
        from waldur_mastermind.marketplace import models as marketplace_models

        from . import handlers

        signals.post_save.connect(
            handlers.update_bindings_on_resource_save,
            sender=marketplace_models.Resource,
            dispatch_uid="waldur_mastermind.infosystem.update_bindings_on_resource_save",
        )
