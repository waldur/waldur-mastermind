from rest_framework import test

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
    )["cluster"]


class KubernetesVersionChoiceTest(test.APISimpleTestCase):
    def test_setting_is_kept(self):
        serializer = catalog_serializers.OptionFieldSerializer(
            data={
                "type": "k8s_cluster_config",
                "label": "Cluster",
                "default_configs": {"kubernetes_version_enabled": False},
            }
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertIs(
            serializer.validated_data["default_configs"]["kubernetes_version_enabled"],
            False,
        )

    def test_customer_picks_the_version_by_default(self):
        self.assertEqual(
            validate({"kubernetes_version": "1.33.0"})["kubernetes_version"],
            "1.33.0",
        )
        self.assertEqual(
            validate({"kubernetes_version": "1.33.0"}, kubernetes_version_enabled=True)[
                "kubernetes_version"
            ],
            "1.33.0",
        )

    def test_version_is_dropped_when_the_offering_decides_it(self):
        # An order placed before the provider turned the choice off still
        # carries one, and editing or approving that order resubmits it.
        value = validate(
            {"kubernetes_version": "1.33.0"}, kubernetes_version_enabled=False
        )
        self.assertNotIn("kubernetes_version", value)

    def test_empty_version_is_dropped_when_the_offering_decides_it(self):
        value = validate(
            {"kubernetes_version": "", "install_longhorn": True},
            kubernetes_version_enabled=False,
        )
        self.assertNotIn("kubernetes_version", value)
        self.assertTrue(value["install_longhorn"])
