from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from rest_framework import status, test

from waldur_core.core.models import Feature
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_core.structure.utils import move_project
from waldur_mastermind.infosystem import enums, models
from waldur_mastermind.marketplace.enums import OfferingStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories


class InfosystemTestBase(test.APITransactionTestCase):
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

    def create(self, user, **data):
        self.client.force_authenticate(user)
        payload = {"name": "school portal", "customer": self.customer.uuid.hex}
        payload.update(data)
        return self.client.post(factories.InfosystemFactory.get_url(), payload)


class InfosystemCreateTest(InfosystemTestBase):
    def test_owner_creates_several_infosystems(self):
        for name in ("school portal", "registry", "e-tax"):
            response = self.create(self.fixture.owner, name=name)
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            models.Infosystem.objects.filter(customer=self.customer).count(), 3
        )

    def test_owner_limits_infosystem_to_own_project(self):
        response = self.create(self.fixture.owner, project=self.project.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(str(response.data["project"]), self.project.uuid.hex)

    def test_project_of_another_organisation_is_refused(self):
        other = structure_factories.ProjectFactory()
        response = self.create(self.fixture.owner, project=other.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_project_manager_cannot_create(self):
        response = self.create(self.fixture.manager)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_owner_of_another_organisation_cannot_create(self):
        other = structure_fixtures.CustomerFixture()
        response = self.create(other.owner)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_staff_creates(self):
        response = self.create(self.fixture.staff)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)


class InfosystemVisibilityTest(InfosystemTestBase):
    def setUp(self):
        super().setUp()
        self.whole = factories.InfosystemFactory(customer=self.customer)
        self.limited = factories.InfosystemFactory(
            customer=self.customer, project=self.project
        )
        self.foreign = factories.InfosystemFactory()

    def names(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(factories.InfosystemFactory.get_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {item["uuid"] for item in response.data}

    def test_owner_sees_the_organisations_infosystems(self):
        self.assertEqual(
            self.names(self.fixture.owner), {self.whole.uuid.hex, self.limited.uuid.hex}
        )

    def test_project_member_sees_the_projects_infosystem(self):
        self.assertEqual(self.names(self.fixture.member), {self.limited.uuid.hex})

    def test_outsider_sees_nothing(self):
        self.assertEqual(self.names(self.fixture.user), set())

    def test_project_manager_cannot_change(self):
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.patch(
            factories.InfosystemFactory.get_url(self.limited), {"name": "x"}
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_owner_changes_and_deletes(self):
        self.client.force_authenticate(self.fixture.owner)
        url = factories.InfosystemFactory.get_url(self.whole)
        response = self.client.patch(url, {"state": enums.InfosystemStates.ACTIVE})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_customer_cannot_be_changed(self):
        self.client.force_authenticate(self.fixture.staff)
        other = structure_factories.CustomerFactory()
        self.client.patch(
            factories.InfosystemFactory.get_url(self.whole),
            {"customer": other.uuid.hex},
        )
        self.whole.refresh_from_db()
        self.assertEqual(self.whole.customer, self.customer)


class FeatureFlagTest(InfosystemTestBase):
    def test_routes_are_hidden_while_disabled(self):
        infosystem = factories.InfosystemFactory(customer=self.customer)
        component = factories.ComponentFactory(infosystem=infosystem)
        binding = factories.BindingFactory(component=component)
        Feature.objects.filter(key="infosystem.enabled").update(value=False)
        self.client.force_authenticate(self.fixture.staff)
        for url in (
            factories.InfosystemFactory.get_url(),
            factories.InfosystemFactory.get_url(infosystem),
            factories.ComponentFactory.get_url(),
            factories.ComponentFactory.get_url(component),
            factories.BindingFactory.get_url(),
            factories.BindingFactory.get_url(binding),
        ):
            self.assertEqual(
                self.client.get(url).status_code, status.HTTP_404_NOT_FOUND, url
            )
        response = self.create(self.fixture.staff)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class ComponentTest(InfosystemTestBase):
    def setUp(self):
        super().setUp()
        self.infosystem = factories.InfosystemFactory(customer=self.customer)

    def add(self, user, **data):
        self.client.force_authenticate(user)
        payload = {"infosystem": self.infosystem.uuid.hex, "name": "web"}
        payload.update(data)
        return self.client.post(
            factories.ComponentFactory.get_url(), payload, format="json"
        )

    def test_owner_adds_component_with_resource_selector(self):
        response = self.add(
            self.fixture.owner,
            role=enums.ComponentRoles.APPLICATION,
            selector={"type": "resource", "name_glob": "kp-web-*"},
            expected_min=2,
            expected_max=4,
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_project_member_cannot_add(self):
        response = self.add(self.fixture.member)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_planned_needs_plan(self):
        response = self.add(self.fixture.owner, kind=enums.ComponentKinds.PLANNED)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("intended_plan", response.data)

    def test_planned_with_plan(self):
        plan = marketplace_factories.PlanFactory(
            offering=marketplace_factories.OfferingFactory(shared=True)
        )
        response = self.add(
            self.fixture.owner,
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=plan.uuid.hex,
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_private_plan_of_another_provider_is_refused(self):
        plan = marketplace_factories.PlanFactory(
            offering=marketplace_factories.OfferingFactory(shared=False)
        )
        response = self.add(
            self.fixture.owner,
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=plan.uuid.hex,
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_external_cannot_have_selector(self):
        response = self.add(
            self.fixture.owner,
            kind=enums.ComponentKinds.EXTERNAL,
            selector={"type": "manual"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("selector", response.data)

    def test_external_with_declared_values(self):
        response = self.add(
            self.fixture.owner,
            kind=enums.ComponentKinds.EXTERNAL,
            declared={"availability": 0.995, "window": "year"},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_declared_values_only_on_external(self):
        response = self.add(self.fixture.owner, declared={"availability": 0.99})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_expected_range_must_be_ordered(self):
        response = self.add(self.fixture.owner, expected_min=3, expected_max=2)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_unknown_selector_is_refused(self):
        for selector in (
            {"type": "workload"},
            {"type": "resource", "labels": "app=api"},
            {"type": "resource", "name_glob": 5},
            ["resource"],
        ):
            response = self.add(self.fixture.owner, selector=selector)
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, selector
            )

    def test_names_are_unique_within_infosystem(self):
        factories.ComponentFactory(infosystem=self.infosystem, name="web")
        with self.assertRaises(IntegrityError), transaction.atomic():
            factories.ComponentFactory(infosystem=self.infosystem, name="web")

    def test_member_sees_components_of_projects_infosystem_only(self):
        limited = factories.InfosystemFactory(
            customer=self.customer, project=self.project
        )
        visible = factories.ComponentFactory(infosystem=limited)
        factories.ComponentFactory(infosystem=self.infosystem)
        self.client.force_authenticate(self.fixture.member)
        response = self.client.get(factories.ComponentFactory.get_url())
        self.assertEqual([c["uuid"] for c in response.data], [visible.uuid.hex])


class BindingTest(InfosystemTestBase):
    def setUp(self):
        super().setUp()
        self.resource = marketplace_factories.ResourceFactory(project=self.project)
        self.component = factories.ComponentFactory(
            infosystem=factories.InfosystemFactory(customer=self.customer)
        )

    def test_one_live_binding_per_resource(self):
        factories.BindingFactory(component=self.component, resource=self.resource)
        other = factories.ComponentFactory(
            infosystem=factories.InfosystemFactory(customer=self.customer)
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            factories.BindingFactory(component=other, resource=self.resource)

    def test_ended_binding_frees_the_resource(self):
        old = factories.BindingFactory(component=self.component, resource=self.resource)
        old.unbound_at = old.bound_at
        old.save()
        factories.BindingFactory(component=self.component, resource=self.resource)
        self.assertEqual(self.component.bindings.count(), 2)

    def test_objects_inside_one_resource_are_bound_separately(self):
        for name in ("api", "worker"):
            factories.BindingFactory(
                component=self.component,
                resource=self.resource,
                scope_kind="Deployment",
                scope_name=name,
            )
        self.assertEqual(self.component.bindings.count(), 2)

    def test_owner_lists_bindings_read_only(self):
        binding = factories.BindingFactory(
            component=self.component,
            resource=self.resource,
            resource_uuid=self.resource.uuid.hex,
            resource_name=self.resource.name,
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(
            factories.BindingFactory.get_url(),
            {"infosystem_uuid": self.component.infosystem.uuid.hex, "is_live": True},
        )
        self.assertEqual([b["uuid"] for b in response.data], [binding.uuid.hex])
        response = self.client.post(factories.BindingFactory.get_url(), {})
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)


class MovedProjectTest(InfosystemTestBase):
    def test_moved_project_retires_and_hides_the_infosystem(self):
        infosystem = factories.InfosystemFactory(
            customer=self.customer, project=self.project
        )
        component = factories.ComponentFactory(infosystem=infosystem)
        new_customer = structure_factories.CustomerFactory()
        move_project(self.project, new_customer)
        infosystem.refresh_from_db()
        self.assertEqual(infosystem.state, enums.InfosystemStates.RETIRED)
        self.assertEqual(infosystem.project, self.project)

        newcomer = structure_factories.UserFactory()
        self.project.add_user(newcomer, ProjectRole.MEMBER)
        self.client.force_authenticate(newcomer)
        for url in (
            factories.InfosystemFactory.get_url(),
            factories.ComponentFactory.get_url(),
        ):
            self.assertEqual(self.client.get(url).data, [], url)
        response = self.client.get(factories.InfosystemFactory.get_url(infosystem))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        response = self.client.get(factories.ComponentFactory.get_url(component))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        # The old organisation's owner still sees its retired infosystem.
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(factories.InfosystemFactory.get_url(infosystem))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_project_cannot_be_deleted_under_an_infosystem(self):
        factories.InfosystemFactory(customer=self.customer, project=self.project)
        with self.assertRaises(ProtectedError):
            self.project.delete(soft=False)


class IntendedPlanTest(InfosystemTestBase):
    def setUp(self):
        super().setUp()
        self.infosystem = factories.InfosystemFactory(customer=self.customer)
        self.client.force_authenticate(self.fixture.owner)

    def add(self, plan):
        return self.client.post(
            factories.ComponentFactory.get_url(),
            {
                "infosystem": self.infosystem.uuid.hex,
                "name": "lb",
                "kind": enums.ComponentKinds.PLANNED,
                "intended_plan": plan.uuid.hex,
            },
            format="json",
        )

    def test_archived_plan_is_refused(self):
        plan = marketplace_factories.PlanFactory(
            offering=marketplace_factories.OfferingFactory(shared=True),
            archived=True,
        )
        self.assertEqual(self.add(plan).status_code, status.HTTP_400_BAD_REQUEST)

    def test_inactive_offering_is_refused(self):
        plan = marketplace_factories.PlanFactory(
            offering=marketplace_factories.OfferingFactory(
                shared=True, state=OfferingStates.DRAFT
            )
        )
        self.assertEqual(self.add(plan).status_code, status.HTTP_400_BAD_REQUEST)

    def test_offering_restricted_to_other_groups_is_refused(self):
        offering = marketplace_factories.OfferingFactory(shared=True)
        offering.organization_groups.add(structure_factories.OrganizationGroupFactory())
        plan = marketplace_factories.PlanFactory(offering=offering)
        self.assertEqual(self.add(plan).status_code, status.HTTP_400_BAD_REQUEST)

        self.customer.organization_groups.add(*offering.organization_groups.all())
        self.assertEqual(self.add(plan).status_code, status.HTTP_201_CREATED)
