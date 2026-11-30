from django.test import SimpleTestCase

from waldur_mastermind.marketplace import (
    callbacks as marketplace_callbacks,
)
from waldur_mastermind.marketplace import (
    filters as marketplace_filters,
)
from waldur_mastermind.marketplace import (
    models as marketplace_models,
)
from waldur_mastermind.marketplace import (
    processors as marketplace_processors,
)
from waldur_mastermind.marketplace import (
    serializers as marketplace_serializers,
)
from waldur_mastermind.marketplace import (
    views as marketplace_views,
)
from waldur_mastermind.marketplace.catalog import (
    filters as catalog_filters,
)
from waldur_mastermind.marketplace.catalog import (
    models as catalog_models,
)
from waldur_mastermind.marketplace.catalog import (
    serializers as catalog_serializers,
)
from waldur_mastermind.marketplace.catalog import (
    views as catalog_views,
)
from waldur_mastermind.marketplace.orders import (
    callbacks as orders_callbacks,
)
from waldur_mastermind.marketplace.orders import (
    filters as orders_filters,
)
from waldur_mastermind.marketplace.orders import (
    models as orders_models,
)
from waldur_mastermind.marketplace.orders import (
    order_approval,
    order_flow_description,
    order_rules,
)
from waldur_mastermind.marketplace.orders import (
    processors as orders_processors,
)
from waldur_mastermind.marketplace.orders import (
    serializers as orders_serializers,
)
from waldur_mastermind.marketplace.orders import (
    views as orders_views,
)
from waldur_mastermind.marketplace.resources import (
    filters as resources_filters,
)
from waldur_mastermind.marketplace.resources import (
    models as resources_models,
)
from waldur_mastermind.marketplace.resources import (
    serializers as resources_serializers,
)
from waldur_mastermind.marketplace.resources import (
    views as resources_views,
)


class CoreDomainsTest(SimpleTestCase):
    def test_catalog_models_keep_marketplace_app_label_and_reexports(self):
        for name in (
            "ServiceProvider",
            "Category",
            "CategoryGroup",
            "OfferingGroup",
            "Section",
            "Attribute",
            "AttributeOption",
            "Offering",
            "OfferingComponent",
            "Plan",
            "PlanComponent",
            "OfferingProfile",
            "UserOfferingConsent",
            "OfferingTermsOfService",
            "OfferingUserAttributeConfig",
            "OfferingFile",
            "Screenshot",
            "Tag",
            "OfferingAccessSubnet",
            "OfferingAccessEndpoint",
        ):
            model = getattr(catalog_models, name)
            self.assertEqual(model._meta.app_label, "marketplace")
            self.assertIs(getattr(marketplace_models, name), model)

    def test_resources_models_keep_marketplace_app_label_and_reexports(self):
        for name in (
            "Resource",
            "ResourcePlanPeriod",
            "ResourceAccessEndpoint",
            "ResourceLimitChangeRequest",
            "ResourceEndDateChangeRequest",
        ):
            model = getattr(resources_models, name)
            self.assertEqual(model._meta.app_label, "marketplace")
            self.assertIs(getattr(marketplace_models, name), model)

    def test_orders_models_and_services_keep_app_label_and_reexports(self):
        for name in ("Order", "ProjectOrderAutoApproval"):
            model = getattr(orders_models, name)
            self.assertEqual(model._meta.app_label, "marketplace")
            self.assertIs(getattr(marketplace_models, name), model)

        self.assertIs(
            marketplace_processors.BasicCreateResourceProcessor,
            orders_processors.BasicCreateResourceProcessor,
        )
        self.assertIs(
            marketplace_callbacks.resource_creation_succeeded,
            orders_callbacks.resource_creation_succeeded,
        )
        self.assertIsNotNone(order_approval.evaluate_auto_approval)
        self.assertIsNotNone(order_flow_description.describe)
        self.assertIsNotNone(order_rules.Source)

    def test_filters_serializers_and_views_reexported(self):
        self.assertIs(
            marketplace_filters.OfferingFilter, catalog_filters.OfferingFilter
        )
        self.assertIs(
            marketplace_filters.ResourceFilter, resources_filters.ResourceFilter
        )
        self.assertIs(marketplace_filters.OrderFilter, orders_filters.OrderFilter)
        self.assertIs(
            marketplace_serializers.ProviderOfferingDetailsSerializer,
            catalog_serializers.ProviderOfferingDetailsSerializer,
        )
        self.assertIs(
            marketplace_serializers.ResourceSerializer,
            resources_serializers.ResourceSerializer,
        )
        self.assertIs(
            marketplace_serializers.OrderDetailsSerializer,
            orders_serializers.OrderDetailsSerializer,
        )
        self.assertIs(
            marketplace_views.ProviderOfferingViewSet,
            catalog_views.ProviderOfferingViewSet,
        )
        self.assertIs(
            marketplace_views.ConsumerResourceViewSet,
            resources_views.ConsumerResourceViewSet,
        )
        self.assertIs(marketplace_views.OrderViewSet, orders_views.OrderViewSet)
