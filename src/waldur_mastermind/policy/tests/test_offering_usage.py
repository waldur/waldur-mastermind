import datetime
from unittest import mock

from ddt import data, ddt
from django.test import override_settings
from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.core import utils as core_utils
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.policy import tasks
from waldur_mastermind.policy.models import (
    OfferingUsagePolicy,
    SlurmPeriodicUsagePolicy,
)
from waldur_mastermind.policy.tests import factories, fixtures


@ddt
class GetPolicyTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OfferingUsagePolicyFixture()
        self.offering = self.fixture.offering
        self.policy = self.fixture.policy
        self.url = factories.OfferingUsagePolicyFactory.get_list_url()

    @data("staff", "offering_owner")
    def test_user_can_get_policy(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

    @data("user", "owner", "customer_support", "admin", "manager")
    def test_user_can_not_get_policy(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)


@ddt
class CreatePolicyTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OfferingUsagePolicyFixture()
        self.offering = self.fixture.offering
        self.url = factories.OfferingUsagePolicyFactory.get_list_url()

    def _create_policy(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        payload = {
            "actions": "notify_organization_owners",
            "scope": marketplace_factories.OfferingFactory.get_url(self.offering),
            "organization_groups": [
                structure_factories.OrganizationGroupFactory.get_url()
            ],
            "component_limits_set": [
                {"type": self.fixture.offering_usage_component.type, "limit": 10}
            ],
        }
        return self.client.post(self.url, payload)

    @data("staff", "offering_owner")
    def test_user_can_create_policy(self, user):
        response = self._create_policy(user)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        policy = OfferingUsagePolicy.objects.get(uuid=response.data["uuid"])
        self.assertEqual(policy.has_fired, False)

    @data("admin", "manager", "user", "owner")
    def test_user_can_not_create_policy(self, user):
        response = self._create_policy(user)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_validate_actions(self):
        self.client.force_authenticate(self.fixture.staff)
        payload = {
            "limit_cost": 100,
            "actions": "notify_organization_owners,non_existent_method",
            "scope": marketplace_factories.OfferingFactory.get_url(self.offering),
            "organization_groups": [
                structure_factories.OrganizationGroupFactory.get_url()
            ],
        }
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_some_policies_for_one_offering(self):
        response = self._create_policy("staff")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        response = self._create_policy("staff")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)


@ddt
class DeletePolicyTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OfferingUsagePolicyFixture()
        self.policy = self.fixture.policy
        self.url = factories.OfferingUsagePolicyFactory.get_url(self.policy)

    def _delete_policy(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        return self.client.delete(self.url)

    @data("staff", "offering_owner")
    def test_user_can_delete_policy(self, user):
        response = self._delete_policy(user)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    @data("user", "owner", "admin", "manager")
    def test_user_can_not_delete_policy(self, user):
        response = self._delete_policy(user)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


@ddt
class UpdatePolicyTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OfferingUsagePolicyFixture()
        self.policy = self.fixture.policy
        self.url = factories.OfferingUsagePolicyFactory.get_url(self.policy)

    def _update_policy(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        return self.client.patch(self.url, {"actions": "notify_organization_owners"})

    @data("staff", "offering_owner")
    def test_user_can_update_policy(self, user):
        response = self._update_policy(user)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @data("user", "owner", "admin", "manager")
    def test_user_can_not_update_policy(self, user):
        response = self._update_policy(user)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_update_rejects_duplicate_component_limits(self):
        self.client.force_authenticate(self.fixture.staff)
        duplicate_payload = {
            "component_limits_set": [
                {"type": self.fixture.offering_usage_component.type, "limit": 10},
                {"type": self.fixture.offering_usage_component.type, "limit": 20},
            ]
        }
        response = self.client.patch(self.url, duplicate_payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class MovePolicyTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OfferingUsagePolicyFixture()
        self.policy = self.fixture.policy
        self.component = self.fixture.offering_usage_component
        self.offering = marketplace_factories.OfferingFactory(
            customer=self.fixture.offering.customer
        )
        self.client.force_authenticate(self.fixture.offering_owner)

    def _add_component(self):
        return marketplace_factories.OfferingComponentFactory(
            offering=self.offering, type=self.component.type
        )

    def _move(self, **payload):
        response = self.client.patch(
            factories.OfferingUsagePolicyFactory.get_url(self.policy),
            {
                "scope": marketplace_factories.OfferingFactory.get_url(self.offering),
                **payload,
            },
        )
        self.policy.refresh_from_db()
        limits = self.policy.component_limits_set.values_list("component", "limit")
        return response, list(limits)

    def test_given_limits_are_for_the_new_offering(self):
        component = self._add_component()
        response, limits = self._move(
            component_limits_set=[{"type": component.type, "limit": 77}]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.policy.scope, self.offering)
        self.assertEqual(limits, [(component.pk, 77)])

    def test_existing_limits_move_along(self):
        component = self._add_component()
        limit = self.fixture.component_limit.limit
        response, limits = self._move()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(limits, [(component.pk, limit)])

    def test_component_the_new_offering_lacks_is_refused(self):
        limit = self.fixture.component_limit.limit
        for payload in (
            {},
            {"component_limits_set": [{"type": self.component.type, "limit": 77}]},
        ):
            response, limits = self._move(**payload)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("component_limits_set", response.data)
            self.assertEqual(self.policy.scope, self.fixture.offering)
            self.assertEqual(limits, [(self.component.pk, limit)])


@override_settings(task_always_eager=True)
class OfferingUsagePolicyTriggerTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OfferingUsagePolicyFixture()
        self.customer = self.fixture.customer
        self.resource = self.fixture.resource
        self.policy = self.fixture.policy
        self.component = self.fixture.offering_usage_component
        self.organization_group = self.fixture.organization_group

    def test_policy_has_fired_if_limit_exceeded(self):
        usage = marketplace_factories.ComponentUsageFactory(
            resource=self.resource,
            component=self.component,
            usage=100,
        )

        self.policy.refresh_from_db()
        self.assertFalse(self.policy.has_fired)

        self.customer.organization_groups.add(self.organization_group)

        usage.delete()
        usage = marketplace_factories.ComponentUsageFactory(
            resource=self.resource,
            component=self.component,
            usage=self.fixture.component_limit.limit - 1,
        )
        self.policy.refresh_from_db()
        self.assertFalse(self.policy.has_fired)

        usage.delete()
        marketplace_factories.ComponentUsageFactory(
            resource=self.resource,
            component=self.component,
            usage=self.fixture.component_limit.limit + 1,
        )
        self.policy.refresh_from_db()
        self.assertTrue(self.policy.has_fired)

    @freeze_time("2024-09-01")
    def test_policy_period(self):
        self.customer.organization_groups.add(self.organization_group)

        # period = 1 month
        usage = marketplace_factories.ComponentUsageFactory(
            resource=self.resource,
            component=self.component,
            usage=self.fixture.component_limit.limit + 1,
            billing_period=core_utils.month_start(
                datetime.datetime(day=1, month=9, year=2024)
            ),
        )
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.has_fired, True)

        usage.billing_period = core_utils.month_start(
            datetime.datetime(day=1, month=7, year=2024)
        )
        usage.save()
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.has_fired, False)

        url = factories.OfferingUsagePolicyFactory.get_url(self.policy)
        self.client.force_authenticate(self.fixture.staff)

        # period = 3 month
        self.client.patch(url, {"period": OfferingUsagePolicy.Periods.MONTH_3})
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.has_fired, True)

        usage.billing_period = core_utils.month_start(
            datetime.datetime(day=1, month=10, year=2023)
        )
        usage.save()
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.has_fired, False)

        # period = 12 month
        self.client.patch(url, {"period": OfferingUsagePolicy.Periods.MONTH_12})
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.has_fired, True)

        usage.billing_period = core_utils.month_start(
            datetime.datetime(day=1, month=9, year=2023)
        )
        usage.save()
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.has_fired, False)

        # period = Total
        self.client.patch(url, {"period": OfferingUsagePolicy.Periods.TOTAL})
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.has_fired, True)


@ddt
@override_settings(task_always_eager=True)
class SeveralLimitsTest(test.APITestCase):
    """The policy fires when any of its limits is exceeded."""

    def setUp(self):
        self.fixture = fixtures.OfferingUsagePolicyFixture()
        self.policy = self.fixture.policy
        self.fixture.customer.organization_groups.add(self.fixture.organization_group)
        first = self.fixture.component_limit
        second = factories.OfferingUsageComponentLimitFactory(
            policy=self.policy,
            component=marketplace_factories.OfferingComponentFactory(
                offering=self.fixture.offering, type="storage"
            ),
        )
        self.limits = [first, second]

    def _report(self, limit, excess):
        marketplace_factories.ComponentUsageFactory(
            resource=self.fixture.resource,
            component=limit.component,
            usage=limit.limit + excess,
        )

    @data(
        ((-1, -1), False),
        ((0, 0), False),
        ((1, -1), True),
        ((-1, 1), True),
        ((1, 1), True),
    )
    def test_policy_fires(self, args):
        excesses, expected = args
        for limit, excess in zip(self.limits, excesses, strict=True):
            self._report(limit, excess)
        self.policy.refresh_from_db()
        self.assertIs(self.policy.is_triggered(), expected)
        self.assertIs(self.policy.has_fired, expected)

    def test_policy_without_limits_does_not_fire(self):
        self.policy.component_limits_set.all().delete()
        self._report(self.limits[0], 1)
        self.policy.refresh_from_db()
        self.assertIs(self.policy.is_triggered(), False)
        self.assertIs(self.policy.has_fired, False)


@ddt
class SlurmPolicyTest(test.APITestCase):
    """A SLURM policy compares the usage of each resource with its share. The
    usage of the whole offering does not make it fire."""

    def setUp(self):
        self.fixture = fixtures.OfferingUsagePolicyFixture()
        self.policy = factories.SlurmPeriodicUsagePolicyFactory(
            scope=self.fixture.offering
        )
        self.components = [
            self.fixture.offering_usage_component,
            marketplace_factories.OfferingComponentFactory(
                offering=self.fixture.offering, type="storage"
            ),
        ]
        for component in self.components:
            factories.OfferingUsageComponentLimitFactory(
                policy=self.policy, component=component, limit=10
            )

    def _sweep(self):
        tasks.check_polices()

    def _usage_reported(self):
        tasks.evaluate_policies_async(
            "waldur_mastermind.policy.models.OfferingUsagePolicy",
            {"scope_id": self.fixture.offering.pk},
        )

    @data(
        (0, "_sweep"),
        (1, "_sweep"),
        (0, "_usage_reported"),
        (1, "_usage_reported"),
    )
    def test_it_is_not_evaluated_as_an_offering_usage_policy(self, args):
        exceeded, evaluate = args
        marketplace_factories.ComponentUsageFactory(
            resource=self.fixture.resource,
            component=self.components[exceeded],
            usage=11,
        )
        with (
            mock.patch.object(
                SlurmPeriodicUsagePolicy, "is_triggered", return_value=False
            ),
            mock.patch.object(tasks.notify_customer_owners, "delay") as notify,
        ):
            getattr(self, evaluate)()
        notify.assert_not_called()
        self.policy.refresh_from_db()
        self.assertFalse(self.policy.has_fired)


@ddt
class SlurmPolicyInGeneralEndpointTest(test.APITestCase):
    """The endpoint of offering usage policies lists SLURM policies as well."""

    def setUp(self):
        self.fixture = fixtures.OfferingUsagePolicyFixture()
        self.policy = factories.SlurmPeriodicUsagePolicyFactory(
            scope=self.fixture.offering,
            actions="notify_external_user",
            options={"notify_external_user": "before@example.com"},
        )
        factories.OfferingUsageComponentLimitFactory(
            policy=self.policy,
            component=self.fixture.offering_usage_component,
            limit=10,
        )
        self.url = factories.OfferingUsagePolicyFactory.get_url(self.policy)
        self.client.force_authenticate(self.fixture.staff)

    def _report_usage(self, usage):
        marketplace_factories.ComponentUsageFactory(
            resource=self.fixture.resource,
            component=self.fixture.offering_usage_component,
            usage=usage,
        )

    # Usage of the whole offering over the limit, and under it.
    @data(
        ("patch", 11, False), ("patch", 1, True), ("put", 11, False), ("put", 1, True)
    )
    def test_edit_is_refused(self, args):
        method, usage, has_fired = args
        self._report_usage(usage)
        SlurmPeriodicUsagePolicy.objects.update(has_fired=has_fired)
        payload = {"options": {"notify_external_user": "after@example.com"}}
        if method == "put":
            payload = {**self.client.get(self.url).json(), **payload}
        with mock.patch.object(tasks.notify_external_user, "delay") as notify:
            response = getattr(self.client, method)(self.url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("marketplace-slurm-periodic-usage-policies", str(response.data))
        notify.assert_not_called()
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.has_fired, has_fired)
        self.assertEqual(
            self.policy.options, {"notify_external_user": "before@example.com"}
        )

    def test_edit_by_another_user_does_not_tell_the_policy_exists(self):
        self.client.force_authenticate(self.fixture.user)
        response = self.client.patch(self.url, {"options": {}}, format="json")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_edit_through_its_own_endpoint(self):
        response = self.client.patch(
            factories.SlurmPeriodicUsagePolicyFactory.get_url(self.policy),
            {"options": {"notify_external_user": "after@example.com"}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_policy_is_shown(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.fixture.policy.delete()
        response = self.client.get(factories.OfferingUsagePolicyFactory.get_list_url())
        self.assertEqual(
            [item["uuid"] for item in response.data], [self.policy.uuid.hex]
        )

    def test_deletion_lifts_what_the_policy_set(self):
        self.policy.actions = "request_slurm_resource_downscaling"
        self.policy.save()
        with mock.patch(
            "waldur_mastermind.policy.policy_actions.lift_slurm_actions"
        ) as lift:
            response = self.client.delete(self.url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(SlurmPeriodicUsagePolicy.objects.exists())
        lift.assert_called_once()
        self.assertIn("request_slurm_resource_downscaling", lift.call_args.args[1])
