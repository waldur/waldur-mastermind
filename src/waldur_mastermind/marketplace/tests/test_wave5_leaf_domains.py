from typing import Any, cast

from django.test import SimpleTestCase

from waldur_mastermind.marketplace import (
    models,
    s3_browser,
)
from waldur_mastermind.marketplace.resource_projects import (
    models as rp_models,
)
from waldur_mastermind.marketplace.resource_projects import (
    serializers as rp_serializers,
)
from waldur_mastermind.marketplace.slurm_qos import (
    models as slurm_models,
)
from waldur_mastermind.marketplace.slurm_qos import (
    serializers as slurm_serializers,
)


class Wave5LeafDomainsTest(SimpleTestCase):
    def test_models_stay_in_marketplace_app_with_identical_tables_and_reexports(self):
        expected = {
            (slurm_models, "OfferingPartition"): "marketplace_offeringpartition",
            (slurm_models, "SlurmOfferingQoS"): "marketplace_slurmofferingqos",
            (slurm_models, "SlurmPartitionQoS"): "marketplace_slurmpartitionqos",
            (rp_models, "ResourceProject"): "marketplace_resourceproject",
            (
                rp_models,
                "ResourceMemberSyncStatus",
            ): "marketplace_resourcemembersyncstatus",
            (
                rp_models,
                "ResourceMemberSyncReport",
            ): "marketplace_resourcemembersyncreport",
        }
        for (domain_mod, name), expected_table in expected.items():
            domain_model = getattr(domain_mod, name)
            root_model = getattr(models, name)
            self.assertIs(root_model, domain_model)
            self.assertEqual(domain_model._meta.app_label, "marketplace")
            self.assertEqual(domain_model._meta.db_table, expected_table)

    def test_root_reexports_preserved(self):
        self.assertTrue(hasattr(s3_browser, "S3Client"))

    def test_lazy_fields_resolve_target_models(self):
        self.assertIs(
            cast(
                Any, slurm_serializers.OfferingPartitionSerializer().fields["offering"]
            ).queryset.model,
            models.Offering,
        )
        self.assertIs(
            cast(
                Any, slurm_serializers.OfferingQoSSerializer().fields["offering"]
            ).queryset.model,
            models.Offering,
        )
        self.assertIs(
            cast(
                Any, rp_serializers.ResourceProjectSerializer().fields["resource"]
            ).queryset.model,
            models.Resource,
        )
