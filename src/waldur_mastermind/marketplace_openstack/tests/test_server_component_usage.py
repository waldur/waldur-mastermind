import datetime
from decimal import Decimal

from django.urls import reverse
from freezegun import freeze_time

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_openstack import CORES_TYPE, models, utils

from .test_pci_alias_billing import GPU, PciAliasBillingBase, gpu_server


class ServerComponentUsageBase(PciAliasBillingBase):
    def setUp(self):
        # Load the URL modules before the clock is frozen: pydantic cannot build
        # its schemas from freezegun's datetime.
        self.client.get("/api/")
        super().setUp()

    def poll(self, when, *servers):
        self.list_servers.return_value = list(servers)
        with freeze_time(when):
            utils.import_usage(
                marketplace_models.Resource.objects.get(pk=self.resource.pk)
            )

    def hours(self, month=11):
        return {
            usage.server_name: usage.usage
            for usage in models.ServerComponentUsage.objects.filter(
                component_usage__billing_period__month=month
            )
        }

    def total(self, month=11):
        return marketplace_models.ComponentUsage.objects.get(
            resource=self.resource, component__type=GPU, billing_period__month=month
        ).usage


class ServerComponentUsageTest(ServerComponentUsageBase):
    def test_hours_are_split_by_the_devices_each_server_holds(self):
        servers = [
            gpu_server("a", "ACTIVE", {GPU: 1}),
            gpu_server("b", "SHUTOFF", {GPU: 2}),
            gpu_server("c", "ACTIVE", {}),
        ]
        self.poll("2026-11-10T10:00:00Z", *servers)
        self.poll("2026-11-10T12:00:00Z", *servers)
        self.assertEqual(self.hours(), {"vm-a": 3, "vm-b": 6})

    def test_hours_add_up_to_the_billed_usage(self):
        servers = [gpu_server(name, "ACTIVE", {GPU: 1}) for name in "abc"]
        # Intervals that no share divides evenly.
        for when in ("10:00:00", "10:20:07", "11:00:41", "11:47:03", "12:01:59"):
            self.poll(f"2026-11-10T{when}Z", *servers)
        self.assertEqual(len(self.hours()), 3)
        self.assertEqual(sum(self.hours().values()), self.total())

    def test_deleted_server_keeps_its_hours(self):
        a, b = (gpu_server(name, "ACTIVE", {GPU: 1}) for name in "ab")
        self.poll("2026-11-10T10:00:00Z", a, b)
        self.poll("2026-11-10T11:00:00Z", b)
        self.assertEqual(self.hours(), {"vm-a": 1, "vm-b": 2})
        self.assertEqual(self.total(), 3)

    def test_offloaded_server_stops_adding_hours(self):
        running = gpu_server("a", "ACTIVE", {GPU: 1})
        offloaded = gpu_server("b", "SHELVED_OFFLOADED", {GPU: 1}, has_host=False)
        self.poll("2026-11-10T10:00:00Z", running, offloaded)
        self.poll("2026-11-10T11:00:00Z", running, offloaded)
        self.assertEqual(self.hours(), {"vm-a": 2, "vm-b": 1})
        self.assertEqual(sum(self.hours().values()), self.total())

    def test_each_month_has_its_own_hours(self):
        a = gpu_server("a", "ACTIVE", {GPU: 1})
        self.poll("2026-11-30T23:00:00Z", a)
        self.poll("2026-12-01T01:00:00Z", a)
        self.assertEqual(self.hours(11), {"vm-a": 1})
        self.assertEqual(self.hours(12), {"vm-a": 2})

    def test_renamed_server_keeps_one_row_under_its_new_name(self):
        a = gpu_server("a", "ACTIVE", {GPU: 1})
        self.poll("2026-11-10T10:00:00Z", a)
        self.poll("2026-11-10T11:00:00Z", {**a, "name": "trainer"})
        self.assertEqual(self.hours(), {"trainer": 2})

    def test_nothing_is_recorded_when_a_flavor_cannot_be_read(self):
        self.poll(
            "2026-11-10T10:00:00Z",
            gpu_server("a", "ACTIVE", {GPU: 1}),
            gpu_server("b", "ACTIVE", None),
        )
        self.assertEqual(self.hours(), {})

    def test_only_devices_are_recorded(self):
        self.poll("2026-11-10T10:00:00Z", gpu_server("a", "ACTIVE", {GPU: 1}))
        self.assertFalse(
            models.ServerComponentUsage.objects.filter(
                component_usage__component__type=CORES_TYPE
            ).exists()
        )

    def test_nothing_is_recorded_with_the_option_off(self):
        self.set_options(bill_flavor_gpus=False)
        self.poll("2026-11-10T10:00:00Z", gpu_server("a", "ACTIVE", {GPU: 1}))
        self.assertEqual(self.hours(), {})


class ServerComponentUsageApiTest(ServerComponentUsageBase):
    def setUp(self):
        super().setUp()
        self.url = reverse("marketplace-openstack-server-usage-list")
        self.plan = marketplace_factories.PlanFactory(offering=self.resource.offering)
        self.resource.plan = self.plan
        self.resource.project = self.fixture.project
        self.resource.save()
        marketplace_models.ResourcePlanPeriod.objects.create(
            resource=self.resource,
            plan=self.plan,
            start=datetime.datetime(2026, 11, 1, tzinfo=datetime.UTC),
        )
        self.poll("2026-11-10T10:00:00Z", gpu_server("a", "ACTIVE", {GPU: 2}))

    def get(self, user, **params):
        self.client.force_authenticate(user)
        response = self.client.get(self.url, params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_project_member_and_owner_see_the_hours(self):
        for user in (self.fixture.manager, self.fixture.owner):
            [row] = self.get(
                user,
                resource_uuid=self.resource.uuid.hex,
                plan_uuid=self.plan.uuid.hex,
                component_type=GPU,
                billing_period_year=2026,
                billing_period_month=11,
            )
            self.assertEqual(row["server_name"], "vm-a")
            self.assertEqual(Decimal(row["usage"]), 2)
            self.assertEqual(row["component_type"], GPU)
            self.assertEqual(row["plan_uuid"], self.plan.uuid.hex)

    def test_others_see_nothing(self):
        self.assertEqual(self.get(structure_factories.UserFactory()), [])

    def test_filters_leave_out_other_plans_months_and_resources(self):
        staff = structure_factories.UserFactory(is_staff=True)
        other_plan = marketplace_factories.PlanFactory(offering=self.resource.offering)
        other_resource = marketplace_factories.ResourceFactory()
        self.assertEqual(len(self.get(staff)), 1)
        for params in (
            {"plan_uuid": other_plan.uuid.hex},
            {"billing_period_month": 10},
            {"component_type": CORES_TYPE},
            {"resource_uuid": other_resource.uuid.hex},
        ):
            self.assertEqual(self.get(staff, **params), [], params)
