from io import StringIO

from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase

from waldur_core.core import models as core_models
from waldur_core.logging import models as logging_models
from waldur_core.permissions.models import Role
from waldur_core.structure.models import Customer
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.infosystem import template_library
from waldur_mastermind.infosystem.models import InfosystemTemplate, TemplateComponent
from waldur_mastermind.marketplace_metrics import models as metrics_models
from waldur_mastermind.marketplace_metrics import packs as metric_packs


class CleanupStructureStandardTest(TestCase):
    """Test that standard (non-fast) cleanup handles FK dependencies on core_user."""

    def setUp(self):
        self.user = structure_factories.UserFactory()
        self.other_user = structure_factories.UserFactory()

    def test_cleanup_deletes_user_data_access_logs(self):
        logging_models.UserDataAccessLog.objects.create(
            target_user=self.user,
            accessor=self.other_user,
            accessor_type=logging_models.UserDataAccessLog.AccessorType.STAFF,
            accessed_fields=["email"],
        )
        call_command("cleanup_structure")
        self.assertEqual(core_models.User.all_objects.count(), 0)
        self.assertEqual(logging_models.UserDataAccessLog.objects.count(), 0)

    def test_cleanup_handles_all_user_dependencies(self):
        logging_models.UserDataAccessLog.objects.create(
            target_user=self.user,
            accessor=self.other_user,
            accessor_type=logging_models.UserDataAccessLog.AccessorType.SELF,
            accessed_fields=["username"],
        )
        logging_models.WebHook.objects.create(
            user=self.user,
            destination_url="https://example.com/hook",
            event_types=[],
        )
        logging_models.EmailHook.objects.create(
            user=self.user,
            email="test@example.com",
            event_types=[],
        )
        logging_models.EventSubscription.objects.create(
            user=self.user,
        )
        call_command("cleanup_structure")
        self.assertEqual(core_models.User.all_objects.count(), 0)


class CleanupStructureRolesRestartWarningTest(TestCase):
    def _cleanup(self, *args):
        out = StringIO()
        call_command("cleanup_structure", *args, stdout=out)
        return out.getvalue()

    def test_deleting_roles_tells_to_restart(self):
        Role.objects.create(
            name="SomeRole", content_type=ContentType.objects.get_for_model(Customer)
        )
        self.assertIn("restart the API and Celery workers", self._cleanup())

    def test_keeping_roles_says_nothing(self):
        self.assertNotIn(
            "restart the API and Celery workers", self._cleanup("--skip-roles")
        )


class CleanupStructureFastTest(TransactionTestCase):
    """Test that fast (TRUNCATE/DELETE) cleanup handles FK dependencies on core_user.

    Uses TransactionTestCase because TRUNCATE cannot run inside a test transaction.
    """

    def setUp(self):
        self.user = structure_factories.UserFactory()
        self.other_user = structure_factories.UserFactory()

    def test_fast_cleanup_leaves_the_seeded_metric_packs_filled(self):
        # Truncating the customers empties the metric definitions as well.
        metric_packs.seed_packs()

        call_command("cleanup_structure", "--fast", "--strict", stdout=StringIO())

        self.assertEqual(
            {
                pack.key: set(pack.definitions.values_list("key", flat=True))
                for pack in metrics_models.MetricPack.objects.all()
            },
            {
                seed.key: {definition.key for definition in seed.definitions}
                for seed in metric_packs.SEED_PACKS
            },
        )

    def test_fast_cleanup_deletes_user_data_access_logs(self):
        logging_models.UserDataAccessLog.objects.create(
            target_user=self.user,
            accessor=self.other_user,
            accessor_type=logging_models.UserDataAccessLog.AccessorType.STAFF,
            accessed_fields=["email"],
        )
        call_command("cleanup_structure", "--fast")
        self.assertEqual(core_models.User.all_objects.count(), 0)
        self.assertEqual(logging_models.UserDataAccessLog.objects.count(), 0)

    def test_fast_cleanup_handles_all_user_dependencies(self):
        logging_models.UserDataAccessLog.objects.create(
            target_user=self.user,
            accessor=self.other_user,
            accessor_type=logging_models.UserDataAccessLog.AccessorType.SELF,
            accessed_fields=["username"],
        )
        logging_models.WebHook.objects.create(
            user=self.user,
            destination_url="https://example.com/hook",
            event_types=[],
        )
        logging_models.EmailHook.objects.create(
            user=self.user,
            email="test@example.com",
            event_types=[],
        )
        logging_models.EventSubscription.objects.create(
            user=self.user,
        )
        call_command("cleanup_structure", "--fast")
        self.assertEqual(core_models.User.all_objects.count(), 0)


class CleanupInfosystemTemplatesTest(TestCase):
    def test_standard_cleanup_removes_the_shipped_templates(self):
        # Left behind, a template would keep functions whose category the
        # cleanup unset, and the next load would skip it as already there.
        template_library.load()
        self.assertTrue(InfosystemTemplate.objects.exists())
        call_command("cleanup_structure", stdout=StringIO())
        self.assertFalse(InfosystemTemplate.objects.exists())
        self.assertFalse(TemplateComponent.objects.exists())
