from unittest import mock

from django.core import mail
from rest_framework import exceptions, status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core.enums import ReviewStates
from waldur_core.core.tests.helpers import recorded_recipients, recorded_scopes
from waldur_core.logging.models import Event
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.tests.pat_utils import use_pat
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import BillingTypes, OrderTypes
from waldur_mastermind.marketplace.orders import resource_changes
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.resources import views as resources_views
from waldur_mastermind.marketplace.tests import factories, fixtures

OPTION = "enable_resource_limit_change_requests"


def set_limit_change_requests(offering, enabled=True):
    """Opt the offering in to (or out of) limit change requests."""
    offering.plugin_options = {**offering.plugin_options, OPTION: enabled}
    offering.save()


def grant_limit_change_requests():
    """The project roles ask (PermissionEnum.REQUEST_RESOURCE_LIMITS_CHANGE), as permissions.yaml
    grants them; tests do not load it."""
    for role in (ProjectRole.ADMIN, ProjectRole.MANAGER, ProjectRole.MEMBER):
        role.add_permission(PermissionEnum.REQUEST_RESOURCE_LIMITS_CHANGE)


class ResourceLimitChangeRequestCreateTest(test.APITestCase):
    def setUp(self):
        grant_limit_change_requests()
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.state = models.Resource.States.OK
        self.resource.save()
        set_limit_change_requests(self.resource.offering)
        self.list_url = factories.ResourceLimitChangeRequestFactory.get_list_url()

    def get_valid_payload(self):
        return {
            "resource": self.resource.uuid.hex,
            "requested_limits": {"storage": 500},
        }

    def post_limits(self, limits):
        self.client.force_authenticate(self.fixture.manager)
        return self.client.post(
            self.list_url,
            {"resource": self.resource.uuid.hex, "requested_limits": limits},
            format="json",
        )

    def test_request_is_refused_when_offering_does_not_opt_in(self):
        set_limit_change_requests(self.resource.offering, enabled=False)
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.post(
            self.list_url, self.get_valid_payload(), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("resource", response.data)
        self.assertFalse(models.ResourceLimitChangeRequest.objects.exists())

    def test_request_is_refused_when_option_is_absent(self):
        self.resource.offering.plugin_options = {}
        self.resource.offering.save()
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.post(
            self.list_url, self.get_valid_payload(), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("resource", response.data)
        self.assertFalse(models.ResourceLimitChangeRequest.objects.exists())

    def test_child_offering_follows_parent_option(self):
        # The API shows a child offering with its parent's plugin options, so
        # the parent's switch is the one that applies.
        offering = self.resource.offering
        offering.parent = factories.OfferingFactory(plugin_options={OPTION: True})
        offering.plugin_options = {}
        offering.save()
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.post(
            self.list_url, self.get_valid_payload(), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_child_offering_own_option_is_ignored(self):
        offering = self.resource.offering
        offering.parent = factories.OfferingFactory(plugin_options={})
        offering.save()  # the child itself still carries OPTION: True
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.post(
            self.list_url, self.get_valid_payload(), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_access_is_checked_before_the_offering_option(self):
        """A user who cannot see the resource learns nothing about its offering."""
        set_limit_change_requests(self.resource.offering, enabled=False)
        self.client.force_authenticate(structure_factories.UserFactory())
        response = self.client.post(
            self.list_url, self.get_valid_payload(), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("access", str(response.data["resource"][0]))

    def test_fractional_requested_limit_is_accepted_at_creation(self):
        # Whether a fraction is allowed belongs to the offering component, and
        # that is settled by validate_limits when the request is approved —
        # the same place a limit over the component maximum is caught. The
        # serializer's job here is only to keep non-numeric values out.
        response = self.post_limits({"storage": 0.5})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_non_numeric_requested_limit_is_rejected(self):
        response = self.post_limits({"storage": "a lot"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("requested_limits", response.data)

    def test_negative_requested_limit_is_rejected(self):
        response = self.post_limits({"storage": -1})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("requested_limits", response.data)

    def test_project_member_without_update_permission_can_create_request(self):
        """Project member without UPDATE_RESOURCE_LIMITS can create request."""
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.post(
            self.list_url, self.get_valid_payload(), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["state"], "pending")
        self.assertEqual(
            models.ResourceLimitChangeRequest.objects.filter(
                resource=self.resource, created_by=self.fixture.manager
            ).count(),
            1,
        )

    def grant_owner(self, *permissions):
        for permission in permissions:
            CustomerRole.OWNER.add_permission(permission)
            self.addCleanup(
                lambda permission=permission: CustomerRole.OWNER.delete_permission(
                    permission
                )
            )

    def test_user_who_can_update_limits_directly_cannot_create_request(self):
        """A user able to perform the update outright is sent down that route."""
        self.grant_owner(
            PermissionEnum.UPDATE_RESOURCE_LIMITS, PermissionEnum.CREATE_ORDER
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            self.list_url, self.get_valid_payload(), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            models.ResourceLimitChangeRequest.objects.filter(
                resource=self.resource
            ).exists()
        )

    def test_user_without_order_permission_can_still_create_request(self):
        """Holding the limits permission alone is not enough to update directly,
        so the request flow stays open to a role that may ask -- otherwise such
        a user would have no way to change limits at all."""
        self.grant_owner(PermissionEnum.UPDATE_RESOURCE_LIMITS)
        self.grant_owner(PermissionEnum.REQUEST_RESOURCE_LIMITS_CHANGE)
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            self.list_url, self.get_valid_payload(), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(
            models.ResourceLimitChangeRequest.objects.filter(
                resource=self.resource
            ).exists()
        )

    def test_staff_user_cannot_create_request(self):
        """Staff users should update directly, not create a request."""
        staff_user = structure_factories.UserFactory(is_staff=True)
        self.fixture.project.add_user(staff_user, ProjectRole.MEMBER)
        self.client.force_authenticate(staff_user)
        response = self.client.post(
            self.list_url, self.get_valid_payload(), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            models.ResourceLimitChangeRequest.objects.filter(
                resource=self.resource
            ).exists()
        )

    def test_support_user_cannot_create_request(self):
        """Support users have full visibility and should update directly."""
        support_user = structure_factories.UserFactory(is_support=True)
        self.client.force_authenticate(support_user)
        response = self.client.post(
            self.list_url, self.get_valid_payload(), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            models.ResourceLimitChangeRequest.objects.filter(
                resource=self.resource
            ).exists()
        )

    def test_unauthenticated_user_cannot_create_request(self):
        response = self.client.post(
            self.list_url, self.get_valid_payload(), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_cannot_create_duplicate_pending_request_for_same_resource(self):
        """Only one pending request per resource allowed."""
        factories.ResourceLimitChangeRequestFactory(
            resource=self.resource,
            created_by=self.fixture.manager,
            state=ReviewStates.PENDING,
        )
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.post(
            self.list_url, self.get_valid_payload(), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("pending", str(response.data).lower())


class ResourceLimitChangeRequestListTest(test.APITestCase):
    def setUp(self):
        grant_limit_change_requests()
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.request = factories.ResourceLimitChangeRequestFactory(
            resource=self.resource,
            created_by=self.fixture.manager,
            state=ReviewStates.PENDING,
        )
        self.list_url = factories.ResourceLimitChangeRequestFactory.get_list_url()

    def test_owner_can_list_requests_for_organization_resources(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_RESOURCE_LIMITS)
        self.addCleanup(
            lambda: CustomerRole.OWNER.delete_permission(
                PermissionEnum.UPDATE_RESOURCE_LIMITS
            )
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        uuids = [r["uuid"] for r in response.data]
        self.assertIn(str(self.request.uuid), uuids)

    def test_creator_can_see_own_requests(self):
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.get(
            self.list_url, {"resource_uuid": self.resource.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(len(response.data), 1)

    def test_creator_without_membership_can_see_own_request(self):
        """Creator keeps visibility of their request after losing project membership."""
        outsider = structure_factories.UserFactory()
        outsider_request = factories.ResourceLimitChangeRequestFactory(
            resource=self.resource,
            created_by=outsider,
            state=ReviewStates.PENDING,
        )
        self.client.force_authenticate(outsider)
        response = self.client.get(self.list_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        uuids = [r["uuid"] for r in response.data]
        self.assertIn(str(outsider_request.uuid), uuids)

    def test_filter_by_resource_uuid(self):
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.get(
            self.list_url, {"resource_uuid": self.resource.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        for item in response.data:
            self.assertEqual(item["resource_uuid"], self.resource.uuid.hex)

    def test_filter_by_state(self):
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.get(self.list_url, {"state": "pending"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class ResourceLimitChangeRequestApproveRejectTest(test.APITestCase):
    def setUp(self):
        grant_limit_change_requests()
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.state = models.Resource.States.OK
        self.resource.save()
        self.resource.offering.shared = True
        self.resource.offering.save()
        set_limit_change_requests(self.resource.offering)
        # Approving applies the limits through an order, so the approver needs
        # order creation rights alongside the limits permission.
        for permission in (
            PermissionEnum.UPDATE_RESOURCE_LIMITS,
            PermissionEnum.CREATE_ORDER,
        ):
            CustomerRole.OWNER.add_permission(permission)
            self.addCleanup(
                lambda permission=permission: CustomerRole.OWNER.delete_permission(
                    permission
                )
            )
        self.request = factories.ResourceLimitChangeRequestFactory(
            resource=self.resource,
            created_by=self.fixture.manager,
            state=ReviewStates.PENDING,
            requested_limits={"storage": 500},
        )
        self.approve_url = factories.ResourceLimitChangeRequestFactory.get_url(
            self.request, action="approve"
        )
        self.reject_url = factories.ResourceLimitChangeRequestFactory.get_url(
            self.request, action="reject"
        )

    def test_approve_is_refused_once_offering_opts_out(self):
        factories.OfferingComponentFactory(
            offering=self.resource.offering,
            type="storage",
            billing_type=BillingTypes.LIMIT,
        )
        set_limit_change_requests(self.resource.offering, enabled=False)
        orders = models.Order.objects.filter(resource=self.resource)
        orders_before = orders.count()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(self.approve_url, {"comment": "Approved"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.request.refresh_from_db()
        self.assertEqual(self.request.state, ReviewStates.PENDING)
        self.assertEqual(orders.count(), orders_before)

    def test_reject_still_works_once_offering_opts_out(self):
        set_limit_change_requests(self.resource.offering, enabled=False)
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(self.reject_url, {"comment": "Rejected"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.request.refresh_from_db()
        self.assertEqual(self.request.state, ReviewStates.REJECTED)

    def test_owner_can_approve_request_and_order_is_created(self):
        """Organization owner can approve request and marketplace order is created."""
        factories.OfferingComponentFactory(
            offering=self.resource.offering,
            type="storage",
            billing_type=BillingTypes.LIMIT,
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(self.approve_url, {"comment": "Approved"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("order_uuid", response.data)

        self.request.refresh_from_db()
        self.assertEqual(self.request.state, ReviewStates.APPROVED)
        self.assertEqual(self.request.reviewed_by, self.fixture.owner)

        order = models.Order.objects.get(uuid=response.data["order_uuid"])
        self.assertEqual(order.limits, {"storage": 500})
        self.assertEqual(order.resource, self.resource)

    def test_owner_can_reject_request(self):
        """Organization owner can reject request."""
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(self.reject_url, {"comment": "Rejected"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.request.refresh_from_db()
        self.assertEqual(self.request.state, ReviewStates.REJECTED)

    def test_member_without_permission_cannot_approve(self):
        """Project member without UPDATE_RESOURCE_LIMITS cannot see nor approve the request."""
        self.client.force_authenticate(self.fixture.member)
        response = self.client.post(self.approve_url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_cannot_approve_non_pending_request(self):
        """Cannot approve request that is not pending."""
        self.request.state = ReviewStates.APPROVED
        self.request.save()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(self.approve_url)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_cannot_reject_non_pending_request(self):
        """Cannot reject request that is not pending."""
        self.request.state = ReviewStates.REJECTED
        self.request.save()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(self.reject_url)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_cannot_approve_when_resource_is_not_ok(self):
        """Approval is rejected when the resource is not in OK state."""
        self.resource.state = models.Resource.States.ERRED
        self.resource.save()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(self.approve_url, {"comment": "Approved"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.request.refresh_from_db()
        self.assertEqual(self.request.state, ReviewStates.PENDING)

    def test_cannot_approve_when_requested_limits_equal_current_limits(self):
        """Approval is rejected when requested limits match the resource limits."""
        self.resource.limits = {"storage": 500}
        self.resource.save()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(self.approve_url, {"comment": "Approved"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.request.refresh_from_db()
        self.assertEqual(self.request.state, ReviewStates.PENDING)

    def approve_legacy_fractional_request(self, limit_amount):
        """Approve a row whose fractional value predates the typed serializer.

        The stored value is still a float, and validate_limit_amount compares it
        against a quota sum taken from ComponentQuota.limit — a DecimalField.
        Decimal + float raises TypeError, which surfaced as a bare 500.
        """
        component = factories.OfferingComponentFactory(
            offering=self.resource.offering,
            type="storage",
            billing_type=BillingTypes.LIMIT,
            limit_amount=limit_amount,
            # Let the component accept the fraction, so the comparison against
            # the Decimal quota sum is what this exercises.
            limit_decimal_places=1,
        )
        models.ComponentQuota.objects.create(
            resource=self.resource, component=component, limit=10
        )
        models.ResourceLimitChangeRequest.objects.filter(pk=self.request.pk).update(
            requested_limits={"storage": 0.5}
        )
        self.client.force_authenticate(self.fixture.owner)
        return self.client.post(self.approve_url, {"comment": "Approved"})

    def test_fractional_limit_over_threshold_is_rejected_not_a_server_error(self):
        response = self.approve_legacy_fractional_request(limit_amount=10)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_fractional_limit_under_threshold_is_approved(self):
        response = self.approve_legacy_fractional_request(limit_amount=100)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_fractional_limit_is_rejected_on_an_integer_only_component(self):
        factories.OfferingComponentFactory(
            offering=self.resource.offering,
            type="storage",
            billing_type=BillingTypes.LIMIT,
        )
        models.ResourceLimitChangeRequest.objects.filter(pk=self.request.pk).update(
            requested_limits={"storage": 0.5}
        )
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.post(self.approve_url, {"comment": "Approved"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("whole number", str(response.data))

    def test_cannot_approve_when_requested_limits_exceed_component_maximum(self):
        """Approval is rejected when a requested limit exceeds the component maximum."""
        factories.OfferingComponentFactory(
            offering=self.resource.offering,
            type="storage",
            billing_type=BillingTypes.LIMIT,
            max_value=100,
        )
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(self.approve_url, {"comment": "Approved"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.request.refresh_from_db()
        self.assertEqual(self.request.state, ReviewStates.PENDING)


@override_config(PAT_ENABLED=True)
class ResourceLimitChangeRequestTokenTest(test.APITestCase):
    """A personal access token approves or rejects only where it could change
    the limits itself: RESOURCE.UPDATE_LIMITS among its scopes, on the project
    or its organization. Approving also submits an order, so it needs
    ORDER.CREATE as well."""

    APPROVE_SCOPES = (
        PermissionEnum.UPDATE_RESOURCE_LIMITS.value,
        PermissionEnum.CREATE_ORDER.value,
    )

    def setUp(self):
        grant_limit_change_requests()
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.state = models.Resource.States.OK
        self.resource.save()
        self.resource.offering.shared = True
        self.resource.offering.save()
        set_limit_change_requests(self.resource.offering)
        factories.OfferingComponentFactory(
            offering=self.resource.offering,
            type="storage",
            billing_type=BillingTypes.LIMIT,
        )
        for permission in (
            PermissionEnum.UPDATE_RESOURCE_LIMITS,
            PermissionEnum.CREATE_ORDER,
        ):
            CustomerRole.OWNER.add_permission(permission)
            self.addCleanup(
                lambda permission=permission: CustomerRole.OWNER.delete_permission(
                    permission
                )
            )
        self.request = factories.ResourceLimitChangeRequestFactory(
            resource=self.resource,
            created_by=self.fixture.manager,
            state=ReviewStates.PENDING,
            requested_limits={"storage": 500},
        )
        self.approve_url = factories.ResourceLimitChangeRequestFactory.get_url(
            self.request, action="approve"
        )
        self.reject_url = factories.ResourceLimitChangeRequestFactory.get_url(
            self.request, action="reject"
        )
        self.owner = self.fixture.owner
        self.other_customer = structure_factories.CustomerFactory()
        self.other_customer.add_user(self.owner, CustomerRole.OWNER)

    def assert_refused(self, url):
        response = self.client.post(url, {"comment": "token"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.request.refresh_from_db()
        self.assertEqual(self.request.state, ReviewStates.PENDING)

    def test_token_without_limits_scope_cannot_approve(self):
        # ORDER.CREATE alone passes the order check; the limits check refuses.
        use_pat(self.client, self.owner, PermissionEnum.CREATE_ORDER.value)
        self.assert_refused(self.approve_url)

    def test_token_without_limits_scope_cannot_reject(self):
        use_pat(self.client, self.owner, PermissionEnum.LIST_PROJECTS.value)
        self.assert_refused(self.reject_url)

    def test_token_bound_to_another_organization_fails_the_approval_rule(self):
        # Through the endpoint, the order creation check that approve also runs
        # refuses this token first, so the approval rule is checked directly.
        pat = use_pat(
            self.client,
            self.owner,
            *self.APPROVE_SCOPES,
            bindings=[self.other_customer],
        )
        with self.assertRaises(exceptions.PermissionDenied):
            resources_views.user_can_approve_resource_limit_change_request(
                mock.Mock(user=self.owner, auth=pat), None, self.request
            )
        self.assert_refused(self.approve_url)

    def test_owner_token_bound_to_the_project_cannot_decide(self):
        # The owner's role is on the organization, above a project binding.
        # update_limits refuses such a token, so approving and rejecting do too.
        use_pat(
            self.client,
            self.owner,
            *self.APPROVE_SCOPES,
            bindings=[self.fixture.project],
        )
        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "update_limits"),
            {"limits": {"storage": 500}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_refused(self.reject_url)
        self.assert_refused(self.approve_url)

    def create(self, *bindings):
        use_pat(
            self.client,
            self.fixture.member,
            PermissionEnum.LIST_PROJECTS.value,
            PermissionEnum.REQUEST_RESOURCE_LIMITS_CHANGE.value,
            bindings=bindings,
        )
        return self.client.post(
            factories.ResourceLimitChangeRequestFactory.get_list_url(),
            {"resource": self.resource.uuid.hex, "requested_limits": {"storage": 600}},
            format="json",
        )

    def test_token_bound_elsewhere_cannot_file_a_request(self):
        other_project = structure_factories.ProjectFactory()
        other_project.add_user(self.fixture.member, ProjectRole.MEMBER)
        response = self.create(other_project)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("resource", response.data)
        self.assertEqual(
            models.ResourceLimitChangeRequest.objects.filter(
                requested_limits={"storage": 600}
            ).count(),
            0,
        )

    def test_token_bound_to_the_project_files_a_request(self):
        response = self.create(self.fixture.project)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_token_without_the_request_scope_cannot_file_a_request(self):
        use_pat(
            self.client,
            self.fixture.member,
            PermissionEnum.LIST_PROJECTS.value,
            bindings=[self.fixture.project],
        )
        response = self.client.post(
            factories.ResourceLimitChangeRequestFactory.get_list_url(),
            {"resource": self.resource.uuid.hex, "requested_limits": {"storage": 600}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_token_bound_to_another_organization_cannot_reject(self):
        use_pat(
            self.client,
            self.owner,
            PermissionEnum.UPDATE_RESOURCE_LIMITS.value,
            bindings=[self.other_customer],
        )
        self.assert_refused(self.reject_url)

    def test_token_with_scopes_can_approve(self):
        use_pat(self.client, self.owner, *self.APPROVE_SCOPES)
        response = self.client.post(self.approve_url, {"comment": "token"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.request.refresh_from_db()
        self.assertEqual(self.request.state, ReviewStates.APPROVED)

    def test_token_bound_to_the_organization_can_reject(self):
        use_pat(
            self.client,
            self.owner,
            PermissionEnum.UPDATE_RESOURCE_LIMITS.value,
            bindings=[self.fixture.customer],
        )
        response = self.client.post(self.reject_url, {"comment": "token"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.request.refresh_from_db()
        self.assertEqual(self.request.state, ReviewStates.REJECTED)


class ResourceLimitChangeRequestCancelTest(test.APITestCase):
    def setUp(self):
        grant_limit_change_requests()
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.request = factories.ResourceLimitChangeRequestFactory(
            resource=self.resource,
            created_by=self.fixture.manager,
            state=ReviewStates.PENDING,
        )
        self.cancel_url = factories.ResourceLimitChangeRequestFactory.get_url(
            self.request, action="cancel"
        )

    def test_creator_can_cancel_request(self):
        """User who created the request can cancel it."""
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.post(self.cancel_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.request.refresh_from_db()
        self.assertEqual(self.request.state, ReviewStates.CANCELED)

    def test_creator_can_cancel_after_offering_opts_out(self):
        """Opting out stops new requests, but a pending one can still be withdrawn."""
        set_limit_change_requests(self.resource.offering, enabled=False)
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.post(self.cancel_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.request.refresh_from_db()
        self.assertEqual(self.request.state, ReviewStates.CANCELED)

    def test_other_user_cannot_cancel_request(self):
        """User who did not create the request cannot see nor cancel it."""
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(self.cancel_url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        self.request.refresh_from_db()
        self.assertEqual(self.request.state, ReviewStates.PENDING)

    def test_creator_without_membership_can_cancel_request(self):
        """Creator can cancel their request after losing project membership."""
        outsider = structure_factories.UserFactory()
        outsider_request = factories.ResourceLimitChangeRequestFactory(
            resource=self.resource,
            created_by=outsider,
            state=ReviewStates.PENDING,
        )
        cancel_url = factories.ResourceLimitChangeRequestFactory.get_url(
            outsider_request, action="cancel"
        )
        self.client.force_authenticate(outsider)
        response = self.client.post(cancel_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        outsider_request.refresh_from_db()
        self.assertEqual(outsider_request.state, ReviewStates.CANCELED)

    def test_cannot_cancel_non_pending_request(self):
        """Cannot cancel request that is not pending."""
        self.request.state = ReviewStates.APPROVED
        self.request.save()
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.post(self.cancel_url)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

        self.request.refresh_from_db()
        self.assertEqual(self.request.state, ReviewStates.APPROVED)

    def test_who_did_not_create_the_request_is_refused_whatever_its_state(self):
        """Staff see the request but did not make it: refused before its state
        is checked."""
        self.request.state = ReviewStates.APPROVED
        self.request.save()
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(self.cancel_url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.request.refresh_from_db()
        self.assertEqual(self.request.state, ReviewStates.APPROVED)


class ResourceLimitChangeRequestEventTest(test.APITestCase):
    def setUp(self):
        grant_limit_change_requests()
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.state = models.Resource.States.OK
        self.resource.save()
        set_limit_change_requests(self.resource.offering)

    def test_event_created_when_request_created(self):
        """Event is logged when request is created via API."""
        initial_count = Event.objects.filter(
            event_type="marketplace_resource_limit_change_request_created"
        ).count()
        list_url = factories.ResourceLimitChangeRequestFactory.get_list_url()
        payload = {
            "resource": self.resource.uuid.hex,
            "requested_limits": {"storage": 500},
        }
        self.client.force_authenticate(self.fixture.manager)
        self.client.post(list_url, payload, format="json")
        self.assertEqual(
            Event.objects.filter(
                event_type="marketplace_resource_limit_change_request_created"
            ).count(),
            initial_count + 1,
        )


class ResourceLimitChangeRequestNotificationTest(test.APITestCase):
    def setUp(self):
        grant_limit_change_requests()

    @mock.patch(
        "waldur_mastermind.marketplace.resources.tasks.send_resource_limit_change_request_notification"
    )
    def test_notification_sent_when_request_created(self, mock_task):
        """Notification task is scheduled when request is created."""
        mock_task.delay = mock.Mock()
        fixture = fixtures.MarketplaceFixture()
        resource = fixture.resource
        resource.state = models.Resource.States.OK
        resource.save()
        set_limit_change_requests(resource.offering)
        list_url = factories.ResourceLimitChangeRequestFactory.get_list_url()
        payload = {
            "resource": resource.uuid.hex,
            "requested_limits": {"storage": 500},
        }
        self.client.force_authenticate(fixture.manager)
        response = self.client.post(list_url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_task.delay.assert_called_once()
        call_args = mock_task.delay.call_args[0]
        self.assertEqual(len(call_args[0]), 32)  # UUID hex string

    @mock.patch(
        "waldur_mastermind.marketplace.resources.tasks.send_resource_limit_change_request_approved_notification"
    )
    def test_notification_sent_to_requester_when_request_approved(self, mock_task):
        """Approved notification task is scheduled when request is approved."""
        mock_task.delay = mock.Mock()
        fixture = fixtures.MarketplaceFixture()
        resource = fixture.resource
        resource.state = models.Resource.States.OK
        resource.save()
        resource.offering.shared = True
        resource.offering.save()
        set_limit_change_requests(resource.offering)
        factories.OfferingComponentFactory(
            offering=resource.offering,
            type="storage",
            billing_type=BillingTypes.LIMIT,
        )
        for permission in (
            PermissionEnum.UPDATE_RESOURCE_LIMITS,
            PermissionEnum.CREATE_ORDER,
        ):
            CustomerRole.OWNER.add_permission(permission)
            self.addCleanup(
                lambda permission=permission: CustomerRole.OWNER.delete_permission(
                    permission
                )
            )
        request = factories.ResourceLimitChangeRequestFactory(
            resource=resource,
            created_by=fixture.manager,
            state=ReviewStates.PENDING,
            requested_limits={"storage": 500},
        )
        approve_url = factories.ResourceLimitChangeRequestFactory.get_url(
            request, action="approve"
        )
        self.client.force_authenticate(fixture.owner)
        response = self.client.post(approve_url, {"comment": "Approved"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_task.delay.assert_called_once_with(request.uuid.hex)

    @mock.patch(
        "waldur_mastermind.marketplace.resources.tasks.send_resource_limit_change_request_rejected_notification"
    )
    def test_notification_sent_to_requester_when_request_rejected(self, mock_task):
        """Rejected notification task is scheduled when request is rejected."""
        mock_task.delay = mock.Mock()
        fixture = fixtures.MarketplaceFixture()
        resource = fixture.resource
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_RESOURCE_LIMITS)
        self.addCleanup(
            lambda: CustomerRole.OWNER.delete_permission(
                PermissionEnum.UPDATE_RESOURCE_LIMITS
            )
        )
        request = factories.ResourceLimitChangeRequestFactory(
            resource=resource,
            created_by=fixture.manager,
            state=ReviewStates.PENDING,
        )
        reject_url = factories.ResourceLimitChangeRequestFactory.get_url(
            request, action="reject"
        )
        self.client.force_authenticate(fixture.owner)
        response = self.client.post(reject_url, {"comment": "Rejected"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_task.delay.assert_called_once_with(request.uuid.hex)


class ResourceLimitChangeRequestNotificationDispatchTest(test.APITestCase):
    """The notification tasks must actually deliver email via broadcast_mail.

    broadcast_mail() silently returns unless a Notification row exists for the
    key, so these tests guard against the notifications being unregistered.
    """

    def setUp(self):
        grant_limit_change_requests()
        self.fixture = fixtures.MarketplaceFixture()
        # Materialize the owner so the customer has an owner email to notify.
        self.owner = self.fixture.owner
        self.request = factories.ResourceLimitChangeRequestFactory(
            resource=self.fixture.resource,
            created_by=self.fixture.manager,
            state=ReviewStates.PENDING,
            requested_limits={"storage": 500},
        )

    def test_created_notification_email_is_sent_to_owners(self):
        structure_factories.NotificationFactory(
            key="marketplace.notification_resource_limit_change_request_created"
        )
        resources_tasks.send_resource_limit_change_request_notification(
            self.request.uuid.hex
        )
        recipients = {addr for message in mail.outbox for addr in message.to}
        self.assertIn(self.fixture.owner.email, recipients)
        # Recorded for the owner's account, about the resource
        # (waldur/waldur-mastermind#1654).
        key = "marketplace.notification_resource_limit_change_request_created"
        self.assertIn(
            (self.fixture.owner, self.fixture.owner.email), recorded_recipients(key)
        )
        self.assertEqual(recorded_scopes(key), {self.fixture.resource})

    def test_approved_notification_email_is_sent_to_requester(self):
        structure_factories.NotificationFactory(
            key="marketplace.notification_resource_limit_change_request_approved"
        )
        resources_tasks.send_resource_limit_change_request_approved_notification(
            self.request.uuid.hex
        )
        recipients = {addr for message in mail.outbox for addr in message.to}
        self.assertIn(self.fixture.manager.email, recipients)
        manager = self.fixture.manager
        self.assertEqual(
            recorded_recipients(
                "marketplace.notification_resource_limit_change_request_approved"
            ),
            {(manager, manager.email)},
        )

    def test_rejected_notification_email_is_sent_to_requester(self):
        structure_factories.NotificationFactory(
            key="marketplace.notification_resource_limit_change_request_rejected"
        )
        resources_tasks.send_resource_limit_change_request_rejected_notification(
            self.request.uuid.hex
        )
        recipients = {addr for message in mail.outbox for addr in message.to}
        self.assertIn(self.fixture.manager.email, recipients)
        manager = self.fixture.manager
        self.assertEqual(
            recorded_recipients(
                "marketplace.notification_resource_limit_change_request_rejected"
            ),
            {(manager, manager.email)},
        )


class ResourceLimitChangeRequestIncreaseOnlyTest(test.APITestCase):
    """A request may not lower a limit its provider allows only to grow."""

    def setUp(self):
        grant_limit_change_requests()
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.state = models.Resource.States.OK
        self.resource.limits = {"storage": 100}
        self.resource.save()
        self.resource.offering.shared = True
        self.resource.offering.save()
        set_limit_change_requests(self.resource.offering)
        factories.OfferingComponentFactory(
            offering=self.resource.offering,
            type="storage",
            name="Storage",
            billing_type=BillingTypes.LIMIT,
            limit_increase_only=True,
        )
        for permission in (
            PermissionEnum.UPDATE_RESOURCE_LIMITS,
            PermissionEnum.CREATE_ORDER,
        ):
            CustomerRole.OWNER.add_permission(permission)
            self.addCleanup(
                lambda permission=permission: CustomerRole.OWNER.delete_permission(
                    permission
                )
            )
        self.list_url = factories.ResourceLimitChangeRequestFactory.get_list_url()

    def file_request(self, limits):
        self.client.force_authenticate(self.fixture.manager)
        return self.client.post(
            self.list_url,
            {"resource": self.resource.uuid.hex, "requested_limits": limits},
            format="json",
        )

    def pending_request(self, limits):
        return factories.ResourceLimitChangeRequestFactory(
            resource=self.resource,
            created_by=self.fixture.manager,
            state=ReviewStates.PENDING,
            requested_limits=limits,
        )

    def approve(self, limit_change_request, user):
        self.client.force_authenticate(user)
        return self.client.post(
            factories.ResourceLimitChangeRequestFactory.get_url(
                limit_change_request, action="approve"
            ),
            {"comment": "Approved"},
        )

    def test_request_lowering_a_flagged_limit_is_refused(self):
        response = self.file_request({"storage": 50})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Storage", str(response.data))
        self.assertIn("can only be increased", str(response.data))
        self.assertFalse(models.ResourceLimitChangeRequest.objects.exists())

    def test_request_raising_a_flagged_limit_is_filed(self):
        response = self.file_request({"storage": 150})

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_request_lowering_an_unflagged_limit_is_filed(self):
        models.OfferingComponent.objects.filter(offering=self.resource.offering).update(
            limit_increase_only=False
        )

        response = self.file_request({"storage": 50})

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_approval_is_refused_once_the_request_would_lower_the_limit(self):
        # Filed as an increase; the limit has grown past it since.
        limit_change_request = self.pending_request({"storage": 150})
        self.resource.limits = {"storage": 200}
        self.resource.save()

        response = self.approve(limit_change_request, self.fixture.owner)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("can only be increased", str(response.data))
        limit_change_request.refresh_from_db()
        self.assertEqual(limit_change_request.state, ReviewStates.PENDING)
        self.assertFalse(
            models.Order.objects.filter(
                resource=self.resource, type=OrderTypes.UPDATE
            ).exists()
        )

    def test_approval_of_an_increase_creates_the_order(self):
        limit_change_request = self.pending_request({"storage": 150})

        response = self.approve(limit_change_request, self.fixture.owner)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order = models.Order.objects.get(uuid=response.data["order_uuid"])
        self.assertEqual(order.limits, {"storage": 150})

    def test_staff_may_approve_a_decrease(self):
        limit_change_request = self.pending_request({"storage": 50})

        response = self.approve(limit_change_request, self.fixture.staff)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order = models.Order.objects.get(uuid=response.data["order_uuid"])
        self.assertEqual(order.limits, {"storage": 50})

    def test_awarded_limits_may_still_lower_a_flagged_limit(self):
        order = resource_changes.create_limit_update_order(
            self.resource,
            {"storage": 50},
            orders_services.OrderActor.system(self.fixture.staff),
        )

        self.assertEqual(order.limits, {"storage": 50})
