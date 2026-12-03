"""Where the before-applications gates fall in a recovery (DRIM §9.6): after
the components no application depends on being up, before the web and
application components and whatever depends on them."""

from django.test import SimpleTestCase

from waldur_mastermind.infosystem import enums
from waldur_mastermind.infosystem.drim import manifest as manifest_module
from waldur_mastermind.infosystem.drim import preflight, recovery

from .test_drim_manifest import DrimSystemBase
from .test_drim_recovery import APPROVAL_ID, SECRET_ID, descriptor, lab_manifest

APPLICATIONS_GATE = "c" * 32
ROLES = {
    "db-1": "database",
    "app-1": "application",
    "app-2": "application",
    "web-1": "web",
    "web-2": "web",
    "bastion-1": "access",
}


def manifest_with_roles(roles=ROLES):
    manifest = lab_manifest()
    spec = manifest["spec"]
    for component in spec["components"]:
        if component["name"] in roles:
            component["role"] = roles[component["name"]]
    # The bastion reaches every tier.
    spec["relationships"] += [
        {"from": "bastion-1", "to": target, "type": "depends-on"}
        for target in ("app-1", "app-2", "db-1")
    ]
    spec["recovery"]["gates"].append(
        {
            "id": APPLICATIONS_GATE,
            "position": "before-applications",
            "kind": "manual",
            "title": "Check the database",
            "timeoutSeconds": 3600,
        }
    )
    return manifest


def boot_order(plan):
    return [
        (stage["key"], stage["components"], stage["phase"])
        for stage in plan["stages"]
        if stage["key"].startswith(("boot", "gate-c"))
    ]


class RecoveryPhasesTest(SimpleTestCase):
    def test_the_database_boots_before_the_gate_and_the_rest_after(self):
        plan = recovery.derive(manifest_with_roles(), descriptor())
        self.assertEqual(plan["errors"], [])
        self.assertEqual(
            boot_order(plan),
            [
                ("boot-1", ["db-1"], recovery.PHASE_INFRASTRUCTURE),
                (f"gate-{APPLICATIONS_GATE}", [], None),
                ("boot-2", ["app-1", "app-2"], recovery.PHASE_APPLICATIONS),
                ("boot-3", ["web-1", "web-2"], recovery.PHASE_APPLICATIONS),
                ("boot-4", ["bastion-1"], recovery.PHASE_APPLICATIONS),
            ],
        )
        keys = [stage["key"] for stage in plan["stages"]]
        self.assertEqual(
            keys,
            [
                f"gate-{APPROVAL_ID}",
                "transfer",
                "restore",
                f"gate-{SECRET_ID}",
                "boot-1",
                f"gate-{APPLICATIONS_GATE}",
                "boot-2",
                "boot-3",
                "boot-4",
                "checks",
                "handover",
            ],
        )
        self.assertEqual(plan["notes"], [])

    def test_an_access_component_on_the_database_only_boots_before_the_gate(self):
        manifest = manifest_with_roles()
        spec = manifest["spec"]
        spec["components"].append(
            {
                "name": "vpn-1",
                "type": "vm",
                "role": "access",
                "targetRef": "vm",
                "disks": [{"name": "root", "role": "system", "sizeGiB": 10}],
                "restore": {"method": "volume-import", "bootOrder": 15},
            }
        )
        spec["relationships"].append(
            {"from": "vpn-1", "to": "db-1", "type": "depends-on"}
        )
        plan = recovery.derive(manifest, descriptor())
        order = boot_order(plan)
        gate_at = order.index((f"gate-{APPLICATIONS_GATE}", [], None))
        before = [name for _, names, _ in order[:gate_at] for name in names]
        after = [name for _, names, _ in order[gate_at + 1 :] for name in names]
        self.assertEqual(before, ["db-1", "vpn-1"])
        self.assertEqual(after, ["app-1", "app-2", "web-1", "web-2", "bastion-1"])

    def test_without_roles_the_gates_follow_the_whole_boot(self):
        manifest = manifest_with_roles(roles={})
        plan = recovery.derive(manifest, descriptor())
        self.assertEqual(
            boot_order(plan),
            [
                ("boot-1", ["db-1"], None),
                ("boot-2", ["app-1", "app-2"], None),
                ("boot-3", ["web-1", "web-2"], None),
                ("boot-4", ["bastion-1"], None),
                (f"gate-{APPLICATIONS_GATE}", [], None),
            ],
        )
        self.assertEqual(len(plan["notes"]), 1)
        self.assertIn("no roles", plan["notes"][0])

    def test_with_no_application_the_gates_follow_the_whole_boot(self):
        roles = dict.fromkeys(ROLES, "other")
        plan = recovery.derive(manifest_with_roles(roles), descriptor())
        order = boot_order(plan)
        self.assertEqual(order[-1], (f"gate-{APPLICATIONS_GATE}", [], None))
        self.assertTrue(
            all(phase == recovery.PHASE_INFRASTRUCTURE for _, _, phase in order[:-1])
        )


class ManifestRoleTest(DrimSystemBase):
    def test_each_component_carries_its_role_and_the_manifest_validates(self):
        self.web.role = enums.ComponentRoles.WEB
        self.web.save()
        self.db.role = enums.ComponentRoles.DATABASE
        self.db.save()
        self.mail.role = enums.ComponentRoles.QUEUE
        self.mail.save()
        manifest = manifest_module.build(self.environment)
        roles = {c["name"]: c["role"] for c in manifest["spec"]["components"]}
        self.assertEqual(
            roles,
            {
                "web-1": "web",
                "web-2": "web",
                "db-1": "database",
                "mail-1": "infrastructure",
            },
        )
        self.assertEqual(preflight.schema_errors(manifest), [])

    def test_a_component_without_a_role_is_other(self):
        manifest = manifest_module.build(self.environment)
        self.assertEqual({c["role"] for c in manifest["spec"]["components"]}, {"other"})
        broken = manifest_module.build(self.environment)
        broken["spec"]["components"][0]["role"] = "frontend"
        self.assertNotEqual(preflight.schema_errors(broken), [])
