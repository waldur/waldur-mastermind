from unittest import mock

from django.apps import apps
from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from waldur_mastermind.marketplace import (
    filters as marketplace_filters,
)
from waldur_mastermind.marketplace import (
    models as marketplace_models,
)
from waldur_mastermind.marketplace import (
    serializers as marketplace_serializers,
)
from waldur_mastermind.marketplace import (
    tasks as marketplace_tasks,
)
from waldur_mastermind.marketplace import (
    views as marketplace_views,
)
from waldur_mastermind.marketplace.shared import (
    fields as shared_fields,
)
from waldur_mastermind.marketplace.shared import (
    public_access,
)
from waldur_mastermind.marketplace.software_catalog import (
    filters as sc_filters,
)
from waldur_mastermind.marketplace.software_catalog import (
    models as sc_models,
)
from waldur_mastermind.marketplace.software_catalog import (
    serializers as sc_serializers,
)
from waldur_mastermind.marketplace.software_catalog import (
    tasks as sc_tasks,
)
from waldur_mastermind.marketplace.software_catalog import (
    views as sc_views,
)


class SoftwareCatalogDomainModuleTest(SimpleTestCase):
    def test_models_stay_in_marketplace_app_with_identical_tables_and_reexports(self):
        expected = [
            ("SoftwareCatalog", "marketplace_softwarecatalog"),
            ("SoftwarePackage", "marketplace_softwarepackage"),
            ("SoftwareVersion", "marketplace_softwareversion"),
            ("SoftwareTarget", "marketplace_softwaretarget"),
            ("OfferingSoftwareCatalog", "marketplace_offeringsoftwarecatalog"),
        ]
        for model_name, expected_table in expected:
            domain_cls = getattr(sc_models, model_name)
            reexported_cls = getattr(marketplace_models, model_name)
            self.assertIs(reexported_cls, domain_cls)
            self.assertEqual(domain_cls._meta.app_label, "marketplace")
            self.assertEqual(domain_cls._meta.db_table, expected_table)
            self.assertIs(apps.get_model("marketplace", model_name), domain_cls)

    def test_celery_task_names_and_reexports_preserved(self):
        expected = [
            ("update_software_catalogs", "marketplace.update_software_catalogs"),
            ("import_software_catalog", "marketplace.import_software_catalog"),
            (
                "update_single_software_catalog",
                "marketplace.update_single_software_catalog",
            ),
            (
                "cleanup_old_software_catalogs",
                "marketplace.cleanup_old_software_catalogs",
            ),
        ]
        for attr, task_name in expected:
            domain_task = getattr(sc_tasks, attr)
            reexported_task = getattr(marketplace_tasks, attr)
            self.assertIs(reexported_task, domain_task)
            self.assertEqual(domain_task.name, task_name)

    def test_views_filters_serializers_and_shared_mixins_reexported(self):
        self.assertIs(
            marketplace_views.PublicViewsetMixin, public_access.PublicViewsetMixin
        )
        self.assertIs(
            marketplace_views.PUBLIC_CATALOG_ACCESS, public_access.PUBLIC_CATALOG_ACCESS
        )
        for view_name in (
            "SoftwareCatalogViewSet",
            "SoftwarePackageViewSet",
            "SoftwareVersionViewSet",
            "SoftwareTargetViewSet",
        ):
            self.assertIs(
                getattr(marketplace_views, view_name), getattr(sc_views, view_name)
            )
        for filter_name in (
            "SoftwareCatalogFilter",
            "SoftwarePackageFilter",
            "SoftwareVersionFilter",
            "SoftwareTargetFilter",
            "OfferingSoftwareCatalogFilter",
            "SOFTWARE_PACKAGE_FACETS",
        ):
            self.assertIs(
                getattr(marketplace_filters, filter_name),
                getattr(sc_filters, filter_name),
            )
        for ser_name in (
            "SoftwareCatalogSerializer",
            "SoftwarePackageSerializer",
            "SoftwareVersionSerializer",
            "SoftwareTargetSerializer",
            "OfferingSoftwareCatalogSerializer",
            "OfferingSoftwareCatalogUpdateSerializer",
            "CatalogSummarySerializer",
        ):
            self.assertIs(
                getattr(marketplace_serializers, ser_name),
                getattr(sc_serializers, ser_name),
            )

    def test_lazy_model_slug_related_field_resolves_and_fails_closed(self):
        ser = sc_serializers.OfferingSoftwareCatalogSerializer()
        self.assertIs(
            ser.fields["offering"].queryset.model, marketplace_models.Offering
        )
        self.assertIs(
            ser.fields["partition"].queryset.model, marketplace_models.OfferingPartition
        )

        missing_field = shared_fields.LazyModelSlugRelatedField(
            "marketplace", "NoSuchModel", slug_field="uuid"
        )
        self.assertIsNone(missing_field.get_queryset())
        self.assertIsNone(missing_field.queryset)
        with self.assertRaisesMessage(
            ValidationError, "Target model marketplace.NoSuchModel is not available."
        ):
            missing_field.to_internal_value("00000000-0000-0000-0000-000000000000")

        with mock.patch.object(apps, "ready", False):
            field = shared_fields.LazyModelSlugRelatedField(
                "marketplace", "Offering", slug_field="uuid"
            )
            self.assertIsNone(field.get_queryset())
            with self.assertRaisesMessage(
                ValidationError, "Target model marketplace.Offering is not available."
            ):
                field.to_internal_value("00000000-0000-0000-0000-000000000000")
