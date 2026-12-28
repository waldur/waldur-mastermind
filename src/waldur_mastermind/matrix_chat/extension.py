from celery.schedules import crontab

from waldur_core.configuration.groups import declared_in
from waldur_core.core import WaldurExtension
from waldur_mastermind.matrix_chat import settings_groups


class MatrixChatExtension(WaldurExtension):
    @staticmethod
    def django_app():
        return "waldur_mastermind.matrix_chat"

    @staticmethod
    def settings_groups():
        return declared_in(settings_groups)

    @staticmethod
    def is_assembly():
        return True

    @staticmethod
    def django_urls():
        from .urls import urlpatterns

        return urlpatterns

    @staticmethod
    def rest_urls():
        from .urls import register_in

        return register_in

    @staticmethod
    def celery_tasks():
        return {
            "waldur-matrix-chat-periodic-history-export": {
                "task": "waldur_mastermind.matrix_chat.periodic_history_export",
                "schedule": crontab(minute=0, hour=2),
                "args": (),
            },
            "waldur-matrix-chat-prune-web-devices": {
                "task": "waldur_mastermind.matrix_chat.prune_all_web_devices",
                "schedule": crontab(minute=45, hour=3),
                "args": (),
            },
            "waldur-matrix-chat-cleanup-outbox-messages": {
                "task": "waldur_mastermind.matrix_chat.cleanup_old_outbox_messages",
                "schedule": crontab(minute=20, hour=3),
                "args": (),
            },
            "waldur-matrix-chat-cleanup-appservice-transactions": {
                "task": "waldur_mastermind.matrix_chat.cleanup_old_appservice_transactions",
                "schedule": crontab(minute=15, hour=3),
                "args": (),
            },
            "waldur-matrix-chat-scrub-expired-temporary-passwords": {
                "task": "waldur_mastermind.matrix_chat.scrub_expired_temporary_passwords",
                "schedule": crontab(minute="*/10"),
                "args": (),
            },
            "waldur-matrix-chat-cleanup-expired-ticket-drafts": {
                "task": "waldur_mastermind.matrix_chat.cleanup_expired_ticket_drafts",
                "schedule": crontab(minute="*/5"),
                "args": (),
            },
            "waldur-matrix-chat-cleanup-old-history-exports": {
                "task": "waldur_mastermind.matrix_chat.cleanup_old_history_exports",
                "schedule": crontab(minute=30, hour=3),
                "args": (),
            },
            "waldur-matrix-chat-send-chat-mail": {
                "task": "waldur_mastermind.matrix_chat.send_chat_mail",
                "schedule": crontab(minute="*/5"),
                "args": (),
            },
            "waldur-matrix-chat-cleanup-old-chat-asks": {
                "task": "waldur_mastermind.matrix_chat.cleanup_old_chat_asks",
                "schedule": crontab(minute=40, hour=3),
                "args": (),
            },
        }
