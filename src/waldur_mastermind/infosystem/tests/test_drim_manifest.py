from rest_framework import test

from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.infosystem import enums, models
from waldur_mastermind.infosystem.drim import manifest, preflight
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_openstack import models as openstack_models
from waldur_openstack.tests import factories as openstack_factories

from . import factories


class DrimSystemBase(test.APITestCase):
    """web-1 and web-2 call db-1 on 5432; mail-1 is part of the system and
    talks to nobody."""

    def setUp(self):
        factories.enable_environments()
        self.fixture = structure_fixtures.ProjectFixture()
        self.customer = self.fixture.customer
        self.project = self.fixture.project
        self.tenant = openstack_factories.TenantFactory(project=self.project)
        self.service_settings = self.tenant.service_settings
        self.network = openstack_factories.NetworkFactory(
            tenant=self.tenant, name="backend net"
        )
        self.subnet = openstack_factories.SubNetFactory(
            tenant=self.tenant,
            network=self.network,
            cidr="10.70.0.0/24",
            gateway_ip="10.70.0.1",
            dns_nameservers=["8.8.8.8"],
        )
        self.offering = marketplace_factories.OfferingFactory(
            type="OpenStack.Instance", customer=self.customer
        )
        self.web_group = self.group("is-web")
        self.db_group = self.group("is-db")
        self.mail_group = self.group("is-mail")
        self.rule(self.web_group, 443, cidr="0.0.0.0/0")
        self.rule(self.db_group, 5432, remote=self.web_group)
        self.rule(
            self.db_group, None, direction="egress", cidr="0.0.0.0/0", protocol=""
        )

        self.environment = factories.InfosystemEnvironmentFactory(
            customer=self.customer, project=self.project, name="Lab Three Tier"
        )
        self.web = self.component("web")
        self.db = self.component("db")
        self.mail = self.component("mail")
        self.vm(self.web, "web-1", self.web_group, "10.70.0.11")
        self.vm(self.web, "web-2", self.web_group, "10.70.0.12")
        db = self.vm(self.db, "db-1", self.db_group, "10.70.0.20")
        openstack_factories.VolumeFactory(
            tenant=self.tenant,
            service_settings=self.service_settings,
            instance=db,
            bootable=False,
            device="/dev/vdb",
            size=5 * 1024,
            name="db-1-data",
        )
        self.vm(self.mail, "mail-1", self.mail_group, "10.70.0.30")
        self.dependency = models.Dependency.objects.create(
            environment=self.environment,
            from_component=self.web,
            to_component=self.db,
            port=5432,
            protocol="tcp",
            type=enums.DependencyTypes.DEPENDS_ON,
            origin="detected",
            confirmed=True,
        )

    def group(self, name):
        group = openstack_factories.SecurityGroupFactory(
            name=name, tenant=self.tenant, service_settings=self.service_settings
        )
        group.rules.all().delete()
        return group

    def rule(
        self, group, port, cidr=None, remote=None, direction="ingress", protocol="tcp"
    ):
        return openstack_factories.SecurityGroupRuleFactory(
            security_group=group,
            direction=direction,
            protocol=protocol,
            from_port=port,
            to_port=port,
            cidr=cidr,
            remote_group=remote,
            ethertype="IPv4",
        )

    def component(self, name):
        return factories.ComponentFactory(
            environment=self.environment, name=name, selector={"type": "manual"}
        )

    def vm(self, component, name, group, ip, backend_id=None):
        instance = openstack_factories.InstanceFactory(
            name=name,
            tenant=self.tenant,
            service_settings=self.service_settings,
            project=self.project,
            cores=1,
            ram=2048,
            backend_id=backend_id or f"server-{name}",
        )
        instance.security_groups.add(group)
        # The factory attaches volumes of its own; this system has its own.
        instance.volumes.all().delete()
        openstack_factories.VolumeFactory(
            tenant=self.tenant,
            service_settings=self.service_settings,
            instance=instance,
            bootable=True,
            device="/dev/vda",
            size=10 * 1024,
            name="",
        )
        port = openstack_factories.PortFactory(
            tenant=self.tenant,
            service_settings=self.service_settings,
            network=self.network,
            subnet=self.subnet,
            instance=instance,
            mac_address="fa:16:3e:00:00:01",
            fixed_ips=[{"ip_address": ip, "subnet_id": self.subnet.backend_id}],
            port_security_enabled=True,
            backend_id=f"port-{instance.backend_id}",
        )
        port.security_groups.add(group)
        resource = marketplace_factories.ResourceFactory(
            offering=self.offering, project=self.project, name=name, scope=instance
        )
        factories.BindingFactory(component=component, resource=resource)
        return instance

    def build(self):
        return manifest.build(self.environment)

    def by_name(self, built):
        return {c["name"]: c for c in built["spec"]["components"]}


class ManifestTest(DrimSystemBase):
    def test_the_manifest_validates_against_the_schema(self):
        built = self.build()
        self.assertEqual(preflight.schema_errors(built), [])
        self.assertEqual(built["apiVersion"], "drim/v1beta1")
        self.assertEqual(built["metadata"]["name"], "lab-three-tier")
        self.assertEqual(built["metadata"]["id"], str(self.environment.uuid))

    def test_one_vm_component_per_instance(self):
        components = self.by_name(self.build())
        self.assertEqual(set(components), {"web-1", "web-2", "db-1", "mail-1"})
        db = components["db-1"]
        self.assertEqual(
            db["requirements"], {"cpu": 1, "memoryGiB": 2, "architecture": "x86_64"}
        )
        self.assertEqual(
            [(d["name"], d["role"], d["sizeGiB"]) for d in db["disks"]],
            [("root", "system", 10), ("data-0", "data", 5)],
        )
        self.assertEqual(db["source"]["platform"], "openstack")
        self.assertEqual(db["source"]["serverId"], "server-db-1")
        # The volumes in disk order, the root first.
        self.assertEqual(
            [(v["disk"], v["bootable"]) for v in db["source"]["volumes"]],
            [("root", True), ("data-0", False)],
        )

    def test_topology_names_peer_groups_and_keeps_egress(self):
        db = self.by_name(self.build())["db-1"]
        topology = db["topology"]
        self.assertEqual(
            topology["networks"],
            [
                {
                    "name": "backend-net",
                    "cidr": "10.70.0.0/24",
                    "gateway": "10.70.0.1",
                    "dns": ["8.8.8.8"],
                }
            ],
        )
        self.assertEqual(
            topology["interfaces"][0]["addresses"],
            [{"ip": "10.70.0.20", "subnet": "backend-net"}],
        )
        self.assertEqual(topology["interfaces"][0]["securityGroups"], ["is-db"])
        rules = topology["securityGroups"][0]["rules"]
        self.assertIn(
            {
                "direction": "ingress",
                "protocol": "tcp",
                "ports": "5432",
                "remoteRef": "is-web",
            },
            rules,
        )
        self.assertIn(
            {"direction": "egress", "protocol": "any", "remote": "0.0.0.0/0"}, rules
        )

    def test_dependencies_become_gated_relationships_and_boot_order(self):
        built = self.build()
        relationships = built["spec"]["relationships"]
        self.assertEqual(
            sorted((r["from"], r["to"]) for r in relationships),
            [("web-1", "db-1"), ("web-2", "db-1")],
        )
        gate = relationships[0]["startupGate"]
        self.assertEqual(
            gate,
            {
                "check": "tcp",
                "from": "dr-service",
                "target": "db-1:5432",
                "timeoutSeconds": 600,
            },
        )
        components = self.by_name(built)
        self.assertEqual(components["db-1"]["restore"]["bootOrder"], 10)
        self.assertEqual(components["web-1"]["restore"]["bootOrder"], 20)
        self.assertEqual(components["mail-1"]["restore"]["bootOrder"], 10)

    def test_permitted_and_denied_flows_are_both_checked(self):
        levels = {
            level["name"]: level
            for level in self.build()["spec"]["validation"]["levels"]
        }
        checks = levels["connectivity"]["checks"]
        self.assertIn(
            {
                "type": "tcp",
                "from": "web-1",
                "target": "db-1:5432",
                "expect": "reachable",
            },
            checks,
        )
        self.assertIn(
            {
                "type": "tcp",
                "from": "mail-1",
                "target": "db-1:5432",
                "expect": "blocked",
            },
            checks,
        )
        self.assertNotIn(
            {
                "type": "tcp",
                "from": "web-2",
                "target": "db-1:5432",
                "expect": "blocked",
            },
            checks,
        )
        self.assertEqual(
            [c["target"] for c in levels["infrastructure"]["checks"]],
            ["db-1", "mail-1", "web-1", "web-2"],
        )

    def test_unconfirmed_and_dismissed_dependencies_are_left_out(self):
        self.dependency.confirmed = False
        self.dependency.save()
        self.assertEqual(self.build()["spec"]["relationships"], [])

    def test_a_dependency_cycle_is_refused(self):
        models.Dependency.objects.create(
            environment=self.environment,
            from_component=self.db,
            to_component=self.web,
            port=443,
            type=enums.DependencyTypes.DEPENDS_ON,
            origin="user",
            confirmed=True,
        )
        with self.assertRaises(manifest.ManifestError) as error:
            self.build()
        self.assertIn("cycle", str(error.exception))

    def test_policy_fills_labels_runbook_and_backup_policy(self):
        store = models.DRStore.objects.create(
            customer=self.customer,
            name="lab",
            endpoint="http://127.0.0.1:13900",
            bucket="drim-packages",
            access_key="key",
            secret_key="secret",
        )
        policy = models.DRPolicy.objects.create(
            environment=self.environment,
            store=store,
            rpo_seconds=86400,
            rto_seconds=8 * 3600,
            schedule="0 3 * * *",
            secrets_required=[{"name": "db-password", "consumedBy": ["db-1"]}],
            application_checks=[
                {"type": "tcp", "from": "dr-service", "target": "db-1:5432"}
            ],
        )
        models.DRGate.objects.create(
            policy=policy,
            kind=enums.DRGateKinds.MANUAL,
            title="Switch DNS",
            instructions="Switch DNS by hand.",
        )
        built = self.build()
        self.assertEqual(preflight.schema_errors(built), [])
        self.assertEqual(built["metadata"]["labels"], {"rpo": "1d", "rto": "8h"})
        self.assertIn("Switch DNS by hand.", built["metadata"]["runbook"])
        self.assertEqual(built["spec"]["backupPolicy"]["schedule"], "0 3 * * *")
        self.assertNotIn("encryption", built["spec"]["backupPolicy"])
        self.assertEqual(built["spec"]["secretsRequired"][0]["name"], "db-password")
        self.assertIn(
            "application",
            [level["name"] for level in built["spec"]["validation"]["levels"]],
        )

    def test_no_instances_is_an_error(self):
        empty = factories.InfosystemEnvironmentFactory(customer=self.customer)
        with self.assertRaises(manifest.ManifestError):
            manifest.build(empty)


class PreflightTest(DrimSystemBase):
    def rows(self, built=None):
        descriptor = preflight.known_descriptors()["rhosp17"]
        result = preflight.run(built or self.build(), descriptor)
        return result, {(r["area"], r["item"]): r for r in result["rows"]}

    def test_against_the_lab_descriptor(self):
        result, rows = self.rows()
        self.assertEqual(result["target"], "rhosp17")
        self.assertEqual(rows[("schema", "drim-v1beta1")]["support"], "faithful")
        self.assertEqual(rows[("disks", "db-1 device paths")]["support"], "degraded")
        self.assertEqual(rows[("disks", "db-1.root")]["support"], "degraded")
        self.assertEqual(
            rows[("network", "security groups: icmp")]["support"], "faithful"
        )
        self.assertEqual(
            rows[("orchestration", "gate web-1->db-1")]["status"], "declared"
        )
        self.assertEqual(
            rows[("validation", "application level")]["support"], "degraded"
        )
        self.assertEqual(
            rows[("consistency", "db-1 requested=crash")]["support"], "faithful"
        )
        self.assertEqual(result["blocking"], 0)

    def test_rto_arithmetic_from_the_descriptor_throughput(self):
        built = self.build()
        built["metadata"]["labels"] = {"rto": "1m"}
        result, rows = self.rows(built)
        row = next(r for r in result["rows"] if r["area"] == "rto")
        self.assertEqual(row["support"], "unsupported")
        self.assertIn("cannot meet its own RTO", row["why"])

    def test_a_cycle_and_a_dangling_check_are_blocking(self):
        built = self.build()
        built["spec"]["relationships"].append(
            {"from": "db-1", "to": "web-1", "type": "depends-on"}
        )
        built["spec"]["validation"]["levels"][1]["checks"].append(
            {"type": "vm-running", "target": "ghost"}
        )
        result, rows = self.rows(built)
        self.assertEqual(rows[("manifest", "relationships")]["support"], "unsupported")
        self.assertEqual(
            rows[("manifest", "check vm-running target=ghost")]["support"],
            "unsupported",
        )
        self.assertGreaterEqual(result["blocking"], 2)

    def test_without_a_descriptor_the_target_is_unknown(self):
        result = preflight.run(self.build(), None)
        target = [r for r in result["rows"] if r["area"] == "target"]
        self.assertEqual(target[0]["support"], "unknown")


class ApplicationCheckComponentNamesTest(DrimSystemBase):
    """The checks editor offers the infosystem's components ("web", "db");
    the manifest names one component per instance ("web-1", "web-2",
    "db-1"). A check naming an infosystem component is written as one
    check per instance of it."""

    def build_with(self, checks):
        models.DRPolicy.objects.create(
            environment=self.environment, application_checks=checks
        )
        return self.build()

    def application(self, built):
        return next(
            level["checks"]
            for level in built["spec"]["validation"]["levels"]
            if level["name"] == "application"
        )

    def test_an_http_target_names_every_instance_of_the_component(self):
        checks = self.application(
            self.build_with(
                [{"type": "http", "target": "web:443", "expectStatus": 200}]
            )
        )
        self.assertEqual(
            checks,
            [
                {"type": "http", "target": "web-1:443", "expectStatus": 200},
                {"type": "http", "target": "web-2:443", "expectStatus": 200},
            ],
        )

    def test_an_http_url_target_has_its_host_replaced(self):
        checks = self.application(
            self.build_with(
                [{"type": "http", "target": "https://db/health", "expectStatus": 200}]
            )
        )
        self.assertEqual([check["target"] for check in checks], ["https://db-1/health"])

    def test_from_and_target_expand_to_their_cross_product(self):
        checks = self.application(
            self.build_with(
                [
                    {
                        "type": "tcp",
                        "from": "web",
                        "target": "db:5432",
                        "expect": "reachable",
                        "timeoutSeconds": 5,
                    }
                ]
            )
        )
        self.assertEqual(
            checks,
            [
                {
                    "type": "tcp",
                    "from": "web-1",
                    "target": "db-1:5432",
                    "expect": "reachable",
                    "timeoutSeconds": 5,
                },
                {
                    "type": "tcp",
                    "from": "web-2",
                    "target": "db-1:5432",
                    "expect": "reachable",
                    "timeoutSeconds": 5,
                },
            ],
        )

    def test_dr_service_manifest_names_and_unknown_names_are_kept(self):
        factories.ComponentFactory(
            environment=self.environment,
            name="search",
            kind=enums.ComponentKinds.PLANNED,
            selector={"type": "manual"},
        )
        factories.ComponentFactory(
            environment=self.environment,
            name="db volumes",
            selector={"type": "manual"},
        )
        kept = [
            {"type": "tcp", "from": "dr-service", "target": "db-1:5432"},
            {"type": "tcp", "from": "web-2", "target": "db-1:5432"},
            {"type": "tcp", "target": "ghost:80"},
            {"type": "tcp", "from": "ghost", "target": "db-1:5432"},
            # A planned component has no instance yet, and a volumes
            # component no instance at all: nothing to expand them into.
            {"type": "tcp", "target": "search:9200"},
            {"type": "vm-running", "target": "db volumes"},
        ]
        checks = self.application(
            self.build_with(
                [*kept, {"type": "tcp", "from": "dr-service", "target": "web:443"}]
            )
        )
        self.assertEqual(
            checks,
            [
                *kept,
                {"type": "tcp", "from": "dr-service", "target": "web-1:443"},
                {"type": "tcp", "from": "dr-service", "target": "web-2:443"},
            ],
        )

    def test_a_script_check_runs_on_every_instance(self):
        checks = self.application(
            self.build_with(
                [{"type": "script", "script": "/opt/check.sh", "runOn": "web"}]
            )
        )
        self.assertEqual([check["runOn"] for check in checks], ["web-1", "web-2"])

    def test_a_component_expands_even_when_an_instance_carries_its_name(self):
        app = self.component("app")
        self.vm(app, "app", self.web_group, "10.70.0.41")
        self.vm(app, "app-b", self.web_group, "10.70.0.42")
        cache = self.component("cache")
        self.vm(cache, "cache", self.web_group, "10.70.0.51", "server-cache-a")
        self.vm(cache, "cache", self.web_group, "10.70.0.52", "server-cache-b")
        checks = self.application(
            self.build_with(
                [
                    {"type": "tcp", "target": "app:80"},
                    {"type": "tcp", "target": "cache:6379"},
                    # A machine's own name, not a component's, names it alone.
                    {"type": "tcp", "target": "web-2:443"},
                ]
            )
        )
        self.assertEqual(
            [check["target"] for check in checks],
            ["app:80", "app-b:80", "cache:6379", "cache-2:6379", "web-2:443"],
        )

    def test_preflight_has_no_unsupported_check_rows(self):
        built = self.build_with(
            [
                {"type": "http", "target": "web:443", "expectStatus": 200},
                {"type": "tcp", "from": "web", "target": "db:5432"},
                {"type": "tcp", "from": "dr-service", "target": "mail:25"},
            ]
        )
        self.assertEqual(preflight.schema_errors(built), [])
        result = preflight.run(built, preflight.known_descriptors()["rhosp17"])
        unsupported = [
            row
            for row in result["rows"]
            if row["support"] == "unsupported" and row["item"].startswith("check ")
        ]
        self.assertEqual(unsupported, [])

    def test_an_operation_on_an_older_package_gets_the_checks_expanded(self):
        policy = models.DRPolicy.objects.create(environment=self.environment)
        built = self.build()
        built["spec"]["validation"]["levels"].append(
            {
                "name": "application",
                "checks": [{"type": "tcp", "from": "web", "target": "db:5432"}],
            }
        )
        package = models.DRPackage.objects.create(
            environment=self.environment, revision="r1", manifest=built
        )
        result = manifest.for_operation(package, policy, enums.DROperations.VALIDATE)
        self.assertEqual(
            [(c["from"], c["target"]) for c in self.application(result)],
            [("web-1", "db-1:5432"), ("web-2", "db-1:5432")],
        )

    def test_an_older_package_expands_to_the_machines_it_captured(self):
        # web-1 is captured, then deleted, and a new server is bound to db
        # under the same name: the package's db is still db-1 alone.
        policy = models.DRPolicy.objects.create(environment=self.environment)
        built = self.build()
        built["spec"]["validation"]["levels"].append(
            {
                "name": "application",
                "checks": [
                    {"type": "script", "script": "/opt/check.sh", "runOn": "db"},
                    {"type": "script", "script": "/opt/check.sh", "runOn": "web"},
                ],
            }
        )
        package = models.DRPackage.objects.create(
            environment=self.environment, revision="r1", manifest=built
        )
        openstack_models.Instance.objects.get(name="web-1").delete()
        self.vm(self.db, "web-1", self.db_group, "10.70.0.21", "server-new")
        result = manifest.for_operation(package, policy, enums.DROperations.VALIDATE)
        self.assertEqual(
            [check["runOn"] for check in self.application(result)], ["db-1", "web-2"]
        )


class SlugTest(test.APISimpleTestCase):
    def test_german_letters_are_spelled_out(self):
        self.assertEqual(
            manifest.slug("Wiederherstellung Rechenzentrum Süd"),
            "wiederherstellung-rechenzentrum-sued",
        )
        self.assertEqual(manifest.slug("Größe Ärger Öl"), "groesse-aerger-oel")

    def test_other_accents_are_dropped(self):
        self.assertEqual(manifest.slug("Café Ñandú"), "cafe-nandu")

    def test_ascii_names_are_unchanged(self):
        self.assertEqual(manifest.slug("Lab DR tenant"), "lab-dr-tenant")
