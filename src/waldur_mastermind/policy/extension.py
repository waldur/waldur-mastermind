from waldur_core.configuration.groups import declared_in
from waldur_core.core import WaldurExtension
from waldur_mastermind.policy import settings_groups


class PolicyExtension(WaldurExtension):
    @staticmethod
    def django_app():
        return "waldur_mastermind.policy"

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
        from celery.schedules import crontab

        return {
            # Safety net that re-evaluates every policy 6 times a day (every
            # 4 hours). Evaluation is normally event-driven (invoice-item and
            # credit saves); this periodic sweep bounds how long a policy can
            # stay stale if an async evaluation was ever dropped.
            "check-polices": {
                "task": "waldur_mastermind.policy.check_polices",
                "schedule": crontab(minute=0, hour="*/4"),
                "args": (),
            },
            "cleanup-slurm-evaluation-logs": {
                "task": "waldur_mastermind.policy.cleanup_slurm_evaluation_logs",
                "schedule": crontab(hour=3, minute=0),
                "args": (),
            },
            "cleanup-slurm-command-history": {
                "task": "waldur_mastermind.policy.cleanup_slurm_command_history",
                "schedule": crontab(hour=3, minute=15),
                "args": (),
            },
            "reset-slurm-policy-periods": {
                "task": "waldur_mastermind.policy.reset_slurm_policies_on_period_boundary",
                "schedule": crontab(hour=1, minute=0),
                "args": (),
            },
            "sync-slurm-periodic-settings": {
                "task": "waldur_mastermind.policy.sync_slurm_periodic_settings",
                "schedule": crontab(minute="*/10"),
                "args": (),
            },
        }
