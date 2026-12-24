from typing import Any, cast

from django.apps import apps
from django.test import SimpleTestCase

from waldur_mastermind.marketplace import (
    models as marketplace_models,
)
from waldur_mastermind.marketplace import (
    offering_merge,
)
from waldur_mastermind.marketplace import (
    tasks as marketplace_tasks,
)
from waldur_mastermind.marketplace.offering_merge import (
    engine as om_engine,
)
from waldur_mastermind.marketplace.offering_merge import (
    models as om_models,
)
from waldur_mastermind.marketplace.offering_merge import (
    serializers as om_serializers,
)
from waldur_mastermind.marketplace.offering_merge import (
    tasks as om_tasks,
)


class OfferingMergeDomainModuleTest(SimpleTestCase):
    def test_models_stay_in_marketplace_app_with_identical_tables_and_reexports(self):
        expected = [
            ("OfferingMerge", "marketplace_offeringmerge"),
            ("OfferingMergeChange", "marketplace_offeringmergechange"),
        ]
        for model_name, expected_table in expected:
            domain_cls = getattr(om_models, model_name)
            reexported_cls = getattr(marketplace_models, model_name)
            self.assertIs(reexported_cls, domain_cls)
            self.assertEqual(domain_cls._meta.app_label, "marketplace")
            self.assertEqual(domain_cls._meta.db_table, expected_table)
            self.assertIs(apps.get_model("marketplace", model_name), domain_cls)

    def test_celery_task_names_and_reexports_preserved(self):
        expected = [
            (
                "execute_offering_merge",
                "waldur_mastermind.marketplace.execute_offering_merge",
            ),
            (
                "undo_offering_merge",
                "waldur_mastermind.marketplace.undo_offering_merge",
            ),
        ]
        for attr, task_name in expected:
            domain_task = getattr(om_tasks, attr)
            reexported_task = getattr(marketplace_tasks, attr)
            self.assertIs(reexported_task, domain_task)
            self.assertEqual(domain_task.name, task_name)

    def test_package_facade_and_root_reexports_preserved(self):
        for fn in (
            "OfferingMergeError",
            "build_preview",
            "execute",
            "preview",
            "preview_selection",
            "suggest_mapping",
            "undo",
            "undo_blockers",
        ):
            self.assertIs(getattr(offering_merge, fn), getattr(om_engine, fn))

    def test_serializer_lazy_fields_resolve_offering(self):
        ser = om_serializers.OfferingMergeSerializer()
        self.assertIs(
            cast(Any, ser.fields["target"]).queryset.model, marketplace_models.Offering
        )
        self.assertIs(
            cast(Any, ser.fields["sources"]).child_relation.queryset.model,
            marketplace_models.Offering,
        )
