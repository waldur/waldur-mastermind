from rest_framework import test
from rest_framework.exceptions import ValidationError

from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.option_registry import validate_options


def validate(value, **default_configs):
    return validate_options(
        {
            "cluster": {
                "type": "k8s_cluster_config",
                "label": "Cluster",
                "default_configs": default_configs,
            }
        },
        {"cluster": value},
    )


class FirewallSettingsTest(test.APISimpleTestCase):
    def test_mode_and_sizes_are_kept(self):
        serializer = catalog_serializers.OptionFieldSerializer(
            data={
                "type": "k8s_cluster_config",
                "label": "Cluster",
                "default_configs": {
                    "firewall_mode": "optional",
                    "default_firewall_vcpus": 2,
                    "default_firewall_ram_gb": 4,
                    "default_firewall_system_disk_gb": 30,
                    "default_firewall_logs_disk_gb": 50,
                },
            }
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        configs = serializer.validated_data["default_configs"]
        self.assertEqual(configs["firewall_mode"], "optional")
        self.assertEqual(configs["default_firewall_vcpus"], 2)

    def test_unknown_mode_is_refused(self):
        serializer = catalog_serializers.OptionFieldSerializer(
            data={
                "type": "k8s_cluster_config",
                "label": "Cluster",
                "default_configs": {"firewall_mode": "sometimes"},
            }
        )
        self.assertFalse(serializer.is_valid())


class NodeRoleOrderTest(test.APISimpleTestCase):
    def assertRefused(self, value, key, **default_configs):
        with self.assertRaises(ValidationError) as cm:
            validate(value, **default_configs)
        self.assertIn(key, str(cm.exception.detail))

    def test_firewall_is_not_offered_when_the_offering_sets_no_mode(self):
        self.assertRefused({"firewall": True}, "firewall")

    def test_firewall_is_accepted_when_offered(self):
        validate({"firewall": True}, firewall_mode="optional")
        validate({"firewall": True}, firewall_mode="required")

    def test_firewall_is_refused_when_disabled(self):
        self.assertRefused({"firewall": True}, "firewall", firewall_mode="disabled")

    def test_load_balancer_is_refused_only_when_disabled(self):
        validate({"load_balancer": True})
        validate({"load_balancer": True}, load_balancer_mode="optional")
        self.assertRefused(
            {"load_balancer": True}, "load_balancer", load_balancer_mode="disabled"
        )

    def test_values_without_the_keys_or_turned_off_pass(self):
        validate({}, load_balancer_mode="disabled")
        validate(
            {"firewall": False, "load_balancer": False}, load_balancer_mode="disabled"
        )


class NodeRoleValueTest(test.APISimpleTestCase):
    def value(self, cluster, **default_configs):
        return validate(cluster, **default_configs)["cluster"]

    def test_text_or_number_is_read_as_a_boolean(self):
        with self.assertRaises(ValidationError) as cm:
            validate({"firewall": "true"}, firewall_mode="disabled")
        self.assertIn("does not offer", str(cm.exception.detail))
        with self.assertRaises(ValidationError):
            validate({"load_balancer": 1}, load_balancer_mode="disabled")
        self.assertIs(
            self.value({"firewall": "true"}, firewall_mode="optional")["firewall"], True
        )

    def test_other_values_are_refused(self):
        with self.assertRaises(ValidationError):
            validate({"firewall": "maybe"}, firewall_mode="optional")

    def test_role_the_offering_always_includes_is_on(self):
        value = self.value(
            {"datacenters": [{}], "firewall": False}, firewall_mode="required"
        )
        self.assertIs(value["firewall"], True)
        # Load balancers are always included when the offering sets no mode.
        self.assertIs(self.value({"datacenters": [{}]})["load_balancer"], True)

    def test_value_without_datacenters_is_left_alone(self):
        self.assertNotIn("firewall", self.value({}, firewall_mode="required"))
