from waldur_core.configuration.groups import declared_in
from waldur_core.core import WaldurExtension
from waldur_freeipa import settings_groups


class FreeIPAExtension(WaldurExtension):
    @staticmethod
    def django_app():
        return "waldur_freeipa"

    @staticmethod
    def settings_groups():
        return declared_in(settings_groups)

    @staticmethod
    def rest_urls():
        from .urls import register_in

        return register_in

    @staticmethod
    def celery_tasks():
        from datetime import timedelta

        return {
            "waldur-freeipa-sync-groups": {
                "task": "waldur_freeipa.sync_groups",
                "schedule": timedelta(minutes=10),
                "args": (),
            },
            "waldur-freeipa-sync-names": {
                "task": "waldur_freeipa.sync_names",
                "schedule": timedelta(hours=24),
                "args": (),
            },
        }
