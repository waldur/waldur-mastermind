from importlib import import_module
from pathlib import Path

import yaml
from django.apps import apps
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from rest_framework import test

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import Role, RolePermission
from waldur_core.structure.models import Customer
from waldur_mastermind.marketplace.models import Offering, ServiceProvider

PERMISSIONS_YAML = Path(settings.BASE_DIR) / "docker/rootfs/etc/waldur/permissions.yaml"
PERMISSION = PermissionEnum.PUSH_SOFTWARE_CATALOG.value
HOLDERS = {"CUSTOMER.OWNER", "CUSTOMER.MANAGER", "OFFERING.MANAGER"}

migration = import_module(
    "waldur_core.permissions.migrations.0042_software_catalog_push_permission"
)


class SoftwareCatalogPushPermissionGrantTest(test.APITestCase):
    def test_permissions_yaml_grants_it_to_offering_managers_and_owners(self):
        holders = {
            row["role"]
            for row in yaml.safe_load(PERMISSIONS_YAML.read_text())
            if PERMISSION in row["permissions"]
        }
        self.assertEqual(holders, HOLDERS)


class SoftwareCatalogPushPermissionMigrationTest(test.APITestCase):
    def system_role(self, name, model):
        role, _ = Role.objects.get_or_create(
            name=name,
            content_type=ContentType.objects.get_for_model(model),
            defaults={"is_system_role": True},
        )
        return role

    def test_default_roles_and_their_clones_get_it(self):
        owner = self.system_role("CUSTOMER.OWNER", Customer)
        support = self.system_role("CUSTOMER.SUPPORT", Customer)
        provider_manager = self.system_role("CUSTOMER.MANAGER", ServiceProvider)
        offering_manager = self.system_role("OFFERING.MANAGER", Offering)
        owner_clone = Role.objects.create(
            name="CUSTOMER.acme.OWNER", content_type=owner.content_type, template=owner
        )
        owner_clone.add_permission(PermissionEnum.UPDATE_OFFERING)
        # An owner clone tailored to leave offering management out.
        tailored_clone = Role.objects.create(
            name="CUSTOMER.beta.OWNER", content_type=owner.content_type, template=owner
        )
        support_clone = Role.objects.create(
            name="CUSTOMER.acme.SUPPORT",
            content_type=support.content_type,
            template=support,
        )
        RolePermission.objects.filter(permission=PERMISSION).delete()

        migration.grant_software_catalog_push(apps, None)
        migration.grant_software_catalog_push(apps, None)  # idempotent

        holders = sorted(
            RolePermission.objects.filter(permission=PERMISSION).values_list(
                "role__name", flat=True
            )
        )
        self.assertEqual(
            holders,
            sorted(
                [
                    owner.name,
                    owner_clone.name,
                    provider_manager.name,
                    offering_manager.name,
                ]
            ),
        )
        self.assertNotIn(support_clone.name, holders)
        self.assertNotIn(tailored_clone.name, holders)
