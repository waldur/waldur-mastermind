from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext
from freezegun import freeze_time
from rest_framework import status
from rest_framework.reverse import reverse

from waldur_core.core.tests.helpers import present
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.infosystem import bindings, discovery, enums, models
from waldur_mastermind.marketplace.enums import BillingTypes, ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories
from .test_dependencies import SecurityGroupTestBase
from .test_environments import InfosystemEnvironmentTestBase


class ReferenceTestBase(InfosystemEnvironmentTestBase):
    """A shared-services infosystem owns the load balancer; the portal, an
    infosystem of the same organization, refers to it."""

    def setUp(self):
        super().setUp()
        self.offering = marketplace_factories.OfferingFactory(
            customer=self.customer, name="Load balancers", type="OpenStack.Instance"
        )
        models.OfferingSite.objects.create(offering=self.offering, site="EE02")
        self.lb_resource = marketplace_factories.ResourceFactory(
            project=self.project,
            offering=self.offering,
            name="lb-1",
            state=ResourceStates.OK,
        )
        self.shared = factories.InfosystemEnvironmentFactory(
            customer=self.customer, name="shared services"
        )
        self.lb = factories.ComponentFactory(
            environment=self.shared,
            name="load balancer",
            role=enums.ComponentRoles.LOAD_BALANCER,
            selector={"type": "manual"},
        )
        bindings.bind(self.lb, self.lb_resource, enums.BindingOrigins.MANUAL)
        self.portal = factories.InfosystemEnvironmentFactory(
            customer=self.customer, name="portal"
        )

    def create_reference(self, owner, environment=None, user=None, **data):
        self.client.force_authenticate(user or self.fixture.owner)
        payload = {
            "environment": (environment or self.portal).uuid.hex,
            "name": "shared lb",
            "role": enums.ComponentRoles.LOAD_BALANCER,
            "kind": enums.ComponentKinds.REFERENCE,
            "referenced": owner.uuid.hex if owner else None,
        }
        payload.update(data)
        return self.client.post(
            factories.ComponentFactory.get_url(), payload, format="json"
        )

    def reference(self, owner=None, environment=None, name="shared lb"):
        return factories.ComponentFactory(
            environment=environment or self.portal,
            name=name,
            kind=enums.ComponentKinds.REFERENCE,
            referenced=owner or self.lb,
        )

    def get(self, url, user=None):
        self.client.force_authenticate(user or self.fixture.owner)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def analyse(self, environment=None, user=None):
        return self.get(
            factories.InfosystemEnvironmentFactory.get_url(environment or self.portal)
            + "analysis/",
            user,
        )


class ReferenceCreateTest(ReferenceTestBase):
    def test_owner_refers_to_a_component_of_another_environment(self):
        response = self.create_reference(self.lb)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["kind"], "reference")
        self.assertEqual(str(response.data["referenced"]), self.lb.uuid.hex)
        self.assertEqual(response.data["referenced_component_name"], "load balancer")
        self.assertEqual(
            response.data["referenced_environment_uuid"], self.shared.uuid.hex
        )
        self.assertEqual(
            response.data["referenced_environment_name"], "shared services"
        )
        self.assertFalse(response.data["broken"])
        # It binds nothing of its own.
        self.assertEqual(response.data["live_bindings_count"], 0)
        reference = models.Component.objects.get(uuid=response.data["uuid"])
        self.assertFalse(reference.bindings.exists())

    def test_owner_component_and_environment_name_who_refers_to_them(self):
        self.reference()
        component = self.get(factories.ComponentFactory.get_url(self.lb))
        self.assertEqual(
            component["referenced_by"],
            [{"uuid": self.portal.uuid.hex, "name": "portal"}],
        )
        self.assertEqual(component["referenced_by_hidden_count"], 0)
        environment = self.get(
            factories.InfosystemEnvironmentFactory.get_url(self.shared)
        )
        self.assertEqual(
            environment["referenced_by"],
            [{"uuid": self.portal.uuid.hex, "name": "portal"}],
        )
        self.assertEqual(environment["referenced_by_hidden_count"], 0)
        portal = self.get(factories.InfosystemEnvironmentFactory.get_url(self.portal))
        self.assertEqual(portal["referenced_by"], [])

    def test_environments_the_caller_cannot_see_are_counted_not_named(self):
        # Made directly: the API refuses a reference across organizations,
        # but what refers to a component must still not name what the caller
        # cannot see.
        elsewhere = factories.InfosystemEnvironmentFactory(name="secret")
        self.reference(environment=elsewhere)
        self.reference()
        component = self.get(factories.ComponentFactory.get_url(self.lb))
        self.assertEqual([i["name"] for i in component["referenced_by"]], ["portal"])
        self.assertEqual(component["referenced_by_hidden_count"], 1)
        environment = self.get(
            factories.InfosystemEnvironmentFactory.get_url(self.shared)
        )
        self.assertEqual([i["name"] for i in environment["referenced_by"]], ["portal"])
        self.assertEqual(environment["referenced_by_hidden_count"], 1)
        # Staff see them all.
        component = self.get(
            factories.ComponentFactory.get_url(self.lb), self.fixture.staff
        )
        self.assertEqual(
            [i["name"] for i in component["referenced_by"]], ["portal", "secret"]
        )

    def test_a_reference_needs_its_component(self):
        response = self.create_reference(None)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("referenced", response.data)

    def test_only_a_reference_refers_to_a_component(self):
        response = self.create_reference(self.lb, kind=enums.ComponentKinds.BOUND)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("referenced", response.data)

    def test_component_of_the_same_environment_is_refused(self):
        response = self.create_reference(self.lb, environment=self.shared)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["referenced"],
            ["The component must belong to another infosystem."],
        )

    def test_reference_to_a_reference_is_refused(self):
        first = self.reference()
        third = factories.InfosystemEnvironmentFactory(customer=self.customer)
        response = self.create_reference(first, environment=third)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("another reference", str(response.data["referenced"]))

    def test_second_reference_to_the_same_component_is_refused(self):
        self.reference()
        response = self.create_reference(self.lb, name="lb again")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["referenced"],
            ["The infosystem already refers to this component."],
        )

    def test_another_environment_may_refer_to_it_too(self):
        self.reference()
        other = factories.InfosystemEnvironmentFactory(customer=self.customer)
        response = self.create_reference(self.lb, environment=other)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_component_of_another_organization_is_refused(self):
        foreign = factories.ComponentFactory(name="foreign lb")
        # Staff may change both, and are told why.
        response = self.create_reference(foreign, user=self.fixture.staff)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("same organization", str(response.data["referenced"]))
        # The owner sees nothing of the other organization: as if it did not
        # exist.
        response = self.create_reference(foreign)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("does not exist", str(response.data["referenced"]))

    def test_user_who_may_not_update_the_owner_environment_is_refused(self):
        # An owner here, and a member of a project of the other organization:
        # they see its infosystems but may not change them.
        other = structure_fixtures.ProjectFixture()
        other.project.add_user(self.fixture.owner, ProjectRole.MEMBER)
        foreign = factories.ComponentFactory(
            environment=factories.InfosystemEnvironmentFactory(customer=other.customer)
        )
        response = self.create_reference(foreign)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_project_manager_cannot_add_a_reference(self):
        response = self.create_reference(self.lb, user=self.fixture.manager)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_reference_has_nothing_of_its_own(self):
        plan = marketplace_factories.PlanFactory()
        for field, value in (
            ("selector", {"type": "manual"}),
            ("expected_min", 1),
            ("expected_max", 2),
            ("intended_plan", plan.uuid.hex),
            ("declared", {"availability": "99.9"}),
        ):
            response = self.create_reference(self.lb, **{field: value})
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, field)
            self.assertIn(field, response.data)

    def test_kind_cannot_change_to_or_from_reference(self):
        reference = self.reference()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.patch(
            factories.ComponentFactory.get_url(reference),
            {"kind": enums.ComponentKinds.BOUND},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("kind", response.data)
        response = self.client.patch(
            factories.ComponentFactory.get_url(self.lb),
            {"kind": enums.ComponentKinds.REFERENCE},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("kind", response.data)

    def test_referenced_cannot_be_changed(self):
        reference = self.reference()
        other = factories.ComponentFactory(environment=self.shared, name="db")
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.patch(
            factories.ComponentFactory.get_url(reference),
            {"referenced": other.uuid.hex, "name": "renamed"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        reference.refresh_from_db()
        self.assertEqual(reference.name, "renamed")
        self.assertEqual(reference.referenced, self.lb)

    def test_kind_filter_lists_references(self):
        reference = self.reference()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(
            factories.ComponentFactory.get_url(), {"kind": "reference"}
        )
        self.assertEqual([item["uuid"] for item in response.data], [reference.uuid.hex])


class ReferenceBindingTest(ReferenceTestBase):
    def test_a_reference_never_binds(self):
        reference = self.reference()
        free = marketplace_factories.ResourceFactory(
            project=self.project, offering=self.offering, state=ResourceStates.OK
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.ComponentFactory.get_url(reference) + "bind/",
            {"resource": free.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(self.portal) + "reevaluate/"
        )
        self.assertEqual(response.data, {"bound": 0, "ended": 0})
        self.assertFalse(reference.bindings.exists())

    def test_its_resources_are_the_owners(self):
        reference = self.reference()
        self.assertEqual(
            [b.resource for b in bindings.effective_live_bindings(reference)],
            [self.lb_resource],
        )
        self.assertEqual(bindings.resource_owner(reference), self.lb)


class ReferenceDeletionTest(ReferenceTestBase):
    def assert_broken(self, reference):
        reference.refresh_from_db()
        self.assertIsNone(reference.referenced)
        data = self.get(factories.ComponentFactory.get_url(reference))
        self.assertTrue(data["broken"])
        self.assertIsNone(data["referenced"])
        self.assertIsNone(data["referenced_environment_name"])
        analysis = self.analyse()
        self.assertEqual(analysis["broken_references"], ["shared lb"])
        row = analysis["components"][0]
        self.assertTrue(row["broken"])
        self.assertIsNone(row["referenced"])
        self.assertEqual(row["live_bindings"], [])
        self.assertFalse(row["single_point_of_failure"])

    def test_deleting_the_owner_component_leaves_the_reference_broken(self):
        reference = self.reference()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.delete(factories.ComponentFactory.get_url(self.lb))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assert_broken(reference)

    def test_deleting_the_owner_environment_leaves_the_reference_broken(self):
        reference = self.reference()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.delete(
            factories.InfosystemEnvironmentFactory.get_url(self.shared)
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assert_broken(reference)

    def test_a_working_reference_is_not_broken(self):
        self.reference()
        self.assertEqual(self.analyse()["broken_references"], [])


class ReferenceAnalysisTest(ReferenceTestBase):
    def test_analysis_uses_the_owners_resources_and_sites(self):
        self.reference()
        data = self.analyse()
        row = data["components"][0]
        self.assertEqual(row["kind"], "reference")
        self.assertEqual([b["resource_name"] for b in row["live_bindings"]], ["lb-1"])
        self.assertEqual(row["count"], 1)
        self.assertTrue(row["single_point_of_failure"])
        self.assertFalse(row["broken"])
        self.assertEqual(
            row["referenced"],
            {
                "component_uuid": self.lb.uuid.hex,
                "component_name": "load balancer",
                "environment_uuid": self.shared.uuid.hex,
                "environment_name": "shared services",
            },
        )
        self.assertEqual(data["sites"], ["EE02"])
        self.assertEqual(
            data["single_points_of_failure"],
            [{"name": "shared lb", "reason": "single-copy"}],
        )
        # Its availability is no better than the owner's offering promises.
        self.assertEqual(
            data["availability"]["missing_promises"],
            [
                {
                    "offering": "Load balancers",
                    "offering_uuid": self.offering.uuid.hex,
                    "customer_uuid": present(self.offering.customer).uuid.hex,
                    "components": ["shared lb"],
                }
            ],
        )

    def test_owner_on_two_resources_is_no_single_point_of_failure(self):
        bindings.bind(
            self.lb,
            marketplace_factories.ResourceFactory(
                project=self.project, offering=self.offering, state=ResourceStates.OK
            ),
            enums.BindingOrigins.MANUAL,
        )
        self.reference()
        row = self.analyse()["components"][0]
        self.assertEqual(row["count"], 2)
        self.assertFalse(row["single_point_of_failure"])

    def test_external_owner_lends_its_declared_values(self):
        login = factories.ComponentFactory(
            environment=self.shared,
            name="national login",
            kind=enums.ComponentKinds.EXTERNAL,
            declared={"availability": "99.9"},
        )
        self.reference(owner=login, name="login")
        row = self.analyse()["components"][0]
        self.assertEqual(row["declared"], {"availability": "99.9"})
        self.assertFalse(row["single_point_of_failure"])


class ReferenceProjectUserTest(ReferenceTestBase):
    """A member of one project of the organization sees a reference's
    details only when the owner's resources all lie in their projects."""

    def setUp(self):
        super().setUp()
        self.user = self.fixture.member
        self.other_project = structure_factories.ProjectFactory(customer=self.customer)
        self.hidden_resource = marketplace_factories.ResourceFactory(
            project=self.other_project,
            offering=marketplace_factories.OfferingFactory(name="Secret offering"),
            name="db-secret",
            state=ResourceStates.OK,
        )
        self.secret_db = factories.ComponentFactory(
            environment=self.shared, name="secret db", selector={"type": "manual"}
        )
        bindings.bind(self.secret_db, self.hidden_resource, enums.BindingOrigins.MANUAL)
        self.visible_ref = self.reference()
        self.hidden_ref = self.reference(owner=self.secret_db, name="shared db")

    def test_analysis_hides_a_reference_to_resources_outside_their_projects(self):
        data = self.analyse(user=self.user)
        rows = {row["name"]: row for row in data["components"]}
        self.assertFalse(rows["shared lb"]["details_hidden"])
        self.assertEqual(
            [b["resource_name"] for b in rows["shared lb"]["live_bindings"]],
            ["lb-1"],
        )
        hidden = rows["shared db"]
        self.assertTrue(hidden["details_hidden"])
        self.assertIsNone(hidden["live_bindings"])
        self.assertIsNone(hidden["referenced"])
        self.assertIsNone(hidden["broken"])
        self.assertEqual(data["sites"], ["EE02"])
        self.assertNotIn("Secret offering", str(data["availability"]))
        self.assertEqual(data["broken_references"], [])

    def test_component_list_hides_the_reference_details(self):
        self.client.force_authenticate(self.user)
        response = self.client.get(
            factories.ComponentFactory.get_url(),
            {"environment_uuid": self.portal.uuid.hex},
        )
        rows = {row["name"]: row for row in response.data}
        self.assertFalse(rows["shared lb"]["details_hidden"])
        self.assertEqual(
            rows["shared lb"]["referenced_component_name"], "load balancer"
        )
        self.assertTrue(rows["shared db"]["details_hidden"])
        for field in (
            "referenced",
            "referenced_component_name",
            "referenced_environment_uuid",
            "referenced_environment_name",
        ):
            self.assertIsNone(rows["shared db"][field], field)

    def test_dependencies_of_a_hidden_reference_are_not_listed(self):
        api = factories.ComponentFactory(environment=self.portal, name="api")
        models.Dependency.objects.create(
            environment=self.portal,
            from_component=api,
            to_component=self.hidden_ref,
            confirmed=True,
        )
        models.Dependency.objects.create(
            environment=self.portal,
            from_component=api,
            to_component=self.visible_ref,
            confirmed=True,
        )
        self.client.force_authenticate(self.user)
        response = self.client.get(
            reverse("infosystem-dependency-list"),
            {"environment_uuid": self.portal.uuid.hex},
        )
        self.assertEqual([d["to_component_name"] for d in response.data], ["shared lb"])


@freeze_time("2026-12-10")
class ReferenceEstimateTest(ReferenceTestBase):
    def setUp(self):
        super().setUp()
        self.offering.billable = True
        self.offering.save()
        plan = marketplace_factories.PlanFactory(
            offering=self.offering, name="Small", unit="day"
        )
        marketplace_factories.PlanComponentFactory(
            plan=plan,
            component=marketplace_factories.OfferingComponentFactory(
                offering=self.offering, type="vm", billing_type=BillingTypes.FIXED
            ),
            price=Decimal("1"),
        )
        self.lb_resource.plan = plan
        self.lb_resource.save()
        self.reference()

    def estimate(self, environment):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(environment) + "estimate/",
            {"changes": [], "month": "2027-01-01"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def test_a_reference_costs_nothing_and_is_included_in_the_owner(self):
        data = self.estimate(self.portal)
        self.assertEqual(Decimal(data["environment_current_monthly"]), 0)
        self.assertEqual(Decimal(data["environment_monthly"]["changed"]), 0)
        self.assertEqual(data["resources"], [])
        self.assertEqual(
            data["included"],
            [
                {
                    "component_uuid": models.Component.objects.get(
                        name="shared lb"
                    ).uuid.hex,
                    "component_name": "shared lb",
                    "owner_component_uuid": self.lb.uuid.hex,
                    "owner_component_name": "load balancer",
                    "owner_environment_uuid": self.shared.uuid.hex,
                    "owner_environment_name": "shared services",
                    "broken": False,
                }
            ],
        )
        self.assertEqual(data["shared"], [])

    def test_the_owner_pays_once_and_says_who_else_uses_it(self):
        data = self.estimate(self.shared)
        # 1 a day over January.
        self.assertEqual(Decimal(data["environment_current_monthly"]), Decimal("31"))
        self.assertEqual(
            data["shared"],
            [
                {
                    "component_uuid": self.lb.uuid.hex,
                    "component_name": "load balancer",
                    "used_by_count": 1,
                    "used_by": [{"uuid": self.portal.uuid.hex, "name": "portal"}],
                }
            ],
        )
        self.assertEqual(data["included"], [])
        # The organization's total counts the load balancer once.
        portal = self.estimate(self.portal)
        self.assertEqual(data["monthly"]["current"], portal["monthly"]["current"])
        self.assertEqual(Decimal(data["monthly"]["current"]), Decimal("31"))


class ReferenceDetectionTest(SecurityGroupTestBase):
    """The portal's api reaches the shared load balancer on 443, and the
    load balancer reaches the api on 8080."""

    def setUp(self):
        super().setUp()
        self.groups = {name: self.group(name, self.tenant) for name in ("api", "lb")}
        self.rule("lb", 443, remote_group=self.groups["api"])
        self.rule("api", 8080, remote_group=self.groups["lb"])
        self.shared = factories.InfosystemEnvironmentFactory(
            customer=self.customer, name="shared services"
        )
        self.owner_lb = self.component("load balancer", environment=self.shared)
        bindings.bind(
            self.owner_lb,
            self.instance_resource("lb", "10.0.0.8"),
            enums.BindingOrigins.MANUAL,
        )
        bindings.bind(
            self.api,
            self.instance_resource("api", "10.0.0.5"),
            enums.BindingOrigins.MANUAL,
        )
        self.lb_ref = factories.ComponentFactory(
            environment=self.environment,
            name="shared lb",
            kind=enums.ComponentKinds.REFERENCE,
            referenced=self.owner_lb,
        )

    def test_edges_to_and_from_the_shared_component_are_detected(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "detect_dependencies/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            sorted(
                (d["from_component_name"], d["to_component_name"], d["port"])
                for d in response.data["created"]
            ),
            [("api", "shared lb", 443), ("shared lb", "api", 8080)],
        )
        edge = models.Dependency.objects.get(to_component=self.lb_ref)
        self.assertEqual(edge.environment, self.environment)
        # Nothing is stored in the owner's infosystem.
        self.assertFalse(models.Dependency.objects.filter(environment=self.shared))

    def test_a_dependency_may_end_at_a_reference(self):
        response = self.post(self.db, self.lb_ref, port=443)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_a_broken_reference_has_no_resources_to_detect(self):
        self.owner_lb.delete()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "detect_dependencies/"
        )
        self.assertEqual(response.data["created"], [])


class ReferenceDiscoveryTest(ReferenceTestBase):
    def held(self, user, environment=None):
        return {
            row["name"]: row
            for row in discovery.discover(
                self.customer, user=user, environment=environment
            )["held"]
        }

    def test_a_resource_held_elsewhere_can_be_referenced(self):
        row = self.held(self.fixture.owner)["lb-1"]
        self.assertTrue(row["can_reference"])
        self.assertEqual(row["component_uuid"], self.lb.uuid.hex)
        self.assertEqual(row["environment_uuid"], self.shared.uuid.hex)

    def test_not_from_the_holding_environment_itself(self):
        row = self.held(self.fixture.owner, environment=self.shared)["lb-1"]
        self.assertFalse(row["can_reference"])

    def test_not_by_a_user_who_may_not_update_the_holder(self):
        row = self.held(self.fixture.member)["lb-1"]
        self.assertFalse(row["can_reference"])
        # The holder is still named: the member sees the infosystem.
        self.assertEqual(row["component_name"], "load balancer")

    def test_not_named_or_offered_to_a_user_who_cannot_see_the_holder(self):
        stranger = structure_factories.UserFactory()
        row = self.held(stranger)["lb-1"]
        self.assertFalse(row["can_reference"])
        self.assertIsNone(row["component_uuid"])
        self.assertIsNone(row["environment_name"])

    def test_discover_components_endpoint_offers_it(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.InfosystemEnvironmentFactory.get_url(self.portal)
            + "discover_components/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        (row,) = [r for r in response.data["held"] if r["name"] == "lb-1"]
        self.assertTrue(row["can_reference"])
        self.assertEqual(row["component_uuid"], self.lb.uuid.hex)


class ReferenceQueriesTest(ReferenceTestBase):
    """Lists cost the same number of queries however many references."""

    def count(self, url):
        self.client.force_authenticate(self.fixture.member)
        with CaptureQueriesContext(connection) as context:
            response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return len(context.captured_queries)

    def add(self, count):
        for _ in range(count):
            owner = factories.ComponentFactory(environment=self.shared)
            bindings.bind(
                owner,
                marketplace_factories.ResourceFactory(
                    project=self.project, state=ResourceStates.OK
                ),
                enums.BindingOrigins.MANUAL,
            )
            self.reference(
                owner=owner,
                environment=factories.InfosystemEnvironmentFactory(
                    customer=self.customer
                ),
                name=f"ref-{owner.pk}",
            )

    def test_lists(self):
        for url in (
            factories.InfosystemEnvironmentFactory.get_url(),
            factories.ComponentFactory.get_url(),
        ):
            self.add(2)
            few = self.count(url)
            self.add(5)
            self.assertEqual(few, self.count(url), url)
