import io

from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.core import events as domain_events
from waldur_core.core.middleware import skip_side_effects
from waldur_core.core.models import Feature
from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_core.structure.utils import move_project
from waldur_mastermind.infosystem import (
    analysis,
    bindings,
    enums,
    handlers,
    models,
    tasks,
)
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import events as resource_events
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories


class BindingTestBase(test.APITestCase):
    def setUp(self):
        factories.enable_environments()
        for permission in (
            PermissionEnum.CREATE_INFOSYSTEM,
            PermissionEnum.UPDATE_INFOSYSTEM,
            PermissionEnum.DELETE_INFOSYSTEM,
        ):
            CustomerRole.OWNER.add_permission(permission)
        self.fixture = structure_fixtures.ProjectFixture()
        self.customer = self.fixture.customer
        self.project = self.fixture.project
        self.offering = marketplace_factories.OfferingFactory(
            name="EE02 (Tallinn)", type="OpenStack.Instance"
        )
        self.plan = marketplace_factories.PlanFactory(offering=self.offering)
        self.environment = factories.InfosystemEnvironmentFactory(
            customer=self.customer
        )
        self.web = factories.ComponentFactory(
            environment=self.environment,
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

    def test_move_out_of_project_limited_environment_ends_the_binding(self):
        self.environment.project = self.project
        self.environment.save()
        vm = self.vm("kp-web-1")
        other = structure_factories.ProjectFactory(customer=self.customer)
        with self.captureOnCommitCallbacks(execute=True):
            resources_utils.move_resource(vm, other)
        self.assertEqual(
            self.web.bindings.get().unbind_reason, bindings.LEFT_INFOSYSTEM
        )

    def test_a_plan_change_out_of_the_selector_ends_the_binding(self):
        self.web.selector = {"type": "resource", "plan_uuid": self.plan.uuid.hex}
        self.web.save()
        vm = self.vm("kp-web-1")
        other_plan = marketplace_factories.PlanFactory(offering=self.offering)
        self.save(vm, plan=other_plan)
        self.assertEqual(
            self.web.bindings.get().unbind_reason, bindings.NO_LONGER_MATCHES
        )

    def test_resource_changes_reach_the_bindings_through_resource_events(self):
        # Nothing at startup notices a missing subscription; one in the
        # transaction would bind from a change that may still roll back.
        for event_type in (
            resource_events.ResourceActivated,
            resource_events.ResourceTerminated,
            resource_events.ResourcePlanChanged,
            resource_events.ResourceMoved,
            resource_events.ResourceRenamed,
        ):
            with self.subTest(event_type.__name__):
                self.assertTrue(
                    any(
                        s.handler is handlers.update_bindings_on_resource_change
                        and s.tier is domain_events.Tier.ON_COMMIT
                        and issubclass(event_type, s.event_type)
                        for s in domain_events.subscriptions()
                    )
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
            environment=factories.InfosystemEnvironmentFactory(customer=self.customer),
            name="all",
            selector={"type": "resource"},
        )
        vm = self.vm("kp-web-1")
        holders = models.Binding.objects.filter(resource=vm, unbound_at__isnull=True)
        self.assertEqual(holders.count(), 1)
        holder_component = holders.get().component
        loser = other if holder_component == self.web else self.web
        report = analysis.analyse(loser.environment)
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
            environment=self.environment, name="api", selector={"type": "manual"}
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

    def test_retired_environment_refuses_a_manual_bind(self):
        self.environment.state = enums.InfosystemStates.RETIRED
        self.environment.save(update_fields=["state"])
        response = self.bind(scope_kind="Deployment", scope_name="api")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("retired", str(response.data))
        self.assertFalse(self.api.bindings.exists())

    def test_manual_bindings_survive_reevaluation(self):
        self.bind(scope_kind="Deployment", scope_name="api")
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "reevaluate/"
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
            environment=factories.InfosystemEnvironmentFactory(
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
        self.assertIn(self.environment.name, str(response.data))

    def test_resource_of_another_organisation_is_refused(self):
        foreign = marketplace_factories.ResourceFactory()
        response = self.client.post(
            factories.ComponentFactory.get_url(self.api) + "bind/",
            {"resource": foreign.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_state_of_another_organisations_resource_is_not_told(self):
        foreign = marketplace_factories.ResourceFactory(state=ResourceStates.CREATING)
        response = self.client.post(
            factories.ComponentFactory.get_url(self.api) + "bind/",
            {"resource": foreign.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("must belong to", str(response.data))
        self.assertNotIn("being created", str(response.data))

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
        self.environment.project = self.project
        self.environment.save()
        self.assertEqual(self.bind().status_code, status.HTTP_403_FORBIDDEN)
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "reevaluate/"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class AnalysisTest(BindingTestBase):
    def analyse(self, user=None):
        self.client.force_authenticate(user or self.fixture.owner)
        response = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "analysis/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data

    def row(self, report, name):
        return next(c for c in report["components"] if c["name"] == name)

    def test_hidden_while_resilience_is_disabled(self):
        Feature.objects.filter(key=enums.RESILIENCE).update(value=False)
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "analysis/"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        # The infosystem itself stays visible.
        response = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_count_drift_and_single_point_of_failure(self):
        self.vm("kp-web-1")
        db = factories.ComponentFactory(
            environment=self.environment,
            name="db",
            selector={"type": "resource", "name_glob": "kp-db-*"},
            expected_max=1,
        )
        self.vm("kp-db-1")
        cache = factories.ComponentFactory(
            environment=self.environment,
            name="cache",
            selector={"type": "resource", "name_glob": "kp-cache-*"},
        )
        report = self.analyse()
        self.assertEqual(self.row(report, "web")["drift"], ["below_min"])
        # One VM where up to four were expected is still a single point.
        self.assertTrue(self.row(report, "web")["single_point_of_failure"])
        self.assertEqual(self.row(report, db.name)["drift"], [])
        self.assertTrue(self.row(report, db.name)["single_point_of_failure"])
        self.assertEqual(self.row(report, cache.name)["drift"], ["none_bound"])
        # Nothing depends on any of them, so each is an entry point of the
        # service, and a single copy.
        self.assertEqual(
            report["single_points_of_failure"],
            [
                {"name": "cache", "reason": "single-copy"},
                {"name": "db", "reason": "single-copy"},
                {"name": "web", "reason": "single-copy"},
            ],
        )
        self.vm("kp-web-2")
        report = self.analyse()
        self.assertFalse(self.row(report, "web")["single_point_of_failure"])
        # Two copies, but in one site.
        self.assertIn(
            {"name": "web", "reason": "single-site"},
            report["single_points_of_failure"],
        )

    def test_mixed_plans(self):
        self.vm("kp-web-1")
        self.vm(
            "kp-web-2", plan=marketplace_factories.PlanFactory(offering=self.offering)
        )
        self.assertIn("mixed_plans", self.row(self.analyse(), "web")["drift"])

    def test_objects_inside_a_resource_are_not_observed(self):
        namespace = self.vm("permits-ns")
        api = factories.ComponentFactory(
            environment=self.environment, name="api", selector={"type": "manual"}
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
        self.assertEqual(
            report["availability"]["missing_promises"],
            [
                {
                    "offering": "EE02 (Tallinn)",
                    "offering_uuid": self.offering.uuid.hex,
                    "customer_uuid": present(self.offering.customer).uuid.hex,
                    "components": ["web"],
                }
            ],
        )
        self.assertEqual(report["availability"]["status"], "unknown")

        standby_offering = marketplace_factories.OfferingFactory(
            name="EE03 (Harku)", type="OpenStack.Instance"
        )
        models.OfferingSite.objects.create(
            offering=standby_offering, site="EE03", jurisdiction="EE"
        )
        self.vm(
            "kp-web-3",
            plan=marketplace_factories.PlanFactory(offering=standby_offering),
        )
        self.assertEqual(self.analyse()["sites"], ["EE02", "EE03"])

    def test_an_unmapped_offering_is_its_own_site(self):
        self.vm("kp-web-1")
        report = self.analyse()
        self.assertEqual(report["sites"], [self.plan.offering.name])
        self.assertEqual(report["components_without_site"], [])

    def test_member_of_another_project_sees_no_resources(self):
        self.environment.project = self.project
        self.environment.save()
        vm = self.vm("kp-web-1")
        other_project = structure_factories.ProjectFactory(customer=self.customer)
        other_member = structure_factories.UserFactory()
        other_project.add_user(other_member, ProjectRole.MEMBER)
        report = self.analyse(other_member)
        web = self.row(report, "web")
        # Its resource lies in a project they have no role in.
        self.assertTrue(web["details_hidden"])
        self.assertIsNone(web["count"])
        self.assertIsNone(web["live_bindings"])
        self.assertNotIn("kp-web-1", str(report))
        self.assertNotIn(vm.uuid.hex, str(report))

    def test_user_without_a_role_in_the_organization_gets_404(self):
        other = structure_fixtures.ProjectFixture()
        for user in (structure_factories.UserFactory(), other.member, other.owner):
            self.client.force_authenticate(user)
            response = self.client.get(
                factories.InfosystemEnvironmentFactory.get_url(self.environment)
                + "analysis/"
            )
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class MapOfferingSitesTest(test.APITestCase):
    def test_dry_run_changes_nothing(self):
        marketplace_factories.OfferingFactory(
            name="EE01 (GDC)", type="OpenStack.Instance"
        )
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


class ReviewFixesTest(BindingTestBase):
    def test_selector_binding_cannot_be_unbound(self):
        self.vm("kp-web-1")
        binding = self.live(self.web).get()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.ComponentFactory.get_url(self.web) + "unbind/",
            {"binding": binding.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("selector", str(response.data))

    def test_changing_the_selector_rebinds_at_once(self):
        self.vm("kp-web-1")
        api = self.vm("kp-api-1")
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.patch(
            factories.ComponentFactory.get_url(self.web),
            {"selector": {"type": "resource", "name_glob": "kp-api-*"}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual([b.resource for b in self.live(self.web)], [api])

    def test_new_component_binds_at_once(self):
        db = self.vm("kp-db-1")
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.ComponentFactory.get_url(),
            {
                "environment": self.environment.uuid.hex,
                "name": "db",
                "selector": {"type": "resource", "name_glob": "kp-db-*"},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        component = models.Component.objects.get(uuid=response.data["uuid"])
        self.assertEqual([b.resource for b in self.live(component)], [db])

    def test_kind_change_ends_manual_bindings(self):
        namespace = self.vm("permits-ns")
        api = factories.ComponentFactory(
            environment=self.environment, name="api", selector={"type": "manual"}
        )
        bindings.bind(api, namespace, enums.BindingOrigins.MANUAL, "Deployment", "a")
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.patch(
            factories.ComponentFactory.get_url(api),
            {"kind": enums.ComponentKinds.EXTERNAL, "selector": {}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(api.bindings.get().unbind_reason, bindings.NOT_BOUND_KIND)

    def test_moved_project_ends_bindings_and_retires(self):
        self.environment.project = self.project
        self.environment.save()
        self.vm("kp-web-1")
        move_project(self.project, structure_factories.CustomerFactory())
        self.environment.refresh_from_db()
        self.assertEqual(self.environment.state, enums.InfosystemStates.RETIRED)
        self.assertFalse(self.live(self.web).exists())

    def test_nothing_happens_while_the_feature_is_off(self):
        Feature.objects.filter(key="infosystem.enabled").update(value=False)
        self.vm("kp-web-1")
        tasks.reevaluate_bindings()
        self.assertFalse(self.web.bindings.exists())

    def test_hidden_holder_is_not_named(self):
        # A hold the move handler did not end: another organization's
        # infosystem still holds a resource of this one.
        foreign = factories.InfosystemEnvironmentFactory(name="Secret")
        holder = factories.ComponentFactory(
            environment=foreign, name="all", selector={"type": "manual"}
        )
        vm = self.vm("kp-web-9")
        self.web.bindings.all().delete()
        # Limited to the member's project, so they are shown its details.
        self.web.selector = {**self.web.selector, "project_uuid": self.project.uuid.hex}
        self.web.save()
        models.Binding.objects.create(
            component=holder, resource=vm, resource_uuid=vm.uuid.hex
        )
        self.client.force_authenticate(self.fixture.member)
        response = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "analysis/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        (held,) = next(c for c in response.data["components"] if c["name"] == "web")[
            "held_elsewhere"
        ]
        self.assertEqual(held["resource_name"], "kp-web-9")
        self.assertIsNone(held["environment_name"])
        self.assertNotIn("Secret", str(response.data))

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "analysis/"
        )
        self.assertIn("Secret", str(response.data))

    def test_analysis_queries_do_not_grow_with_resources(self):
        other = factories.ComponentFactory(
            environment=factories.InfosystemEnvironmentFactory(customer=self.customer),
            name="holder",
            selector={"type": "manual"},
        )

        def add(count, start):
            for index in range(start, start + count):
                vm = self.vm(f"kp-web-{index}")
                models.Binding.objects.filter(resource=vm).update(unbound_at=vm.created)
                bindings.bind(other, vm, enums.BindingOrigins.MANUAL)

        add(2, 0)
        # The first call fills the role caches; measure the ones after it.
        analysis.analyse(self.environment, self.fixture.owner)
        with CaptureQueriesContext(connection) as small:
            analysis.analyse(self.environment, self.fixture.owner)
        add(6, 10)
        with CaptureQueriesContext(connection) as large:
            analysis.analyse(self.environment, self.fixture.owner)
        self.assertEqual(len(small), len(large))
        self.assertLess(len(large), 15)


class ProjectMemberTest(BindingTestBase):
    """A user with a role only in one project of the organization sees its
    infosystems and their counts, but only the resources of their project."""

    def setUp(self):
        super().setUp()
        self.other_project = structure_factories.ProjectFactory(customer=self.customer)
        self.mine = self.vm("kp-web-1")
        self.theirs = self.vm("kp-web-2", project=self.other_project)
        # A resource the web selector picks that another component holds.
        holder = factories.ComponentFactory(
            environment=factories.InfosystemEnvironmentFactory(customer=self.customer),
            name="holder",
            selector={"type": "manual"},
        )
        self.held = self.vm("kp-web-3", project=self.other_project)
        models.Binding.objects.filter(resource=self.held).delete()
        bindings.bind(holder, self.held, enums.BindingOrigins.MANUAL)
        self.my_binding = self.web.bindings.get(resource=self.mine)
        self.their_binding = self.web.bindings.get(resource=self.theirs)

    def list_bindings(self, user, **params):
        self.client.force_authenticate(user)
        response = self.client.get(factories.BindingFactory.get_url(), params)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {item["resource_name"] for item in response.data}

    def test_member_sees_only_their_projects_bindings(self):
        for user in (self.fixture.member, self.fixture.manager, self.fixture.admin):
            self.assertEqual(
                self.list_bindings(user, environment_uuid=self.environment.uuid.hex),
                {"kp-web-1"},
            )
            response = self.client.get(
                factories.BindingFactory.get_url(self.their_binding)
            )
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
            response = self.client.get(
                factories.BindingFactory.get_url(self.my_binding)
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_owner_and_staff_see_every_binding(self):
        for user in (self.fixture.owner, self.fixture.staff):
            self.assertEqual(
                self.list_bindings(user, component_uuid=self.web.uuid.hex),
                {"kp-web-1", "kp-web-2"},
            )

    def test_user_without_a_role_in_the_organization_sees_none(self):
        other = structure_fixtures.ProjectFixture()
        for user in (other.owner, other.member):
            self.assertEqual(self.list_bindings(user), set())
            response = self.client.get(
                factories.BindingFactory.get_url(self.my_binding)
            )
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_member_is_not_told_the_count_of_a_component_reaching_other_projects(
        self,
    ):
        self.client.force_authenticate(self.fixture.member)
        response = self.client.get(factories.ComponentFactory.get_url(self.web))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["details_hidden"])
        self.assertIsNone(response.data["live_bindings_count"])
        self.assertIsNone(response.data["selector"])

    def test_analysis_hides_other_projects_resources(self):
        self.client.force_authenticate(self.fixture.member)
        response = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "analysis/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        web = next(c for c in response.data["components"] if c["name"] == "web")
        # The web component reaches another project: it is named only.
        self.assertTrue(web["details_hidden"])
        for field in ("count", "live_bindings", "held_elsewhere", "drift"):
            self.assertIsNone(web[field], field)
        text = str(response.data)
        for hidden in (self.theirs, self.held):
            self.assertNotIn(hidden.name, text)
            self.assertNotIn(hidden.uuid.hex, text)

        # The owner is told everything.
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "analysis/"
        )
        web = next(c for c in response.data["components"] if c["name"] == "web")
        self.assertEqual(
            {b["resource_name"] for b in web["live_bindings"]},
            {"kp-web-1", "kp-web-2"},
        )
        self.assertEqual(
            [h["resource_name"] for h in web["held_elsewhere"]], ["kp-web-3"]
        )

    def test_member_cannot_change_bindings_or_discover(self):
        self.client.force_authenticate(self.fixture.member)
        environment_url = factories.InfosystemEnvironmentFactory.get_url(
            self.environment
        )
        component_url = factories.ComponentFactory.get_url(self.web)
        for url, data in (
            (component_url + "bind/", {"resource": self.mine.uuid.hex}),
            (component_url + "unbind/", {"binding": self.my_binding.uuid.hex}),
            (environment_url + "reevaluate/", {}),
            (environment_url + "discover_components/", {}),
            (
                factories.InfosystemEnvironmentFactory.get_url() + "discover/",
                {"customer": self.customer.uuid.hex},
            ),
        ):
            response = self.client.post(url, data)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, url)
        self.assertTrue(self.live(self.web).filter(resource=self.mine).exists())
