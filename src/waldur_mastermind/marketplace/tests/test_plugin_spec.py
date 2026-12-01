from django.test import SimpleTestCase

from waldur_core.core.executors import BaseExecutor
from waldur_mastermind.marketplace import plugins
from waldur_mastermind.marketplace.orders.processors import BaseOrderProcessor


class PluginSpecRegistrationTest(SimpleTestCase):
    def setUp(self):
        self.manager = plugins.PluginManager()

    def test_register_takes_a_spec_not_keywords(self):
        with self.assertRaises(TypeError):
            self.manager.register("Test.Dummy")  # type: ignore[arg-type]

    def test_misspelt_capability_is_rejected(self):
        # Keywords used to land in a dict that nothing read, so a typo
        # silently left the capability at its default.
        with self.assertRaises(TypeError):
            plugins.PluginSpec(  # type: ignore[call-arg]
                offering_type="Test.Dummy", can_terminate=True
            )

    def test_unregistered_type_gets_the_defaults(self):
        offering_type = "Test.Unregistered"
        self.assertIsNone(self.manager.get_service_type(offering_type))
        self.assertEqual(self.manager.get_components(offering_type), [])
        self.assertEqual(self.manager.get_secret_attributes(offering_type), [])
        self.assertEqual(self.manager.get_available_limits(offering_type), [])
        self.assertIsNone(
            self.manager.get_processor(offering_type, "create_resource_processor")
        )
        self.assertIsNone(self.manager.get_resource_model(offering_type))
        self.assertFalse(self.manager.can_cancel_order(offering_type))
        self.assertFalse(self.manager.can_update_limits(offering_type))
        self.assertFalse(self.manager.can_import_resource(offering_type))
        self.assertFalse(self.manager.supports_order_retry(offering_type))
        self.assertTrue(self.manager.can_manage_plans(offering_type))
        self.assertTrue(self.manager.can_manage_offering_components(offering_type))

    def test_later_registration_replaces_the_earlier_one(self):
        self.manager.register(
            plugins.PluginSpec(offering_type="Test.Dummy", can_update_limits=True)
        )
        self.manager.register(plugins.PluginSpec(offering_type="Test.Dummy"))
        self.assertFalse(self.manager.can_update_limits("Test.Dummy"))

    def test_callable_secret_attributes_are_evaluated_on_lookup(self):
        names = ["password"]
        self.manager.register(
            plugins.PluginSpec(
                offering_type="Test.Dummy", secret_attributes=lambda: names
            )
        )
        self.assertEqual(self.manager.get_secret_attributes("Test.Dummy"), ["password"])
        names.append("token")
        self.assertEqual(
            self.manager.get_secret_attributes("Test.Dummy"), ["password", "token"]
        )

    def test_resource_actions_are_collected_from_every_plugin(self):
        self.manager.register(
            plugins.PluginSpec(
                offering_type="Test.A", get_available_resource_actions=lambda r: ["a"]
            )
        )
        self.manager.register(
            plugins.PluginSpec(
                offering_type="Test.B", get_available_resource_actions=lambda r: ["b"]
            )
        )
        self.assertEqual(
            self.manager.get_available_resource_actions(resource=None), ["a", "b"]
        )


class InstalledPluginsHonourTheSpecTest(SimpleTestCase):
    """Annotations are not checked at runtime; this checks the installed plugins."""

    def test_every_registered_plugin_declares_well_typed_capabilities(self):
        self.assertTrue(plugins.manager.backends)
        for offering_type, spec in plugins.manager.backends.items():
            with self.subTest(offering_type=offering_type):
                self.assertIsInstance(spec, plugins.PluginSpec)
                self.assertEqual(spec.offering_type, offering_type)
                for processor_type in (
                    "create_resource_processor",
                    "update_resource_processor",
                    "delete_resource_processor",
                ):
                    processor = getattr(spec, processor_type)
                    if processor is not None:
                        self.assertTrue(issubclass(processor, BaseOrderProcessor))
                if spec.pull_resource_executor is not None:
                    self.assertTrue(
                        issubclass(spec.pull_resource_executor, BaseExecutor)
                    )
                for component in spec.components:
                    self.assertIsInstance(component, plugins.Component)
                self.assertIsInstance(
                    plugins.manager.get_secret_attributes(offering_type), list
                )
