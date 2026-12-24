import datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase
from django.utils import formats
from rest_framework import serializers

from waldur_core.core.tests.helpers import present
from waldur_mastermind.common.cidr import CIDR_POLICY_KEYS, CidrOptionPolicySerializer
from waldur_mastermind.common.ipsec import IPSEC_POLICY_KEYS, IpsecPolicySerializer
from waldur_mastermind.common.secrets import SECRET_POLICY_KEYS, SecretPolicySerializer
from waldur_mastermind.common.serializers import StringListSerializer
from waldur_mastermind.marketplace import option_registry as option_types
from waldur_mastermind.marketplace.catalog.serializers import (
    OptionFieldSerializer,
    option_default_configs_serializer,
)
from waldur_mastermind.marketplace.option_registry import (
    OptionSchema,
    get_hidden_options,
    validate_options,
)
from waldur_mastermind.marketplace.option_registry import registry as registry_module
from waldur_mastermind.marketplace_k8s.serializers import (
    K8sDefaultConfigurationSerializer,
)

# The type enum of an offering's option definitions in the API, in its order.
API_TYPE_ENUM = (
    "boolean",
    "integer",
    "money",
    "string",
    "text",
    "html_text",
    "select_string",
    "select_string_multi",
    "select_openstack_tenant",
    "select_multiple_openstack_tenants",
    "select_openstack_instance",
    "select_multiple_openstack_instances",
    "resource_reference",
    "date",
    "time",
    "conditional_cascade",
    "component_multiplier",
    "component_formula",
    "component_sum",
    "k8s_cluster_config",
    "k8s_egress_rules",
    "storage_folder_manager",
    "cidr",
    "ipsec_vpn_config",
    "secret",
    "release",
)


class BuiltinOptionTypesTest(SimpleTestCase):
    def test_declarable_types_are_the_api_enum_in_its_order(self):
        self.assertEqual(option_types.declarable_names(), API_TYPE_ENUM)
        self.assertEqual(
            tuple(cast(Any, OptionFieldSerializer().fields["type"]).choices),
            API_TYPE_ENUM,
        )

    def test_legacy_type_is_checked_but_not_offered(self):
        self.assertIn("select_multiple_emails", option_types.names())
        self.assertNotIn("select_multiple_emails", option_types.declarable_names())

    def test_capabilities(self):
        def having(attribute):
            return set(option_types.names(lambda t: getattr(t, attribute)))

        self.assertEqual(having("accepts_pattern"), {"string", "text"})
        self.assertEqual(having("accepts_transform"), {"string", "text"})
        self.assertEqual(
            having("can_be_unique"), {"string", "text", "integer", "select_string"}
        )
        self.assertEqual(
            having("controls_visibility"),
            {"boolean", "select_string", "select_string_multi"},
        )
        self.assertEqual(
            having("stores_cleaned"),
            {
                "k8s_cluster_config",
                "k8s_egress_rules",
                "cidr",
                "ipsec_vpn_config",
                "resource_reference",
            },
        )
        self.assertEqual(
            set(option_types.names(lambda t: not t.takes_input)), {"component_sum"}
        )
        self.assertEqual(
            set(option_types.names(lambda t: not t.stored_with_values)),
            {"component_sum", "secret"},
        )
        self.assertEqual(having("comparable"), {"integer", "money"})
        self.assertEqual(having("is_quantity"), {"integer"})
        self.assertEqual(having("sensitive"), {"secret"})
        self.assertEqual(
            set(option_types.names(lambda t: t.value_when_missing is not None)),
            {"boolean"},
        )
        self.assertIs(option_types.by_name("boolean").value_when_missing, False)
        self.assertEqual(
            option_types.by_name("k8s_cluster_config").visible_if_keys,
            ("install_longhorn", "topology"),
        )
        self.assertEqual(option_types.by_name("cidr").policy_keys, CIDR_POLICY_KEYS)
        self.assertEqual(
            option_types.by_name("ipsec_vpn_config").policy_keys, IPSEC_POLICY_KEYS
        )
        self.assertEqual(option_types.by_name("secret").policy_keys, SECRET_POLICY_KEYS)

    def test_undeclared_type_is_checked_as_a_string(self):
        option_type = option_types.by_name("no_such_type")
        self.assertIsNone(option_types.get("no_such_type"))
        self.assertIs(option_type.value_field, serializers.CharField)
        self.assertFalse(option_type.accepts_pattern)
        self.assertEqual(
            validate_options({"x": {"type": "no_such_type"}}, {"x": "value"}),
            {"x": "value"},
        )

    def test_non_input_value_is_dropped(self):
        self.assertEqual(
            validate_options(
                {"total": {"type": "component_sum"}, "name": {"type": "string"}},
                {"total": 5, "name": "a"},
            ),
            {"name": "a"},
        )

    def test_required_option_with_default_may_be_left_out(self):
        # DRF refuses a field built with both required and default; the
        # default stands in for a missing value, which is not stored.
        options = {
            "limit": {
                "type": "integer",
                "required": True,
                "default": 100,
                "min": 1,
                "max": 10000,
            }
        }
        self.assertEqual(validate_options(options, {"limit": 111}), {"limit": 111})
        self.assertEqual(validate_options(options, {}), {})

    def test_required_option_without_default_must_be_given(self):
        options = {"limit": {"type": "integer", "required": True}}
        with self.assertRaises(serializers.ValidationError):
            validate_options(options, {})
        self.assertEqual(validate_options(options, {}, optional=True), {})


class OptionTypeDeclarationTest(SimpleTestCase):
    def test_a_test_declares_a_type_inside_temporary(self):
        with option_types.temporary():

            class Colour(option_types.OptionType, name="test_colour"):
                value_field = serializers.ChoiceField
                controls_visibility = True

            self.assertIn("test_colour", option_types.declarable_names())
            self.assertIs(option_types.get("test_colour").__class__, Colour)
        self.assertIsNone(option_types.get("test_colour"))

    def test_declaring_outside_discovery_is_refused(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "temporary()"):

            class Late(option_types.OptionType, name="test_late"):
                pass

        self.assertIsNone(option_types.get("test_late"))

    def test_a_declaration_needs_a_name(self):
        with option_types.temporary():
            with self.assertRaisesMessage(ImproperlyConfigured, "name="):

                class Nameless(option_types.OptionType):
                    pass

    def test_a_name_is_declared_once(self):
        with option_types.temporary():
            with self.assertRaisesMessage(ImproperlyConfigured, "declared twice"):

                class Again(option_types.OptionType, name="string"):
                    pass

    def test_value_field_must_be_a_serializer_field(self):
        with option_types.temporary():
            with self.assertRaisesMessage(ImproperlyConfigured, "value_field"):

                class Wrong(option_types.OptionType, name="test_wrong"):
                    value_field = cast(Any, dict)

    def test_abstract_type_is_not_declared(self):
        with option_types.temporary():

            class Shared(option_types.OptionType, abstract=True):
                accepts_pattern = True

            class Concrete(Shared, name="test_concrete"):
                pass

            self.assertNotIn("Shared", option_types.names())
            self.assertTrue(option_types.by_name("test_concrete").accepts_pattern)

    def test_reading_before_discovery_is_an_error(self):
        with mock.patch.object(registry_module, "_discovered", False):
            with self.assertRaisesMessage(ImproperlyConfigured, "autodiscover"):
                option_types.all_types()


class OptionTypeHooksTest(SimpleTestCase):
    """The runners call every declared type's hooks; catalog and orders call
    the runners instead of naming the modules that hold a type's rules."""

    def test_kubernetes_types_are_declared_by_their_app_and_keep_their_place(self):
        for name in ("k8s_cluster_config", "k8s_egress_rules"):
            self.assertEqual(
                type(option_types.get(name)).__module__,
                "waldur_mastermind.marketplace_k8s.option_types",
            )
        self.assertEqual(option_types.declarable_names(), API_TYPE_ENUM)

    def test_a_type_declared_later_goes_after_the_pinned_ones(self):
        with option_types.temporary():

            class Late(option_types.OptionType, name="test_late_type"):
                pass

            self.assertEqual(
                option_types.declarable_names(), (*API_TYPE_ENUM, "test_late_type")
            )

    def test_runners_call_each_type_s_hooks(self):
        calls = []

        with option_types.temporary():

            class Recording(option_types.PairedResourceOption, name="test_recording"):
                def check_offering(self, options, customer, *, resource_options):
                    calls.append(("offering", customer, resource_options))

                def check_order_options(self, options):
                    calls.append(("order_options", tuple(options)))

                def check_in_project(
                    self,
                    options,
                    attributes,
                    project,
                    *,
                    enforce_limits,
                    provider=None,
                    user=None,
                    stored=None,
                ):
                    calls.append(("project", project, enforce_limits, provider, user))
                    return {**attributes, "checked": True}

                def check_without_project(self, options, values):
                    calls.append(("without_project", tuple(options), dict(values)))

                def pair(self, resource_options, order_options):
                    return {**resource_options, "paired": True}

                def ordered_values(self, resource_options, attributes):
                    return {"r": attributes.get("source")}

                def backfill(self, offering):
                    return lambda attributes: {"r": "backfilled"}

            option_types.run_offering_checks(
                {}, cast(Any, "customer"), resource_options=True
            )
            option_types.run_order_option_checks({"a": {}})
            self.assertEqual(
                option_types.run_project_checks(
                    {},
                    {"x": 1},
                    cast(Any, "project"),
                    enforce_limits=False,
                    provider=cast(Any, "cust"),
                    user=cast(Any, "alice"),
                ),
                {"x": 1, "checked": True},
            )
            option_types.run_without_project_checks({"a": {}}, {"a": 1})
            self.assertEqual(
                option_types.pair_resource_options({"options": {}}, {}),
                {"options": {}, "paired": True},
            )
            self.assertEqual(
                option_types.ordered_resource_values({}, {"source": "v"}), {"r": "v"}
            )
            self.assertEqual(
                present(
                    option_types.resource_backfill(
                        mock.Mock(resource_options={"options": {}})
                    )
                )({}),
                {"r": "backfilled"},
            )
            self.assertTrue(
                option_types.is_paired_resource_option({"type": "test_recording"})
            )

        self.assertIn(("offering", "customer", True), calls)
        self.assertIn(("order_options", ("a",)), calls)
        self.assertIn(("project", "project", False, "cust", "alice"), calls)
        self.assertIn(("without_project", ("a",), {"a": 1}), calls)

    def test_a_value_check_error_is_keyed_by_the_option(self):
        with option_types.temporary():

            class Picky(option_types.OptionType, name="test_picky"):
                def check_value(self, value, option):
                    if value != "ok":
                        raise serializers.ValidationError("Not ok.")

            options = {"choice": {"type": "test_picky"}}
            self.assertEqual(
                validate_options(options, {"choice": "ok"}), {"choice": "ok"}
            )
            with self.assertRaises(serializers.ValidationError) as caught:
                validate_options(options, {"choice": "bad"})
        self.assertIn("choice", caught.exception.detail)

    def test_no_type_backfills_an_offering_without_paired_options(self):
        offering = mock.Mock(resource_options={"options": {"n": {"type": "integer"}}})
        self.assertIsNone(option_types.resource_backfill(offering))

    def test_policy_serializers_keep_pinned_api_schema_order(self):
        self.assertEqual(
            option_types.policy_serializers(),
            (
                K8sDefaultConfigurationSerializer,
                CidrOptionPolicySerializer,
                SecretPolicySerializer,
                IpsecPolicySerializer,
            ),
        )
        policy_fields = list(option_default_configs_serializer()().fields)
        self.assertIn("default_controller_vcpus", policy_fields)
        self.assertIn("ip_version", policy_fields)
        self.assertIn("secret_source", policy_fields)
        self.assertIn("no_overlap_with", policy_fields)
        self.assertLess(
            policy_fields.index("default_controller_vcpus"),
            policy_fields.index("ip_version"),
        )
        self.assertLess(
            policy_fields.index("ip_version"),
            policy_fields.index("secret_source"),
        )
        self.assertLess(
            policy_fields.index("secret_source"),
            policy_fields.index("no_overlap_with"),
        )

    def test_can_seed_resource_option_dispatches_to_type(self):
        self.assertTrue(option_types.can_seed_resource_option({"type": "string"}, None))
        self.assertFalse(option_types.can_seed_resource_option({"type": "cidr"}, None))
        self.assertFalse(
            option_types.can_seed_resource_option({"type": "cidr"}, {"type": "string"})
        )
        self.assertTrue(
            option_types.can_seed_resource_option({"type": "cidr"}, {"type": "cidr"})
        )
        self.assertFalse(
            option_types.can_seed_resource_option(
                {"type": "ipsec_vpn_config"}, {"type": "cidr"}
            )
        )
        self.assertTrue(
            option_types.can_seed_resource_option(
                {"type": "ipsec_vpn_config"}, {"type": "ipsec_vpn_config"}
            )
        )
        ref_cfg = {"offering_uuids": ["abc"]}
        self.assertTrue(
            option_types.can_seed_resource_option(
                {"type": "resource_reference", "resource_reference_config": ref_cfg},
                {"type": "resource_reference", "resource_reference_config": ref_cfg},
            )
        )
        self.assertFalse(
            option_types.can_seed_resource_option(
                {"type": "resource_reference", "resource_reference_config": ref_cfg},
                {
                    "type": "resource_reference",
                    "resource_reference_config": {"offering_uuids": ["other"]},
                },
            )
        )

    def test_cross_value_and_option_reference_runners_call_hooks(self):
        calls = []

        with option_types.temporary():

            class CrossChecked(option_types.OptionType, name="test_cross_checked"):
                def check_values(self, options, validated_data, stored):
                    calls.append(("values", tuple(options), dict(validated_data)))

                def check_option_references(
                    self, options, order_options=None, *, field="options"
                ):
                    calls.append(("refs", tuple(options), field))

            validate_options({"a": {"type": "test_cross_checked"}}, {"a": "ok"})
            option_types.run_option_reference_checks(
                {"a": {"type": "test_cross_checked"}}, field="resource_options"
            )

        self.assertIn(("values", ("a",), {"a": "ok"}), calls)
        self.assertIn(("refs", ("a",), "resource_options"), calls)

    def test_ipsec_option_reference_check_requires_cidr_target(self):
        options = {
            "vpn": {
                "type": "ipsec_vpn_config",
                "default_configs": {"no_overlap_with": ["missing"]},
            }
        }
        with self.assertRaises(serializers.ValidationError) as caught:
            option_types.run_option_reference_checks(options, field="resource_options")
        self.assertIn("resource_options", caught.exception.detail)

        option_types.run_option_reference_checks(
            options, order_options={"missing": {"type": "cidr"}}
        )

    def test_secret_check_definition_refuses_default(self):
        with self.assertRaises(serializers.ValidationError) as caught:
            option_types.by_name("secret").check_definition(
                {"type": "secret", "default": "plain"}
            )
        self.assertIn("default", caught.exception.detail)

    def test_marketplace_types_are_declared_by_marketplace_and_keep_their_place(self):
        for name in ("resource_reference", "component_formula", "component_sum"):
            self.assertEqual(
                type(option_types.get(name)).__module__,
                "waldur_mastermind.marketplace.option_types",
            )
        self.assertEqual(option_types.declarable_names(), API_TYPE_ENUM)

    def test_check_option_definition_validates_required_configs_and_strips_exclusive_keys(
        self,
    ):
        for option_type, missing_key in (
            ("conditional_cascade", "cascade_config"),
            ("component_multiplier", "component_multiplier_config"),
            ("component_sum", "component_sum_config"),
            ("storage_folder_manager", "storage_folder_config"),
            ("resource_reference", "resource_reference_config"),
        ):
            with self.assertRaises(serializers.ValidationError):
                option_types.check_option_definition({"type": option_type})
            accepted = option_types.check_option_definition(
                {"type": option_type, missing_key: {"ok": True}}
            )
            self.assertIn(missing_key, accepted)

        cleaned = option_types.check_option_definition(
            {"type": "string", "resource_reference_config": {"offering_uuids": ["x"]}}
        )
        self.assertNotIn("resource_reference_config", cleaned)

    def test_component_formula_pairs_and_seeds_via_option_types_runners(self):
        with self.assertRaises(serializers.ValidationError):
            option_types.run_order_option_checks(
                {"nodes": {"type": "component_formula"}}
            )

        order_options = {
            "nodes": {
                "type": "component_formula",
                "min": 2,
                "max": 10,
                "component_formula_config": {"formulas": {"cpu": "input * 4"}},
            }
        }
        resource_options = {
            "order": ["nodes"],
            "options": {
                "nodes": {
                    "type": "component_formula",
                    "label": "Nodes",
                    "min": 1,
                }
            },
        }
        paired = option_types.pair_resource_options(resource_options, order_options)
        self.assertEqual(paired["options"]["nodes"]["min"], 2)
        self.assertEqual(paired["options"]["nodes"]["max"], 10)
        self.assertEqual(
            option_types.ordered_resource_values(paired["options"], {"nodes": 4}),
            {"nodes": 4},
        )


class StoredFormsTest(SimpleTestCase):
    def test_an_integer_counts_its_number_and_its_text_as_one_value(self):
        integer = option_types.by_name("integer")
        self.assertEqual(integer.stored_forms("5"), [5, "5"])
        self.assertEqual(integer.stored_forms(5), [5, "5"])
        self.assertEqual(integer.stored_forms("five"), ["five"])

    def test_other_types_keep_the_value_as_given(self):
        self.assertEqual(option_types.by_name("string").stored_forms("5"), ["5"])
        self.assertEqual(option_types.by_name("select_string").stored_forms("a"), ["a"])


class OptionTypeVisibilityTest(SimpleTestCase):
    """A type answers for itself what a visible_if rule on its options may say
    and what it means; neither the offering serializer nor get_hidden_options
    names it."""

    def test_a_declared_type_decides_visibility_by_its_own_rules(self):
        with option_types.temporary():

            class Size(option_types.OptionType, name="test_size"):
                value_field = serializers.IntegerField
                controls_visibility = True

                def visible_if_values_valid(self, option, values):
                    return all(isinstance(value, int) for value in values)

                def visible_if_matches(self, option, value, values):
                    return value in values

            size = option_types.get("test_size")
            assert size is not None
            option = {"type": "test_size"}
            self.assertIsNone(size.visible_if_error(option, "in", (), [1, 2]))
            self.assertIsNotNone(size.visible_if_error(option, "in", (), ["big"]))

            options = {
                "size": option,
                "disk": {
                    "type": "string",
                    "visible_if": {"field": "size", "values": [2]},
                },
            }
            self.assertEqual(get_hidden_options(options, {"size": 1}), {"disk"})
            self.assertEqual(get_hidden_options(options, {"size": 2}), set())

    def test_a_type_that_does_not_control_visibility_refuses_a_rule(self):
        string = option_types.get("string")
        assert string is not None
        self.assertIsNotNone(string.visible_if_error({}, "in", (), ["a"]))
        self.assertFalse(string.visible_if_matches({}, "a", ["a"]))

    def test_a_switch_refuses_not_empty_and_reads_missing_as_unticked(self):
        boolean = option_types.get("boolean")
        assert boolean is not None
        self.assertIsNotNone(boolean.visible_if_error({}, "not_empty", (), []))
        self.assertTrue(boolean.visible_if_matches({}, None, [False]))
        self.assertTrue(boolean.visible_if_matches({}, "true", [True]))


class ResourcePickerTypesTest(SimpleTestCase):
    def test_openstack_pickers_are_the_openstack_plugin_s(self):
        expected = {
            "select_openstack_tenant": ("OpenStack.Tenant", serializers.CharField),
            "select_multiple_openstack_tenants": (
                "OpenStack.Tenant",
                StringListSerializer,
            ),
            "select_openstack_instance": ("OpenStack.Instance", serializers.CharField),
            "select_multiple_openstack_instances": (
                "OpenStack.Instance",
                StringListSerializer,
            ),
        }
        for name, (offering_type, value_field) in expected.items():
            option_type = option_types.by_name(name)
            self.assertEqual(
                type(option_type).__module__,
                "waldur_mastermind.marketplace_openstack.option_types",
            )
            self.assertEqual(option_type.references_offering_type, offering_type)
            self.assertIs(option_type.value_field, value_field)
        self.assertEqual(
            set(option_types.names(lambda t: t.references_offering_type)),
            set(expected),
        )
        self.assertIsNone(option_types.by_name("string").references_offering_type)
        self.assertIsNone(option_types.by_name("no_such_type").references_offering_type)


class ValueRenderingTest(SimpleTestCase):
    """A type with a rendering of its own answers how its value reads; any
    other leaves the value to the document."""

    def test_rich_text_reads_without_its_tags(self):
        html_text = option_types.by_name("html_text")
        self.assertEqual(
            html_text.value_as_text("<p>Line one</p><p>Line <b>two</b></p>"),
            "Line one Line two",
        )
        self.assertEqual(html_text.value_as_text("<p></p>"), "")

    def test_a_date_reads_as_a_date(self):
        date_type = option_types.by_name("date")
        self.assertEqual(
            date_type.value_as_text("2026-12-14"),
            formats.date_format(datetime.date(2026, 12, 14), "DATE_FORMAT"),
        )
        self.assertIsNone(date_type.value_as_text("not a date"))

    def test_other_types_leave_the_value_to_the_document(self):
        string = option_types.by_name("string")
        self.assertIsNone(string.value_as_text("a"))
        self.assertEqual(string.value_for_provider({}, "a", None), "a")
        self.assertIsNone(string.provider_text("Label", {}, "a", None))


class OptionSchemaTest(SimpleTestCase):
    def test_from_raw_handles_none_and_malformed_inputs(self):
        for raw in (None, {}, [], "bad", {"options": "not-a-dict", "order": 123}):
            schema = OptionSchema.from_raw(raw)
            self.assertFalse(schema)
            self.assertEqual(len(schema), 0)
            self.assertEqual(schema.options, {})
            self.assertEqual(schema.order, ())

    def test_reads_order_and_resource_options_from_offering(self):
        offering = SimpleNamespace(
            options={
                "order": ["net", "psk"],
                "options": {
                    "net": {"type": "cidr", "label": "Net"},
                    "psk": {"type": "secret", "label": "PSK"},
                },
            },
            resource_options={
                "order": ["host"],
                "options": {"host": {"type": "string", "label": "Host"}},
            },
        )
        order_schema = OptionSchema.of_order(offering)
        self.assertTrue(order_schema)
        self.assertEqual(len(order_schema), 2)
        self.assertIn("net", order_schema)
        self.assertEqual(
            order_schema.matching(lambda opt: opt.get("type") == "secret"),
            {"psk": {"type": "secret", "label": "PSK"}},
        )
        self.assertEqual(list(OptionSchema.of_resource(offering)), ["host"])

    def test_from_raw_preserves_none_option_definitions_as_empty_dicts(self):
        from waldur_mastermind.marketplace.orders.utils import (
            resource_options_from_attributes,
        )

        schema = OptionSchema.from_raw(
            {"options": {"cpu": None, "ram": None}, "order": []}
        )
        self.assertTrue(schema)
        self.assertEqual(schema.options, {"cpu": {}, "ram": {}})
        self.assertIn("cpu", schema)
        self.assertIn("ram", schema)

        offering = SimpleNamespace(
            options={},
            resource_options={"options": {"cpu": None, "ram": None}, "order": []},
        )
        self.assertEqual(
            resource_options_from_attributes(
                offering, {"cpu": 2, "ram": 1024, "storage": 500}
            ),
            {"cpu": 2, "ram": 1024},
        )

    def test_immutable_transformation(self):
        raw = {
            "order": ["b", "a"],
            "options": {
                "a": {"type": "string"},
                "b": {"type": "integer"},
            },
        }
        schema = OptionSchema.from_raw(raw)
        updated = schema.with_options({**schema.options, "c": {"type": "boolean"}})
        self.assertNotIn("c", schema)
        self.assertIn("c", updated)
        self.assertEqual(
            updated.to_dict(),
            {
                "order": ["b", "a"],
                "options": {
                    "a": {"type": "string"},
                    "b": {"type": "integer"},
                    "c": {"type": "boolean"},
                },
            },
        )
