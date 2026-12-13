from rest_framework import test
from rest_framework.exceptions import ValidationError

from waldur_mastermind.marketplace.option_registry import validate_options

RULE = {
    "id": "https",
    "name": "HTTPS",
    "cidr": "0.0.0.0/0",
    "protocol": "TCP",
    "direction": "ingress",
    "port_range_min": 443,
    "port_range_max": 443,
}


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


class AccessRuleSwitchTest(test.APITestCase):
    def assertRefused(self, value, key, **default_configs):
        with self.assertRaises(ValidationError) as cm:
            validate(value, **default_configs)
        self.assertIn(key, str(cm.exception.detail))

    def test_rules_are_accepted_when_the_switches_are_missing(self):
        validate({"public_access_rules": [RULE], "administrative_access_rules": [RULE]})

    def test_rules_are_accepted_when_switched_on(self):
        validate(
            {"public_access_rules": [RULE]},
            public_access_rules_enabled=True,
        )

    def test_public_rules_are_refused_when_switched_off(self):
        self.assertRefused(
            {"public_access_rules": [RULE]},
            "public access rules",
            public_access_rules_enabled=False,
        )

    def test_administrative_rules_are_refused_when_switched_off(self):
        self.assertRefused(
            {"administrative_access_rules": [RULE]},
            "administrative access rules",
            administrative_access_rules_enabled=False,
        )

    def test_empty_or_missing_lists_pass_when_switched_off(self):
        validate(
            {"public_access_rules": [], "administrative_access_rules": []},
            public_access_rules_enabled=False,
            administrative_access_rules_enabled=False,
        )
        validate({}, public_access_rules_enabled=False)

    def test_one_kind_off_leaves_the_other(self):
        validate(
            {"administrative_access_rules": [RULE]},
            public_access_rules_enabled=False,
        )
