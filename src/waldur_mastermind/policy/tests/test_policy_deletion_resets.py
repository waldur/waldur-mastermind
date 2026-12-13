"""Deleting a policy that has fired lifts what it set on its resources.

Project, organisation and organisation component usage policies run the
reset of each of their immediate actions when they are deleted, unless
another policy that has fired still wants the flag. Only flags the policy set
are lifted: one staff set by hand, or set while the policy had not fired,
stays.
"""

from unittest import mock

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
from waldur_mastermind.policy import models, policy_actions, utils
from waldur_mastermind.policy.tests import factories

TOTAL = models.CustomerEstimatedCostPolicy.Periods.TOTAL

FLAGS = {
    "request_pausing": ("paused", "supports_pausing"),
    "request_downscaling": ("downscaled", "supports_downscaling"),
    "restrict_members": (
        "restrict_member_access",
        "service_provider_can_create_offering_user",
    ),
}


@ddt
@override_settings(task_always_eager=True, WALDUR_COST_POLICY_DEBOUNCE_SECONDS=0)
@freeze_time("2026-07-15")
class OrganisationPolicyDeletionTest(test.APITestCase):
    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.customer = self.fixture.customer
        self.project = self.fixture.project
        self.offering = self.fixture.offering
        self.offering.plugin_options = {
            **(self.offering.plugin_options or {}),
            **{option: True for _, option in FLAGS.values()},
        }
        self.offering.save()
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.save()
        # A second project of the same organisation, so the reset is seen to
        # reach every project the organisation policy covers.
        self.other_project = structure_factories.ProjectFactory(customer=self.customer)
        self.other_resource = marketplace_factories.ResourceFactory(
            project=self.other_project,
            offering=self.offering,
            state=ResourceStates.OK,
        )

        self.invoice, _ = invoices_models.Invoice.objects.get_or_create(
            customer=self.customer, month=7, year=2026
        )
        self.invoice.tax_percent = 0
        self.invoice.save()
        invoices_models.InvoiceItem.objects.filter(invoice=self.invoice).delete()
        invoices_factories.InvoiceItemFactory(
            invoice=self.invoice,
            project=self.project,
            resource=self.resource,
            unit_price=100,
            quantity=1,
        )

    def _fired_policy(self, actions, policy_class=None):
        # No credit exists, so the full cost is compared with the limit.
        if policy_class is models.ProjectEstimatedCostPolicy:
            factory = factories.ProjectEstimatedCostPolicyFactory
            scope = self.project
        else:
            factory = factories.CustomerEstimatedCostPolicyFactory
            scope = self.customer
        policy = factory(scope=scope, limit_cost=10, period=TOTAL, actions=actions)
        utils.evaluate_policies([policy])
        policy.refresh_from_db()
        self.assertTrue(policy.has_fired)
        return policy

    def _flag(self, resource, field):
        resource.refresh_from_db()
        return getattr(resource, field)

    @data(*FLAGS)
    def test_deleting_a_fired_organisation_policy_lifts_its_action(self, action):
        field, _ = FLAGS[action]
        policy = self._fired_policy(action)
        self.assertTrue(self._flag(self.resource, field))
        self.assertTrue(self._flag(self.other_resource, field))

        policy.delete()

        self.assertFalse(self._flag(self.resource, field))
        self.assertFalse(self._flag(self.other_resource, field))

    def test_deleting_through_the_api_lifts_the_pause(self):
        policy = self._fired_policy("request_pausing")
        self.assertTrue(self._flag(self.resource, "paused"))
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.delete(
            factories.CustomerEstimatedCostPolicyFactory.get_url(policy)
        )

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(self._flag(self.resource, "paused"))
        self.assertFalse(self._flag(self.other_resource, "paused"))

    def test_another_fired_organisation_policy_keeps_the_pause(self):
        deleted = self._fired_policy("request_pausing")
        self._fired_policy("request_pausing")

        deleted.delete()

        self.assertTrue(self._flag(self.resource, "paused"))
        self.assertTrue(self._flag(self.other_resource, "paused"))

    def test_a_fired_project_policy_keeps_the_pause_of_its_project_only(self):
        deleted = self._fired_policy("request_pausing")
        self._fired_policy(
            "request_pausing", policy_class=models.ProjectEstimatedCostPolicy
        )

        deleted.delete()

        self.assertTrue(self._flag(self.resource, "paused"))
        self.assertFalse(self._flag(self.other_resource, "paused"))

    def test_deleting_an_organisation_component_usage_policy_lifts_its_pause(self):
        policy = factories.CustomerComponentUsagePolicyFactory(
            scope=self.customer, actions="request_pausing", has_fired=True
        )
        policy_actions.request_pausing(policy)
        self.assertTrue(self._flag(self.resource, "paused"))

        policy.delete()

        self.assertFalse(self._flag(self.resource, "paused"))

    def _staff_set(self, resource, field):
        setter = {"paused": "set_paused", "downscaled": "set_downscaled"}[field]
        getattr(resources_services, setter)(
            resource=resource, **{field: True}, actor=self.fixture.staff
        )
        self.assertTrue(self._flag(resource, field))

    @data(
        (models.CustomerEstimatedCostPolicy, "paused"),
        (models.CustomerEstimatedCostPolicy, "downscaled"),
        (models.ProjectEstimatedCostPolicy, "paused"),
        (models.ProjectEstimatedCostPolicy, "downscaled"),
    )
    @unpack
    def test_a_flag_staff_set_survives_deleting_a_fired_policy(
        self, policy_class, field
    ):
        # Staff set it on the resource the policy never touched; the policy
        # fires and sets the same flag on the other resource only.
        self._staff_set(self.other_resource, field)
        action = {"paused": "request_pausing", "downscaled": "request_downscaling"}[
            field
        ]
        policy = self._fired_policy(action, policy_class=policy_class)
        self.assertTrue(self._flag(self.resource, field))

        policy.delete()

        self.assertFalse(self._flag(self.resource, field))
        self.assertTrue(self._flag(self.other_resource, field))

    @data(models.CustomerEstimatedCostPolicy, models.ProjectEstimatedCostPolicy)
    def test_deleting_a_policy_that_has_not_fired_lifts_nothing(self, policy_class):
        self._staff_set(self.resource, "paused")
        self._staff_set(self.resource, "downscaled")
        factory = (
            factories.ProjectEstimatedCostPolicyFactory
            if policy_class is models.ProjectEstimatedCostPolicy
            else factories.CustomerEstimatedCostPolicyFactory
        )
        policy = factory(
            scope=self.project
            if policy_class is models.ProjectEstimatedCostPolicy
            else self.customer,
            limit_cost=10**6,
            period=TOTAL,
            actions="request_pausing,request_downscaling",
        )
        self.assertFalse(policy.has_fired)

        policy.delete()

        self.assertTrue(self._flag(self.resource, "paused"))
        self.assertTrue(self._flag(self.resource, "downscaled"))

    def test_a_pause_left_by_a_deleted_policy_is_lifted_with_the_last_one(self):
        # Two fired policies: the first paused both resources, the second
        # found them paused already. Deleting the first keeps the pause for the
        # second; deleting the second lifts it although the first set it.
        first = self._fired_policy("request_pausing")
        second = self._fired_policy("request_pausing")

        first.delete()
        self.assertTrue(self._flag(self.resource, "paused"))
        second.delete()

        self.assertFalse(self._flag(self.resource, "paused"))
        self.assertFalse(self._flag(self.other_resource, "paused"))

    def test_deleting_policies_together_lifts_their_pause(self):
        # An admin bulk delete: each policy must not find the other still
        # there and keep the pause for it.
        first = self._fired_policy("request_pausing")
        second = self._fired_policy("request_pausing")

        models.CustomerEstimatedCostPolicy.objects.filter(
            pk__in=[first.pk, second.pk]
        ).delete()

        self.assertFalse(self._flag(self.resource, "paused"))
        self.assertFalse(self._flag(self.other_resource, "paused"))

    def test_a_pause_left_by_a_policy_that_stopped_firing_is_lifted(self):
        # The first policy paused the resources and has stopped firing since;
        # its own reset was held back by the second. Nothing wants the pause
        # once the second is deleted.
        first = self._fired_policy("request_pausing")
        second = self._fired_policy("request_pausing")
        models.CustomerEstimatedCostPolicy.objects.filter(pk=first.pk).update(
            has_fired=False
        )

        second.delete()

        self.assertFalse(self._flag(self.resource, "paused"))
        self.assertFalse(self._flag(self.other_resource, "paused"))

    def test_a_fired_component_usage_policy_keeps_the_pause(self):
        deleted = self._fired_policy("request_pausing")
        usage_policy = factories.CustomerComponentUsagePolicyFactory(
            scope=self.customer, actions="request_pausing", has_fired=True
        )
        # It finds the resources paused already and records nothing.
        policy_actions.request_pausing(usage_policy)

        deleted.delete()

        self.assertTrue(self._flag(self.resource, "paused"))
        self.assertTrue(self._flag(self.other_resource, "paused"))

    def test_a_pause_held_for_the_grace_period_is_handed_to_it(self):
        # The pause is the first, already deleted, policy's; deleting the
        # second during the project's grace period hands it over, so extending
        # the end date lifts it.
        first = self._fired_policy("request_pausing")
        second = self._fired_policy("request_pausing")
        first.delete()

        with mock.patch(
            "waldur_mastermind.marketplace.resources.utils.is_held_by_project_grace",
            return_value=True,
        ):
            second.delete()

        self.assertTrue(self._flag(self.resource, "paused"))
        self.assertTrue(self._flag(self.resource, "paused_by_grace_period"))
