import importlib

from django.test import SimpleTestCase

from waldur_mastermind.marketplace import (
    models as marketplace_models,
)
from waldur_mastermind.marketplace import (
    processors as marketplace_processors,
)
from waldur_mastermind.marketplace.catalog import (
    models as catalog_models,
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
from waldur_mastermind.marketplace.resources import (
    models as resources_models,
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
        self.assertIsNotNone(order_approval.evaluate_auto_approval)
        self.assertIsNotNone(order_flow_description.describe)
        self.assertIsNotNone(order_rules.Source)

    def test_root_view_serializer_filter_and_callback_facades_are_gone(self):
        # Callers import these from the domain module that defines them; a
        # root facade would let new code reach them through the root again.
        for name in ("views", "serializers", "filters", "callbacks"):
            with self.subTest(module=name):
                with self.assertRaises(ModuleNotFoundError):
                    importlib.import_module(f"waldur_mastermind.marketplace.{name}")
