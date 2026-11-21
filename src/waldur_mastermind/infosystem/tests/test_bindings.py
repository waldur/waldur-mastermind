import io

from django.core.management import call_command
from rest_framework import status, test

from waldur_core.core.middleware import skip_side_effects
from waldur_core.core.models import Feature
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.infosystem import analysis, bindings, enums, models, tasks
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories


class BindingTestBase(test.APITestCase):
    def setUp(self):
        Feature.objects.update_or_create(
            key="infosystem.enabled", defaults={"value": True}
        )
        for permission in (
            PermissionEnum.CREATE_INFOSYSTEM,
            PermissionEnum.UPDATE_INFOSYSTEM,
            PermissionEnum.DELETE_INFOSYSTEM,
        ):
            CustomerRole.OWNER.add_permission(permission)
        self.fixture = structure_fixtures.ProjectFixture()
        self.customer = self.fixture.customer
        self.project = self.fixture.project
        self.offering = marketplace_factories.OfferingFactory(name="EE02 (Tallinn)")
        self.plan = marketplace_factories.PlanFactory(offering=self.offering)
        self.infosystem = factories.InfosystemFactory(customer=self.customer)
        self.web = factories.ComponentFactory(
            infosystem=self.infosystem,
            name="web",
            selector={"type": "resource", "name_glob": "kp-web-*"},
            expected_min=2,
            expected_max=4,
        )

    def vm(self, name, project=None, plan=None, state=ResourceStates.OK):
        with self.captureOnCommitCallbacks(execute=True):
            resource = marketplace_factories.ResourceFactory(
                name=name,
                project=project or self.project,
                offering=(plan or self.plan).offering,
                plan=plan or self.plan,
                state=ResourceStates.CREATING,
            )
            if state != ResourceStates.CREATING:
                resource.state = state
                resource.save()
        return resource

    def save(self, resource, **changes):
        with self.captureOnCommitCallbacks(execute=True):
            for field, value in changes.items():
                setattr(resource, field, value)
            resource.save()

    def live(self, component):
        return component.bindings.filter(unbound_at__isnull=True)


class SelectorTest(BindingTestBase):
    def test_matching_vm_is_bound_when_it_becomes_ok(self):
        vm = self.vm("kp-web-1", state=ResourceStates.CREATING)
        self.assertFalse(self.live(self.web).exists())
        self.save(vm, state=ResourceStates.OK)
        (binding,) = self.live(self.web)
        self.assertEqual(binding.resource, vm)
        self.assertEqual(binding.origin, enums.BindingOrigins.SELECTOR)

    def test_recreated_vm_keeps_the_component(self):
        old = self.vm("kp-web-1")
        self.save(old, state=ResourceStates.TERMINATING)
        self.save(old, state=ResourceStates.TERMINATED)
        new = self.vm("kp-web-1")

        self.assertEqual(self.web.bindings.count(), 2)
        ended = self.web.bindings.get(resource=old)
        self.assertEqual(ended.unbind_reason, bindings.TERMINATED)
        self.assertEqual(self.live(self.web).get().resource, new)

    def test_rename_out_of_the_glob_ends_the_binding(self):
        vm = self.vm("kp-web-1")
        self.save(vm, name="kp-db-1")
        binding = self.web.bindings.get()
        self.assertEqual(binding.unbind_reason, bindings.NO_LONGER_MATCHES)
        self.assertEqual(binding.resource_name, "kp-db-1")

    def test_move_out_of_project_limited_infosystem_ends_the_binding(self):
        self.infosystem.project = self.project
        self.infosystem.save()
        vm = self.vm("kp-web-1")
        other = structure_factories.ProjectFactory(customer=self.customer)
        self.save(vm, project=other)
        self.assertEqual(
            self.web.bindings.get().unbind_reason, bindings.LEFT_INFOSYSTEM
        )

    def test_resources_of_other_organisations_are_not_bound(self):
        foreign = structure_factories.ProjectFactory()
        self.vm("kp-web-1", project=foreign)
        self.assertFalse(self.web.bindings.exists())

    def test_selector_filters_on_offering_and_plan(self):
        self.web.selector = {
            "type": "resource",
            "plan_uuid": self.plan.uuid.hex,
            "name_glob": "kp-*",
        }
        self.web.save()
        other_plan = marketplace_factories.PlanFactory(offering=self.offering)
        self.vm("kp-a", plan=other_plan)
        matched = self.vm("kp-b")
        self.assertEqual(
            [b.resource for b in self.live(self.web)],
            [matched],
        )

    def test_a_resource_is_bound_to_one_component_only(self):
        other = factories.ComponentFactory(
            infosystem=factories.InfosystemFactory(customer=self.customer),
            name="all",
            selector={"type": "resource"},
        )
        vm = self.vm("kp-web-1")
        holders = models.Binding.objects.filter(resource=vm, unbound_at__isnull=True)
        self.assertEqual(holders.count(), 1)
        holder_component = holders.get().component
        loser = other if holder_component == self.web else self.web
        report = analysis.analyse(loser.infosystem)
        (row,) = [c for c in report["components"] if c["name"] == loser.name]
        self.assertEqual(row["held_elsewhere"][0]["resource_name"], "kp-web-1")
        self.assertEqual(
            row["held_elsewhere"][0]["component_name"], holder_component.name
        )

    def test_daily_task_catches_changes_made_without_side_effects(self):
        with skip_side_effects():
            vm = self.vm("kp-web-1")
        self.assertFalse(self.web.bindings.exists())
        tasks.reevaluate_bindings()
        self.assertEqual(self.live(self.web).get().resource, vm)


class ManualBindingTest(BindingTestBase):
    def setUp(self):
        super().setUp()
        self.namespace = self.vm("permits-ns")
        self.api = factories.ComponentFactory(
            infosystem=self.infosystem, name="api", selector={"type": "manual"}
        )
        self.client.force_authenticate(self.fixture.owner)

    def bind(self, **data):
        return self.client.post(
            factories.ComponentFactory.get_url(self.api) + "bind/",
            {"resource": self.namespace.uuid.hex, **data},
        )

    def test_owner_binds_a_workload_inside_a_namespace(self):
        response = self.bind(scope_kind="Deployment", scope_name="api")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        response = self.bind(scope_kind="Deployment", scope_name="worker")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(self.live(self.api).count(), 2)

    def test_manual_bindings_survive_reevaluation(self):
        self.bind(scope_kind="Deployment", scope_name="api")
        response = self.client.post(
            factories.InfosystemFactory.get_url(self.infosystem) + "reevaluate/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.live(self.api).count(), 1)

    def test_terminated_resource_ends_manual_bindings(self):
        self.bind(scope_kind="Deployment", scope_name="api")
        self.save(self.namespace, state=ResourceStates.TERMINATING)
        self.save(self.namespace, state=ResourceStates.TERMINATED)
        self.assertFalse(self.live(self.api).exists())

    def test_held_object_is_refused_with_the_holder(self):
        self.bind(scope_kind="Deployment", scope_name="api")
        other = factories.ComponentFactory(
            infosystem=factories.InfosystemFactory(
                customer=self.customer, name="tickets"
            ),
            name="web",
            selector={"type": "manual"},
        )
        response = self.client.post(
            factories.ComponentFactory.get_url(other) + "bind/",
            {
                "resource": self.namespace.uuid.hex,
                "scope_kind": "Deployment",
                "scope_name": "api",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(self.infosystem.name, str(response.data))

    def test_resource_of_another_organisation_is_refused(self):
        foreign = marketplace_factories.ResourceFactory()
        response = self.client.post(
            factories.ComponentFactory.get_url(self.api) + "bind/",
            {"resource": foreign.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_unbind(self):
        binding_uuid = self.bind(scope_kind="Deployment", scope_name="api").data["uuid"]
        response = self.client.post(
            factories.ComponentFactory.get_url(self.api) + "unbind/",
            {"binding": binding_uuid},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["unbind_reason"], bindings.UNBOUND_BY_USER)

    def test_project_member_cannot_bind_or_reevaluate(self):
        self.client.force_authenticate(self.fixture.member)
        self.infosystem.project = self.project
        self.infosystem.save()
        self.assertEqual(self.bind().status_code, status.HTTP_403_FORBIDDEN)
        response = self.client.post(
            factories.InfosystemFactory.get_url(self.infosystem) + "reevaluate/"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class AnalysisTest(BindingTestBase):
    def analyse(self, user=None):
        self.client.force_authenticate(user or self.fixture.owner)
        response = self.client.get(
            factories.InfosystemFactory.get_url(self.infosystem) + "analysis/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data

    def row(self, report, name):
        return next(c for c in report["components"] if c["name"] == name)

    def test_count_drift_and_single_point_of_failure(self):
        self.vm("kp-web-1")
        db = factories.ComponentFactory(
            infosystem=self.infosystem,
            name="db",
            selector={"type": "resource", "name_glob": "kp-db-*"},
            expected_max=1,
        )
        self.vm("kp-db-1")
        cache = factories.ComponentFactory(
            infosystem=self.infosystem,
            name="cache",
            selector={"type": "resource", "name_glob": "kp-cache-*"},
        )
        report = self.analyse()
        self.assertEqual(self.row(report, "web")["drift"], ["below_min"])
        self.assertFalse(self.row(report, "web")["single_point_of_failure"])
        self.assertEqual(self.row(report, db.name)["drift"], [])
        self.assertTrue(self.row(report, db.name)["single_point_of_failure"])
        self.assertEqual(self.row(report, cache.name)["drift"], ["none_bound"])
        self.assertEqual(report["single_points_of_failure"], ["cache", "db"])

    def test_mixed_plans(self):
        self.vm("kp-web-1")
        self.vm(
            "kp-web-2", plan=marketplace_factories.PlanFactory(offering=self.offering)
        )
        self.assertIn("mixed_plans", self.row(self.analyse(), "web")["drift"])

    def test_objects_inside_a_resource_are_not_observed(self):
        namespace = self.vm("permits-ns")
        api = factories.ComponentFactory(
            infosystem=self.infosystem, name="api", selector={"type": "manual"}
        )
        bindings.bind(api, namespace, enums.BindingOrigins.MANUAL, "Deployment", "api")
        self.assertIn("not_observed", self.row(self.analyse(), "api")["drift"])

    def test_sites_spanned_and_unknown_availability(self):
        self.vm("kp-web-1")
        self.vm("kp-web-2")
        call_command(
            "map_offering_sites",
            "--pattern",
            "EE02*",
            "--site",
            "EE02",
            "--jurisdiction",
            "EE",
            stdout=io.StringIO(),
        )
        report = self.analyse()
        self.assertEqual(report["sites"], ["EE02"])
        self.assertEqual(report["availability"]["missing_promises"], ["EE02 (Tallinn)"])
        self.assertEqual(report["availability"]["status"], "unknown")

        standby_offering = marketplace_factories.OfferingFactory(name="EE03 (Harku)")
        models.OfferingSite.objects.create(
            offering=standby_offering, site="EE03", jurisdiction="EE"
        )
        self.vm(
            "kp-web-3",
            plan=marketplace_factories.PlanFactory(offering=standby_offering),
        )
        self.assertEqual(self.analyse()["sites"], ["EE02", "EE03"])

    def test_unmapped_offerings_are_listed(self):
        self.vm("kp-web-1")
        report = self.analyse()
        self.assertEqual(report["sites"], [])
        self.assertEqual(report["components_without_site"], ["web"])

    def test_member_of_another_project_cannot_see_analysis(self):
        self.infosystem.project = self.project
        self.infosystem.save()
        other_project = structure_factories.ProjectFactory(customer=self.customer)
        outsider = structure_factories.UserFactory()
        other_project.add_user(outsider, ProjectRole.MEMBER)
        self.client.force_authenticate(outsider)
        response = self.client.get(
            factories.InfosystemFactory.get_url(self.infosystem) + "analysis/"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class MapOfferingSitesTest(test.APITestCase):
    def test_dry_run_changes_nothing(self):
        marketplace_factories.OfferingFactory(name="EE01 (GDC)")
        out = io.StringIO()
        call_command(
            "map_offering_sites",
            "--pattern",
            "EE01*",
            "--site",
            "EE01",
            "--dry-run",
            stdout=out,
        )
        self.assertIn("EE01 (GDC) -> EE01", out.getvalue())
        self.assertFalse(models.OfferingSite.objects.exists())
