from datetime import timedelta

from waldur_core.core import WaldurExtension


class InfosystemExtension(WaldurExtension):
    class Settings:
        WALDUR_INFOSYSTEM = {
            # How long a DR service may stay silent before an abort ends its
            # operation at once instead of waiting for it to stop.
            "DR_ABORT_SILENCE": timedelta(minutes=30),
            # How long a DR service may stay silent before the watchdog fails
            # its operation.
            "DR_STALE_AFTER": timedelta(hours=6),
            # Whether a package store may live on a loopback or link-local
            # address, such as an S3 service beside a development stack.
            "DR_STORE_ALLOW_LOCAL_ENDPOINTS": False,
        }

    @staticmethod
    def django_app():
        return "waldur_mastermind.infosystem"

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
            "infosystem-reevaluate-bindings": {
                "task": "waldur_mastermind.infosystem.reevaluate_bindings",
                "schedule": timedelta(days=1),
                "args": (),
            },
            "infosystem-check-dr-rpo": {
                "task": "waldur_mastermind.infosystem.check_dr_rpo",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "infosystem-check-dr-gate-timeouts": {
                "task": "waldur_mastermind.infosystem.check_dr_gate_timeouts",
                "schedule": timedelta(minutes=5),
                "args": (),
            },
            "infosystem-fail-stale-dr-operations": {
                "task": "waldur_mastermind.infosystem.fail_stale_dr_operations",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            # validation.SCHEDULE_INTERVAL: change the two together.
            "infosystem-schedule-dr-validations": {
                "task": "waldur_mastermind.infosystem.schedule_dr_validations",
                "schedule": timedelta(hours=1),
                "args": (),
            },
        }
