"""Start and end date checks count from the deployment's local date.

The sweeps that act on start and end dates take "today" from
``timezone.localdate()``. A check that took it from the UTC date instead would,
on a deployment ahead of UTC, disagree with them in the first hours after local
midnight: an order would stay held for a start date the sweeps already treat as
today, and an end date the sweeps already treat as expired would still pass.

The ``start_date__lte=timezone.now()`` filters of the pending-project sweeps
already counted in the local date, since Django converts an aware datetime to
the current time zone for a date column. Their test pins that behaviour.
"""

import datetime
from decimal import Decimal
from unittest import mock

from django.test import override_settings
from freezegun import freeze_time
from rest_framework import serializers, status, test
from rest_framework.request import Request

from waldur_core.configuration.testing import override_config
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.structure import models as structure_models
from waldur_core.structure import serializers as structure_serializers
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.users import tasks as users_tasks
from waldur_core.users.enums import InvitationState
from waldur_core.users.tests import factories as users_factories
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.orders import order_checks
from waldur_mastermind.marketplace.orders import tasks as orders_tasks
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.project_digest import EndDateProvider
from waldur_mastermind.marketplace.resources import (
    serializers as resources_serializers,
)
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.tests import factories, fixtures
from waldur_mastermind.marketplace.user_actions import ExpiringResourceProvider

# 7 Dec 00:30 in Tallinn (UTC+2) is still 6 Dec in UTC.
JUST_AFTER_LOCAL_MIDNIGHT = "2026-12-06 22:30:00"
LOCAL_TODAY = datetime.date(2026, 12, 7)
LOCAL_YESTERDAY = datetime.date(2026, 12, 6)

TALLINN = override_settings(TIME_ZONE="Europe/Tallinn")
UTC = override_settings(TIME_ZONE="UTC")


def _set_project_start_date(project, start_date):
    # Set without save(): the project start handlers would release the held
    # orders and invitations themselves.
    structure_models.Project.objects.filter(pk=project.pk).update(start_date=start_date)
    project.refresh_from_db()


def _staff_request():
    request = Request(test.APIRequestFactory().get("/"))
    request.user = structure_factories.UserFactory(is_staff=True)
    return request


@freeze_time(JUST_AFTER_LOCAL_MIDNIGHT)
class StartDateSweepTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.order = self.fixture.order
        self.order.state = models.OrderStates.PENDING_START_DATE
        self.order.start_date = LOCAL_TODAY
        self.order.save()

    def _sweep(self):
        orders_tasks.process_pending_start_date_orders()
        self.order.refresh_from_db()
        return self.order.state

    @TALLINN
    def test_order_starting_today_is_released(self):
        self.assertEqual(self._sweep(), models.OrderStates.EXECUTING)

    @UTC
    def test_utc_deployment_is_unchanged(self):
        self.assertEqual(self._sweep(), models.OrderStates.PENDING_START_DATE)


@freeze_time(JUST_AFTER_LOCAL_MIDNIGHT)
class ProjectStartTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.project = self.fixture.project
        _set_project_start_date(self.project, LOCAL_TODAY)
        self.order = self.fixture.order

    @TALLINN
    def test_order_does_not_wait_for_project_starting_today(self):
        self.assertFalse(orders_utils.order_waits_for_project_start(self.order))

    @UTC
    def test_order_waits_on_utc_deployment(self):
        self.assertTrue(orders_utils.order_waits_for_project_start(self.order))

    @TALLINN
    @override_config(ENABLE_ORDER_START_DATE=True)
    def test_order_does_not_wait_for_own_start_date_today(self):
        self.order.start_date = LOCAL_TODAY
        self.assertFalse(orders_utils.order_waits_for_start_date(self.order))

    @TALLINN
    def test_held_order_and_invitation_are_released_together(self):
        self.order.state = models.OrderStates.PENDING_PROJECT
        self.order.save()
        invitation = users_factories.ProjectInvitationFactory(
            scope=self.project, state=InvitationState.PENDING_PROJECT
        )

        with mock.patch(
            "waldur_mastermind.marketplace.orders.tasks.continue_order_processing"
        ) as continue_order:
            orders_tasks.process_pending_project_orders()
        with mock.patch("waldur_core.users.tasks.process_invitation"):
            users_tasks.process_pending_project_invitations()

        continue_order.assert_called_once()
        self.assertEqual(continue_order.call_args.args[0], self.order)
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.PENDING)

    @TALLINN
    def test_start_date_of_project_starting_today_is_read_only(self):
        serializer = structure_serializers.ProjectSerializer(
            instance=self.project, context={"request": _staff_request()}
        )
        self.assertTrue(serializer.fields["start_date"].read_only)

    @UTC
    def test_start_date_stays_editable_on_utc_deployment(self):
        serializer = structure_serializers.ProjectSerializer(
            instance=self.project, context={"request": _staff_request()}
        )
        self.assertFalse(serializer.fields["start_date"].read_only)


@freeze_time(JUST_AFTER_LOCAL_MIDNIGHT)
class InvitationStartTest(test.APITestCase):
    def setUp(self):
        self.project = structure_factories.ProjectFactory()
        _set_project_start_date(self.project, LOCAL_TODAY)

    def _create_invitation(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        with mock.patch("waldur_core.users.views.tasks"):
            response = self.client.post(
                users_factories.InvitationBaseFactory.get_list_url(),
                {
                    "email": "invitee@example.com",
                    "scope": structure_factories.ProjectFactory.get_url(self.project),
                    "role": ProjectRole.ADMIN.uuid.hex,
                },
            )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return response.data["state"]

    @TALLINN
    def test_invitation_to_project_starting_today_is_not_held(self):
        self.assertEqual(self._create_invitation(), InvitationState.PENDING)

    @UTC
    def test_invitation_is_held_on_utc_deployment(self):
        self.assertEqual(self._create_invitation(), InvitationState.PENDING_PROJECT)

    @TALLINN
    def test_lifetime_of_invitation_created_on_start_day_counts_from_creation(self):
        invitation = users_factories.ProjectInvitationFactory(scope=self.project)
        self.assertEqual(invitation.get_expiration_base_datetime(), invitation.created)

    @UTC
    def test_lifetime_counts_from_project_start_on_utc_deployment(self):
        invitation = users_factories.ProjectInvitationFactory(scope=self.project)
        self.assertEqual(
            invitation.get_expiration_base_datetime(),
            datetime.datetime(2026, 12, 7, tzinfo=datetime.UTC),
        )


@freeze_time(JUST_AFTER_LOCAL_MIDNIGHT)
class PastDateValidationTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()

    @TALLINN
    def test_order_start_date_yesterday_is_refused(self):
        with self.assertRaises(serializers.ValidationError):
            order_checks._check_start_date(
                self.fixture.project, self.fixture.offering, LOCAL_YESTERDAY
            )

    @TALLINN
    def test_order_end_date_yesterday_is_refused(self):
        with self.assertRaises(serializers.ValidationError):
            resources_utils.validate_end_date(
                self.fixture.offering, LOCAL_YESTERDAY, end_date=LOCAL_YESTERDAY
            )

    @UTC
    def test_order_end_date_yesterday_passes_on_utc_deployment(self):
        resources_utils.validate_end_date(
            self.fixture.offering, LOCAL_YESTERDAY, end_date=LOCAL_YESTERDAY
        )

    @TALLINN
    def test_prepaid_term_ending_today_is_refused(self):
        with self.assertRaisesMessage(
            serializers.ValidationError, "End date must be in the future."
        ):
            order_checks._check_prepaid_term({"end_date": LOCAL_TODAY.isoformat()}, [])

    @UTC
    def test_prepaid_term_ending_local_today_passes_on_utc_deployment(self):
        order_checks._check_prepaid_term({"end_date": LOCAL_TODAY.isoformat()}, [])

    def _adjust_dates(self, end_date):
        return resources_serializers.AdjustResourceDatesSerializer(
            data={
                "start_date": LOCAL_YESTERDAY - datetime.timedelta(days=30),
                "end_date": end_date,
            }
        )

    @TALLINN
    def test_adjusted_end_date_yesterday_is_refused(self):
        serializer = self._adjust_dates(LOCAL_YESTERDAY)
        self.assertFalse(serializer.is_valid())
        self.assertIn("end_date", serializer.errors)

    @UTC
    def test_adjusted_end_date_passes_on_utc_deployment(self):
        self.assertTrue(self._adjust_dates(LOCAL_YESTERDAY).is_valid())

    @TALLINN
    def test_resource_end_date_yesterday_is_refused_by_update(self):
        resource = factories.ResourceFactory(end_date=LOCAL_TODAY)
        serializer = resources_serializers.ResourceUpdateSerializer(
            instance=resource, context={"request": _staff_request()}
        )
        # The update serializer's own message, not the offering rule's
        # "Cannot be earlier than the current date." checked further down.
        with self.assertRaisesMessage(
            serializers.ValidationError,
            "End date cannot be earlier than the current date.",
        ):
            serializer.validate_end_date(LOCAL_YESTERDAY)

    @TALLINN
    def test_project_start_date_yesterday_is_refused(self):
        serializer = structure_serializers.ProjectSerializer()
        with self.assertRaises(serializers.ValidationError):
            serializer.validate_start_date(LOCAL_YESTERDAY)

    @TALLINN
    def test_project_end_date_request_for_today_is_refused(self):
        serializer = structure_serializers.ProjectEndDateChangeRequestCreateSerializer()
        with self.assertRaises(serializers.ValidationError):
            serializer.validate_requested_end_date(LOCAL_TODAY)

    @UTC
    def test_project_end_date_request_for_local_today_passes_on_utc_deployment(self):
        serializer = structure_serializers.ProjectEndDateChangeRequestCreateSerializer()
        self.assertEqual(
            serializer.validate_requested_end_date(LOCAL_TODAY), LOCAL_TODAY
        )


@freeze_time(JUST_AFTER_LOCAL_MIDNIGHT)
class TerminationOffsetTest(test.APITestCase):
    """The maximum termination offset counts from the local creation date."""

    def setUp(self):
        offering = factories.OfferingFactory(
            plugin_options={"max_resource_termination_offset_in_days": 30}
        )
        # Created at the frozen moment: 7 Dec in Tallinn, 6 Dec in UTC.
        self.resource = factories.ResourceFactory(offering=offering)
        self.end_date = LOCAL_TODAY + datetime.timedelta(days=30)

    @TALLINN
    def test_end_date_at_max_offset_from_local_creation_date_is_allowed(self):
        self.assertEqual(
            resources_utils.validate_end_date_for_resource(
                self.resource, self.end_date
            ),
            self.end_date,
        )

    @UTC
    def test_same_end_date_exceeds_max_offset_on_utc_deployment(self):
        with self.assertRaises(serializers.ValidationError):
            resources_utils.validate_end_date_for_resource(self.resource, self.end_date)


@freeze_time(JUST_AFTER_LOCAL_MIDNIGHT)
class ExpiringResourceActionTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.fixture.offering_component.is_prepaid = True
        self.fixture.offering_component.save()
        resource = self.fixture.resource
        resource.end_date = LOCAL_TODAY + datetime.timedelta(days=1)
        resource.state = ResourceStates.OK
        resource.save()
        self.fixture.project.add_user(self.fixture.user, ProjectRole.ADMIN)

    def _descriptions(self):
        actions = ExpiringResourceProvider().get_actions_for_user(self.fixture.user)
        return [action["description"] for action in actions]

    @TALLINN
    def test_resource_ending_tomorrow_expires_tomorrow(self):
        self.assertEqual(self._descriptions(), ["Resource expires tomorrow."])

    @UTC
    def test_same_resource_expires_in_two_days_on_utc_deployment(self):
        self.assertEqual(self._descriptions(), ["Resource will expire in 2 days."])


@freeze_time(JUST_AFTER_LOCAL_MIDNIGHT)
class ProviderEndDateNoticeTest(test.APITestCase):
    """A provider must set a resource's end date at least 7 local days ahead."""

    def setUp(self):
        self.resource = factories.ResourceFactory()
        # 7 days from the UTC date, 6 from the local one.
        self.end_date = LOCAL_YESTERDAY + datetime.timedelta(days=7)

    def _validate(self):
        serializer = resources_serializers.ResourceEndDateByProviderSerializer(
            instance=self.resource
        )
        return serializer.validate_end_date(self.end_date)

    @TALLINN
    def test_six_local_days_ahead_is_refused(self):
        with self.assertRaisesMessage(
            serializers.ValidationError, "Please set at least 7 days in advance."
        ):
            self._validate()

    @UTC
    def test_seven_days_ahead_passes_on_utc_deployment(self):
        self.assertEqual(self._validate(), self.end_date)


@freeze_time(JUST_AFTER_LOCAL_MIDNIGHT)
class ProjectDigestDaysRemainingTest(test.APITestCase):
    def setUp(self):
        self.project = structure_factories.ProjectFactory(
            end_date=LOCAL_TODAY + datetime.timedelta(days=10)
        )

    def _days_remaining(self):
        data = EndDateProvider().get_section_data(self.project, None, None)
        return data.context["days_remaining"]

    @TALLINN
    def test_days_remaining_counts_from_local_date(self):
        self.assertEqual(self._days_remaining(), 10)

    @UTC
    def test_days_remaining_on_utc_deployment(self):
        self.assertEqual(self._days_remaining(), 11)


@freeze_time(JUST_AFTER_LOCAL_MIDNIGHT)
class OldCostEstimateTest(test.APITestCase):
    """A renewal prices the old limits from the resource's local creation date."""

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        # Created at the frozen moment: 7 Dec in Tallinn, 6 Dec in UTC.
        self.order = self.fixture.order
        self.order.attributes = {
            "old_limits": {"cpu": 1},
            "old_end_date": "2027-01-20",
        }

    def _estimate_start_date(self):
        with mock.patch.object(
            type(self.order.plan), "get_estimate", return_value=Decimal(0)
        ) as get_estimate:
            self.order._compute_old_cost_estimate()
        return get_estimate.call_args.args[1]

    @TALLINN
    def test_starts_on_local_creation_date(self):
        self.assertEqual(self._estimate_start_date(), LOCAL_TODAY)

    @UTC
    def test_starts_on_utc_creation_date_on_utc_deployment(self):
        self.assertEqual(self._estimate_start_date(), LOCAL_YESTERDAY)
