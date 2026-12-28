import os
import tempfile
from io import StringIO
from unittest import mock

import yaml
from django.contrib.contenttypes.models import ContentType
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase, TransactionTestCase
from rest_framework import test

from waldur_core.logging.enums import EventType
from waldur_core.logging.event_logger import event_emitted
from waldur_core.logging.models import Event
from waldur_core.permissions import audit, models
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.permissions.tests import factories as permission_factories
from waldur_core.structure.models import Customer
from waldur_core.structure.tests import factories as structure_factories

UPDATE = PermissionEnum.UPDATE_OFFERING.value
CREATE = PermissionEnum.CREATE_OFFERING.value
DELETE = PermissionEnum.DELETE_OFFERING.value


def role_events(role_name=None):
    events = Event.objects.filter(
        event_type__in=[
            EventType.ROLE_DEFINITION_CREATED,
            EventType.ROLE_DEFINITION_UPDATED,
            EventType.ROLE_DEFINITION_DELETED,
            EventType.ROLE_ENABLED,
            EventType.ROLE_DISABLED,
        ]
    ).order_by("id")
    if role_name:
        events = [e for e in events if e.context["role_name"] == role_name]
    return list(events)


class RoleFilesTest(TestCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name

    def write(self, name, rows):
        path = os.path.join(self.directory, name)
        with open(path, "w") as f:
            yaml.safe_dump(rows, f)
        return path

    def run_command(self, *args):
        call_command(*args, stdout=StringIO())


class RoleCommandAuditTest(RoleFilesTest):
    def setUp(self):
        super().setUp()
        self.role = CustomerRole.OWNER
        self.role.permissions.all().delete()
        self.role.add_permission(UPDATE)

    def test_import_records_the_permission_delta_and_the_command(self):
        path = self.write(
            "roles.yaml", [{"role": self.role.name, "permissions": [CREATE]}]
        )

        self.run_command("import_roles", path)

        (event,) = role_events()
        self.assertEqual(event.event_type, EventType.ROLE_DEFINITION_UPDATED)
        self.assertEqual(event.context["added_permissions"], [CREATE])
        self.assertEqual(event.context["removed_permissions"], [UPDATE])
        self.assertEqual(event.context["change_source"], "import_roles command")
        self.assertIn("Initiated by: System (import_roles command)", event.message)

    def test_import_records_new_role_and_disabling(self):
        path = self.write(
            "roles.yaml",
            [
                {
                    "role": "CUSTOMER.NEW",
                    "scope": "customer",
                    "description": "New",
                    "permissions": [CREATE],
                },
                {
                    "role": self.role.name,
                    "permissions": [UPDATE],
                    "is_active": False,
                },
            ],
        )

        self.run_command("import_roles", path)

        (created,) = role_events("CUSTOMER.NEW")
        self.assertEqual(created.event_type, EventType.ROLE_DEFINITION_CREATED)
        self.assertEqual(created.context["permissions"], [CREATE])
        (disabled,) = role_events(self.role.name)
        self.assertEqual(disabled.event_type, EventType.ROLE_DISABLED)

    def test_import_that_changes_nothing_records_nothing(self):
        path = self.write(
            "roles.yaml", [{"role": self.role.name, "permissions": [UPDATE]}]
        )
        self.run_command("import_roles", path)
        self.assertEqual(role_events(), [])

    def test_override_records_description_and_permissions_in_one_event(self):
        path = self.write(
            "override.yaml",
            [
                {
                    "role": self.role.name,
                    "description": "Boss",
                    "add_permissions": [CREATE],
                }
            ],
        )

        self.run_command("override_roles", path)

        (event,) = role_events()
        self.assertEqual(event.context["added_permissions"], [CREATE])
        self.assertEqual(event.context["new_descriptions"]["description"], "Boss")

    def test_drop_stale_permissions_is_recorded(self):
        self.role.add_permission("GONE.PERMISSION")
        self.run_command("drop_stale_permissions")
        (event,) = role_events()
        self.assertEqual(event.context["removed_permissions"], ["GONE.PERMISSION"])

    def test_no_audit_flag_records_nothing(self):
        path = self.write(
            "roles.yaml", [{"role": self.role.name, "permissions": [CREATE]}]
        )
        self.run_command("import_roles", "--no-audit", path)
        self.assertEqual(role_events(), [])

    def test_failure_to_record_does_not_stop_the_command(self):
        path = self.write(
            "roles.yaml", [{"role": self.role.name, "permissions": [CREATE]}]
        )
        for broken in ("snapshot_roles", "record_changes"):
            self.role.permissions.all().delete()
            with mock.patch.object(audit, broken, side_effect=RuntimeError):
                call_command("import_roles", path, stdout=StringIO(), stderr=StringIO())
            self.assertEqual(
                list(self.role.permissions.values_list("permission", flat=True)),
                [CREATE],
            )

    def test_changes_made_before_a_failure_are_recorded(self):
        path = self.write(
            "override.yaml",
            [
                {"role": self.role.name, "add_permissions": [CREATE]},
                {"role": "NO.SUCH.ROLE"},
            ],
        )
        with self.assertRaises(models.Role.DoesNotExist):
            self.run_command("override_roles", path)
        (event,) = role_events()
        self.assertEqual(event.context["added_permissions"], [CREATE])


class DeploymentAuditTest(RoleFilesTest):
    """The steps initdb runs, in its order."""

    def setUp(self):
        super().setUp()
        self.role = CustomerRole.OWNER
        self.role.permissions.all().delete()
        self.shipped = self.write(
            "permissions.yaml",
            [{"role": self.role.name, "permissions": [CREATE, UPDATE]}],
        )
        self.override = self.write(
            "override.yaml",
            [
                {
                    "role": self.role.name,
                    "add_permissions": [DELETE],
                    "drop_permissions": [UPDATE],
                }
            ],
        )
        self.snapshot = os.path.join(self.directory, "snapshot.json")

    def deploy(self, migration=None):
        self.run_command("audit_role_changes", "--snapshot", self.snapshot)
        if migration:
            migration()
        self.run_command("import_roles", "--no-audit", self.shipped)
        self.run_command("override_roles", "--no-audit", self.override)
        self.run_command("drop_stale_permissions", "--no-audit")
        self.run_command("audit_role_changes", "--compare", self.snapshot)

    def test_only_the_net_change_is_recorded_once(self):
        self.deploy()
        (event,) = role_events()
        self.assertEqual(event.context["added_permissions"], sorted([CREATE, DELETE]))
        self.assertEqual(event.context["removed_permissions"], [])
        self.assertEqual(event.context["initiated_by"], "System (deployment)")

        self.deploy()
        self.assertEqual(len(role_events()), 1)

    def test_change_made_by_a_migration_to_a_clone_is_recorded(self):
        self.deploy()
        customer = structure_factories.CustomerFactory()
        clone = permission_factories.RoleFactory(
            name="CUSTOMER.X.OWNER", content_type=self.role.content_type
        )
        models.RoleAvailability.objects.create(role=clone, scope=customer)

        # What a data migration does: the table is written without the model's
        # methods or signals.
        self.deploy(
            lambda: models.RolePermission.objects.bulk_create(
                [models.RolePermission(role=clone, permission=CREATE)]
            )
        )

        (event,) = role_events(clone.name)
        self.assertEqual(event.context["added_permissions"], [CREATE])
        self.assertEqual(event.context["customer_uuid"], customer.uuid.hex)

    def test_deleted_role_is_recorded_with_its_permissions(self):
        role = permission_factories.RoleFactory(
            name="CUSTOMER.OLD", content_type=self.role.content_type
        )
        role.add_permission(CREATE)
        self.deploy(role.delete)
        (event,) = role_events("CUSTOMER.OLD")
        self.assertEqual(event.event_type, EventType.ROLE_DEFINITION_DELETED)
        self.assertEqual(event.context["permissions"], [CREATE])
        self.assertEqual(event.context["role_uuid"], role.uuid.hex)

    def test_empty_database_gives_an_empty_snapshot(self):
        with mock.patch.object(
            connection.introspection, "table_names", return_value=[]
        ):
            self.assertEqual(audit.snapshot_roles(), {})

    def test_language_column_added_by_the_upgrade_is_not_a_change(self):
        before = audit.snapshot_roles()
        for definition in before.values():
            del definition["descriptions"]["description_et"]
        audit.record_changes(before, audit.snapshot_roles())
        self.assertEqual(role_events(), [])

    def test_template_column_added_by_the_upgrade_is_not_a_change(self):
        permission_factories.RoleFactory(
            name="CUSTOMER.CLONE",
            content_type=self.role.content_type,
            template=self.role,
        )
        before = audit.snapshot_roles()
        for definition in before.values():
            del definition["template"]
        audit.record_changes(before, audit.snapshot_roles())
        self.assertEqual(role_events(), [])

    def test_changed_template_is_recorded_and_a_renamed_one_is_not(self):
        template = permission_factories.RoleFactory(
            name="CUSTOMER.TEMPLATE", content_type=self.role.content_type
        )
        clone = permission_factories.RoleFactory(
            name="CUSTOMER.CLONE",
            content_type=self.role.content_type,
            template=template,
        )
        with audit.recorded_changes("test"):
            template.name = "CUSTOMER.RENAMED"
            template.save()
        self.assertEqual(role_events(clone.name), [])

        with audit.recorded_changes("test"):
            clone.template = None
            clone.save()
        (event,) = role_events(clone.name)
        self.assertEqual(event.context["old_template"], "CUSTOMER.RENAMED")
        self.assertEqual(event.context["new_template"], "")

    def test_recording_does_not_need_columns_of_later_migrations(self):
        # As after a migration failed halfway: a column this release's model has
        # is not there yet.
        before = audit.snapshot_roles()
        self.role.add_permission(CREATE)
        after = audit.snapshot_roles()
        with connection.cursor() as cursor:
            cursor.execute(
                "ALTER TABLE permissions_role RENAME COLUMN template_id TO later"
            )
        audit.record_changes(before, after)
        self.assertEqual(len(role_events()), 1)

    def test_unreadable_snapshot_is_an_error(self):
        with open(self.snapshot, "w"):
            pass
        with self.assertRaises(CommandError):
            self.run_command("audit_role_changes", "--compare", self.snapshot)


class PublishingFailureTest(TransactionTestCase):
    def test_every_event_is_stored_when_publishing_fails(self):
        content_type = ContentType.objects.get_for_model(Customer)
        roles = [
            permission_factories.RoleFactory(name=name, content_type=content_type)
            for name in ("CUSTOMER.ONE", "CUSTOMER.TWO")
        ]
        before = audit.snapshot_roles()
        for role in roles:
            role.add_permission(CREATE)

        def publish(**kwargs):
            # Not transaction.on_commit, which the test suite runs at once.
            connection.on_commit(mock.Mock(side_effect=ConnectionError))

        event_emitted.connect(publish)
        self.addCleanup(event_emitted.disconnect, publish)
        with self.assertRaises(ConnectionError):
            audit.record_changes(before, audit.snapshot_roles())

        self.assertEqual(len(role_events()), 2)


class CloneRenameAuditTest(test.APITestCase):
    def test_slug_change_records_the_rename_of_the_clone(self):
        staff = structure_factories.UserFactory(is_staff=True)
        customer = structure_factories.CustomerFactory(slug="before")
        self.client.force_authenticate(staff)
        url = permission_factories.RoleFactory.get_url(
            CustomerRole.OWNER, "clone_to_customer"
        )
        response = self.client.post(url, {"customer": customer.uuid.hex})
        self.assertEqual(response.status_code, 201, response.data)
        old_name = response.data["name"]

        customer.slug = "after"
        customer.save()

        (event,) = role_events()
        self.assertEqual(event.context["old_name"], old_name)
        self.assertNotEqual(event.context["role_name"], old_name)
        self.assertEqual(event.context["change_source"], "organization slug change")


class RoleEventFilterTest(test.APITestCase):
    def setUp(self):
        content_type = CustomerRole.OWNER.content_type
        self.role = permission_factories.RoleFactory(
            name="CUSTOMER.ONE", content_type=content_type
        )
        self.other = permission_factories.RoleFactory(
            name="CUSTOMER.TWO", content_type=content_type
        )
        with audit.recorded_changes("test"):
            self.role.add_permission(CREATE)
            self.other.add_permission(CREATE)

    def list_events(self, user, **params):
        self.client.force_authenticate(user)
        response = self.client.get(
            "/api/events/", {"role_uuid": self.role.uuid.hex, **params}
        )
        self.assertEqual(response.status_code, 200)
        return response.data

    def test_staff_lists_events_of_one_role(self):
        events = self.list_events(structure_factories.UserFactory(is_staff=True))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["context"]["role_uuid"], self.role.uuid.hex)

    def test_grants_of_the_role_are_not_included(self):
        event = Event.objects.get(context__role_uuid=self.role.uuid.hex)
        Event.objects.create(
            event_type=EventType.ROLE_GRANTED, message="", context=event.context
        )
        events = self.list_events(structure_factories.UserFactory(is_staff=True))
        self.assertEqual([e["uuid"] for e in events], [event.uuid.hex])

    def test_owner_finds_a_role_through_the_organization_only(self):
        customer = structure_factories.CustomerFactory()
        owner = structure_factories.UserFactory()
        customer.add_user(owner, CustomerRole.OWNER)
        for role in (self.role, self.other):
            models.RoleAvailability.objects.create(role=role, scope=customer)
        with audit.recorded_changes("test"):
            self.role.add_permission(UPDATE)
            self.other.add_permission(UPDATE)

        self.assertEqual(self.list_events(owner), [])
        scope = structure_factories.CustomerFactory.get_url(customer)
        (event,) = self.list_events(owner, scope=scope)
        self.assertEqual(event["context"]["role_uuid"], self.role.uuid.hex)
        self.assertEqual(event["context"]["added_permissions"], [UPDATE])
