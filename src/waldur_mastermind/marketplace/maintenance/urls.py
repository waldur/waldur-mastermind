from . import views


def register_urls(router):
    router.register(
        r"maintenance-announcements",
        views.MaintenanceAnnouncementViewSet,
        basename="maintenance-announcement",
    )
    router.register(
        r"public-maintenance-announcements",
        views.PublicMaintenanceAnnouncementViewSet,
        basename="public-maintenance-announcement",
    )
    router.register(
        r"maintenance-announcement-offerings",
        views.MaintenanceAnnouncementOfferingViewSet,
        basename="maintenance-announcement-offering",
    )
    router.register(
        r"maintenance-announcements-template",
        views.MaintenanceAnnouncementTemplateViewSet,
        basename="maintenance-announcement-template",
    )
    router.register(
        r"maintenance-announcement-template-offerings",
        views.MaintenanceAnnouncementOfferingTemplateViewSet,
        basename="maintenance-announcement-template-offering",
    )
