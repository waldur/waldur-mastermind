import datetime
from io import StringIO
from types import SimpleNamespace

from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.core import contributions
from waldur_core.core.tests.helpers import create_pat
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.site_agent import (
    serializers as site_agent_serializers,
)
from waldur_mastermind.marketplace.site_agent.models import IntegrationStatus
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_site_agent.tests import factories, fixtures

NOW = "2026-12-19 12:00"
PAUSED_ON = "2026-11-18 09:00"
SYNCED_ON = "2026-12-16 08:00"

QOS = {"qos_default": "normal", "qos_paused": "paused", "qos_downscaled": "slow"}

HEALTH_URL = "http://testserver" + reverse("marketplace-site-agent-delivery-health")
RESOURCES_URL = "http://testserver" + reverse(
    "marketplace-site-agent-delivery-health-resources"
)


def at(moment):
    return timezone.make_aware(datetime.datetime.fromisoformat(moment))


class DeliveryHealthTest(test.APITestCase):
    def setUp(self):
        self.freezer = freeze_time(NOW)
        self.freezer.start()
        self.addCleanup(self.freezer.stop)
        self.fixture = fixtures.MarketplaceSiteAgentFixture()
        self.offering = self.fixture.offering
        self.set_qos(QOS)
        self.resource = self.fixture.resource
        self.resource.state = marketplace_models.Resource.States.OK
        self.resource.backend_id = "acc_1"
        self.resource.save()
        self.report("normal", synced_on=SYNCED_ON)
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.client.force_authenticate(self.staff)

    def set_qos(self, settings):
        self.offering.agent_configuration = {"backend_settings": settings}
        self.offering.save()

    def report(self, qos, synced_on=SYNCED_ON):
        metadata = {} if qos is None else {"qos": qos}
        marketplace_models.Resource.objects.filter(pk=self.resource.pk).update(
            backend_metadata=metadata, last_sync=at(synced_on)
        )
        self.resource.refresh_from_db()

    def set_flags(self, on, **flags):
        with freeze_time(on):
            for name, value in flags.items():
                setattr(self.resource, name, value)
            self.resource.save()
        self.resource.refresh_from_db()

    def health(self, **params):
        response = self.client.get(HEALTH_URL, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        rows = [
            row
            for row in response.data
            if row["offering_uuid"] == self.offering.uuid.hex
        ]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def affected(self, **params):
        response = self.client.get(RESOURCES_URL, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data


class FlagsNotAppliedTest(DeliveryHealthTest):
    def test_paused_resource_still_on_the_default_qos_is_reported(self):
        self.set_flags(PAUSED_ON, paused=True)
        self.report("normal")

        self.assertEqual(self.health()["flags_not_applied"], 1)
        [row] = self.affected()
        self.assertEqual(row["resource_uuid"], self.resource.uuid.hex)
        self.assertEqual(row["backend_id"], "acc_1")
        self.assertEqual(row["problem"], "flags_not_applied")
        self.assertEqual(
            row["reason"],
            "Paused since 2026-11-18, but the site agent reports QoS normal, "
            "expected paused (last sync 2026-12-16).",
        )

    def test_downscaled_resource_on_the_default_qos_is_reported(self):
        self.set_flags(PAUSED_ON, downscaled=True)
        self.report("normal")

        [row] = self.affected()
        self.assertEqual(
            row["reason"],
            "Downscaled since 2026-11-18, but the site agent reports QoS normal, "
            "expected slow (last sync 2026-12-16).",
        )

    def test_paused_and_downscaled_expects_the_paused_qos(self):
        self.set_flags(PAUSED_ON, paused=True, downscaled=True)
        self.report("slow")

        [row] = self.affected()
        self.assertIn("expected paused", row["reason"])

    def test_lifted_restriction_still_applied_is_reported(self):
        self.set_flags(PAUSED_ON, paused=True)
        self.set_flags("2026-12-01 10:00", paused=False)
        self.report("paused")

        [row] = self.affected()
        self.assertEqual(
            row["reason"],
            "Neither paused nor downscaled since 2026-12-01, but the site agent "
            "still reports QoS paused, expected normal (last sync 2026-12-16).",
        )

    def test_applied_pause_is_not_reported(self):
        self.set_flags(PAUSED_ON, paused=True)
        self.report("paused")

        self.assertEqual(self.health()["flags_not_applied"], 0)
        self.assertEqual(self.affected(), [])

    def test_custom_qos_of_an_unrestricted_account_is_left_alone(self):
        self.report("high")
        self.assertEqual(self.affected(), [])

    def test_recent_pause_is_not_reported_yet(self):
        self.set_flags("2026-12-19 11:30", paused=True)
        self.report("normal")

        self.assertEqual(self.affected(), [])

    def test_pause_from_before_the_field_existed_counts_as_old(self):
        self.set_flags(PAUSED_ON, paused=True)
        marketplace_models.Resource.objects.filter(pk=self.resource.pk).update(
            flags_changed_at=None
        )
        self.report("normal")

        [row] = self.affected()
        self.assertTrue(row["reason"].startswith("Paused, but the site agent"))

    def test_resource_without_reported_qos_is_not_reported(self):
        self.set_flags(PAUSED_ON, paused=True)
        self.report(None)

        row = self.health()
        self.assertEqual(row["flags_not_applied"], 0)
        self.assertEqual(row["not_verifiable"], 0)

    def test_offering_skipping_the_qos_swap_is_not_verifiable(self):
        self.set_qos({"qos_management": {"skip_qos_swap": True}})
        self.set_flags(PAUSED_ON, paused=True)
        self.report("normal")

        row = self.health()
        self.assertEqual(row["flags_not_applied"], 0)
        self.assertEqual(row["not_verifiable"], 1)
        self.assertEqual(self.affected(), [])

    def test_offering_enforcing_qos_is_not_verifiable(self):
        # The agent then pauses through GrpSubmitJobs and keeps the QoS.
        self.offering.plugin_options = {"enforce_qos": True}
        self.offering.save()
        self.set_flags(PAUSED_ON, paused=True)
        self.report("normal")

        row = self.health()
        self.assertEqual(row["flags_not_applied"], 0)
        self.assertEqual(row["not_verifiable"], 1)

    def test_qos_enforcement_turned_off_here_keeps_the_check(self):
        self.offering.plugin_options = {"enforce_qos": True}
        self.offering.save()
        self.set_qos({**QOS, "qos_enforcement_enabled": False})
        self.set_flags(PAUSED_ON, paused=True)
        self.report("normal")

        self.assertEqual(self.health()["flags_not_applied"], 1)

    def test_erred_resource_with_a_flag_not_applied_is_reported(self):
        # A QoS swap slurmdbd refuses leaves the resource erred.
        self.set_flags(PAUSED_ON, paused=True)
        marketplace_models.Resource.objects.filter(pk=self.resource.pk).update(
            state=marketplace_models.Resource.States.ERRED
        )
        self.report("normal")

        self.assertEqual(self.health()["flags_not_applied"], 1)

    def test_offering_without_a_paused_qos_is_not_verifiable(self):
        self.set_qos({"qos_default": "normal"})
        self.set_flags(PAUSED_ON, paused=True)
        self.report("normal")

        row = self.health()
        self.assertEqual(row["not_verifiable"], 1)
        self.assertEqual(self.affected(), [])

    def test_legacy_plugin_options_are_read(self):
        self.offering.agent_configuration = {}
        self.offering.plugin_options = {**self.offering.plugin_options, **QOS}
        self.offering.save()
        self.set_flags(PAUSED_ON, paused=True)
        self.report("normal")

        self.assertEqual(self.health()["flags_not_applied"], 1)


class LegacyOfferingDataTest(DeliveryHealthTest):
    def test_offering_options_that_are_not_a_mapping_leave_flags_unverifiable(self):
        self.set_flags(PAUSED_ON, paused=True)
        self.report("normal")
        marketplace_models.Offering.objects.filter(pk=self.offering.pk).update(
            plugin_options=["legacy"], agent_configuration="legacy"
        )

        row = self.health()
        self.assertEqual(row["flags_not_applied"], 0)
        self.assertEqual(row["not_verifiable"], 1)


class FlagsChangedAtTest(DeliveryHealthTest):
    def test_changing_a_flag_records_when(self):
        self.set_flags(PAUSED_ON, paused=True)
        self.assertEqual(self.resource.flags_changed_at, at(PAUSED_ON))

    def test_changing_a_flag_with_update_fields_records_when(self):
        with freeze_time(PAUSED_ON):
            self.resource.downscaled = True
            self.resource.save(update_fields=["downscaled"])
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.flags_changed_at, at(PAUSED_ON))

    def test_other_changes_leave_it_alone(self):
        self.set_flags(PAUSED_ON, paused=True)
        with freeze_time("2026-12-01"):
            self.resource.name = "renamed"
            self.resource.save()
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.flags_changed_at, at(PAUSED_ON))

    def test_new_resource_has_none(self):
        resource = marketplace_factories.ResourceFactory(
            offering=self.offering, paused=True
        )
        self.assertIsNone(resource.flags_changed_at)


class NeverConfirmedTest(DeliveryHealthTest):
    def ask(self, on):
        marketplace_models.Resource.objects.filter(pk=self.resource.pk).update(
            last_sync_requested=at(on)
        )

    def test_resource_asked_again_after_an_old_sync_is_reported(self):
        self.report("normal", synced_on="2026-03-02 10:00")
        self.ask("2026-12-19 09:00")

        self.assertEqual(self.health()["never_confirmed"], 1)
        [row] = self.affected(problem="never_confirmed")
        self.assertEqual(
            row["reason"],
            "Last synced on 2026-03-02; asked again on 2026-12-19; the site agent "
            "has not confirmed a sync since.",
        )

    def test_resource_that_answered_is_not_reported(self):
        self.report("normal", synced_on="2026-12-19 10:00")
        self.ask("2026-12-19 09:00")

        self.assertEqual(self.health()["never_confirmed"], 0)

    def test_recent_sync_is_not_reported(self):
        self.report("normal", synced_on="2026-12-18 20:00")
        self.ask("2026-12-19 09:00")

        self.assertEqual(self.health()["never_confirmed"], 0)

    def test_problem_filter_narrows_the_list(self):
        self.set_flags(PAUSED_ON, paused=True)
        self.report("normal", synced_on="2026-03-02 10:00")
        self.ask("2026-12-19 09:00")

        self.assertEqual(len(self.affected()), 2)
        [row] = self.affected(problem="flags_not_applied")
        self.assertEqual(row["problem"], "flags_not_applied")


class AgentHealthTest(DeliveryHealthTest):
    def agent(self, version, last_run=NOW, mode=None):
        identity = factories.AgentIdentityFactory(
            offering=self.offering, version=version
        )
        if last_run:
            service = factories.AgentServiceFactory(
                identity=identity, **({"mode": mode} if mode else {})
            )
            factories.AgentProcessorFactory(service=service, last_run=at(last_run))
        return identity

    def problems(self):
        return {
            agent["version"]: agent["problems"] for agent in self.health()["agents"]
        }

    def test_agent_versions_and_runs(self):
        self.agent("1.0.8-rc.5")
        self.agent("1.0.8-rc.7")
        self.agent("1.0.9", last_run="2026-12-19 10:30")
        self.agent("dev")
        self.agent("1.0.8", last_run=None)

        self.assertEqual(
            self.problems(),
            {
                "1.0.8-rc.5": ["outdated"],
                "1.0.8-rc.7": [],
                "1.0.9": ["silent"],
                "dev": ["unknown_version"],
                "1.0.8": ["silent"],
            },
        )

    def integration(self, agent_type, last_request):
        IntegrationStatus.objects.create(
            offering=self.offering,
            agent_type=agent_type,
            last_request_timestamp=at(last_request),
        )

    def test_a_quiet_agent_that_still_calls_waldur_is_not_silent(self):
        # Event mode: no message for hours, so no processor run, but the
        # agent's periodic calls keep arriving.
        self.agent("1.0.9", last_run="2026-12-19 08:00")
        self.integration(IntegrationStatus.AgentTypes.EVENT_PROCESSING, NOW)
        self.assertEqual(self.problems(), {"1.0.9": []})

    def test_requests_in_another_mode_do_not_count(self):
        self.agent("1.0.9", last_run="2026-12-19 08:00", mode="event_process")
        self.integration(IntegrationStatus.AgentTypes.ORDER_PROCESSING, NOW)
        self.assertEqual(self.problems(), {"1.0.9": ["silent"]})

    def test_a_usage_reporter_is_never_silent(self):
        # It reports on the provider's schedule, days apart if need be.
        self.agent("1.0.9", last_run="2026-12-15 08:00", mode="report")
        self.assertEqual(self.problems(), {"1.0.9": []})

    def test_usage_reports_do_not_count_as_hearing_from_the_agent(self):
        self.agent("1.0.9", last_run="2026-12-19 08:00")
        self.integration(IntegrationStatus.AgentTypes.USAGE_REPORTING, NOW)
        self.integration(
            IntegrationStatus.AgentTypes.EVENT_PROCESSING, "2026-12-19 09:00"
        )
        self.assertEqual(self.problems(), {"1.0.9": ["silent"]})

    def test_offering_with_healthy_agents_has_no_problems(self):
        self.agent("1.0.8")
        self.assertFalse(self.health()["has_problems"])

    def test_offering_with_an_outdated_agent_has_problems(self):
        self.agent("1.0.7")
        self.assertTrue(self.health()["has_problems"])


class DeliveryProblemsGateTest(DeliveryHealthTest):
    def request(self, user, scopes=None):
        auth = create_pat(user, scopes=scopes)[0] if scopes is not None else None
        return SimpleNamespace(user=user, auth=auth)

    def visible(self, request):
        visible = site_agent_serializers.RESOURCE_DELIVERY_PROBLEMS.visible
        return visible(contributions.RenderContext({"request": request}))

    def test_staff_and_support_sessions_see_them(self):
        self.assertTrue(self.visible(self.request(self.staff)))
        support = structure_factories.UserFactory(is_support=True)
        self.assertTrue(self.visible(self.request(support)))

    def test_a_token_needs_the_staff_or_support_scope(self):
        self.assertFalse(self.visible(self.request(self.staff, scopes=[])))
        self.assertTrue(
            self.visible(
                self.request(self.staff, scopes=[PermissionEnum.STAFF_ACCESS.value])
            )
        )

    def test_no_request_no_problems(self):
        self.assertFalse(self.visible(None))


class DeliveryHealthAccessTest(DeliveryHealthTest):
    def test_staff_and_support_may_read(self):
        for user in (self.staff, structure_factories.UserFactory(is_support=True)):
            self.client.force_authenticate(user)
            for url in (HEALTH_URL, RESOURCES_URL):
                self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)

    def test_others_may_not(self):
        for user in (self.fixture.service_owner, self.fixture.owner):
            self.client.force_authenticate(user)
            for url in (HEALTH_URL, RESOURCES_URL):
                self.assertEqual(
                    self.client.get(url).status_code, status.HTTP_403_FORBIDDEN
                )

    def test_anonymous_may_not(self):
        self.client.force_authenticate(None)
        self.assertEqual(
            self.client.get(HEALTH_URL).status_code, status.HTTP_401_UNAUTHORIZED
        )

    def test_unknown_problem_is_refused(self):
        response = self.client.get(RESOURCES_URL, {"problem": "anything"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_offering_filter(self):
        other = fixtures.MarketplaceSiteAgentFixture().offering
        response = self.client.get(HEALTH_URL, {"offering_uuid": other.uuid.hex})
        self.assertEqual(
            [row["offering_uuid"] for row in response.data], [other.uuid.hex]
        )


class ResourceDeliveryProblemsFieldTest(DeliveryHealthTest):
    def setUp(self):
        super().setUp()
        self.set_flags(PAUSED_ON, paused=True)
        self.report("normal")

    def test_staff_and_support_see_the_problems(self):
        for user in (self.staff, structure_factories.UserFactory(is_support=True)):
            self.client.force_authenticate(user)
            for url in (
                marketplace_factories.ResourceFactory.get_url(self.resource),
                marketplace_factories.ResourceFactory.get_provider_resource_url(
                    self.resource
                ),
            ):
                response = self.client.get(url)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                [problem] = response.data["delivery_problems"]
                self.assertEqual(problem["problem"], "flags_not_applied")
                self.assertIn("expected paused", problem["reason"])

    def test_list_carries_the_field(self):
        response = self.client.get(
            marketplace_factories.ResourceFactory.get_provider_resource_list_url(),
            {"offering_uuid": self.offering.uuid.hex},
        )
        [row] = response.data
        self.assertEqual(len(row["delivery_problems"]), 1)

    def test_others_get_null(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(
            marketplace_factories.ResourceFactory.get_url(self.resource)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["delivery_problems"])

        self.client.force_authenticate(self.fixture.service_owner)
        response = self.client.get(
            marketplace_factories.ResourceFactory.get_provider_resource_url(
                self.resource
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["delivery_problems"])

    def test_resource_without_problems_has_an_empty_list(self):
        self.report("paused")
        response = self.client.get(
            marketplace_factories.ResourceFactory.get_url(self.resource)
        )
        self.assertEqual(response.data["delivery_problems"], [])


class DeliveryHealthQueriesTest(DeliveryHealthTest):
    def count_queries(self):
        with CaptureQueriesContext(connection) as queries:
            self.health()
        return len(queries)

    def add_offering(self, resources):
        fixture = fixtures.MarketplaceSiteAgentFixture()
        offering = fixture.offering
        offering.agent_configuration = {"backend_settings": QOS}
        offering.save()
        factories.AgentIdentityFactory(offering=offering, version="1.0.8")
        for _ in range(resources):
            marketplace_factories.ResourceFactory(
                offering=offering,
                project=fixture.project,
                state=marketplace_models.Resource.States.OK,
                paused=True,
                backend_metadata={"qos": "normal"},
            )

    def test_query_count_does_not_grow_with_offerings_or_resources(self):
        self.add_offering(1)
        baseline = self.count_queries()
        self.add_offering(5)
        self.add_offering(3)
        self.assertEqual(self.count_queries(), baseline)


class CheckSiteAgentDeliveryCommandTest(DeliveryHealthTest):
    def run_command(self):
        out = StringIO()
        try:
            call_command("check_site_agent_delivery", stdout=out)
        except SystemExit as exc:
            return exc.code, out.getvalue()
        return 0, out.getvalue()

    def test_prints_problems_and_exits_1(self):
        self.set_flags(PAUSED_ON, paused=True)
        self.report("normal")

        code, output = self.run_command()
        self.assertEqual(code, 1)
        self.assertIn("1 flags not applied", output)
        self.assertIn("acc_1", output)
        self.assertIn("expected paused", output)

    def test_refuses_an_offering_that_is_not_a_uuid(self):
        with self.assertRaisesMessage(CommandError, "Not an offering UUID: lp"):
            call_command("check_site_agent_delivery", offering="lp", stdout=StringIO())

    def test_exits_0_when_nothing_is_found(self):
        code, output = self.run_command()
        self.assertEqual(code, 0)
        self.assertIn("No delivery problems found.", output)


class DeliveryActionsReachTest(DeliveryHealthTest):
    def test_actions_reach_no_agent_without_a_queue(self):
        row = self.health()
        self.assertFalse(row["takes_resource_messages"])
        self.assertFalse(row["takes_sync_requests"])

    def test_an_agent_on_its_own_queue_takes_both(self):
        factories.make_agent_with_consumer(
            offering=self.offering,
            user=self.staff,
            rmq_username="agent",
            queue_created=True,
        )
        row = self.health()
        self.assertTrue(row["takes_resource_messages"])
        self.assertTrue(row["takes_sync_requests"])
