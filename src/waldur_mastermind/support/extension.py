from datetime import timedelta

from waldur_core.configuration.groups import declared_in
from waldur_core.core import WaldurExtension
from waldur_mastermind.support import settings_groups


class SupportExtension(WaldurExtension):
    class Settings:
        SUPPRESS_NOTIFICATION_EMAILS = False
        ISSUE_FEEDBACK_ENABLE = False
        # Measured in days
        ISSUE_FEEDBACK_TOKEN_PERIOD = 7

    @staticmethod
    def django_app():
        return "waldur_mastermind.support"

    @staticmethod
    def settings_groups():
        return declared_in(settings_groups)

    @staticmethod
    def django_urls():
        from .urls import urlpatterns

        return urlpatterns

    @staticmethod
    def rest_urls():
        from .urls import register_in

        return register_in

    @staticmethod
    def is_assembly():
        return True

    @staticmethod
    def celery_tasks():
        return {
            "pull-support-users": {
                "task": "waldur_mastermind.support.pull_support_users",
                "schedule": timedelta(hours=6),
                "args": (),
            },
            "pull-priorities": {
                "task": "waldur_mastermind.support.pull_priorities",
                "schedule": timedelta(hours=24),
                "args": (),
            },
            "sync_request_types": {
                "task": "waldur_mastermind.support.sync_request_types",
                "schedule": timedelta(hours=24),
                "args": (),
            },
            "check-sla-breaches": {
                "task": "waldur_mastermind.support.check_sla_breaches",
                "schedule": timedelta(minutes=15),
                "args": (),
            },
            "check-sla-warnings": {
                "task": "waldur_mastermind.support.check_sla_warnings",
                "schedule": timedelta(minutes=30),
                "args": (),
            },
            "retry-attachment-forwarding": {
                "task": "waldur_mastermind.support.retry_attachment_forwarding",
                "schedule": timedelta(minutes=15),
                "args": (),
            },
        }
