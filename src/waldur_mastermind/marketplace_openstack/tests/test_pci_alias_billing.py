import datetime
from unittest import mock

from django.utils import timezone
from freezegun import freeze_time

from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import BillingTypes
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_openstack import CORES_TYPE, RAM_TYPE, utils
from waldur_openstack.backend import OpenStackBackendError

from .test_inactive_instance_billing import InactiveInstanceBillingBase, at, server

GPU = "B200_180G"


def gpu_server(
    server_id,
    status,
    aliases,
    updated="2026-11-27T08:00:00Z",
    has_host=True,
    launched=True,
):
    return {
        **server(server_id, status, 2, 2048, updated),
        "name": f"vm-{server_id}",
        "pci_aliases": aliases,
        "has_host": has_host,
        "launched": launched,
    }


class PciAliasBillingBase(InactiveInstanceBillingBase):
    plugin_options = {"bill_flavor_gpus": True}

    def setUp(self):
        super().setUp()
        marketplace_factories.OfferingComponentFactory(
            offering=self.resource.offering,
            type=GPU,
            name="B200",
            billing_type=BillingTypes.USAGE,
        )
        self.set_quota_usage(cores=6, ram=6144, storage=10240)
        marketplace_models.ComponentUsage.objects.filter(
            resource=self.resource
        ).delete()
        marketplace_models.ComponentUsagePollRecord.objects.filter(
            resource=self.resource
        ).delete()


class PciAliasUsageValuesTest(PciAliasBillingBase):
    def get_usage_values(self):
        return utils.compute_usage_values(self.resource, self.tenant)[0]

    def test_devices_of_billed_servers_are_counted(self):
        self.list_servers.return_value = [
            gpu_server("a", "ACTIVE", {GPU: 1}),
            gpu_server("b", "SHUTOFF", {GPU: 2}),
            gpu_server("c", "ACTIVE", {"L40S_48G": 1}),
            gpu_server("d", "ACTIVE", {}),
        ]
        values = self.get_usage_values()
        self.assertEqual(values[GPU], 3)
        self.assertEqual(values["L40S_48G"], 1)
        # Stopped servers stay billed, so cores and RAM keep the quota values.
        self.assertEqual(values[CORES_TYPE], 6)
        self.assertEqual(values[RAM_TYPE], 6144)

    def test_stopped_server_keeps_its_gpu_when_stopped_servers_are_not_billed(self):
        self.set_options(bill_inactive_instances=False)
        self.prime(
            [
                gpu_server("a", "ACTIVE", {GPU: 1}),
                gpu_server("b", "SHUTOFF", {GPU: 2}),
                gpu_server("c", "SHELVED", {GPU: 1}),
            ]
        )
        values = self.get_usage_values()
        self.assertEqual(values[GPU], 4)
        self.assertEqual(values[CORES_TYPE], 2)

    def test_server_that_never_got_a_host_holds_no_gpu(self):
        self.list_servers.return_value = [
            gpu_server("a", "ACTIVE", {GPU: 1}),
            gpu_server("b", "ERROR", {GPU: 3}, has_host=False, launched=False),
        ]
        self.assertEqual(self.get_usage_values()[GPU], 1)

    def test_server_in_error_on_a_host_keeps_its_gpu(self):
        self.prime([gpu_server("a", "ERROR", {GPU: 1})])
        self.assertEqual(self.get_usage_values()[GPU], 1)

    def test_option_off_leaves_component_unreported(self):
        self.set_options(bill_flavor_gpus=False, bill_inactive_instances=False)
        self.list_servers.return_value = []
        self.assertNotIn(GPU, self.get_usage_values())

    def test_placement_failure_reports_no_zeros(self):
        self.set_options(billing_source="placement")
        self.list_servers.return_value = []
        with (
            mock.patch.object(
                utils,
                "collect_placement_allocations",
                side_effect=OpenStackBackendError("Placement is down"),
            ),
            self.assertLogs("waldur_mastermind.marketplace_openstack.utils", "WARNING"),
        ):
            values = self.get_usage_values()
        self.assertNotIn(GPU, values)

    def test_server_list_failure_reports_no_devices(self):
        self.list_servers.side_effect = OpenStackBackendError("Nova is down")
        with self.assertLogs(
            "waldur_mastermind.marketplace_openstack.utils", "WARNING"
        ):
            values = self.get_usage_values()
        self.assertNotIn(GPU, values)

    def test_unknown_extra_specs_report_no_devices(self):
        self.list_servers.return_value = [
            gpu_server("a", "ACTIVE", {GPU: 1}),
            gpu_server("b", "ACTIVE", None),
        ]
        with self.assertLogs(
            "waldur_mastermind.marketplace_openstack.utils", "WARNING"
        ):
            values = self.get_usage_values()
        self.assertNotIn(GPU, values)


class PciAliasHourlyBillingTest(PciAliasBillingBase):
    def setUp(self):
        super().setUp()
        marketplace_models.ResourcePlanPeriod.objects.create(
            resource=self.resource, plan=self.resource.plan, start=timezone.now()
        )

    def poll(self, when, servers):
        self.list_servers.return_value = servers
        with freeze_time(when):
            utils.import_usage(self.resource)
        return float(self.usage(GPU))

    def test_gpu_free_stretch_is_not_billed_to_the_next_server(self):
        self.assertEqual(
            self.poll(at("10:00"), [gpu_server("a", "ACTIVE", {GPU: 1})]), 1
        )
        for hour in ("11:00", "12:00", "13:00", "14:00", "15:00", "16:00"):
            self.assertEqual(self.poll(at(hour), []), 1)
        # Created at 16:04: the five minutes since the last poll are billed.
        self.assertAlmostEqual(
            self.poll(at("16:05"), [gpu_server("b", "ACTIVE", {GPU: 1})]),
            1 + 5 / 60,
            places=2,
        )

    def test_offloaded_server_is_billed_for_the_interval_it_is_offloaded_in(self):
        self.poll(at("10:00"), [gpu_server("a", "ACTIVE", {GPU: 1})])
        offloaded = gpu_server(
            "a",
            "SHELVED_OFFLOADED",
            {GPU: 1},
            updated="2026-11-27T10:50:00Z",
            has_host=False,
        )
        self.assertEqual(self.poll(at("11:00"), [offloaded]), 2)
        self.assertEqual(self.poll(at("12:00"), [offloaded]), 2)

    def test_current_usage_is_zero_after_the_last_gpu_server_is_deleted(self):
        self.poll(at("10:00"), [gpu_server("a", "ACTIVE", {GPU: 1})])
        self.poll(at("11:00"), [])
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.current_usages[GPU], 0)

    def test_component_reported_by_hand_is_not_overwritten(self):
        component = marketplace_factories.OfferingComponentFactory(
            offering=self.resource.offering,
            type="support_hours",
            billing_type=BillingTypes.USAGE,
        )
        with freeze_time(at("09:30")):
            marketplace_factories.ComponentUsageFactory(
                resource=self.resource,
                component=component,
                usage=7,
                billing_period=datetime.date(2026, 11, 1),
            )
        self.poll(at("10:00"), [gpu_server("a", "ACTIVE", {GPU: 1})])
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.current_usages["support_hours"], 7)
        self.assertEqual(self.usage("support_hours"), 7)
        self.assertFalse(
            marketplace_models.ComponentUsagePollRecord.objects.filter(
                component=component
            ).exists()
        )
