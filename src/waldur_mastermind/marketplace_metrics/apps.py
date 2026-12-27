from django.apps import AppConfig


class MarketplaceMetricsConfig(AppConfig):
    name = "waldur_mastermind.marketplace_metrics"
    verbose_name = "Marketplace custom metrics"

    def ready(self):
        from django.db.models.signals import post_migrate

        from waldur_core.core import contributions
        from waldur_core.structure import serializers as structure_serializers

        from . import handlers, packs

        post_migrate.connect(
            handlers.create_default_retention_policy,
            sender=self,
            dispatch_uid="waldur_mastermind.marketplace_metrics.create_default_retention_policy",
        )
        post_migrate.connect(
            packs.seed_packs_after_migrate,
            sender=self,
            dispatch_uid="waldur_mastermind.marketplace_metrics.seed_packs",
        )
        contributions.register(
            structure_serializers.ProjectSerializer, handlers.PROJECT_HAS_METRICS
        )
