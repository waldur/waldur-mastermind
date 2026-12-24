from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from django.core.management import get_commands
from django.db.models import Q, signals
from django.test import SimpleTestCase

from waldur_core.changelog import tasks as changelog_tasks
from waldur_core.changelog import version as changelog_version
from waldur_core.core import exceptions as core_exceptions
from waldur_core.core import hooks as core_hooks
from waldur_core.core import managers as core_managers
from waldur_core.core import permissions as core_permissions
from waldur_core.core import utils as core_utils
from waldur_core.logging import serializers_data_access as logging_data_access
from waldur_core.permissions import handlers as permission_handlers
from waldur_core.permissions import pat_filtering
from waldur_core.permissions import serializers as permission_serializers
from waldur_core.permissions import utils as permission_utils
from waldur_core.structure import exceptions as structure_exceptions
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import managers as structure_managers
from waldur_core.structure import models as structure_models
from waldur_core.structure import notifications as structure_notifications
from waldur_core.structure import permissions as structure_permissions
from waldur_core.structure import serializers_data_access as structure_data_access
from waldur_core.users.scim.server import matching as scim_matching


class KernelDecouplingHooksTest(SimpleTestCase):
    def test_scim_pull_user_command_is_discoverable_under_users_app(self):
        self.assertEqual(get_commands().get("scim_pull_user"), "waldur_core.users")

    def test_scim_match_attribute_validator_late_binds_and_fails_closed_when_unregistered(
        self,
    ):
        with mock.patch.object(scim_matching, "validate_waldur_attribute") as mocked:
            core_hooks.validate_scim_match_attribute("email")
            mocked.assert_called_once_with("email")

        with mock.patch.object(core_hooks, "_scim_match_attribute_validator", None):
            with self.assertRaisesMessage(
                ValueError, "SCIM match attribute validation is not available."
            ):
                core_hooks.validate_scim_match_attribute("username")

    def test_send_version_update_notification_preserves_celery_task_name(self):
        self.assertEqual(
            changelog_tasks.send_version_update_notification.name,
            "waldur_core.send_version_update_notification",
        )

    def test_changelog_version_populator_late_binds_and_handles_unregistered(self):
        response_data = {"version": "8.0.0"}

        def fallback():
            return "8.0.1"

        with mock.patch.object(
            changelog_version, "populate_changelog_fields"
        ) as mocked:
            handled = core_hooks.populate_changelog_version_fields(
                response_data, "8.0.0", fallback
            )
            self.assertTrue(handled)
            mocked.assert_called_once_with(response_data, "8.0.0", fallback)

        with mock.patch.object(core_hooks, "_changelog_version_populator", None):
            self.assertFalse(
                core_hooks.populate_changelog_version_fields(
                    response_data, "8.0.0", fallback
                )
            )

    def test_structure_reexports_kernel_classes_and_helpers(self):
        self.assertIs(
            structure_permissions.IsStaffOrSupportUser,
            core_permissions.IsStaffOrSupportUser,
        )
        self.assertIs(
            structure_exceptions.ServiceBackendError,
            core_exceptions.ServiceBackendError,
        )
        self.assertIs(
            structure_exceptions.SerializableBackendError,
            core_exceptions.SerializableBackendError,
        )
        self.assertIs(
            structure_exceptions.ServiceBackendRateLimited,
            core_exceptions.ServiceBackendRateLimited,
        )
        self.assertIs(
            structure_exceptions.ServiceBackendNotImplemented,
            core_exceptions.ServiceBackendNotImplemented,
        )
        self.assertIs(
            structure_managers.get_active_tokens,
            core_managers.get_active_tokens,
        )
        self.assertIs(
            structure_data_access.GlobalUserDataAccessLogSerializer,
            logging_data_access.GlobalUserDataAccessLogSerializer,
        )
        self.assertIs(
            structure_data_access.AccessorUserSerializer,
            logging_data_access.AccessorUserSerializer,
        )
        self.assertIs(
            structure_data_access.TargetUserSerializer,
            logging_data_access.TargetUserSerializer,
        )
        self.assertIs(
            structure_data_access.AccessorTypeEnum,
            logging_data_access.AccessorTypeEnum,
        )

    def test_notifications_registry_is_registered_and_handles_unregistered(self):
        self.assertIs(
            core_hooks.get_notifications(), structure_notifications.NOTIFICATIONS
        )
        self.assertTrue(core_utils.get_valid_notification_keys())
        self.assertTrue(core_utils.get_valid_template_paths())

        with mock.patch.object(core_hooks, "_notifications_registry", None):
            self.assertEqual(core_hooks.get_notifications(), {})
            self.assertEqual(core_utils.get_valid_notification_keys(), set())
            self.assertEqual(core_utils.get_valid_template_paths(), set())
            self.assertIsNone(
                core_utils.find_template_from_registry("core", "anything", "subject")
            )

    def test_tenancy_provider_registered_and_late_binds(self):
        self.assertIs(core_hooks.get_customer_model(), structure_models.Customer)
        self.assertIs(core_hooks.get_project_model(), structure_models.Project)

        sentinel_qs = mock.MagicMock()
        sentinel_user = SimpleNamespace(id=1)

        with mock.patch.object(
            structure_filters, "filter_visible_users", return_value="visible"
        ) as mocked:
            self.assertEqual(
                core_hooks.filter_visible_users(sentinel_qs, sentinel_user), "visible"
            )
            mocked.assert_called_once_with(sentinel_qs, sentinel_user)

        with mock.patch.object(
            structure_managers, "filter_queryset_for_user", return_value="filtered"
        ) as mocked:
            self.assertEqual(
                core_hooks.filter_queryset_for_user(sentinel_qs, sentinel_user),
                "filtered",
            )
            mocked.assert_called_once_with(sentinel_qs, sentinel_user)

        with mock.patch.object(
            structure_managers, "get_connected_customers", return_value=[1]
        ) as mocked:
            self.assertEqual(
                core_hooks.get_connected_customers(sentinel_user, "role"), [1]
            )
            mocked.assert_called_once_with(sentinel_user, "role")

        with mock.patch.object(
            structure_managers, "get_connected_projects", return_value=[2]
        ) as mocked:
            self.assertEqual(core_hooks.get_connected_projects(sentinel_user), [2])
            mocked.assert_called_once_with(sentinel_user, None)

        with mock.patch.object(
            structure_managers, "filter_customer_by_ip_address", return_value=[3]
        ) as mocked:
            self.assertEqual(core_hooks.filter_customer_by_ip_address("127.0.0.1"), [3])
            mocked.assert_called_once_with("127.0.0.1")

    def test_tenancy_provider_fails_closed_when_unregistered(self):
        fake_qs = mock.MagicMock()
        fake_qs.none.return_value = "EMPTY_QS"
        user = SimpleNamespace(id=1)

        with mock.patch.object(core_hooks, "_tenancy_provider", None):
            self.assertIsNone(core_hooks.get_customer_model())
            self.assertIsNone(core_hooks.get_project_model())
            self.assertEqual(core_hooks.filter_visible_users(fake_qs, user), "EMPTY_QS")
            self.assertEqual(
                core_hooks.filter_queryset_for_user(fake_qs, user), "EMPTY_QS"
            )
            self.assertEqual(core_hooks.get_connected_customers(user), set())
            self.assertEqual(core_hooks.get_connected_projects(user), set())
            self.assertEqual(core_hooks.filter_customer_by_ip_address("1.2.3.4"), set())

    def test_get_scope_customer_resolves_permission_paths(self):
        customer = SimpleNamespace(Permissions=SimpleNamespace(customer_path="self"))
        project = SimpleNamespace(
            customer=customer,
            Permissions=SimpleNamespace(customer_path="customer"),
        )
        resource = SimpleNamespace(
            project=project,
            Permissions=SimpleNamespace(customer_path="project__customer"),
        )
        global_scope = SimpleNamespace(Permissions=SimpleNamespace(customer_path=None))

        self.assertIs(permission_utils.get_scope_customer(customer), customer)
        self.assertIs(permission_utils.get_scope_customer(project), customer)
        self.assertIs(permission_utils.get_scope_customer(resource), customer)
        self.assertIsNone(permission_utils.get_scope_customer(global_scope))
        self.assertIs(structure_permissions._get_customer(resource), customer)

    def test_structure_registers_customer_slug_signals_and_pat_filters(self):
        pre_save_receivers, _ = signals.pre_save._live_receivers(
            structure_models.Customer
        )
        post_save_receivers, _ = signals.post_save._live_receivers(
            structure_models.Customer
        )
        self.assertIn(permission_handlers.stash_customer_slug, pre_save_receivers)
        self.assertIn(
            permission_handlers.rename_clones_on_customer_slug_change,
            post_save_receivers,
        )

        customer_builder = pat_filtering._FILTER_BUILDERS[structure_models.Customer]
        project_builder = pat_filtering._FILTER_BUILDERS[structure_models.Project]
        self.assertEqual(customer_builder({"customer": {1, 2}}), Q(id__in={1, 2}))
        self.assertIsNone(customer_builder({}))
        self.assertEqual(
            project_builder({"project": {3}, "customer": {1}}),
            Q(id__in={3}) | Q(customer_id__in={1}),
        )

    def test_customer_slug_related_field_resolves_lazily(self):
        clone_field = permission_serializers.RoleCloneSerializer().fields["customer"]
        conceal_field = (
            permission_serializers.CustomerRoleConcealmentSerializer().fields[
                "customer"
            ]
        )
        self.assertIs(cast(Any, clone_field).queryset.model, structure_models.Customer)
        self.assertIs(
            cast(Any, conceal_field).queryset.model, structure_models.Customer
        )

        with mock.patch.object(core_hooks, "_tenancy_provider", None):
            lazy_field = permission_serializers.CustomerSlugRelatedField(
                slug_field="uuid"
            )
            self.assertIsNone(cast(Any, lazy_field).get_queryset())
            self.assertIsNone(cast(Any, lazy_field).queryset)
            serializer = permission_serializers.RoleCloneSerializer(
                data={"customer": "00000000-0000-0000-0000-000000000000"}
            )
            self.assertFalse(serializer.is_valid())
            self.assertIn(
                "Organization support is not available.",
                str(serializer.errors["customer"]),
            )
