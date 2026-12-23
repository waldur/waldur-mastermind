"""``attributes._policy_attribution`` is Waldur's own record, not order input.

The code that pauses and lifts resources reads it to tell whose flag it is, so
a value that arrived with an order could make a resource's pause look like
somebody else's, or, malformed, stop the pause.
"""

import datetime
import importlib
from unittest import mock

from django.apps import apps as django_apps
from django.core.cache import cache
from django.test import SimpleTestCase
from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import (
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.resources import flag_attribution, tasks
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.tests import factories, fixtures
from waldur_mastermind.policy import policy_actions
from waldur_mastermind.policy.models import SlurmPeriodicUsagePolicy
from waldur_mastermind.policy.tests import factories as policy_factories

FAKE = {
    "paused": {
        "policy_class": "SlurmPeriodicUsagePolicy",
        "policy_uuid": "1" * 32,
        "action": "request_slurm_resource_pausing",
        "scope_name": "Made up",
    }
}
MALFORMED = "not an object"
GENUINE = {"paused": {"source": "grace_period", "timestamp": "2020-01-15T00:00:00"}}


class IntakeBase(test.APITestCase):
    def setUp(self):
        cache.clear()
        self.fixture = fixtures.MarketplaceFixture()
        self.offering = self.fixture.offering
        self.offering.plugin_options = {"supports_pausing": True}
        self.offering.shared = True
        self.offering.save()
        ProjectRole.MEMBER.add_permission(PermissionEnum.CREATE_ORDER)
        ProjectRole.MANAGER.add_permission(PermissionEnum.CREATE_ORDER)
        ProjectRole.ADMIN.add_permission(PermissionEnum.APPROVE_ORDER)
        CustomerRole.OWNER.add_permission(PermissionEnum.APPROVE_ORDER)

    def place(self, attribution, name="ordered"):
        """Order a resource as an ordinary project member."""
        self.client.force_authenticate(self.fixture.member)
        response = self.client.post(
            factories.OrderFactory.get_list_url(),
            {
                "project": structure_factories.ProjectFactory.get_url(
                    self.fixture.project
                ),
                "offering": factories.OfferingFactory.get_public_url(self.offering),
                "plan": factories.PlanFactory.get_public_url(self.fixture.plan),
                "attributes": {
                    "name": name,
                    flag_attribution.ATTRIBUTION_KEY: attribution,
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return models.Resource.objects.get(name=name)

    def pending_order(self, state, **resource_values):
        order = factories.OrderFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=self.fixture.plan,
            type=OrderTypes.CREATE,
            state=state,
            created_by=self.fixture.manager,
            attributes={"name": "pending"},
        )
        if resource_values:
            models.Resource.objects.filter(pk=order.resource.pk).update(
                **resource_values
            )
        return order

    def assert_attribution(self, resource, expected):
        resource.refresh_from_db()
        self.assertEqual(
            resource.attributes.get(flag_attribution.ATTRIBUTION_KEY), expected
        )


class OrderIntakeTest(IntakeBase):
    def test_a_new_order_cannot_set_it(self):
        for number, value in enumerate((FAKE, MALFORMED)):
            with self.subTest(value=value):
                resource = self.place(value, name=f"ordered-{number}")
                self.assert_attribution(resource, None)
                self.assertNotIn(
                    flag_attribution.ATTRIBUTION_KEY,
                    models.Order.objects.get(resource=resource).attributes,
                )

    def edit(self, order, attributes):
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.patch(
            factories.OrderFactory.get_url(order), {"attributes": attributes}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            models.Resource.objects.get(pk=order.resource.pk).attributes["name"],
            attributes["name"],
        )

    def approve(self, order, attributes):
        self.client.force_authenticate(self.fixture.offering_owner)
        response = self.client.post(
            factories.OrderFactory.get_url(order, "approve_by_provider"),
            {"attributes": attributes},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_an_edit_cannot_set_it(self):
        order = self.pending_order(OrderStates.PENDING_CONSUMER)
        self.edit(
            order, {"name": "edited", flag_attribution.ATTRIBUTION_KEY: MALFORMED}
        )
        self.assert_attribution(order.resource, None)

    def test_an_edit_keeps_the_recorded_one(self):
        order = self.pending_order(
            OrderStates.PENDING_CONSUMER,
            paused=True,
            paused_by_grace_period=True,
            attributes={"name": "pending", flag_attribution.ATTRIBUTION_KEY: GENUINE},
        )
        self.edit(order, {"name": "edited", flag_attribution.ATTRIBUTION_KEY: FAKE})
        self.assert_attribution(order.resource, GENUINE)

    def test_a_resource_created_outside_an_order_cannot_set_it(self):
        resource = resources_services.create_resource(
            project=self.fixture.project,
            offering=self.offering,
            attributes={"size": 1, flag_attribution.ATTRIBUTION_KEY: FAKE},
        )
        self.assert_attribution(resource, None)
        self.assertEqual(resource.attributes["size"], 1)

    def test_a_provider_approval_cannot_set_it(self):
        order = self.pending_order(OrderStates.PENDING_PROVIDER)
        self.approve(order, {"size": 1, flag_attribution.ATTRIBUTION_KEY: FAKE})
        self.assert_attribution(order.resource, None)
        self.assertEqual(order.resource.attributes["size"], 1)

    def test_a_provider_approval_keeps_the_recorded_one(self):
        order = self.pending_order(
            OrderStates.PENDING_PROVIDER,
            attributes={"name": "pending", flag_attribution.ATTRIBUTION_KEY: GENUINE},
        )
        self.approve(order, {"size": 1})
        self.assert_attribution(order.resource, GENUINE)


class WithEntriesOfTest(SimpleTestCase):
    def test_takes_no_entry_from_pairs(self):
        """``dict`` accepts a list of pairs, so the key is dropped after it."""
        pairs = [["size", 1], [flag_attribution.ATTRIBUTION_KEY, FAKE]]
        self.assertEqual(flag_attribution.with_entries_of(pairs, {}), {"size": 1})


class StoredMalformedValueTest(IntakeBase):
    """A malformed value stored before orders were cleaned stops nobody's pause."""

    VALUES = (
        MALFORMED,
        ["a", "list"],
        {"paused": MALFORMED},
        {"paused": {"action": {}, "policy_class": []}},
        {
            "paused": {
                "policy_class": "ProjectEstimatedCostPolicy",
                "policy_uuid": "not a uuid",
                "action": "request_pausing",
            }
        },
    )

    def setUp(self):
        super().setUp()
        self.stored = [
            factories.ResourceFactory(
                offering=self.offering,
                state=ResourceStates.OK,
                attributes={"size": 1, flag_attribution.ATTRIBUTION_KEY: value},
            )
            for value in self.VALUES
        ]
        self.other = factories.ResourceFactory(
            offering=self.offering, state=ResourceStates.OK
        )
        self.resources = [*self.stored, self.other]

    def assert_paused(self, expected):
        for resource in self.resources:
            resource.refresh_from_db()
        self.assertEqual(
            [resource.paused for resource in self.resources],
            [expected] * len(self.resources),
        )
        for resource in self.stored:
            self.assertEqual(resource.attributes["size"], 1)

    def slurm_policy(self):
        return SlurmPeriodicUsagePolicy.objects.create(
            scope=self.offering,
            apply_to_all=True,
            actions="request_slurm_resource_pausing",
            grace_ratio=0.2,
        )

    def evaluate(self, policy, usage):
        with mock.patch.object(
            SlurmPeriodicUsagePolicy,
            "get_resource_usage_percentage",
            return_value=usage,
        ):
            policy_actions.request_slurm_resource_pausing(policy)

    def test_grace_period_pauses_every_project(self):
        for resource in self.resources:
            type(resource.project).objects.filter(pk=resource.project.pk).update(
                end_date=datetime.date(2020, 1, 1), grace_period_days=30
            )
        with freeze_time("2020-01-15"):
            tasks.terminate_resources_if_project_end_date_has_been_reached()
        self.assert_paused(True)
        for resource in self.stored:
            entry = flag_attribution.get_entry(resource, "paused")
            assert entry is not None
            self.assertEqual(entry["source"], flag_attribution.GRACE_PERIOD_SOURCE)

    def test_migration_0355_attributes_the_grace_pauses(self):
        models.Resource.objects.filter(
            pk__in=[resource.pk for resource in self.stored]
        ).update(paused=True, paused_by_grace_period=True)
        importlib.import_module(
            "waldur_mastermind.marketplace.migrations."
            "0355_attribute_grace_and_usage_limit_flags"
        ).attribute_flags(django_apps, None)
        # The last value has the shape of an entry that holds the pause.
        for resource in self.stored[:-1]:
            self.assert_attribution(resource, {"paused": {"source": "grace_period"}})

    def test_attributes_that_are_not_an_object_stop_nobodys_pause(self):
        """No order stores one, but a pause must not depend on that."""
        broken = self.stored[0]
        models.Resource.objects.filter(pk=broken.pk).update(attributes=["x"])
        self.stored.remove(broken)
        policy = self.slurm_policy()
        self.evaluate(policy, 150)
        self.assert_paused(True)
        self.evaluate(policy, 10)
        self.assert_paused(False)

        models.Resource.objects.filter(pk=broken.pk).update(attributes=["x"])
        type(broken.project).objects.filter(pk=broken.project.pk).update(
            end_date=datetime.date(2020, 1, 1), grace_period_days=30
        )
        with freeze_time("2020-01-15"):
            tasks.terminate_resources_if_project_end_date_has_been_reached()
        broken.refresh_from_db()
        self.assertTrue(broken.paused)
        entry = flag_attribution.get_entry(broken, "paused") or {}
        self.assertEqual(entry.get("source"), "grace_period")

    def test_slurm_policy_pauses_and_lifts_every_resource(self):
        policy = self.slurm_policy()
        self.evaluate(policy, 150)
        self.assert_paused(True)
        self.evaluate(policy, 10)
        self.assert_paused(False)

    def test_policies_read_it_as_no_entry_on_a_paused_resource(self):
        models.Resource.objects.filter(
            pk__in=[resource.pk for resource in self.resources]
        ).update(paused=True)
        slurm_policy = self.slurm_policy()
        cost_policy = policy_factories.ProjectEstimatedCostPolicyFactory()
        for resource in self.resources:
            resource.refresh_from_db()
            self.assertTrue(slurm_policy.may_lift_uncovered(resource, "paused"))
            self.assertFalse(
                policy_actions._cost_policy_set_it(resource, "paused", cost_policy)
            )
            self.assertFalse(policy_actions._paused_by_policy(resource, cost_policy))
