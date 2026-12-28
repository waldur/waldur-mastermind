import datetime

from waldur_core.configuration.groups import declared_in
from waldur_core.core import WaldurExtension
from waldur_mastermind.notifications import settings_groups


class NotificationsExtension(WaldurExtension):
    @staticmethod
    def django_app():
        return "waldur_mastermind.notifications"

    @staticmethod
    def settings_groups():
        return declared_in(settings_groups)

    @staticmethod
    def is_assembly():
        return True

    @staticmethod
    def rest_urls():
        from .urls import register_in

        return register_in

    @staticmethod
    def celery_tasks():
        return {
            "send-scheduled-broadcast-notifications": {
                "task": "waldur_mastermind.notifications.send_scheduled_broadcast_messages",
                "schedule": datetime.timedelta(hours=12),
                "args": (),
            },
        }
