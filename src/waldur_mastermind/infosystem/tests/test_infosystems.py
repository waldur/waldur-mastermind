from django.db import IntegrityError, transaction
from django.db.models import RestrictedError
from rest_framework import status, test

from waldur_core.core.models import Feature
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.models import Project
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_core.structure.utils import move_project
from waldur_mastermind.infosystem import enums, models, views
from waldur_mastermind.marketplace.enums import OfferingStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories


class InfosystemTestBase(test.APITestCase):
    def setUp(self):
        factories.enable_infosystems()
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

    def test_project_member_sees_the_organisations_infosystems(self):
        self.assertEqual(
            self.names(self.fixture.member),
            {self.whole.uuid.hex, self.limited.uuid.hex},
        )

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
    def test_module_needs_infosystems_enabled_too(self):
        module = "infosystem.some_module"
        self.assertFalse(views.is_module_enabled(module))
        Feature.objects.create(key=module, value=True)
        self.assertTrue(views.is_module_enabled(module))
        Feature.objects.filter(key="infosystem.enabled").update(value=False)
        self.assertFalse(views.is_module_enabled(module))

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

    def test_member_sees_components_of_the_organisations_infosystems_only(self):
        limited = factories.InfosystemFactory(
            customer=self.customer, project=self.project
        )
        visible = {
            factories.ComponentFactory(infosystem=limited).uuid.hex,
            factories.ComponentFactory(infosystem=self.infosystem).uuid.hex,
        }
        factories.ComponentFactory()
        self.client.force_authenticate(self.fixture.member)
        response = self.client.get(factories.ComponentFactory.get_url())
        self.assertEqual({c["uuid"] for c in response.data}, visible)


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

    def test_bindings_of_resources_in_a_project(self):
        here = factories.BindingFactory(
            component=self.component, resource=self.resource
        )
        factories.BindingFactory(
            component=self.component,
            resource=marketplace_factories.ResourceFactory(
                project=structure_factories.ProjectFactory(customer=self.customer)
            ),
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(
            factories.BindingFactory.get_url(),
            {"resource_project_uuid": self.project.uuid.hex},
        )
        self.assertEqual([b["uuid"] for b in response.data], [here.uuid.hex])

    def test_linked_project_lists_its_own_and_those_bound_to_it(self):
        own = factories.InfosystemFactory(customer=self.customer, project=self.project)
        bound = self.component.infosystem
        factories.ComponentFactory(infosystem=bound)  # a second component
        factories.BindingFactory(component=self.component, resource=self.resource)
        ended = factories.InfosystemFactory(customer=self.customer)
        old = factories.BindingFactory(
            component=factories.ComponentFactory(infosystem=ended),
            resource=marketplace_factories.ResourceFactory(project=self.project),
        )
        old.unbound_at = old.bound_at
        old.save()
        factories.InfosystemFactory(customer=self.customer)  # unrelated
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(
            factories.InfosystemFactory.get_url(),
            {"linked_project_uuid": self.project.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        rows = {row["uuid"]: row for row in response.data}
        self.assertEqual(set(rows), {own.uuid.hex, bound.uuid.hex})
        # Not multiplied by the join through the bindings.
        self.assertEqual(rows[bound.uuid.hex]["components_count"], 2)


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

    def test_an_infosystem_limited_to_a_project_goes_with_it(self):
        limited = factories.InfosystemFactory(
            customer=self.customer, project=self.project
        )
        whole = factories.InfosystemFactory(customer=self.customer)
        self.project.delete(soft=False)
        self.assertFalse(models.Infosystem.objects.filter(pk=limited.pk).exists())
        self.assertTrue(models.Infosystem.objects.filter(pk=whole.pk).exists())

    def test_an_organization_with_infosystems_and_dr_can_be_deleted(self):
        infosystem = factories.InfosystemFactory(
            customer=self.customer, project=self.project
        )
        store = models.DRStore.objects.create(
            customer=self.customer,
            name="lab",
            endpoint="http://127.0.0.1:13900",
            bucket="drim-packages",
            access_key="key",
            secret_key="secret",
        )
        models.DRPolicy.objects.create(infosystem=infosystem, store=store)
        # A store a policy uses is kept while the policy is.
        with self.assertRaises(RestrictedError):
            store.delete()
        self.customer.delete()
        self.assertFalse(models.Infosystem.objects.filter(pk=infosystem.pk).exists())
        self.assertFalse(models.DRStore.objects.filter(pk=store.pk).exists())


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


class ProjectChangeTest(InfosystemTestBase):
    def setUp(self):
        super().setUp()
        self.limited = factories.InfosystemFactory(
            customer=self.customer, project=self.project
        )
        self.url = factories.InfosystemFactory.get_url(self.limited)

    def patch_project(self, user, project):
        self.client.force_authenticate(user)
        return self.client.patch(self.url, {"project": project}, format="json")

    def test_project_level_user_cannot_widen_to_the_organization(self):
        # Even a project role granted the permission acts on the project
        # only, and the infosystem is changed through its organization.
        ProjectRole.MANAGER.add_permission(PermissionEnum.UPDATE_INFOSYSTEM)
        for user in (self.fixture.manager, self.fixture.member):
            response = self.patch_project(user, None)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.limited.refresh_from_db()
        self.assertEqual(self.limited.project, self.project)

    def test_owner_may_widen_to_the_organization(self):
        response = self.patch_project(self.fixture.owner, None)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.limited.refresh_from_db()
        self.assertIsNone(self.limited.project)

    def test_soft_deleted_project_is_refused(self):
        removed = structure_factories.ProjectFactory(customer=self.customer)
        removed.delete()
        self.assertTrue(Project.objects.filter(pk=removed.pk, is_removed=True).exists())
        response = self.patch_project(self.fixture.owner, removed.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("project", response.data)
        self.limited.refresh_from_db()
        self.assertEqual(self.limited.project, self.project)


class OrganizationWideVisibilityTest(InfosystemTestBase):
    """Anyone with a role in the organization, or in one of its projects,
    sees the base info of its infosystems, including those not limited to a
    project, and their components; changing them still needs the
    organization's permission."""

    def setUp(self):
        super().setUp()
        self.whole = factories.InfosystemFactory(
            customer=self.customer, external_ref="RIHA-1"
        )
        self.component = factories.ComponentFactory(infosystem=self.whole)
        self.project_users = (
            self.fixture.member,
            self.fixture.manager,
            self.fixture.admin,
        )

    def test_project_members_see_it_and_its_components(self):
        whole = self.whole.uuid.hex
        for user in self.project_users:
            self.client.force_authenticate(user)
            for url, params, expected in (
                (factories.InfosystemFactory.get_url(), {}, whole),
                (
                    factories.InfosystemFactory.get_url(),
                    {"customer_uuid": self.customer.uuid.hex},
                    whole,
                ),
                (
                    factories.ComponentFactory.get_url(),
                    {"infosystem_uuid": whole},
                    self.component.uuid.hex,
                ),
            ):
                response = self.client.get(url, params)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(
                    [item["uuid"] for item in response.data],
                    [expected],
                    (user, url, params),
                )
            response = self.client.get(factories.InfosystemFactory.get_url(self.whole))
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            for field, value in (
                ("name", self.whole.name),
                ("description", self.whole.description),
                ("state", self.whole.state),
                ("external_ref", "RIHA-1"),
                ("project", None),
                ("customer", self.customer.uuid),
            ):
                self.assertEqual(response.data[field], value, field)
            response = self.client.get(
                factories.ComponentFactory.get_url(self.component)
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_project_members_cannot_change_it(self):
        for user in self.project_users:
            self.client.force_authenticate(user)
            url = factories.InfosystemFactory.get_url(self.whole)
            self.assertEqual(
                self.client.patch(url, {"name": "x"}).status_code,
                status.HTTP_403_FORBIDDEN,
            )
            self.assertEqual(
                self.client.delete(url).status_code, status.HTTP_403_FORBIDDEN
            )
            url = factories.ComponentFactory.get_url(self.component)
            self.assertEqual(
                self.client.patch(url, {"name": "x"}).status_code,
                status.HTTP_403_FORBIDDEN,
            )
            self.assertEqual(
                self.client.delete(url).status_code, status.HTTP_403_FORBIDDEN
            )
            response = self.client.post(
                factories.ComponentFactory.get_url(),
                {"infosystem": self.whole.uuid.hex, "name": "y"},
            )
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.whole.refresh_from_db()
        self.assertNotEqual(self.whole.name, "x")
        self.assertEqual(self.whole.components.count(), 1)

    def test_hidden_from_users_without_a_role_in_the_organization(self):
        # A role in another organization's project does not count.
        other = structure_fixtures.ProjectFixture()
        for user in (self.fixture.user, other.member, other.owner):
            self.client.force_authenticate(user)
            for url in (
                factories.InfosystemFactory.get_url(),
                factories.ComponentFactory.get_url(),
            ):
                self.assertEqual(self.client.get(url).data, [], (user, url))
            for url in (
                factories.InfosystemFactory.get_url(self.whole),
                factories.ComponentFactory.get_url(self.component),
            ):
                response = self.client.get(url)
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, url)
                response = self.client.patch(url, {"name": "x"})
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, url)

    def test_staff_and_support_see_it(self):
        for user in (
            self.fixture.staff,
            structure_factories.UserFactory(is_support=True),
        ):
            self.client.force_authenticate(user)
            response = self.client.get(factories.InfosystemFactory.get_url(self.whole))
            self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_seen_by_the_organization_owner(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(factories.InfosystemFactory.get_url(self.whole))
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class KindSwitchTest(InfosystemTestBase):
    def setUp(self):
        super().setUp()
        self.plan = marketplace_factories.PlanFactory(
            offering=marketplace_factories.OfferingFactory(shared=True)
        )
        self.component = factories.ComponentFactory(
            infosystem=factories.InfosystemFactory(customer=self.customer),
            intended_plan=self.plan,
        )
        self.url = factories.ComponentFactory.get_url(self.component)
        self.client.force_authenticate(self.fixture.owner)

    def test_switching_to_planned_on_an_archived_plan_is_refused(self):
        self.plan.archived = True
        self.plan.save()
        response = self.client.patch(self.url, {"kind": enums.ComponentKinds.PLANNED})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("intended_plan", response.data)
        self.component.refresh_from_db()
        self.assertEqual(self.component.kind, enums.ComponentKinds.BOUND)

    def test_switching_to_planned_on_an_available_plan(self):
        response = self.client.patch(self.url, {"kind": enums.ComponentKinds.PLANNED})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_planned_component_stays_editable_after_its_plan_is_archived(self):
        # Archiving the plan is the provider's call and is reported through
        # the dependents; it must not lock the customer out of the component.
        self.component.kind = enums.ComponentKinds.PLANNED
        self.component.save()
        self.plan.archived = True
        self.plan.save()
        response = self.client.patch(
            self.url,
            {"name": "renamed", "kind": enums.ComponentKinds.PLANNED},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


class NameRoundTripTest(InfosystemTestBase):
    NAMES = (
        '<script>alert("x")</script> & <b>bold</b>',
        "Ühtne süsteem — Õigusaktid",
        "Электронная школа",
        "電子政府ポータル",
        "نظام المعلومات",
    )

    def test_names_are_stored_and_returned_as_given(self):
        self.client.force_authenticate(self.fixture.owner)
        for name in self.NAMES:
            response = self.create(self.fixture.owner, name=name, description=name)
            self.assertEqual(response.status_code, status.HTTP_201_CREATED, name)
            url = response.data["url"]
            response = self.client.get(url)
            self.assertEqual(response.data["name"], name)
            self.assertEqual(response.data["description"], name)

            response = self.client.post(
                factories.ComponentFactory.get_url(),
                {"infosystem": response.data["uuid"], "name": name},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED, name)
            self.assertEqual(response.data["name"], name)
            self.assertEqual(response.data["infosystem_name"], name)

        response = self.client.get(
            factories.InfosystemFactory.get_url(), {"name": "süsteem"}
        )
        self.assertEqual([i["name"] for i in response.data], [self.NAMES[1]])
