"""Resources a cost policy covers but cannot pause, downscale or restrict."""

from unittest import mock

from ddt import data, ddt
from django.db import connection
from django.test import override_settings
from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event, Feed
from waldur_mastermind.invoices.models import Invoice
from waldur_mastermind.invoices.tests import factories as invoices_factories
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures
from waldur_mastermind.policy import serializers, utils
from waldur_mastermind.policy.tests import factories


class PolicyScopeMixin:
    def setUp(self):
        self.fixture = self.empty_fixture()
        self.project = self.fixture.project

    def empty_fixture(self):
        """A fixture without the resource it creates, so tests add their own."""
        fixture = marketplace_fixtures.MarketplaceFixture()
        fixture.resource.state = ResourceStates.TERMINATED
        fixture.resource.save()
        return fixture

    def add_resource(self, project=None, state=ResourceStates.OK, **plugin_options):
        return marketplace_factories.ResourceFactory(
            project=project or self.project,
            offering=marketplace_factories.OfferingFactory(
                customer=self.fixture.offering_customer, plugin_options=plugin_options
            ),
            state=state,
        )


@ddt
@override_settings(task_always_eager=True)
@freeze_time("2024-09-01")
class UnsupportedResourcesCountTest(PolicyScopeMixin, test.APITestCase):
    def count(self, policy, user=None, factory=None):
        factory = factory or factories.ProjectEstimatedCostPolicyFactory
        self.client.force_authenticate(user or self.fixture.staff)
        response = self.client.get(factory.get_url(policy))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data["unsupported_resources_count"]

    def policy(self, actions="request_pausing", **kwargs):
        return factories.ProjectEstimatedCostPolicyFactory(
            scope=self.project, actions=actions, limit_cost=10, **kwargs
        )

    def test_supported_resources_are_not_counted(self):
        self.add_resource(supports_pausing=True)
        self.assertEqual(self.count(self.policy()), 0)

    def test_unsupported_resources_are_counted(self):
        self.add_resource()
        self.add_resource(supports_pausing=False)
        self.assertEqual(self.count(self.policy()), 2)

    def test_only_the_unsupported_of_a_mixed_scope_are_counted(self):
        self.add_resource(supports_pausing=True)
        self.add_resource(supports_downscaling=True)
        self.assertEqual(self.count(self.policy()), 1)

    @data(True, False)
    def test_counted_whether_or_not_the_policy_has_fired(self, has_fired):
        self.add_resource()
        self.assertEqual(self.count(self.policy(has_fired=has_fired)), 1)

    @data(
        ("request_downscaling", "supports_downscaling"),
        ("restrict_members", "service_provider_can_create_offering_user"),
    )
    def test_each_action_has_its_own_option(self, case):
        action, option = case
        self.add_resource(**{option: True})
        self.add_resource(supports_pausing=True)
        self.assertEqual(self.count(self.policy(action)), 1)

    def test_resource_supporting_one_of_several_actions_is_not_counted(self):
        self.add_resource(supports_downscaling=True)
        self.add_resource()
        policy = self.policy("request_pausing,request_downscaling")
        self.assertEqual(self.count(policy), 1)

    @data(
        "notify_project_team",
        "block_creation_of_new_resources",
        "terminate_resources,request_pausing",
    )
    def test_zero_for_actions_that_need_no_option(self, action):
        self.add_resource()
        self.assertEqual(self.count(self.policy(action)), 0)

    def test_terminated_and_foreign_resources_are_not_counted(self):
        self.add_resource(state=ResourceStates.TERMINATED)
        marketplace_factories.ResourceFactory(state=ResourceStates.OK)
        self.assertEqual(self.count(self.policy()), 0)

    def test_policy_on_one_resource_counts_only_it(self):
        resource = self.add_resource()
        self.add_resource()
        self.assertEqual(self.count(self.policy(resource=resource)), 1)

    def test_organization_policy_counts_every_project(self):
        self.add_resource()
        other = self.empty_fixture()
        other.project.customer = self.fixture.customer
        other.project.save()
        self.add_resource(project=other.project)
        policy = factories.CustomerEstimatedCostPolicyFactory(
            scope=self.fixture.customer, actions="request_pausing", limit_cost=10
        )
        factory = factories.CustomerEstimatedCostPolicyFactory

        self.assertEqual(self.count(policy, factory=factory), 2)
        self.assertEqual(self.count(policy, self.fixture.owner, factory), 2)

    def test_resources_the_user_may_not_see_are_not_counted(self):
        self.add_resource()
        policy = self.policy()
        # The API does not show this user the policy at all, so the count is
        # read from the serializer.
        for user, expected in ((self.fixture.owner, 1), (self.fixture.user, 0)):
            request = mock.Mock(user=user)
            serializer = serializers.ProjectEstimatedCostPolicySerializer(
                policy, context={"request": request}
            )
            self.assertEqual(
                serializer.get_unsupported_resources_count(policy), expected
            )


@ddt
@override_settings(task_always_eager=True)
@freeze_time("2024-09-01")
class UnsupportedActionEventTest(PolicyScopeMixin, test.APITestCase):
    def add_cost(self):
        invoice, _ = Invoice.objects.get_or_create(
            customer=self.fixture.customer, month=9, year=2024
        )
        invoices_factories.InvoiceItemFactory(
            invoice=invoice, project=self.project, quantity=1, unit_price=100
        )

    def fire(self, actions="request_pausing"):
        policy = factories.ProjectEstimatedCostPolicyFactory(
            scope=self.project, actions=actions, limit_cost=10
        )
        self.add_cost()
        utils.evaluate_policies(type(policy).objects.filter(pk=policy.pk))
        policy.refresh_from_db()
        self.assertTrue(policy.has_fired)
        return policy

    def events(self):
        return Event.objects.filter(event_type=EventType.POLICY_ACTION_UNSUPPORTED)

    def test_recorded_once_on_the_project_when_nothing_is_supported(self):
        self.add_resource()

        policy = self.fire()
        utils.evaluate_policies(
            type(policy).objects.filter(pk=policy.pk), reconcile_already_fired=True
        )

        event = self.events().get()
        self.assertIn("pausing is not possible for any resource", event.message)
        scopes = [feed.scope for feed in Feed.objects.filter(event=event)]
        self.assertCountEqual(scopes, [self.project, self.fixture.customer])

    def test_carries_no_cost_figures(self):
        self.add_resource()
        self.fire()
        context = self.events().get().context
        for key in ("evaluated_cost", "limit_cost", "credit_balance"):
            self.assertNotIn(key, context)

    def test_recorded_when_the_policy_covers_no_resource(self):
        self.fire()
        self.assertEqual(self.events().count(), 1)

    def test_not_recorded_when_one_resource_is_supported(self):
        self.add_resource()
        supported = self.add_resource(supports_pausing=True)

        self.fire()

        supported.refresh_from_db()
        self.assertTrue(supported.paused)
        self.assertFalse(self.events().exists())

    @data(
        "notify_project_team",
        "block_creation_of_new_resources",
        "terminate_resources,request_pausing",
    )
    def test_not_recorded_for_actions_that_need_no_option(self, action):
        self.add_resource()
        self.fire(action)
        self.assertFalse(self.events().exists())

    def test_recorded_when_saving_the_policy_fires_it(self):
        self.add_resource()
        self.add_cost()
        policy = factories.ProjectEstimatedCostPolicyFactory(
            scope=self.project, actions="request_pausing", limit_cost=1000
        )
        self.client.force_authenticate(self.fixture.staff)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                factories.ProjectEstimatedCostPolicyFactory.get_url(policy),
                {"limit_cost": 10},
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["has_fired"])
        self.assertEqual(self.events().count(), 1)

    def test_not_recorded_when_a_resource_being_terminated_was_paused(self):
        resource = self.add_resource(
            state=ResourceStates.TERMINATING, supports_pausing=True
        )
        self.fire()
        resource.refresh_from_db()
        self.assertTrue(resource.paused)
        self.assertFalse(self.events().exists())

    def test_recorded_when_the_only_resource_is_being_terminated(self):
        """A resource being terminated can be paused, but not downscaled."""
        resource = self.add_resource(
            state=ResourceStates.TERMINATING, supports_downscaling=True
        )
        self.fire("request_downscaling")
        resource.refresh_from_db()
        self.assertFalse(resource.downscaled)
        self.assertEqual(self.events().count(), 1)

    def edit(self, policy, **changes):
        self.client.force_authenticate(self.fixture.staff)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                factories.ProjectEstimatedCostPolicyFactory.get_url(policy), changes
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["has_fired"])

    def test_not_recorded_when_a_fired_policy_is_edited(self):
        self.add_resource()
        policy = self.fire("notify_project_team")

        self.edit(policy, actions="request_pausing")

        self.assertFalse(self.events().exists())

    def test_organization_policy_records_it_on_the_organization(self):
        self.add_resource()
        self.add_cost()
        policy = factories.CustomerEstimatedCostPolicyFactory(
            scope=self.fixture.customer, actions="request_pausing", limit_cost=10
        )

        utils.evaluate_policies(type(policy).objects.filter(pk=policy.pk))

        feeds = Feed.objects.filter(event=self.events().get())
        self.assertEqual([feed.scope for feed in feeds], [self.fixture.customer])

    def test_failed_query_leaves_the_transaction_usable(self):
        def fail(policy):
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 / 0")

        with mock.patch(
            "waldur_mastermind.policy.policy_actions.report_unsupported_actions",
            side_effect=fail,
        ):
            factories.ProjectEstimatedCostPolicyFactory(
                scope=self.project
            ).report_unsupported_actions()

        self.assertFalse(self.events().exists())

    def test_failure_to_report_does_not_stop_other_policies(self):
        self.add_resource()
        self.add_cost()
        policies = [
            factories.ProjectEstimatedCostPolicyFactory(
                scope=self.project, actions="request_pausing", limit_cost=10
            )
            for _ in range(2)
        ]
        queryset = type(policies[0]).objects.filter(pk__in=[p.pk for p in policies])

        with mock.patch(
            "waldur_mastermind.policy.policy_actions.report_unsupported_actions",
            side_effect=RuntimeError,
        ):
            utils.evaluate_policies(queryset)

        self.assertEqual(queryset.filter(has_fired=True).count(), 2)
