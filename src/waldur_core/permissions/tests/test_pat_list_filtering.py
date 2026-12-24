"""End-to-end tests for the PAT list-endpoint filter backend.

These tests use staff users and a Bearer PAT so the underlying
permission checks pass unconditionally and the only thing under test is
the queryset narrowing applied by ``PATScopeListFilter``.
"""

from datetime import timedelta

from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from rest_framework import status, test
from rest_framework.authtoken.models import Token

from waldur_core.configuration.testing import override_config
from waldur_core.core.models import PersonalAccessToken
from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal.tests import factories as proposal_factories


def _create_pat(user, scopes, bindings):
    """Create a PAT and (optionally) attach entity bindings.

    ``bindings`` is a list of model instances; each is recorded as a
    ``{content_type_id, object_id}`` pair, mirroring how the create
    serializer stores them.
    """
    full_token, prefix, token_hash = PersonalAccessToken.generate_token(
        timezone.now() + timedelta(days=30)
    )
    allowed_scopes = [
        {
            "content_type_id": ContentType.objects.get_for_model(type(b)).id,
            "object_id": b.id,
        }
        for b in bindings
    ]
    pat = PersonalAccessToken.objects.create(
        user=user,
        name="filter-test",
        token_prefix=prefix,
        token_hash=token_hash,
        scopes=scopes,
        allowed_scopes=allowed_scopes,
        expires_at=timezone.now() + timedelta(days=30),
    )
    pat._plaintext_token = full_token
    return pat


def _auth_header(pat):
    return f"Bearer {pat._plaintext_token}"


# A staff user's token acts as staff only with STAFF.ACCESS (#987). The tests
# below use a staff token so that the binding is the only check that can deny.
STAFF_LIST_PROJECTS = [
    PermissionEnum.STAFF_ACCESS.value,
    PermissionEnum.LIST_PROJECTS.value,
]


@override_config(PAT_ENABLED=True)
class PATListFilterCustomerTest(test.APITestCase):
    def setUp(self):
        self.staff = structure_factories.UserFactory(
            is_staff=True, can_use_personal_access_tokens=True
        )
        Token.objects.get_or_create(user=self.staff)
        self.bound = structure_factories.CustomerFactory(name="bound")
        self.unbound = structure_factories.CustomerFactory(name="unbound")

    def test_customer_list_filtered_by_binding(self):
        # The customer list endpoint doesn't gate on a specific permission,
        # so any valid scope keeps the PAT auth flow happy.
        pat = _create_pat(
            self.staff,
            scopes=STAFF_LIST_PROJECTS,
            bindings=[self.bound],
        )
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))
        response = self.client.get("/api/customers/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        uuids = {row["uuid"] for row in response.data}
        self.assertEqual(uuids, {self.bound.uuid.hex})

    def test_customer_detail_404_for_unbound(self):
        pat = _create_pat(
            self.staff,
            scopes=STAFF_LIST_PROJECTS,
            bindings=[self.bound],
        )
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))
        response = self.client.get(f"/api/customers/{self.unbound.uuid.hex}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_unscoped_pat_sees_all(self):
        pat = _create_pat(
            self.staff,
            scopes=STAFF_LIST_PROJECTS,
            bindings=[],  # no bindings → legacy behaviour
        )
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))
        response = self.client.get("/api/customers/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        uuids = {row["uuid"] for row in response.data}
        self.assertIn(self.bound.uuid.hex, uuids)
        self.assertIn(self.unbound.uuid.hex, uuids)

    def test_session_auth_unaffected(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.get("/api/customers/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        uuids = {row["uuid"] for row in response.data}
        self.assertIn(self.bound.uuid.hex, uuids)
        self.assertIn(self.unbound.uuid.hex, uuids)


@override_config(PAT_ENABLED=True)
class PATListFilterDescendantTest(test.APITestCase):
    """Project bound to Customer must reach descendant Projects, not siblings."""

    def setUp(self):
        self.staff = structure_factories.UserFactory(
            is_staff=True, can_use_personal_access_tokens=True
        )
        Token.objects.get_or_create(user=self.staff)
        self.bound_customer = structure_factories.CustomerFactory()
        self.other_customer = structure_factories.CustomerFactory()
        self.bound_project = structure_factories.ProjectFactory(
            customer=self.bound_customer
        )
        self.other_project = structure_factories.ProjectFactory(
            customer=self.other_customer
        )

    def _setup_pat(self, bindings):
        pat = _create_pat(
            self.staff,
            scopes=STAFF_LIST_PROJECTS,
            bindings=bindings,
        )
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))
        return pat

    def test_customer_binding_reaches_project(self):
        self._setup_pat([self.bound_customer])
        response = self.client.get("/api/projects/")
        uuids = {row["uuid"] for row in response.data}
        self.assertEqual(uuids, {self.bound_project.uuid.hex})

    def test_project_binding_does_not_reach_parent_customer(self):
        """Decision B: binding to a child must not authorise its parent."""
        self._setup_pat([self.bound_project])
        response = self.client.get("/api/customers/")
        # The project's customer is NOT reachable from a project binding.
        self.assertEqual(response.data, [])

    def test_project_binding_reaches_self(self):
        self._setup_pat([self.bound_project])
        response = self.client.get("/api/projects/")
        uuids = {row["uuid"] for row in response.data}
        self.assertEqual(uuids, {self.bound_project.uuid.hex})


@override_config(PAT_ENABLED=True)
class PATBindingRemovedProjectTest(test.APITestCase):
    """``ProjectViewSet`` reads removed projects past the queryset."""

    def setUp(self):
        self.staff = structure_factories.UserFactory(
            is_staff=True, can_use_personal_access_tokens=True
        )
        Token.objects.get_or_create(user=self.staff)
        self.bound = structure_factories.CustomerFactory(name="bound")
        self.unbound = structure_factories.CustomerFactory(name="unbound")
        self.inside = structure_factories.ProjectFactory(customer=self.bound)
        self.outside = structure_factories.ProjectFactory(customer=self.unbound)
        self.inside.delete()
        self.outside.delete()

    def _authenticate(self, user, scopes, bindings):
        pat = _create_pat(user, scopes, bindings=bindings)
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))

    def _get(self, project, bindings, user=None):
        scopes = (
            STAFF_LIST_PROJECTS
            if user is None
            else [PermissionEnum.LIST_PROJECTS.value]
        )
        self._authenticate(user or self.staff, scopes, bindings)
        return self.client.get(structure_factories.ProjectFactory.get_url(project))

    def _move(self, project, target, scopes, bindings):
        self._authenticate(self.staff, scopes, bindings)
        return self.client.post(
            structure_factories.ProjectFactory.get_url(project, "move_project"),
            {
                "customer": structure_factories.CustomerFactory.get_url(target),
                "preserve_permissions": False,
            },
        )

    def assert_stays_in(self, project, customer):
        project.refresh_from_db()
        self.assertEqual(project.customer, customer)

    def test_removed_project_outside_the_binding_is_not_found(self):
        response = self._get(self.outside, [self.bound])
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_role_in_the_project_does_not_widen_the_binding(self):
        user = structure_factories.UserFactory(can_use_personal_access_tokens=True)
        self.unbound.add_user(user, CustomerRole.OWNER)
        response = self._get(self.outside, [self.bound], user=user)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_removed_project_inside_the_binding_is_found(self):
        response = self._get(self.inside, [self.bound])
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_project_binding_finds_its_removed_project(self):
        response = self._get(self.inside, [self.inside])
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_unscoped_token_finds_a_removed_project(self):
        response = self._get(self.outside, [])
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_recovering_outside_the_binding_is_not_found(self):
        self._authenticate(
            self.staff, [PermissionEnum.CREATE_PROJECT.value], [self.bound]
        )
        response = self.client.post(
            structure_factories.ProjectFactory.get_url(self.outside, "recover")
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_moving_a_project_from_outside_the_binding_is_refused(self):
        response = self._move(
            self.outside,
            self.bound,
            [PermissionEnum.CREATE_PROJECT.value],
            [self.bound],
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_stays_in(self.outside, self.unbound)

    def test_moving_a_project_to_outside_the_binding_is_refused(self):
        response = self._move(
            self.inside,
            self.unbound,
            [PermissionEnum.CREATE_PROJECT.value],
            [self.bound],
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_stays_in(self.inside, self.bound)

    def test_moving_a_project_needs_the_create_scope(self):
        response = self._move(
            self.inside, self.unbound, [PermissionEnum.LIST_PROJECTS.value], []
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_stays_in(self.inside, self.bound)

    def test_moving_a_project_within_the_bindings_is_allowed(self):
        response = self._move(
            self.inside,
            self.unbound,
            [PermissionEnum.STAFF_ACCESS.value, PermissionEnum.CREATE_PROJECT.value],
            [self.bound, self.unbound],
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_stays_in(self.inside, self.unbound)

    def test_staff_access_token_moves_a_project(self):
        response = self._move(
            self.outside, self.bound, [PermissionEnum.STAFF_ACCESS.value], []
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_stays_in(self.outside, self.bound)


@override_config(PAT_ENABLED=True)
class PATListFilterMarketplaceTest(test.APITestCase):
    def setUp(self):
        self.staff = structure_factories.UserFactory(
            is_staff=True, can_use_personal_access_tokens=True
        )
        Token.objects.get_or_create(user=self.staff)
        self.bound_customer = structure_factories.CustomerFactory()
        self.other_customer = structure_factories.CustomerFactory()
        self.bound_offering = marketplace_factories.OfferingFactory(
            customer=self.bound_customer, shared=True
        )
        self.other_offering = marketplace_factories.OfferingFactory(
            customer=self.other_customer, shared=True
        )

    def test_offering_list_filtered_by_customer_binding(self):
        # The provider list: the public catalog shows every shared offering
        # to a bound token (#1705).
        pat = _create_pat(
            self.staff,
            scopes=STAFF_LIST_PROJECTS,
            bindings=[self.bound_customer],
        )
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))
        response = self.client.get("/api/marketplace-provider-offerings/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        uuids = {row["uuid"] for row in response.data}
        self.assertIn(self.bound_offering.uuid.hex, uuids)
        self.assertNotIn(self.other_offering.uuid.hex, uuids)


@override_config(PAT_ENABLED=True, ANONYMOUS_USER_CAN_VIEW_OFFERINGS=True)
class PATListFilterPublicCatalogTest(test.APITestCase):
    """A token bound to the consumer side reads the public catalog (#1705).

    A binding narrows what a token acts on. The catalog is readable without
    credentials, so a consumer-side binding must not hide another provider's
    shared offering from it.
    """

    def setUp(self):
        self.owner = structure_factories.UserFactory(
            can_use_personal_access_tokens=True
        )
        Token.objects.get_or_create(user=self.owner)
        self.bound_customer = structure_factories.CustomerFactory()
        self.bound_customer.add_user(self.owner, CustomerRole.OWNER)
        self.bound_project = structure_factories.ProjectFactory(
            customer=self.bound_customer
        )
        self.provider_offering = marketplace_factories.OfferingFactory(shared=True)
        self.plan = marketplace_factories.PlanFactory(offering=self.provider_offering)
        # Another organization the owner belongs to, with a private offering:
        # visible to the owner's session, but outside the token's binding.
        self.other_customer = structure_factories.CustomerFactory()
        self.other_customer.add_user(self.owner, CustomerRole.OWNER)
        self.private_offering = marketplace_factories.OfferingFactory(
            customer=self.other_customer, shared=False
        )
        marketplace_factories.PlanFactory(offering=self.private_offering)

    def use_token(self, binding):
        pat = _create_pat(
            self.owner,
            scopes=[PermissionEnum.LIST_PROJECTS.value],
            bindings=[binding],
        )
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))

    def get(self, path):
        response = self.client.get(f"/api/marketplace-public-offerings/{path}")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def assert_reads_provider_offering(self):
        uuids = {row["uuid"] for row in self.get("")}
        self.assertIn(self.provider_offering.uuid.hex, uuids)
        offering = self.provider_offering.uuid.hex
        detail = self.get(f"{offering}/")
        plans = self.get(f"{offering}/plans/")
        plan = self.get(f"{offering}/plans/{self.plan.uuid.hex}/")

        self.client.credentials()
        anonymous = self.get(f"{offering}/")
        self.assertEqual(
            [p["url"] for p in detail["plans"]],
            [p["url"] for p in anonymous["plans"]],
        )
        self.assertEqual(
            [p["url"] for p in plans], [p["url"] for p in anonymous["plans"]]
        )
        self.assertEqual(plan["url"], anonymous["plans"][0]["url"])

    def test_customer_bound_token_reads_another_providers_offering(self):
        self.use_token(self.bound_customer)
        self.assert_reads_provider_offering()

    def test_project_bound_token_reads_another_providers_offering(self):
        self.use_token(self.bound_project)
        self.assert_reads_provider_offering()

    def test_bound_token_sees_every_offering_an_anonymous_request_sees(self):
        anonymous = {row["uuid"] for row in self.get("")}
        self.use_token(self.bound_customer)
        self.assertLessEqual(anonymous, {row["uuid"] for row in self.get("")})

    def test_private_offering_outside_binding_stays_hidden(self):
        self.use_token(self.bound_customer)
        uuids = {row["uuid"] for row in self.get("")}
        self.assertNotIn(self.private_offering.uuid.hex, uuids)
        response = self.client.get(
            f"/api/marketplace-public-offerings/{self.private_offering.uuid.hex}/"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_private_offering_reachable_through_binding_is_shown(self):
        self.use_token(self.other_customer)
        uuids = {row["uuid"] for row in self.get("")}
        self.assertIn(self.private_offering.uuid.hex, uuids)

    def use_session(self):
        self.client.credentials()
        self.client.force_authenticate(self.owner)

    def list_uuids(self):
        return {row["uuid"] for row in self.get("")}

    def grouped_offering(self, group, **kwargs):
        offering = marketplace_factories.OfferingFactory(shared=True, **kwargs)
        offering.organization_groups.add(group)
        marketplace_factories.PlanFactory(offering=offering)
        return offering

    def grouped_plan(self, group):
        plan = marketplace_factories.PlanFactory(offering=self.provider_offering)
        plan.organization_groups.add(group)
        return plan

    def add_groups(self):
        # The owner's other organization is in other_group, the bound one in
        # bound_group.
        self.other_group = structure_factories.OrganizationGroupFactory()
        self.other_customer.organization_groups.add(self.other_group)
        self.bound_group = structure_factories.OrganizationGroupFactory()
        self.bound_customer.organization_groups.add(self.bound_group)

    def test_plans_of_other_organizations_groups_stay_hidden(self):
        self.add_groups()
        other_plan = self.grouped_plan(self.other_group)
        bound_plan = self.grouped_plan(self.bound_group)
        offering = self.provider_offering.uuid.hex

        self.use_session()
        session_urls = " ".join(p["url"] for p in self.get(f"{offering}/")["plans"])
        self.assertIn(other_plan.uuid.hex, session_urls)

        self.use_token(self.bound_customer)
        for plans in (
            self.get(f"{offering}/")["plans"],
            self.get(f"{offering}/plans/"),
        ):
            urls = " ".join(p["url"] for p in plans)
            self.assertIn(self.plan.uuid.hex, urls)
            self.assertIn(bound_plan.uuid.hex, urls)
            self.assertNotIn(other_plan.uuid.hex, urls)
        response = self.client.get(
            f"/api/marketplace-public-offerings/{offering}/plans/{other_plan.uuid.hex}/"
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_project_bound_token_sees_plans_of_its_organizations_group(self):
        self.add_groups()
        bound_plan = self.grouped_plan(self.bound_group)
        self.use_token(self.bound_project)
        offering = self.provider_offering.uuid.hex
        urls = " ".join(p["url"] for p in self.get(f"{offering}/")["plans"])
        self.assertIn(bound_plan.uuid.hex, urls)

    @override_config(RESTRICTED_OFFERING_VISIBILITY_MODE="hide_inaccessible")
    def test_hiding_mode_hides_offerings_of_other_organizations_groups(self):
        self.add_groups()
        other_grouped = self.grouped_offering(self.other_group)
        bound_grouped = self.grouped_offering(self.bound_group)

        self.use_session()
        self.assertIn(other_grouped.uuid.hex, self.list_uuids())

        self.use_token(self.bound_customer)
        uuids = self.list_uuids()
        self.assertIn(bound_grouped.uuid.hex, uuids)
        self.assertIn(self.provider_offering.uuid.hex, uuids)
        self.assertNotIn(other_grouped.uuid.hex, uuids)

        self.use_token(self.other_customer)
        self.assertIn(other_grouped.uuid.hex, self.list_uuids())

    def test_show_all_mode_keeps_grouped_offering_that_anonymous_sees(self):
        self.add_groups()
        other_grouped = self.grouped_offering(self.other_group)
        self.assertIn(other_grouped.uuid.hex, self.list_uuids())
        self.use_token(self.bound_customer)
        self.assertIn(other_grouped.uuid.hex, self.list_uuids())

    def test_role_restricted_offering_needs_the_role_within_the_binding(self):
        admin_project = structure_factories.ProjectFactory(customer=self.other_customer)
        admin_project.add_user(self.owner, ProjectRole.ADMIN)
        restricted = marketplace_factories.OfferingFactory(
            shared=True,
            plugin_options={"restricted_to_roles": [ProjectRole.ADMIN.name]},
        )
        marketplace_factories.PlanFactory(offering=restricted)

        self.use_session()
        self.assertIn(restricted.uuid.hex, self.list_uuids())

        self.use_token(self.bound_customer)
        self.assertNotIn(restricted.uuid.hex, self.list_uuids())

        self.use_token(admin_project)
        self.assertIn(restricted.uuid.hex, self.list_uuids())

    def test_role_restricted_offering_held_on_bound_organization_is_shown(self):
        restricted = marketplace_factories.OfferingFactory(
            shared=True,
            plugin_options={"restricted_to_roles": [CustomerRole.OWNER.name]},
        )
        marketplace_factories.PlanFactory(offering=restricted)
        self.use_token(self.bound_customer)
        self.assertIn(restricted.uuid.hex, self.list_uuids())

    def customer_facet(self):
        facets = self.get("facets/?facet=customer")
        (customer,) = [f for f in facets if f["name"] == "customer"]
        return {v["value"].replace("-", ""): v["count"] for v in customer["values"]}

    def test_facets_count_what_the_list_shows(self):
        other = self.other_customer.uuid.hex

        self.use_session()
        self.assertIn(other, self.customer_facet())

        self.use_token(self.bound_customer)
        counts = self.customer_facet()
        self.assertNotIn(other, counts)
        self.assertEqual(
            counts.get(present(self.provider_offering.customer).uuid.hex), 1
        )

    def test_resource_offering_details_are_not_narrowed(self):
        # Outside the public catalog the plans are the user's, as before.
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_RESOURCES)
        self.add_groups()
        other_plan = self.grouped_plan(self.other_group)
        resource = marketplace_factories.ResourceFactory(
            project=self.bound_project,
            offering=self.provider_offering,
            plan=other_plan,
        )
        self.use_session()
        response = self.client.get(
            f"/api/marketplace-resources/{resource.uuid.hex}/offering/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.use_token(self.bound_project)
        response = self.client.get(
            f"/api/marketplace-resources/{resource.uuid.hex}/offering/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        urls = " ".join(p["url"] for p in response.data["plans"])
        self.assertIn(other_plan.uuid.hex, urls)

    def test_staff_token_plans_are_not_narrowed(self):
        self.add_groups()
        unrelated_plan = self.grouped_plan(
            structure_factories.OrganizationGroupFactory()
        )
        staff = structure_factories.UserFactory(
            is_staff=True, can_use_personal_access_tokens=True
        )
        Token.objects.get_or_create(user=staff)
        pat = _create_pat(
            staff, scopes=STAFF_LIST_PROJECTS, bindings=[self.bound_customer]
        )
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))
        detail = self.get(f"{self.provider_offering.uuid.hex}/")
        urls = " ".join(p["url"] for p in detail["plans"])
        self.assertIn(unrelated_plan.uuid.hex, urls)

    @override_config(RESTRICTED_OFFERING_VISIBILITY_MODE="hide_inaccessible")
    def test_hiding_mode_hides_offering_without_a_plan_of_the_binding(self):
        self.add_groups()
        offering = marketplace_factories.OfferingFactory(shared=True)
        plan = marketplace_factories.PlanFactory(offering=offering)
        plan.organization_groups.add(self.other_group)

        self.use_session()
        self.assertIn(offering.uuid.hex, self.list_uuids())

        self.use_token(self.bound_customer)
        self.assertNotIn(offering.uuid.hex, self.list_uuids())

        self.use_token(self.other_customer)
        self.assertIn(offering.uuid.hex, self.list_uuids())

    def test_role_restricted_offering_consumed_in_bound_project_is_shown(self):
        restricted = marketplace_factories.OfferingFactory(
            shared=True,
            plugin_options={"restricted_to_roles": [ProjectRole.ADMIN.name]},
        )
        marketplace_factories.PlanFactory(offering=restricted)
        marketplace_factories.ResourceFactory(
            project=self.bound_project, offering=restricted
        )
        # The session keeps a consumed offering in a project where the user
        # holds a role; this one is not among those the offering lists.
        self.bound_project.add_user(self.owner, ProjectRole.MANAGER)

        self.use_session()
        self.assertIn(restricted.uuid.hex, self.list_uuids())

        self.use_token(self.bound_project)
        self.assertIn(restricted.uuid.hex, self.list_uuids())

    def test_role_on_organization_without_projects_counts(self):
        # An owner setting up a new organization finds what to order into its
        # first project.
        fresh = structure_factories.CustomerFactory()
        fresh.add_user(self.owner, CustomerRole.OWNER)
        restricted = marketplace_factories.OfferingFactory(
            shared=True,
            plugin_options={"restricted_to_roles": [CustomerRole.OWNER.name]},
        )
        marketplace_factories.PlanFactory(offering=restricted)
        self.use_token(fresh)
        self.assertIn(restricted.uuid.hex, self.list_uuids())

    def test_role_on_sibling_project_does_not_count_for_project_binding(self):
        sibling = structure_factories.ProjectFactory(customer=self.bound_customer)
        sibling.add_user(self.owner, ProjectRole.ADMIN)
        restricted = marketplace_factories.OfferingFactory(
            shared=True,
            plugin_options={"restricted_to_roles": [ProjectRole.ADMIN.name]},
        )
        marketplace_factories.PlanFactory(offering=restricted)

        self.use_token(self.bound_project)
        self.assertNotIn(restricted.uuid.hex, self.list_uuids())

        # Bound to the organization, the token can order in the sibling.
        self.use_token(self.bound_customer)
        self.assertIn(restricted.uuid.hex, self.list_uuids())

    def test_provider_offerings_keep_the_binding_filter(self):
        self.use_token(self.bound_customer)
        response = self.client.get("/api/marketplace-provider-offerings/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        uuids = {row["uuid"] for row in response.data}
        self.assertNotIn(self.private_offering.uuid.hex, uuids)
        self.assertNotIn(self.provider_offering.uuid.hex, uuids)


@override_config(PAT_ENABLED=True)
class PATListFilterCallTest(test.APITestCase):
    """Calls have no ancestor inheritance — a customer binding mustn't reach them."""

    def setUp(self):
        from waldur_mastermind.proposal.enums import CallStates

        self.staff = structure_factories.UserFactory(
            is_staff=True, can_use_personal_access_tokens=True
        )
        Token.objects.get_or_create(user=self.staff)
        self.cmo = proposal_factories.CallManagingOrganisationFactory()
        # PublicCallViewSet only lists ACTIVE/ARCHIVED calls.
        self.call_a = proposal_factories.CallFactory(
            manager=self.cmo, state=CallStates.ACTIVE
        )
        self.call_b = proposal_factories.CallFactory(
            manager=self.cmo, state=CallStates.ACTIVE
        )

    def test_call_list_filtered_by_call_binding(self):
        pat = _create_pat(
            self.staff,
            scopes=[PermissionEnum.LIST_PROJECTS.value],
            bindings=[self.call_a],
        )
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))
        response = self.client.get("/api/proposal-public-calls/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        uuids = {row["uuid"] for row in response.data}
        self.assertEqual(uuids, {self.call_a.uuid.hex})

    def test_call_organizer_binding_does_not_reach_call(self):
        """get_scope_ancestors doesn't walk Call->manager, so neither do we."""
        pat = _create_pat(
            self.staff,
            scopes=[PermissionEnum.LIST_PROJECTS.value],
            bindings=[self.cmo],
        )
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))
        response = self.client.get("/api/proposal-public-calls/")
        # Manager binding doesn't reach calls — empty result.
        self.assertEqual(response.data, [])


@override_config(PAT_ENABLED=True)
class PATListFilterUnregisteredModelTest(test.APITestCase):
    """Endpoints whose model has no registered rule fall through unchanged."""

    def setUp(self):
        self.staff = structure_factories.UserFactory(
            is_staff=True, can_use_personal_access_tokens=True
        )
        Token.objects.get_or_create(user=self.staff)
        self.bound_customer = structure_factories.CustomerFactory()

    def test_users_endpoint_not_filtered(self):
        # users have no PAT-filter rule; the scoped PAT shouldn't hide them.
        pat = _create_pat(
            self.staff,
            scopes=[PermissionEnum.LIST_PROJECTS.value],
            bindings=[self.bound_customer],
        )
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))
        response = self.client.get("/api/users/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # The staff user themselves should be visible.
        usernames = {row["username"] for row in response.data}
        self.assertIn(self.staff.username, usernames)


@override_config(PAT_ENABLED=True)
class PATListFilterResourceProviderCustomerLeakTest(test.APITestCase):
    """Mirror `get_scope_ancestors` exactly for Resource / ResourceProject.

    ``Resource.customer`` returns ``project.customer`` (the *consumer*),
    not ``offering.customer`` (the *provider*). So a binding to the
    provider customer must NOT surface resources whose consumer lives
    elsewhere — otherwise the list endpoint discloses resources the
    permission check (and detail endpoint) would deny.
    """

    def setUp(self):
        from waldur_mastermind.marketplace import models as marketplace_models

        self.staff = structure_factories.UserFactory(
            is_staff=True, can_use_personal_access_tokens=True
        )
        Token.objects.get_or_create(user=self.staff)

        # Provider side: customer + offering they sell.
        self.provider_customer = structure_factories.CustomerFactory(name="provider")
        self.provider_offering = marketplace_factories.OfferingFactory(
            customer=self.provider_customer, shared=True
        )
        # Consumer side: completely separate customer + project.
        self.consumer_customer = structure_factories.CustomerFactory(name="consumer")
        self.consumer_project = structure_factories.ProjectFactory(
            customer=self.consumer_customer
        )
        # The leaky resource: provider's offering, consumed by an unrelated
        # customer's project.
        self.leaky_resource = marketplace_factories.ResourceFactory(
            offering=self.provider_offering,
            project=self.consumer_project,
        )
        # A second resource whose consumer project lives under the provider's
        # own customer — this one IS reachable from the provider-customer
        # binding via ``project.customer``. Pairing it with the leak case
        # makes the negative assertion below meaningful.
        self.provider_owned_project = structure_factories.ProjectFactory(
            customer=self.provider_customer
        )
        self.legitimate_resource = marketplace_factories.ResourceFactory(
            offering=self.provider_offering,
            project=self.provider_owned_project,
        )
        # ResourceProject under the leaky resource for the RP-level check.
        self.leaky_resource_project = marketplace_models.ResourceProject.objects.create(
            resource=self.leaky_resource,
            name="leaky-rp",
        )

    def _pat(self, bindings):
        pat = _create_pat(
            self.staff,
            scopes=STAFF_LIST_PROJECTS,
            bindings=bindings,
        )
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))
        return pat

    def test_provider_customer_binding_does_not_leak_resources(self):
        """Binding to the offering owner must NOT surface resources with a
        different consumer project. Matches ``get_scope_ancestors`` which
        only walks ``resource.project.customer``, not ``resource.offering.customer``."""
        self._pat([self.provider_customer])
        response = self.client.get("/api/marketplace-resources/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        uuids = {row["uuid"] for row in response.data}
        # The resource consumed by the provider's own project is reachable
        # via the project.customer ancestor — legitimate hit.
        self.assertIn(self.legitimate_resource.uuid.hex, uuids)
        # The leaky resource (consumed by an unrelated customer) MUST NOT
        # appear; otherwise the filter is broader than the permission check.
        self.assertNotIn(self.leaky_resource.uuid.hex, uuids)

    def test_consumer_customer_binding_surfaces_resource(self):
        """Sanity: binding to the consumer's customer DOES reach the resource."""
        self._pat([self.consumer_customer])
        response = self.client.get("/api/marketplace-resources/")
        uuids = {row["uuid"] for row in response.data}
        self.assertIn(self.leaky_resource.uuid.hex, uuids)
        self.assertNotIn(self.legitimate_resource.uuid.hex, uuids)

    def test_resource_project_provider_leak_denied(self):
        """Same leak applies to ResourceProject — its ancestor chain goes
        through ``resource.project.customer``, not ``resource.offering.customer``."""
        self._pat([self.provider_customer])
        response = self.client.get("/api/marketplace-resource-projects/")
        # The endpoint may or may not be available in test_settings_local;
        # accept either a clean 200 with no leak or a 404 (route missing).
        if response.status_code == status.HTTP_404_NOT_FOUND:
            self.skipTest("marketplace-resource-projects endpoint not routed")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        uuids = {row["uuid"] for row in response.data}
        self.assertNotIn(self.leaky_resource_project.uuid.hex, uuids)


@override_config(PAT_ENABLED=True)
class PATMalformedBindingsTest(test.APITestCase):
    """A PAT row written with malformed ``allowed_scopes`` (e.g. via admin or
    a buggy migration) must not 500 every PAT-auth'd request."""

    def setUp(self):
        self.staff = structure_factories.UserFactory(
            is_staff=True, can_use_personal_access_tokens=True
        )
        Token.objects.get_or_create(user=self.staff)

    def test_missing_keys_are_skipped(self):
        from django.contrib.contenttypes.models import ContentType

        customer_ct = ContentType.objects.get_for_model(
            structure_factories.CustomerFactory._meta.model
        )
        bound = structure_factories.CustomerFactory()
        # Direct DB write — bypass the create serializer to simulate a row
        # that was put in by admin/migration.
        full_token, prefix, token_hash = PersonalAccessToken.generate_token(
            timezone.now() + timedelta(days=30)
        )
        pat = PersonalAccessToken.objects.create(
            user=self.staff,
            name="malformed",
            token_prefix=prefix,
            token_hash=token_hash,
            scopes=STAFF_LIST_PROJECTS,
            allowed_scopes=[
                {"object_id": bound.id},  # missing content_type_id
                {"content_type_id": customer_ct.id},  # missing object_id
                {"content_type_id": customer_ct.id, "object_id": bound.id},  # ok
            ],
            expires_at=timezone.now() + timedelta(days=30),
        )
        pat._plaintext_token = full_token

        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))
        response = self.client.get("/api/customers/")
        # Should NOT 500 — bad entries skipped, good entry applied.
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        uuids = {row["uuid"] for row in response.data}
        self.assertEqual(uuids, {bound.uuid.hex})


@override_config(PAT_ENABLED=True)
class PATListFilterOrderTest(test.APITestCase):
    """Orders are narrowed by the token's bindings as resources are (#1381)."""

    def setUp(self):
        self.staff = structure_factories.UserFactory(
            is_staff=True, can_use_personal_access_tokens=True
        )
        self.customer = structure_factories.CustomerFactory()
        self.project_a = structure_factories.ProjectFactory(customer=self.customer)
        self.project_b = structure_factories.ProjectFactory(customer=self.customer)
        self.provider_customer = structure_factories.CustomerFactory()
        self.offering = marketplace_factories.OfferingFactory(
            customer=self.provider_customer, shared=True
        )
        self.order_a = marketplace_factories.OrderFactory(
            project=self.project_a, offering=self.offering
        )
        self.order_b = marketplace_factories.OrderFactory(
            project=self.project_b, offering=self.offering
        )
        # Placed by the provider's own organization, so its customer binding
        # reaches it through the project.
        self.own_order = marketplace_factories.OrderFactory(
            project=structure_factories.ProjectFactory(customer=self.provider_customer),
            offering=self.offering,
        )
        self.other_order = marketplace_factories.OrderFactory()

    def authenticate(self, bindings):
        pat = _create_pat(
            self.staff,
            scopes=[
                PermissionEnum.STAFF_ACCESS.value,
                PermissionEnum.LIST_ORDERS.value,
            ],
            bindings=bindings,
        )
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))

    def listed(self) -> set[str]:
        response = self.client.get("/api/marketplace-orders/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {row["uuid"] for row in response.data}

    def detail(self, order):
        return self.client.get(f"/api/marketplace-orders/{order.uuid.hex}/")

    def test_project_binding_lists_only_its_orders(self):
        self.authenticate([self.project_a])
        listed = self.listed()
        self.assertIn(self.order_a.uuid.hex, listed)
        self.assertNotIn(self.order_b.uuid.hex, listed)
        self.assertNotIn(self.other_order.uuid.hex, listed)

    def test_project_binding_hides_another_projects_order(self):
        self.authenticate([self.project_a])
        self.assertEqual(self.detail(self.order_a).status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.detail(self.order_b).status_code, status.HTTP_404_NOT_FOUND
        )

    def test_consumer_customer_binding_reaches_its_projects_orders(self):
        self.authenticate([self.customer])
        listed = self.listed()
        self.assertIn(self.order_a.uuid.hex, listed)
        self.assertIn(self.order_b.uuid.hex, listed)
        self.assertNotIn(self.own_order.uuid.hex, listed)

    def test_resource_binding_reaches_its_order(self):
        self.authenticate([self.order_a.resource])
        self.assertEqual(self.listed(), {self.order_a.uuid.hex})

    def test_offering_binding_reaches_orders_for_the_offering(self):
        self.authenticate([self.offering])
        listed = self.listed()
        self.assertTrue(
            {self.order_a.uuid.hex, self.order_b.uuid.hex, self.own_order.uuid.hex}
            <= listed
        )
        self.assertNotIn(self.other_order.uuid.hex, listed)

    def test_provider_customer_binding_does_not_reach_other_consumers(self):
        # As for resources: the offering's owner is not an ancestor of an
        # order another organization placed.
        self.authenticate([self.provider_customer])
        listed = self.listed()
        self.assertIn(self.own_order.uuid.hex, listed)
        self.assertNotIn(self.order_a.uuid.hex, listed)

    def test_service_provider_binding_reaches_orders_for_its_offerings(self):
        provider = marketplace_factories.ServiceProviderFactory(
            customer=self.provider_customer
        )
        self.authenticate([provider])
        listed = self.listed()
        self.assertIn(self.order_a.uuid.hex, listed)
        self.assertIn(self.order_b.uuid.hex, listed)
        self.assertNotIn(self.other_order.uuid.hex, listed)

    def test_unbound_token_lists_every_order(self):
        self.authenticate([])
        listed = self.listed()
        self.assertTrue(
            {self.order_a.uuid.hex, self.order_b.uuid.hex, self.other_order.uuid.hex}
            <= listed
        )
