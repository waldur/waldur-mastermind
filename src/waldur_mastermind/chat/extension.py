from waldur_core.configuration.groups import declared_in
from waldur_core.core import WaldurExtension
from waldur_mastermind.chat import settings_groups


class MarketplaceChatExtension(WaldurExtension):
    @staticmethod
    def django_app():
        return "waldur_mastermind.chat"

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
    def django_urls():
        from .urls import urlpatterns

        return urlpatterns

    @staticmethod
    def celery_tasks():
        from celery.schedules import crontab

        return {
            "waldur-chat-reset-daily-token-usage": {
                "task": "waldur_mastermind.chat.reset_daily_token_usage",
                "schedule": crontab(minute=0, hour=0),
                "args": (),
            },
            "waldur-chat-reset-weekly-token-usage": {
                "task": "waldur_mastermind.chat.reset_weekly_token_usage",
                "schedule": crontab(minute=0, hour=0, day_of_week=1),
                "args": (),
            },
            "waldur-chat-reset-monthly-token-usage": {
                "task": "waldur_mastermind.chat.reset_monthly_token_usage",
                "schedule": crontab(minute=0, hour=0, day_of_month=1),
                "args": (),
            },
            "waldur-chat-cleanup-old-sessions": {
                "task": "waldur_mastermind.chat.cleanup_old_chat_sessions",
                "schedule": crontab(minute=0, hour=2),  # 2 AM daily
                "args": (),
            },
            "waldur-chat-cleanup-pending-confirmations": {
                "task": "waldur_mastermind.chat.cleanup_pending_confirmations",
                "schedule": crontab(minute=15, hour=2),  # 2:15 AM daily
                "args": (),
            },
            "waldur-chat-cleanup-anonymous-chat-artifacts": {
                "task": "waldur_mastermind.chat.cleanup_anonymous_chat_artifacts",
                "schedule": crontab(minute=30, hour=2),  # 2:30 AM daily
                "args": (),
            },
            # LLM-as-judge nightly review.
            "waldur-chat-anonymous-review-sessions": {
                "task": "waldur_mastermind.chat.review_completed_sessions",
                "schedule": crontab(minute=0, hour=5),  # 5 AM UTC daily
                "args": (),
            },
        }
