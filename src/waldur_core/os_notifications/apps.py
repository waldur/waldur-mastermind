from django.apps import AppConfig
from django.db.models import signals


class OsNotificationsConfig(AppConfig):
    name = "waldur_core.os_notifications"
    verbose_name = "OS notifications"

    def ready(self):
        from waldur_core.core.models import User
        from waldur_core.os_notifications import handlers

        signals.post_save.connect(
            handlers.delete_subscriptions_on_deactivation,
            sender=User,
            dispatch_uid="waldur_core.os_notifications.handlers.delete_subscriptions_on_deactivation",
        )
