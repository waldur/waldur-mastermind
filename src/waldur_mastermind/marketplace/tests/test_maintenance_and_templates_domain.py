from django.test import SimpleTestCase

from waldur_mastermind.marketplace import (
    filters,
    handlers,
    log,
    models,
    offering_templates,
    serializers,
    tasks,
    views,
)
from waldur_mastermind.marketplace.maintenance import (
    filters as maintenance_filters,
)
from waldur_mastermind.marketplace.maintenance import (
    handlers as maintenance_handlers,
)
from waldur_mastermind.marketplace.maintenance import (
    log as maintenance_log,
)
from waldur_mastermind.marketplace.maintenance import (
    models as maintenance_models,
)
from waldur_mastermind.marketplace.maintenance import (
    serializers as maintenance_serializers,
)
from waldur_mastermind.marketplace.maintenance import (
    tasks as maintenance_tasks,
)
from waldur_mastermind.marketplace.maintenance import (
    views as maintenance_views,
)
from waldur_mastermind.marketplace.offering_templates import (
    filters as template_filters,
)
from waldur_mastermind.marketplace.offering_templates import (
    models as template_models,
)
from waldur_mastermind.marketplace.offering_templates import (
    serializers as template_serializers,
)
from waldur_mastermind.marketplace.offering_templates import (
    views as template_views,
)


class MaintenanceAndTemplatesDomainModuleTest(SimpleTestCase):
    def test_models_stay_in_marketplace_app_with_identical_tables_and_reexports(self):
        expected = {
            (
                maintenance_models,
                "MaintenanceAnnouncement",
            ): "marketplace_maintenanceannouncement",
            (
                maintenance_models,
                "MaintenanceAnnouncementOffering",
            ): "marketplace_maintenanceannouncementoffering",
            (
                maintenance_models,
                "MaintenanceAnnouncementTemplate",
            ): "marketplace_maintenanceannouncementtemplate",
            (
                maintenance_models,
                "MaintenanceAnnouncementOfferingTemplate",
            ): "marketplace_maintenanceannouncementofferingtemplate",
            (template_models, "OfferingTemplate"): "marketplace_offeringtemplate",
            (
                template_models,
                "OfferingTemplateVersion",
            ): "marketplace_offeringtemplateversion",
        }
        for (domain_mod, name), expected_table in expected.items():
            domain_model = getattr(domain_mod, name)
            root_model = getattr(models, name)
            self.assertIs(root_model, domain_model)
            self.assertEqual(domain_model._meta.app_label, "marketplace")
            self.assertEqual(domain_model._meta.db_table, expected_table)

    def test_celery_task_name_and_reexports_preserved(self):
        self.assertIs(
            tasks.process_maintenance_announcement_transitions,
            maintenance_tasks.process_maintenance_announcement_transitions,
        )
        self.assertEqual(
            maintenance_tasks.process_maintenance_announcement_transitions.name,
            "waldur_mastermind.marketplace.process_maintenance_announcement_transitions",
        )

    def test_root_reexports_and_presets_directory_preserved(self):
        self.assertTrue(hasattr(offering_templates, "PRESETS_DIRECTORY"))
        self.assertIs(
            views.MaintenanceAnnouncementViewSet,
            maintenance_views.MaintenanceAnnouncementViewSet,
        )
        self.assertIs(
            views.PublicMaintenanceAnnouncementViewSet,
            maintenance_views.PublicMaintenanceAnnouncementViewSet,
        )
        self.assertIs(
            views.OfferingTemplateViewSet,
            template_views.OfferingTemplateViewSet,
        )
        self.assertIs(
            filters.MaintenanceAnnouncementFilter,
            maintenance_filters.MaintenanceAnnouncementFilter,
        )
        self.assertIs(
            filters.OfferingTemplateFilter,
            template_filters.OfferingTemplateFilter,
        )
        self.assertIs(
            handlers.log_maintenance_announcement_events,
            maintenance_handlers.log_maintenance_announcement_events,
        )
        self.assertIs(
            log.get_maintenance_announcement_scopes,
            maintenance_log.get_maintenance_announcement_scopes,
        )
        self.assertIs(
            serializers.MaintenanceAnnouncementSerializer,
            maintenance_serializers.MaintenanceAnnouncementSerializer,
        )
        self.assertIs(
            serializers.OfferingTemplateSerializer,
            template_serializers.OfferingTemplateSerializer,
        )

    def test_template_create_offering_lazy_category_field(self):
        field = template_serializers.OfferingTemplateCreateOfferingSerializer().fields[
            "category"
        ]
        self.assertIs(field.queryset.model, models.Category)
