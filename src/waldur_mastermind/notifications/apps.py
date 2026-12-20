from django.apps import AppConfig
from django.db.models import signals


class NotificationsConfig(AppConfig):
    name = "waldur_mastermind.notifications"
    verbose_name = "Notifications"

    def ready(self):
        from waldur_core.core import contributions
        from waldur_mastermind.marketplace.maintenance import (
            models as maintenance_models,
        )
        from waldur_mastermind.notifications import maintenance_handlers
        from waldur_mastermind.notifications.serializers import (
            AdminAnnouncementSerializer,
        )

        signals.post_save.connect(
            maintenance_handlers.manage_maintenance_admin_announcements,
            sender=maintenance_models.MaintenanceAnnouncement,
            dispatch_uid="waldur_mastermind.notifications.manage_maintenance_admin_announcements",
        )
        signals.post_save.connect(
            maintenance_handlers.update_maintenance_announcement_on_offering_change,
            sender=maintenance_models.MaintenanceAnnouncementOffering,
            dispatch_uid="waldur_mastermind.notifications.update_maintenance_announcement_on_offering_change",
        )
        signals.post_delete.connect(
            maintenance_handlers.update_maintenance_announcement_on_offering_change,
            sender=maintenance_models.MaintenanceAnnouncementOffering,
            dispatch_uid="waldur_mastermind.notifications.update_maintenance_announcement_on_offering_delete",
        )
        signals.pre_delete.connect(
            maintenance_handlers.cleanup_admin_announcement_on_maintenance_deletion,
            sender=maintenance_models.MaintenanceAnnouncement,
            dispatch_uid="waldur_mastermind.notifications.cleanup_admin_announcement_on_maintenance_deletion",
        )
        contributions.register(
            AdminAnnouncementSerializer,
            maintenance_handlers.ANNOUNCEMENT_MAINTENANCE,
            subclasses=False,
        )
