from waldur_core.configuration.groups import declared_in
from waldur_core.core import WaldurExtension
from waldur_mastermind.marketplace_script import settings_groups


class MarketplaceScriptExtension(WaldurExtension):
    @staticmethod
    def django_app():
        return "waldur_mastermind.marketplace_script"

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
        from datetime import timedelta

        return {
            "waldur-marketplace-script-pull-resources": {
                "task": "waldur_marketplace_script.pull_resources",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "waldur-marketplace-script-remove-old-dry-runs": {
                "task": "waldur_marketplace_script.remove_old_dry_runs",
                "schedule": timedelta(days=1),
                "args": (),
            },
            "waldur-marketplace-script-cleanup-orphaned-k8s-resources": {
                "task": "waldur_marketplace_script.cleanup_orphaned_k8s_resources",
                "schedule": timedelta(hours=1),
                "args": (),
            },
        }
