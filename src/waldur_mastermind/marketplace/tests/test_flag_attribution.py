"""Every writer of a resource flag records itself as the flag's holder.

``attributes._policy_attribution[<field>]`` explains a flag in the UI and tells
the policy code whose flag it is. A writer that recorded nothing left the
previous entry in place: in production a deleted cost policy's ``reset_pausing``
entry was shown, and read, as the policy holding a pause that the project grace
period had set since (waldur-mastermind#1780).
"""

import datetime
import importlib

from django.apps import apps as django_apps
from django.utils import timezone
from freezegun import freeze_time
from rest_framework import test

from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import BillingTypes, ResourceStates
from waldur_mastermind.marketplace.resources import flag_attribution
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.tests import factories, fixtures
from waldur_mastermind.marketplace.usage import utils as usage_utils
from waldur_mastermind.policy import policy_actions
from waldur_mastermind.policy.tests import factories as policy_factories

END_DATE = datetime.date(2020, 1, 1)
IN_GRACE = "2020-01-15"

RESET_ENTRY = {
    "policy_class": "ProjectEstimatedCostPolicy",
    "policy_uuid": "0" * 32,
    "action": "reset_pausing",
}
REQUEST_ENTRY = {
    "policy_class": "ProjectEstimatedCostPolicy",
    "policy_uuid": "1" * 32,
    "action": "request_pausing",
}


def entry(resource, field="paused"):
    resource.refresh_from_db()
    return flag_attribution.get_entry(resource, field)


class GracePeriodBase(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.project = self.fixture.project
        self.project.end_date = END_DATE
        self.project.grace_period_days = 30
        self.project.save()
        self.offering = self.fixture.offering
        self.offering.plugin_options = {"supports_pausing": True}
        self.offering.save()
        self.resource = self.fixture.resource
        self.resource.set_state_ok()
        self.resource.save()


@freeze_time(IN_GRACE)
class GracePeriodAttributionTest(GracePeriodBase):
    def test_grace_pause_replaces_a_lifted_policy_entry(self):
        models.Resource.objects.filter(pk=self.resource.pk).update(
            attributes={"_policy_attribution": {"paused": RESET_ENTRY}}
        )
        self.resource.refresh_from_db()

        self.assertTrue(resources_utils.pause_for_project_grace(self.resource))

        self.assertEqual(
            entry(self.resource)["source"], flag_attribution.GRACE_PERIOD_SOURCE
        )
        self.assertNotIn("policy_uuid", entry(self.resource))

    def test_release_drops_the_grace_entry(self):
        resources_utils.pause_for_project_grace(self.resource)

        with self.captureOnCommitCallbacks(execute=True):
            self.project.end_date = datetime.date(2020, 3, 1)
            self.project.save()

        self.resource.refresh_from_db()
        self.assertFalse(self.resource.paused)
        self.assertIsNone(entry(self.resource))

    def _fired(self, policy, fired):
        type(policy).objects.filter(pk=policy.pk).update(has_fired=fired)
        policy.refresh_from_db()

    def test_cost_policy_keeps_its_entry_when_it_hands_its_pause_over(self):
        policy = policy_factories.ProjectEstimatedCostPolicyFactory(
            scope=self.project, actions="request_pausing"
        )
        policy_actions.request_pausing(policy)

        policy_actions.reset_pausing(policy)

        self.resource.refresh_from_db()
        self.assertTrue(self.resource.paused)
        self.assertTrue(self.resource.paused_by_grace_period)
        self.assertEqual(entry(self.resource)["policy_uuid"], policy.uuid.hex)

    def test_deleting_a_policy_lifts_the_pause_it_kept_past_the_grace_period(self):
        """Hand the pause to the grace period, fire again, leave the grace
        period: the policy still holds the pause, and its deletion lifts it."""
        policy = policy_factories.ProjectEstimatedCostPolicyFactory(
            scope=self.project, actions="request_pausing"
        )
        self._fired(policy, True)
        policy_actions.request_pausing(policy)
        self._fired(policy, False)
        policy_actions.reset_pausing(policy)
        self._fired(policy, True)
        # Already paused: nothing is written.
        policy_actions.request_pausing(policy)

        with self.captureOnCommitCallbacks(execute=True):
            self.project.end_date = datetime.date(2020, 3, 1)
            self.project.save()
        self.resource.refresh_from_db()
        self.assertTrue(self.resource.paused)
        self.assertFalse(self.resource.paused_by_grace_period)

        policy_actions.reset_pausing(policy, own_flags_only=True)

        self.resource.refresh_from_db()
        self.assertFalse(self.resource.paused)

    def test_an_adopted_grace_pause_replaces_an_older_entry(self):
        resources_utils.pause_for_project_grace(self.resource)
        # As left by a pause from before the marker and the entry were kept.
        models.Resource.objects.filter(pk=self.resource.pk).update(
            paused_by_grace_period=False,
            attributes={"_policy_attribution": {"paused": RESET_ENTRY}},
        )

        resources_utils.adopt_grace_period_pauses()

        self.resource.refresh_from_db()
        self.assertTrue(self.resource.paused_by_grace_period)
        self.assertEqual(
            entry(self.resource)["source"], flag_attribution.GRACE_PERIOD_SOURCE
        )


@freeze_time(IN_GRACE)
class PolicyOnGracePauseTest(GracePeriodBase):
    """The grace period pauses first; a cost policy fires on the paused resource.

    The policy changes no flag, and it used to record nothing. Once the grace
    period let go, the policy kept the pause but nothing named it, so deleting
    the policy left the resource paused for good.
    """

    def fire(self):
        policy = policy_factories.ProjectEstimatedCostPolicyFactory(
            scope=self.project, actions="request_pausing"
        )
        type(policy).objects.filter(pk=policy.pk).update(has_fired=True)
        policy.refresh_from_db()
        policy_actions.request_pausing(policy)
        return policy

    def leave_grace(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.project.end_date = datetime.date(2020, 3, 1)
            self.project.save()
        self.resource.refresh_from_db()

    def delete(self, policy):
        with self.captureOnCommitCallbacks(execute=True):
            policy.delete()
        self.resource.refresh_from_db()

    def setUp(self):
        super().setUp()
        resources_utils.pause_for_project_grace(self.resource)

    def test_the_policy_records_itself_on_the_grace_pause(self):
        policy = self.fire()

        self.resource.refresh_from_db()
        self.assertTrue(self.resource.paused_by_grace_period)
        self.assertEqual(entry(self.resource)["policy_uuid"], policy.uuid.hex)
        self.assertEqual(entry(self.resource)["action"], "request_pausing")

    def test_deleting_the_policy_after_the_grace_period_lifts_the_pause(self):
        policy = self.fire()
        self.leave_grace()
        self.assertTrue(self.resource.paused)

        self.delete(policy)

        self.assertFalse(self.resource.paused)

    def test_deleting_the_policy_during_the_grace_period_leaves_it_to_the_grace(self):
        policy = self.fire()

        self.delete(policy)
        self.assertTrue(self.resource.paused)
        self.leave_grace()

        self.assertFalse(self.resource.paused)

    def test_the_last_of_two_policies_deleted_lifts_the_pause(self):
        first = self.fire()
        second = self.fire()
        self.assertEqual(entry(self.resource)["policy_uuid"], first.uuid.hex)
        self.leave_grace()

        self.delete(first)
        self.assertTrue(self.resource.paused, "the second policy still holds it")
        self.delete(second)

        self.assertFalse(self.resource.paused)

    def daily_task(self):
        """What the daily end-date task does to these pauses: adopt, then release."""
        marked = resources_utils.adopt_grace_period_pauses()
        resources_utils.release_project_grace_pauses(models.Resource.objects.all())
        self.resource.refresh_from_db()
        return marked

    def test_the_daily_task_leaves_the_policy_holding_the_pause(self):
        policy = self.fire()
        self.leave_grace()

        self.daily_task()

        self.assertTrue(self.resource.paused)
        self.assertEqual(entry(self.resource)["policy_uuid"], policy.uuid.hex)
        self.delete(policy)
        self.assertFalse(self.resource.paused)

    def test_the_daily_task_does_not_mark_a_pause_a_policy_keeps(self):
        self.fire()
        self.leave_grace()

        self.assertEqual([self.daily_task(), self.daily_task()], [0, 0])
        self.assertFalse(self.resource.paused_by_grace_period)

    def test_a_staff_pause_is_not_claimed(self):
        models.Resource.objects.filter(pk=self.resource.pk).update(
            paused_by_grace_period=False,
            attributes={"_policy_attribution": {"paused": {"source": "staff"}}},
        )

        self.fire()

        self.assertEqual(entry(self.resource), {"source": "staff"})

    def test_a_repeated_sweep_records_the_policy_once(self):
        policy = self.fire()
        recorded = entry(self.resource)

        with freeze_time("2020-01-16"):
            policy_actions.request_pausing(policy)

        self.assertEqual(entry(self.resource), recorded)


class UsageLimitAttributionTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(
            plugin_options={"action_on_usage_limit": "pause"}
        )
        self.component = factories.OfferingComponentFactory(
            offering=self.offering,
            type="cpu",
            billing_type=BillingTypes.LIMIT,
            limit_amount=100,
        )
        self.resource = factories.ResourceFactory(
            offering=self.offering, state=ResourceStates.OK
        )

    def report(self, usage):
        factories.ComponentUsageFactory(
            resource=self.resource,
            component=self.component,
            usage=usage,
            date=timezone.now(),
            billing_period=datetime.date.today().replace(day=1),
        )

    def test_restriction_records_the_usage_limit_and_its_lift_drops_it(self):
        models.Resource.objects.filter(pk=self.resource.pk).update(
            attributes={"_policy_attribution": {"paused": RESET_ENTRY}}
        )
        self.report(150)

        usage_utils.evaluate_usage_limit_restriction(self.resource)

        self.assertEqual(
            entry(self.resource)["source"], flag_attribution.USAGE_LIMIT_SOURCE
        )

        models.ComponentUsage.objects.filter(resource=self.resource).update(usage=10)
        usage_utils.evaluate_usage_limit_restriction(self.resource)

        self.resource.refresh_from_db()
        self.assertFalse(self.resource.paused)
        self.assertIsNone(entry(self.resource))

    def test_marking_a_pause_the_grace_period_holds_keeps_its_entry(self):
        grace_entry = {"source": flag_attribution.GRACE_PERIOD_SOURCE}
        models.Resource.objects.filter(pk=self.resource.pk).update(
            paused=True,
            paused_by_grace_period=True,
            attributes={"_policy_attribution": {"paused": grace_entry}},
        )
        self.resource.refresh_from_db()
        self.report(150)

        usage_utils.evaluate_usage_limit_restriction(self.resource)

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.usage_limit_restriction, "paused")
        self.assertEqual(entry(self.resource), grace_entry)


class StaffMemberAccessAttributionTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource

    def test_staff_restriction_is_recorded_and_its_lift_drops_it(self):
        models.Resource.objects.filter(pk=self.resource.pk).update(
            attributes={
                "_policy_attribution": {
                    "restrict_member_access": {
                        **RESET_ENTRY,
                        "action": "reset_restrict",
                    }
                }
            }
        )
        self.resource.refresh_from_db()

        resources_services.set_restrict_member_access(
            resource=self.resource, restrict=True, actor=self.fixture.staff
        )
        recorded = entry(self.resource, "restrict_member_access")
        self.assertEqual(recorded["source"], flag_attribution.STAFF_SOURCE)
        self.assertEqual(recorded["user_uuid"], self.fixture.staff.uuid.hex)

        resources_services.set_restrict_member_access(
            resource=self.resource, restrict=False, actor=self.fixture.staff
        )
        self.assertIsNone(entry(self.resource, "restrict_member_access"))


class AttributeHeldFlagsMigrationTest(test.APITestCase):
    migration = importlib.import_module(
        "waldur_mastermind.marketplace.migrations."
        "0355_attribute_grace_and_usage_limit_flags"
    )

    def make(self, **values):
        resource = factories.ResourceFactory()
        models.Resource.objects.filter(pk=resource.pk).update(**values)
        return resource

    def test_skips_attributes_that_are_not_an_object(self):
        values = {"paused": True, "paused_by_grace_period": True}
        broken = {
            self.make(attributes=attributes, **values): attributes
            for attributes in ("x", [1], 5)
        }
        valid = self.make(attributes={}, **values)

        self.migration.attribute_flags(django_apps, None)

        for resource, attributes in broken.items():
            resource.refresh_from_db()
            self.assertEqual(resource.attributes, attributes)
        valid.refresh_from_db()
        self.assertEqual(
            valid.attributes,
            {"_policy_attribution": {"paused": {"source": "grace_period"}}},
        )

    def test_backfills_grace_and_usage_limit_holders(self):
        grace = self.make(
            paused=True,
            paused_by_grace_period=True,
            attributes={"other": 1, "_policy_attribution": {"paused": RESET_ENTRY}},
        )
        grace_staff = self.make(
            paused=True,
            paused_by_grace_period=True,
            attributes={"_policy_attribution": {"paused": {"source": "staff"}}},
        )
        usage = self.make(
            downscaled=True,
            usage_limit_restriction="downscaled",
            attributes={},
        )
        usage_over_policy = self.make(
            paused=True,
            usage_limit_restriction="paused",
            attributes={"_policy_attribution": {"paused": REQUEST_ENTRY}},
        )
        grace_over_policy = self.make(
            paused=True,
            paused_by_grace_period=True,
            attributes={"_policy_attribution": {"paused": REQUEST_ENTRY}},
        )
        untouched = self.make(
            paused=True, attributes={"_policy_attribution": {"paused": RESET_ENTRY}}
        )

        self.migration.attribute_flags(django_apps, None)

        grace.refresh_from_db()
        self.assertEqual(grace.attributes["other"], 1)
        self.assertEqual(entry(grace), {"source": flag_attribution.GRACE_PERIOD_SOURCE})
        self.assertEqual(entry(grace_staff), {"source": "staff"})
        self.assertEqual(
            entry(usage, "downscaled"),
            {"source": flag_attribution.USAGE_LIMIT_SOURCE},
        )
        self.assertEqual(entry(usage_over_policy), REQUEST_ENTRY)
        self.assertEqual(entry(grace_over_policy), REQUEST_ENTRY)
        self.assertEqual(entry(untouched), RESET_ENTRY)
