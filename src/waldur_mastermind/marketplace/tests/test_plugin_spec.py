from unittest import mock

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase
from rest_framework import serializers

from waldur_core.core.executors import BaseExecutor
from waldur_mastermind.marketplace import plugins
from waldur_mastermind.marketplace.catalog.serializers import (
    MergedPluginOptionsSerializer,
    MergedSecretOptionsSerializer,
)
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
        self.assertEqual(
            self.manager.get_synced_offering_fields(offering_type), frozenset()
        )
        self.assertEqual(
            self.manager.get_local_plugin_options(offering_type), frozenset()
        )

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

    def test_plugin_options_serializers_are_collected_and_deduplicated(self):
        class SliceA(serializers.Serializer):
            opt_a = serializers.BooleanField(required=False)

        class SliceB(serializers.Serializer):
            opt_b = serializers.CharField(required=False)

        self.manager.register(
            plugins.PluginSpec(
                offering_type="Test.A1", plugin_options_serializer=SliceA
            )
        )
        self.manager.register(
            plugins.PluginSpec(
                offering_type="Test.A2", plugin_options_serializer=SliceA
            )
        )
        self.manager.register_plugin_options(SliceB)
        self.manager.register_plugin_options(SliceB)

        self.assertEqual(
            self.manager.get_plugin_options_serializers(), (SliceA, SliceB)
        )

    def test_invalid_plugin_options_serializer_is_rejected(self):
        with self.assertRaises(TypeError):
            self.manager.register(
                plugins.PluginSpec(
                    offering_type="Test.Bad",
                    plugin_options_serializer=dict,  # type: ignore[arg-type]
                )
            )
        with self.assertRaises(TypeError):
            self.manager.register_plugin_options("not-a-serializer")  # type: ignore[arg-type]

    def test_secret_options_serializers_are_collected_and_deduplicated(self):
        class SecretSliceA(serializers.Serializer):
            secret_a = serializers.CharField(required=False)

        class SecretSliceB(serializers.Serializer):
            secret_b = serializers.CharField(required=False)

        self.manager.register(
            plugins.PluginSpec(
                offering_type="Test.A1", secret_options_serializer=SecretSliceA
            )
        )
        self.manager.register(
            plugins.PluginSpec(
                offering_type="Test.A2", secret_options_serializer=SecretSliceA
            )
        )
        self.manager.register_secret_options(SecretSliceB)
        self.manager.register_secret_options(SecretSliceB)

        self.assertEqual(
            self.manager.get_secret_options_serializers(),
            (SecretSliceA, SecretSliceB),
        )

    def test_invalid_secret_options_serializer_is_rejected(self):
        with self.assertRaises(TypeError):
            self.manager.register(
                plugins.PluginSpec(
                    offering_type="Test.Bad",
                    secret_options_serializer=dict,  # type: ignore[arg-type]
                )
            )
        with self.assertRaises(TypeError):
            self.manager.register_secret_options("not-a-serializer")  # type: ignore[arg-type]


class MergedPluginOptionsRegistryTest(SimpleTestCase):
    def test_merged_serializer_includes_registered_plugin_fields_and_validators(self):
        class CustomPluginOptionsSerializer(serializers.Serializer):
            custom_plugin_flag = serializers.BooleanField(required=False)
            custom_plugin_tag = serializers.CharField(required=False)

            def validate_custom_plugin_tag(self, value):
                if value == "forbidden":
                    raise serializers.ValidationError("Tag is forbidden.")
                return value.upper()

            def validate(self, attrs):
                if attrs.get("custom_plugin_flag") and not attrs.get(
                    "custom_plugin_tag"
                ):
                    raise serializers.ValidationError(
                        "custom_plugin_tag is required when custom_plugin_flag is set."
                    )
                return attrs

        test_manager = plugins.PluginManager()
        test_manager.register(
            plugins.PluginSpec(
                offering_type="Test.Custom",
                plugin_options_serializer=CustomPluginOptionsSerializer,
            )
        )

        with mock.patch(
            "waldur_mastermind.marketplace.catalog.serializers.manager", test_manager
        ):
            serializer = MergedPluginOptionsSerializer(
                data={"custom_plugin_flag": True, "custom_plugin_tag": "ok"}
            )
            self.assertTrue(serializer.is_valid(), serializer.errors)
            self.assertEqual(serializer.validated_data["custom_plugin_tag"], "OK")

            bad_field = MergedPluginOptionsSerializer(
                data={"custom_plugin_tag": "forbidden"}
            )
            self.assertFalse(bad_field.is_valid())
            self.assertIn("custom_plugin_tag", bad_field.errors)

            bad_obj = MergedPluginOptionsSerializer(data={"custom_plugin_flag": True})
            self.assertFalse(bad_obj.is_valid())
            self.assertIn("non_field_errors", bad_obj.errors)

    def test_duplicate_plugin_option_field_name_raises_improperly_configured(self):
        class CollidingOptionsSerializer(serializers.Serializer):
            releases_enabled = serializers.BooleanField(required=False)

        test_manager = plugins.PluginManager()
        test_manager.register_plugin_options(CollidingOptionsSerializer)

        with mock.patch(
            "waldur_mastermind.marketplace.catalog.serializers.manager", test_manager
        ):
            with self.assertRaises(ImproperlyConfigured):
                MergedPluginOptionsSerializer().get_fields()


class MergedSecretOptionsRegistryTest(SimpleTestCase):
    def test_merged_serializer_includes_registered_secret_fields_and_validators(self):
        class CustomSecretOptionsSerializer(serializers.Serializer):
            custom_secret_flag = serializers.BooleanField(required=False)
            custom_secret_token = serializers.CharField(required=False)

            def validate_custom_secret_token(self, value):
                if value == "forbidden":
                    raise serializers.ValidationError("Token is forbidden.")
                return value.strip()

            def validate(self, attrs):
                if attrs.get("custom_secret_flag") and not attrs.get(
                    "custom_secret_token"
                ):
                    raise serializers.ValidationError(
                        "custom_secret_token is required when custom_secret_flag is set."
                    )
                return attrs

        test_manager = plugins.PluginManager()
        test_manager.register(
            plugins.PluginSpec(
                offering_type="Test.Custom",
                secret_options_serializer=CustomSecretOptionsSerializer,
            )
        )

        with mock.patch(
            "waldur_mastermind.marketplace.catalog.serializers.manager", test_manager
        ):
            serializer = MergedSecretOptionsSerializer(
                data={"custom_secret_flag": True, "custom_secret_token": "  ok  "}
            )
            self.assertTrue(serializer.is_valid(), serializer.errors)
            self.assertEqual(serializer.validated_data["custom_secret_token"], "ok")

            bad_field = MergedSecretOptionsSerializer(
                data={"custom_secret_token": "forbidden"}
            )
            self.assertFalse(bad_field.is_valid())
            self.assertIn("custom_secret_token", bad_field.errors)

            bad_obj = MergedSecretOptionsSerializer(data={"custom_secret_flag": True})
            self.assertFalse(bad_obj.is_valid())
            self.assertIn("non_field_errors", bad_obj.errors)

    def test_shared_secret_option_field_keeps_first_definition(self):
        class FirstSlice(serializers.Serializer):
            shared_uuid = serializers.CharField(required=False, help_text="first")

        class SecondSlice(serializers.Serializer):
            shared_uuid = serializers.CharField(required=False, help_text="second")

        test_manager = plugins.PluginManager()
        test_manager.register_secret_options(FirstSlice)
        test_manager.register_secret_options(SecondSlice)

        with mock.patch(
            "waldur_mastermind.marketplace.catalog.serializers.manager", test_manager
        ):
            fields = MergedSecretOptionsSerializer().get_fields()
            self.assertEqual(fields["shared_uuid"].help_text, "first")

    def test_incompatible_duplicate_secret_option_field_raises(self):
        from django.core.exceptions import ImproperlyConfigured

        class FirstSlice(serializers.Serializer):
            shared_key = serializers.CharField(required=False)

        class SecondSlice(serializers.Serializer):
            shared_key = serializers.IntegerField(required=False)

        test_manager = plugins.PluginManager()
        test_manager.register_secret_options(FirstSlice)
        test_manager.register_secret_options(SecondSlice)

        with mock.patch(
            "waldur_mastermind.marketplace.catalog.serializers.manager", test_manager
        ):
            with self.assertRaises(ImproperlyConfigured):
                MergedSecretOptionsSerializer().get_fields()

    def test_slice_validation_collects_all_field_errors_and_forwards_instance_partial(
        self,
    ):
        observed: dict[str, object] = {}

        class MultiFieldSlice(serializers.Serializer):
            slice_a = serializers.CharField(required=False)
            slice_b = serializers.CharField(required=False)

            def validate_slice_a(self, value):
                if value == "bad":
                    raise serializers.ValidationError("bad a")
                return value

            def validate_slice_b(self, value):
                if value == "bad":
                    raise serializers.ValidationError("bad b")
                return value

            def validate(self, attrs):
                observed["instance"] = self.instance
                observed["partial"] = self.partial
                return attrs

        test_manager = plugins.PluginManager()
        test_manager.register_secret_options(MultiFieldSlice)

        with mock.patch(
            "waldur_mastermind.marketplace.catalog.serializers.manager", test_manager
        ):
            bad = MergedSecretOptionsSerializer(
                data={"slice_a": "bad", "slice_b": "bad"}
            )
            self.assertFalse(bad.is_valid())
            self.assertIn("slice_a", bad.errors)
            self.assertIn("slice_b", bad.errors)

            sentinel = object()
            ok = MergedSecretOptionsSerializer(
                instance=sentinel,
                data={"slice_a": "good"},
                partial=True,
            )
            self.assertTrue(ok.is_valid(), ok.errors)
            self.assertIs(observed["instance"], sentinel)
            self.assertTrue(observed["partial"])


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
                if spec.plugin_options_serializer is not None:
                    self.assertTrue(
                        issubclass(
                            spec.plugin_options_serializer, serializers.Serializer
                        )
                    )
                if spec.secret_options_serializer is not None:
                    self.assertTrue(
                        issubclass(
                            spec.secret_options_serializer, serializers.Serializer
                        )
                    )
                for component in spec.components:
                    self.assertIsInstance(component, plugins.Component)
                self.assertIsInstance(
                    plugins.manager.get_secret_attributes(offering_type), list
                )
