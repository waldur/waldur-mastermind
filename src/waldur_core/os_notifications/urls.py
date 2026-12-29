from django.urls import path

from waldur_core.os_notifications import views


def register_in(router):
    router.register(
        r"os-notifications/subscriptions",
        views.WebPushSubscriptionViewSet,
        basename="os-notification-subscription",
    )


urlpatterns = [
    path(
        "api/os-notifications/config/",
        views.OsNotificationConfigView.as_view(),
        name="os-notification-config",
    ),
]
