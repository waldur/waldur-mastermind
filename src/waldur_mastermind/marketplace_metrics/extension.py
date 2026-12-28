from waldur_core.configuration.groups import declared_in
from waldur_core.core import WaldurExtension
from waldur_mastermind.marketplace_metrics import settings_groups


class MarketplaceMetricsExtension(WaldurExtension):
    @staticmethod
    def settings_groups():
        return declared_in(settings_groups)

    @staticmethod
    def django_app():
        return "waldur_mastermind.marketplace_metrics"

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
            # The buckets new points touched; once a day, the whole window.
            "marketplace-metrics-roll-up": {
                "task": "waldur_mastermind.marketplace_metrics.roll_up",
                "schedule": timedelta(minutes=15),
                "args": (),
            },
            "marketplace-metrics-roll-up-window": {
                "task": "waldur_mastermind.marketplace_metrics.roll_up_window",
                "schedule": timedelta(days=1),
                "args": (),
            },
            "marketplace-metrics-enforce-retention": {
                "task": "waldur_mastermind.marketplace_metrics.enforce_retention",
                "schedule": timedelta(days=1),
                "args": (),
            },
            "marketplace-metrics-purge-archived": {
                "task": "waldur_mastermind.marketplace_metrics.purge_archived",
                "schedule": timedelta(days=1),
                "args": (),
            },
        }
