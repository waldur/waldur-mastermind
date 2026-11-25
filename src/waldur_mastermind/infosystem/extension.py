from waldur_core.core import WaldurExtension


class InfosystemExtension(WaldurExtension):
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
        from datetime import timedelta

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
            "infosystem-schedule-dr-validations": {
                "task": "waldur_mastermind.infosystem.schedule_dr_validations",
                "schedule": timedelta(hours=1),
                "args": (),
            },
        }
