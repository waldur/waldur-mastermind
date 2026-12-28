import datetime

from waldur_core.configuration.groups import declared_in
from waldur_core.core import WaldurExtension
from waldur_mastermind.feedback import settings_groups


class FeedbackExtension(WaldurExtension):
    @staticmethod
    def django_app():
        return "waldur_mastermind.feedback"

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
            "expire-feedback-requests": {
                "task": "waldur_mastermind.feedback.expire_requests",
                "schedule": datetime.timedelta(hours=1),
                "args": (),
            },
            "delete-old-feedback-screenshots": {
                "task": "waldur_mastermind.feedback.delete_old_screenshots",
                "schedule": datetime.timedelta(days=1),
                "args": (),
            },
        }
