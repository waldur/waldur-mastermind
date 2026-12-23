from ddt import data, ddt, unpack
from django.test import override_settings
from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.invoices.tests import factories as invoices_factories
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures
from waldur_mastermind.policy import policy_actions, rebill_helpers
from waldur_mastermind.policy.models import ProjectEstimatedCostPolicy
from waldur_mastermind.policy.tests import factories

FLAGS = (
    ("paused", "set_paused", "request_pausing"),
    ("downscaled", "set_downscaled", "request_downscaling"),
    ("restrict_member_access", "set_restrict_member_access", "restrict_members"),
)


@ddt
@override_settings(WALDUR_COST_POLICY_DEBOUNCE_SECONDS=0)
@freeze_time("2026-07-15")
class StaffFlagHoldTest(test.APITestCase):
    """Only staff may set and lift a resource's flags, while an organization
    owner configures the project's cost policies: a policy must not lift what
    staff set."""

    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.save()
        self.resource.offering.plugin_options = {
            "supports_pausing": True,
            "supports_downscaling": True,
            "service_provider_can_create_offering_user": True,
        }
        self.resource.offering.save()
        invoice, _ = invoices_models.Invoice.objects.get_or_create(
            customer=self.fixture.customer, month=7, year=2026
        )
        invoices_factories.InvoiceItemFactory(
            invoice=invoice,
            project=self.fixture.project,
            resource=self.resource,
            unit_price=500,
            quantity=1,
        )

    def call(self, user, method, url, payload, expected):
        self.client.force_authenticate(getattr(self.fixture, user))
        with self.captureOnCommitCallbacks(execute=True):
            response = getattr(self.client, method)(url, payload)
        self.assertEqual(response.status_code, expected, response.data)
        return response.data

    def set_flag(self, user, action, field, value, expected=status.HTTP_200_OK):
        url = marketplace_factories.ResourceFactory.get_url(self.resource, action)
        return self.call(user, "post", url, {field: value}, expected)

    def create_policy(self, action, limit):
        return self.call(
            "owner",
            "post",
            factories.ProjectEstimatedCostPolicyFactory.get_list_url(),
            {
                "scope": self.project_url,
                "limit_cost": limit,
                "actions": action,
                "period": ProjectEstimatedCostPolicy.Periods.TOTAL,
                "use_credit": False,
            },
            status.HTTP_201_CREATED,
        )["url"]

    @property
    def project_url(self):
        return structure_factories.ProjectFactory.get_url(self.fixture.project)

    def assert_policy(self, has_fired):
        policy = ProjectEstimatedCostPolicy.objects.get()
        self.assertEqual(policy.has_fired, has_fired)

    def assert_flag(self, field, value):
        self.resource.refresh_from_db()
        self.assertEqual(getattr(self.resource, field), value)

    @data(*FLAGS)
    def test_owner_cannot_lift_the_flag_through_a_policy(self, case):
        field, action, request_action = case
        self.set_flag("staff", action, field, True)
        self.set_flag("owner", action, field, False, status.HTTP_403_FORBIDDEN)

        url = self.create_policy(request_action, limit=1)
        self.assert_policy(has_fired=True)
        self.call("owner", "patch", url, {"limit_cost": 100000}, status.HTTP_200_OK)

        self.assert_policy(has_fired=False)
        self.assert_flag(field, True)

    def pull(self, attributes):
        """As the hourly pull of a resource of a remote Waldur does."""
        resources_services.sync_resource_from_backend(
            resource=self.resource, attributes=attributes
        )

    def test_owner_cannot_lift_the_flag_after_a_pull(self):
        self.set_flag("staff", "set_paused", "paused", True)
        self.resource.refresh_from_db()
        self.pull({"size": 1})

        url = self.create_policy("request_pausing", limit=1)
        self.assert_policy(has_fired=True)
        self.call("owner", "patch", url, {"limit_cost": 100000}, status.HTTP_200_OK)

        self.assert_flag("paused", True)
        self.assertEqual(self.resource.attributes["size"], 1)

    def test_policy_lifts_its_own_flag_after_a_pull(self):
        url = self.create_policy("request_pausing", limit=1)
        self.assert_flag("paused", True)
        self.pull({"_policy_attribution": {"paused": {"source": "staff"}}})

        self.call("owner", "patch", url, {"limit_cost": 100000}, status.HTTP_200_OK)

        self.assert_flag("paused", False)

    @data("update", "delete")
    def test_owner_cannot_lift_the_flag_by_removing_the_action(self, how):
        self.set_flag("staff", "set_paused", "paused", True)
        url = self.create_policy("request_pausing", limit=1)
        self.assert_policy(has_fired=True)
        if how == "update":
            payload = {"actions": "notify_project_team"}
            self.call("owner", "patch", url, payload, status.HTTP_200_OK)
        else:
            self.call("owner", "delete", url, {}, status.HTTP_204_NO_CONTENT)
        self.assert_flag("paused", True)

    @data(
        (factories.CustomerEstimatedCostPolicyFactory, "customer"),
        (factories.OfferingEstimatedCostPolicyFactory, "offering"),
        (factories.CustomerComponentUsagePolicyFactory, "customer"),
    )
    @unpack
    def test_other_policies_leave_the_flag(self, factory, scope):
        self.set_flag("staff", "set_paused", "paused", True)
        policy = factory(scope=getattr(self.fixture, scope), actions="request_pausing")
        if scope == "offering":
            policy.apply_to_all = True
            policy.save()
        policy_actions.request_pausing(policy)
        policy_actions.reset_pausing(policy)
        self.assert_flag("paused", True)

    def test_preview_of_a_rebill_leaves_the_flag_out(self):
        policy = factories.ProjectEstimatedCostPolicyFactory(
            scope=self.fixture.project, actions="request_pausing"
        )
        policy_actions.request_pausing(policy)
        meta = {"filter_kwargs": {}, "exclude_states": [], "field_name": "paused"}

        def preview():
            return rebill_helpers.preview_policy_action_resources(
                policy, "request_pausing", meta, now_triggered=False
            )

        self.assertEqual(preview(), (True, [self.resource]))
        self.set_flag("staff", "set_paused", "paused", False)
        self.set_flag("staff", "set_paused", "paused", True)
        self.assertEqual(preview(), (True, []))

    @data(*FLAGS)
    def test_staff_lift_their_flag(self, case):
        field, action, _ = case
        self.set_flag("staff", action, field, True)
        self.set_flag("staff", action, field, False)
        self.assert_flag(field, False)

    @data(*FLAGS)
    def test_policy_lifts_the_flag_it_set(self, case):
        field, _, request_action = case
        url = self.create_policy(request_action, limit=1)
        self.assert_flag(field, True)

        self.call("owner", "patch", url, {"limit_cost": 100000}, status.HTTP_200_OK)
        self.assert_flag(field, False)
