from django.test import SimpleTestCase

from waldur_mastermind.marketplace import (
    filters as marketplace_filters,
)
from waldur_mastermind.marketplace import (
    handlers as marketplace_handlers,
)
from waldur_mastermind.marketplace import (
    models as marketplace_models,
)
from waldur_mastermind.marketplace import (
    serializers as marketplace_serializers,
)
from waldur_mastermind.marketplace import (
    tasks as marketplace_tasks,
)
from waldur_mastermind.marketplace import (
    views as marketplace_views,
)
from waldur_mastermind.marketplace.site_agent import (
    agent_configuration,
    agent_import_serializers,
    consistency,
)
from waldur_mastermind.marketplace.site_agent import (
    filters as site_agent_filters,
)
from waldur_mastermind.marketplace.site_agent import (
    models as site_agent_models,
)
from waldur_mastermind.marketplace.site_agent import (
    serializers as site_agent_serializers,
)
from waldur_mastermind.marketplace.site_agent import (
    views as site_agent_views,
)
from waldur_mastermind.marketplace.usage import (
    daily_usage,
    derived_limits,
)
from waldur_mastermind.marketplace.usage import (
    filters as usage_filters,
)
from waldur_mastermind.marketplace.usage import (
    handlers as usage_handlers,
)
from waldur_mastermind.marketplace.usage import (
    models as usage_models,
)
from waldur_mastermind.marketplace.usage import (
    serializers as usage_serializers,
)
from waldur_mastermind.marketplace.usage import (
    tasks as usage_tasks,
)
from waldur_mastermind.marketplace.usage import (
    views as usage_views,
)


class UsageAndSiteAgentDomainTest(SimpleTestCase):
    def test_usage_models_keep_marketplace_app_label_and_reexports(self):
        for name in (
            "CategoryComponentUsage",
            "ComponentQuota",
            "ComponentUsage",
            "ComponentDailyUsage",
            "ComponentUsagePollRecord",
            "ComponentUserUsage",
            "ComponentUserUsageLimit",
            "ComponentUsageMonthly",
        ):
            model = getattr(usage_models, name)
            self.assertEqual(model._meta.app_label, "marketplace")
            self.assertIs(getattr(marketplace_models, name), model)

        self.assertIsNotNone(daily_usage.has_daily_usage)
        self.assertIsNotNone(derived_limits.compute_derived_limits)

    def test_site_agent_models_keep_marketplace_app_label_and_reexports(self):
        for name in (
            "IntegrationStatus",
            "BackendResource",
            "BackendResourceRequest",
        ):
            model = getattr(site_agent_models, name)
            self.assertEqual(model._meta.app_label, "marketplace")
            self.assertIs(getattr(marketplace_models, name), model)

        self.assertIsNotNone(agent_configuration.get_plugins)
        self.assertIsNotNone(agent_import_serializers.COMPARED_COMPONENT_FIELDS)
        self.assertIsNotNone(consistency.check_offering)

    def test_filters_serializers_views_handlers_and_tasks_reexported(self):
        self.assertIs(
            marketplace_filters.ComponentUsageFilter,
            usage_filters.ComponentUsageFilter,
        )
        self.assertIs(
            marketplace_filters.IntegrationStatusFilter,
            site_agent_filters.IntegrationStatusFilter,
        )
        self.assertIs(
            marketplace_serializers.ComponentUsageCreateSerializer,
            usage_serializers.ComponentUsageCreateSerializer,
        )
        self.assertIs(
            marketplace_serializers.SiteAgentConfigGenerationSerializer,
            site_agent_serializers.SiteAgentConfigGenerationSerializer,
        )
        self.assertIs(
            marketplace_views.ComponentUsageViewSet,
            usage_views.ComponentUsageViewSet,
        )
        self.assertIs(
            marketplace_views.BackendResourceViewSet,
            site_agent_views.BackendResourceViewSet,
        )
        self.assertIs(
            marketplace_handlers.sync_current_usages_from_component_usage,
            usage_handlers.sync_current_usages_from_component_usage,
        )
        self.assertIs(
            marketplace_tasks.calculate_usage_for_current_month,
            usage_tasks.calculate_usage_for_current_month,
        )
        self.assertEqual(
            usage_tasks.calculate_usage_for_current_month.name,
            "waldur_mastermind.marketplace.calculate_usage_for_current_month",
        )
        self.assertEqual(
            usage_tasks.evaluate_usage_limit_restriction_task.name,
            "waldur_mastermind.marketplace.evaluate_usage_limit_restriction",
        )
        self.assertEqual(
            usage_tasks.cleanup_usage_poll_records.name,
            "waldur_mastermind.marketplace.cleanup_usage_poll_records",
        )
