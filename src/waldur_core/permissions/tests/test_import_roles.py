import io
import os
import tempfile

import yaml
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.test import TestCase

from waldur_core.permissions.enums import TYPE_MAP
from waldur_core.permissions.models import Role, RolePermission

SHIPPED_ROLES = os.path.join(
    settings.BASE_DIR, "docker/rootfs/etc/waldur/permissions.yaml"
)


def run_import_roles(rows, *args):
    out = io.StringIO()
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml") as f:
        yaml.safe_dump(rows, f)
        f.flush()
        call_command("import_roles", f.name, *args, stdout=out)
    return out.getvalue()


def shipped_role(name):
    with open(SHIPPED_ROLES) as f:
        return next(row for row in yaml.safe_load(f) if row["role"] == name)


def permissions_of(name):
    return set(
        RolePermission.objects.filter(role__name=name).values_list(
            "permission", flat=True
        )
    )


class ImportRolesCommandTest(TestCase):
    def test_creates_a_new_role_with_permissions(self):
        run_import_roles(
            [
                {
                    "role": "TEST.NEW_ROLE",
                    "scope": "customer",
                    "permissions": ["CUSTOMER.LIST_USERS"],
                }
            ]
        )

        role = Role.objects.get(name="TEST.NEW_ROLE")
        self.assertTrue(role.is_system_role)
        self.assertEqual(
            {p.permission for p in RolePermission.objects.filter(role=role)},
            {"CUSTOMER.LIST_USERS"},
        )

    def test_replaces_the_full_permission_set_of_an_existing_role(self):
        customer_ct = ContentType.objects.get_by_natural_key(*TYPE_MAP["customer"])
        role = Role.objects.create(
            name="TEST.EXISTING_ROLE", content_type=customer_ct, is_system_role=True
        )
        RolePermission.objects.create(role=role, permission="CUSTOMER.LIST_USERS")

        run_import_roles(
            [
                {
                    "role": "TEST.EXISTING_ROLE",
                    "scope": "customer",
                    "permissions": ["PROJECT.LIST"],
                }
            ]
        )

        self.assertEqual(
            {p.permission for p in RolePermission.objects.filter(role=role)},
            {"PROJECT.LIST"},
        )

    def test_is_active_false_deactivates_the_role(self):
        customer_ct = ContentType.objects.get_by_natural_key(*TYPE_MAP["customer"])
        role = Role.objects.create(
            name="TEST.ACTIVE_ROLE",
            content_type=customer_ct,
            is_system_role=True,
            is_active=True,
        )

        run_import_roles(
            [
                {
                    "role": "TEST.ACTIVE_ROLE",
                    "scope": "customer",
                    "permissions": [],
                    "is_active": False,
                }
            ]
        )

        role.refresh_from_db()
        self.assertFalse(role.is_active)

    def test_is_active_true_leaves_an_active_role_active(self):
        customer_ct = ContentType.objects.get_by_natural_key(*TYPE_MAP["customer"])
        role = Role.objects.create(
            name="TEST.ACTIVE_ROLE",
            content_type=customer_ct,
            is_system_role=True,
            is_active=True,
        )

        run_import_roles(
            [
                {
                    "role": "TEST.ACTIVE_ROLE",
                    "scope": "customer",
                    "permissions": [],
                    "is_active": True,
                }
            ]
        )

        role.refresh_from_db()
        self.assertTrue(role.is_active)


class CustomRolesOverridingShippedRolesTest(TestCase):
    """initdb imports permissions.yaml, then custom-roles.yaml with --defaults.

    A custom list for a built-in role replaces its permissions, so a permission
    a release adds to that role is granted and removed again on every deploy.
    """

    def setUp(self):
        out = io.StringIO()
        call_command("import_roles", SHIPPED_ROLES, stdout=out)
        self.shipped_import_output = out.getvalue()
        self.owner = shipped_role("CUSTOMER.OWNER")
        self.dropped = {"OFFERING.MANAGE_AGENT", "OFFERING.UPDATE_AGENT_CONFIGURATION"}
        self.older_owner = {
            **self.owner,
            "permissions": sorted(set(self.owner["permissions"]) - self.dropped),
        }

    def test_warns_about_each_shipped_permission_the_custom_list_drops(self):
        output = run_import_roles([self.older_owner], "--defaults", SHIPPED_ROLES)

        self.assertIn("Role CUSTOMER.OWNER replaces the permissions", output)
        self.assertIn(
            "OFFERING.MANAGE_AGENT, OFFERING.UPDATE_AGENT_CONFIGURATION", output
        )
        self.assertIn("waldur.customRolePermissions", output)
        # The replace semantics stay: the warning does not keep them.
        self.assertFalse(permissions_of("CUSTOMER.OWNER") & self.dropped)

    def test_no_warning_when_the_custom_list_keeps_the_shipped_permissions(self):
        extended = {
            **self.owner,
            "permissions": [*self.owner["permissions"], "PROJECT.LIST"],
        }
        output = run_import_roles([extended], "--defaults", SHIPPED_ROLES)

        self.assertNotIn("replaces the permissions", output)
        self.assertIn("PROJECT.LIST", permissions_of("CUSTOMER.OWNER"))

    def test_no_warning_for_a_role_the_shipped_file_does_not_define(self):
        output = run_import_roles(
            [
                {
                    "role": "CUSTOMER.AUDITOR",
                    "scope": "customer",
                    "permissions": ["CUSTOMER.LIST_USERS", "CUSTOMER.VIEW_TEAM"],
                }
            ],
            "--defaults",
            SHIPPED_ROLES,
        )

        self.assertNotIn("replaces the permissions", output)

    def test_importing_the_shipped_file_itself_is_silent(self):
        self.assertNotIn("replaces the permissions", self.shipped_import_output)
        output = io.StringIO()
        call_command(
            "import_roles", SHIPPED_ROLES, "--defaults", SHIPPED_ROLES, stdout=output
        )
        self.assertNotIn("replaces the permissions", output.getvalue())

    def test_without_defaults_the_import_is_unchanged(self):
        output = run_import_roles([self.older_owner])

        self.assertNotIn("replaces the permissions", output)
        self.assertFalse(permissions_of("CUSTOMER.OWNER") & self.dropped)

    def write_yaml(self, data):
        f = tempfile.NamedTemporaryFile(mode="w", suffix=".yaml")
        self.addCleanup(f.close)
        f.write(data if isinstance(data, str) else yaml.safe_dump(data))
        f.flush()
        return f.name

    def test_permissions_the_override_restores_or_drops_are_not_reported(self):
        override = self.write_yaml(
            [
                {
                    "role": "CUSTOMER.OWNER",
                    "add_permissions": ["OFFERING.MANAGE_AGENT"],
                    "drop_permissions": ["OFFERING.UPDATE_AGENT_CONFIGURATION"],
                }
            ]
        )
        output = run_import_roles(
            [self.older_owner], "--defaults", SHIPPED_ROLES, "--override", override
        )

        self.assertNotIn("replaces the permissions", output)

    def test_override_for_another_role_does_not_silence_the_warning(self):
        override = self.write_yaml(
            [{"role": "PROJECT.ADMIN", "add_permissions": ["OFFERING.MANAGE_AGENT"]}]
        )
        output = run_import_roles(
            [self.older_owner], "--defaults", SHIPPED_ROLES, "--override", override
        )

        self.assertIn(
            "OFFERING.MANAGE_AGENT, OFFERING.UPDATE_AGENT_CONFIGURATION", output
        )

    def test_malformed_reference_files_warn_and_import(self):
        broken = self.write_yaml("- role: [unclosed\n")
        not_a_list = self.write_yaml({"role": "CUSTOMER.OWNER"})
        output = run_import_roles(
            [self.older_owner], "--defaults", broken, "--override", not_a_list
        )

        self.assertIn("Cannot read default roles", output)
        self.assertIn("Ignoring role overrides", output)
        self.assertFalse(permissions_of("CUSTOMER.OWNER") & self.dropped)

    def test_unreadable_defaults_file_warns_and_imports(self):
        output = run_import_roles(
            [self.older_owner], "--defaults", "/nonexistent/permissions.yaml"
        )

        self.assertIn("Cannot read default roles", output)
        self.assertFalse(permissions_of("CUSTOMER.OWNER") & self.dropped)
