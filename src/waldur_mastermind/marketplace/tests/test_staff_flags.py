import datetime
from unittest import mock

from ddt import data, ddt
from django.contrib import admin
from django.test import RequestFactory
from freezegun import freeze_time
from rest_framework import test

from waldur_core.core import utils as core_utils
from waldur_core.structure.tests.factories import UserFactory
from waldur_mastermind.marketplace import models, tasks
from waldur_mastermind.marketplace.admin import ResourceAdmin
from waldur_mastermind.marketplace.orders.processors import (
    AbstractCreateResourceProcessor,
)
from waldur_mastermind.marketplace.resources import flag_attribution
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.tests.fixtures import MarketplaceFixture
from waldur_mastermind.marketplace.tests.test_grace_period_pause import (
    IN_GRACE,
    GracePeriodPauseBaseTest,
)
from waldur_mastermind.marketplace.tests.test_usage_limit_restriction import (
    build_setup,
    report,
)
from waldur_mastermind.marketplace.usage.utils import evaluate_usage_limit_restriction
from waldur_mastermind.marketplace_support import tasks as support_tasks
from waldur_mastermind.marketplace_support import utils as support_utils
from waldur_mastermind.support.tests.factories import IssueFactory

SETTERS = {
    "paused": resources_services.set_paused,
    "downscaled": resources_services.set_downscaled,
    "restrict_member_access": resources_services.set_restrict_member_access,
}
ACTIONS = {"paused": "pause", "downscaled": "downscale"}


def staff_set(resource, field, value=True):
    argument = "restrict" if field == "restrict_member_access" else field
    SETTERS[field](
        resource=resource, **{argument: value}, actor=UserFactory(is_staff=True)
    )
    resource.refresh_from_db()


class SavedAfterProviderCallTest(test.APITestCase):
    """Staff pause a resource while its order waits for the provider's answer."""

    def setUp(self):
        self.order = MarketplaceFixture().order
        self.resource = models.Resource.objects.get(pk=self.order.resource.pk)

    def assert_paused_by_staff(self, backend_id):
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.backend_id, backend_id)
        self.assertTrue(self.resource.paused)
        self.assertTrue(flag_attribution.set_by_staff(self.resource, "paused"))

    def test_order_processor(self):
        def send_request(processor, user):
            staff_set(self.resource, "paused")
            return "backend-1"

        with mock.patch.object(
            AbstractCreateResourceProcessor, "send_request", send_request, create=True
        ):
            AbstractCreateResourceProcessor(self.order).process_order(
                UserFactory(is_staff=True)
            )
        self.assert_paused_by_staff("backend-1")

    def test_helpdesk_issue(self):
        issue = IssueFactory(backend_id="ISSUE-1")

        def create_issue(order, **kwargs):
            self.assertFalse(order.resource.paused)
            staff_set(self.resource, "paused")
            return issue

        with (
            mock.patch.object(support_utils, "create_issue", create_issue),
            mock.patch.object(
                support_utils, "format_create_description", return_value=""
            ),
        ):
            support_tasks.create_issue_for_pending_order(
                core_utils.serialize_instance(self.order)
            )
        self.assert_paused_by_staff("ISSUE-1")
        self.assertEqual(self.resource.scope, issue)


@ddt
class UsageLimitTest(test.APITestCase):
    def keeper_wants(self, field):
        name = "PAUSE_KEEPERS" if field == "paused" else "DOWNSCALE_KEEPERS"
        return mock.patch.object(
            resources_utils, name, [lambda resource, exclude_policy=None: True]
        )

    def drop_usage(self, usage, resource):
        usage.usage = 1
        usage.save()
        evaluate_usage_limit_restriction(resource)
        resource.refresh_from_db()

    @data("paused", "downscaled")
    def test_usage_limit_does_not_take_over_a_flag_a_policy_also_wants(self, field):
        _, component, resource = build_setup(action=ACTIONS[field])
        staff_set(resource, field)
        usage = report(resource, component, usage=150)
        with self.keeper_wants(field):
            evaluate_usage_limit_restriction(resource)

        self.drop_usage(usage, resource)

        self.assertTrue(getattr(resource, field))

    @data("paused", "downscaled")
    def test_flag_staff_set_again_while_the_limit_holds_it(self, field):
        _, component, resource = build_setup(action=ACTIONS[field])
        usage = report(resource, component, usage=150)
        evaluate_usage_limit_restriction(resource)
        staff_set(resource, field, False)
        staff_set(resource, field)
        self.assertEqual(resource.usage_limit_restriction, field)

        self.drop_usage(usage, resource)

        self.assertTrue(getattr(resource, field))
        self.assertEqual(resource.usage_limit_restriction, "")
        self.assertTrue(flag_attribution.set_by_staff(resource, field))

    def test_flag_staff_set_stays_when_the_offering_switches_its_action(self):
        offering, component, resource = build_setup(action="pause")
        report(resource, component, usage=150)
        evaluate_usage_limit_restriction(resource)
        staff_set(resource, "paused", False)
        staff_set(resource, "paused")
        offering.plugin_options = {"action_on_usage_limit": "downscale"}
        offering.save()

        tasks.re_evaluate_usage_limit_restrictions()

        resource.refresh_from_db()
        self.assertTrue(resource.paused)
        self.assertTrue(resource.downscaled)
        self.assertEqual(resource.usage_limit_restriction, "downscaled")


@freeze_time(IN_GRACE)
class GracePeriodTest(GracePeriodPauseBaseTest):
    def run_daily_task(self):
        resources_tasks.terminate_resources_if_project_end_date_has_been_reached()
        self.resource.refresh_from_db()

    def test_pause_staff_took_over_survives_the_daily_task(self):
        self.run_daily_task()
        self.assertTrue(self.resource.paused_by_grace_period)
        staff_set(self.resource, "paused")
        self.assertFalse(self.resource.paused_by_grace_period)

        self.run_daily_task()
        self.assertFalse(self.resource.paused_by_grace_period)
        self.extend_end_date(datetime.date(2020, 6, 1))

        self.assertTrue(self.resource.paused)

    def test_staff_pause_marked_as_the_grace_periods_is_not_released(self):
        # As the daily task has left some.
        staff_set(self.resource, "paused")
        models.Resource.objects.filter(pk=self.resource.pk).update(
            paused_by_grace_period=True
        )

        self.extend_end_date(datetime.date(2020, 6, 1))

        self.assertTrue(self.resource.paused)
        self.assertFalse(self.resource.paused_by_grace_period)


@ddt
class ResourceAdminTest(test.APITestCase):
    def save(self, resource, **changes):
        request = RequestFactory().post("/admin/")
        request.user = UserFactory(is_staff=True, is_superuser=True)
        model_admin = ResourceAdmin(models.Resource, admin.site)
        for field, value in changes.items():
            setattr(resource, field, value)
        form = mock.Mock(changed_data=list(changes))
        model_admin.save_model(request, resource, form, change=True)
        resource.refresh_from_db()

    @data("paused", "downscaled", "restrict_member_access")
    def test_flag_is_recorded_as_set_by_staff(self, field):
        _, _, resource = build_setup()
        self.save(resource, **{field: True})
        self.assertTrue(getattr(resource, field))
        self.assertTrue(flag_attribution.set_by_staff(resource, field))

        self.save(resource, **{field: False})
        self.assertFalse(getattr(resource, field))
        self.assertIsNone(flag_attribution.get_entry(resource, field))

    def test_pause_is_taken_over_from_the_grace_period(self):
        _, _, resource = build_setup()
        resource.paused = resource.paused_by_grace_period = True
        resource.save()

        self.save(resource, paused=False)

        self.assertFalse(resource.paused_by_grace_period)

    def test_other_changes_leave_the_record(self):
        _, _, resource = build_setup()
        self.save(resource, name="New name")
        self.assertFalse(flag_attribution.set_by_staff(resource, "paused"))
