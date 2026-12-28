"""The infosystem's messages in the portal's language: German when the
request asks for it, English otherwise, and English always in what is sent
to a DR service."""

from typing import Any, cast

from django.test import SimpleTestCase
from django.utils import translation
from rest_framework import status, test

from waldur_mastermind.infosystem import bindings, dependencies, enums, models
from waldur_mastermind.infosystem.drim import plan
from waldur_mastermind.marketplace.enums import BillingTypes

from . import factories, test_drim_recovery, test_suggestions
from .test_drim_operation_steps import RECOVER, gate, lab_with_roles
from .test_drim_recovery import descriptor

# The test classes of other modules are referred to through their modules,
# so that their tests are not collected here again.


def deactivate_after(case):
    """A request with Accept-Language activates its language for the thread
    and leaves it active: the next test would see German."""
    case.addCleanup(translation.deactivate)


P = enums.DRGatePositions


def titles(result):
    return {row["key"]: row["title"] for row in result["rows"]}


class PlanTranslationTest(SimpleTestCase):
    def derive(self):
        slow = gate(position=P.BEFORE_HANDOVER, title="Sign-off")
        return plan.derive(RECOVER, lab_with_roles(), [slow], descriptor(), 600)

    def test_english_by_default(self):
        result = self.derive()
        self.assertEqual(titles(result)["transfer"], "Transfer the package")
        self.assertEqual(titles(result)["boot-1"], "Boot level 1")
        [finding] = result["findings"]
        self.assertTrue(finding["message"].startswith("The steps alone take about "))
        self.assertTrue(finding["message"].endswith("more than the RTO of 10m."))

    def test_steps_slots_and_findings_in_german(self):
        with translation.override("de"):
            result = self.derive()
        self.assertEqual(titles(result)["transfer"], "Paket übertragen")
        self.assertEqual(titles(result)["boot-1"], "Startebene 1")
        self.assertEqual(titles(result)["handover"], "Übergabe")
        labels = [slot["label"] for slot in result["slots"]]
        self.assertIn("Vor der Übertragung", labels)
        self.assertIn("Vor Startebene 2 (app-1, app-2)", labels)
        [finding] = result["findings"]
        self.assertEqual(finding["code"], enums.DRPlanFindingCodes.OVER_RTO)
        self.assertTrue(finding["message"].startswith("Allein die Schritte dauern"))
        self.assertTrue(finding["message"].endswith("länger als die RTO von 10m."))

    def test_stored_reasons_are_shown_in_the_active_language(self):
        with translation.override("de"):
            self.assertEqual(
                bindings.reason_text(bindings.UNBOUND_BY_USER),
                "von einem Benutzer gelöst",
            )
            self.assertEqual(
                dependencies.detail_text({"reason": dependencies.BROAD_REASON}),
                {
                    "reason": "Regel lässt das gesamte Subnetz bzw. den gesamten Bereich zu"
                },
            )
            # A value the module did not write is left as it is.
            self.assertEqual(bindings.reason_text("by hand"), "by hand")
        self.assertEqual(
            bindings.reason_text(bindings.UNBOUND_BY_USER), "unbound by user"
        )


class PlanApiTranslationTest(test_drim_recovery.RecoverBase):
    def setUp(self):
        super().setUp()
        deactivate_after(self)

    def test_the_plan_follows_accept_language(self):
        approval = self.gate(position=P.BEFORE_TRANSFER, approvals_required=3)
        self.client.force_authenticate(self.manager)
        response = self.client.get(
            self.environment_url("dr_plan"), HTTP_ACCEPT_LANGUAGE="de"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        rows = {row["key"]: row["title"] for row in response.data["rows"]}
        self.assertEqual(rows["restore"], "Datenträger wiederherstellen")
        [finding] = response.data["findings"]
        self.assertEqual(finding["code"], enums.DRPlanFindingCodes.NO_APPROVER)
        self.assertEqual(
            finding["message"],
            f"Freigabepunkt {approval.title} benötigt 3 verschiedene "
            "DR-Freigabeberechtigte; das Informationssystem hat 2, und wer die "
            "Operation anfordert, zählt nicht.",
        )

    def test_the_manifest_a_german_request_sends_stays_english(self):
        self.gate(position=P.BEFORE_TRANSFER, approvals_required=1)
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            self.environment_url("dr_operation"),
            {"operation": "recover"},
            format="json",
            HTTP_ACCEPT_LANGUAGE="de",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        operation = models.DROperation.objects.get(uuid=response.data["uuid"])
        self.assertIn(
            "Approval by 1 DR approver, before the transfer of a recovery.",
            operation.manifest["metadata"]["runbook"],
        )

    def test_a_refusal_follows_accept_language(self):
        self.policy.profiles.clear()
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            self.environment_url("dr_operation"),
            {"operation": "recover"},
            format="json",
            HTTP_ACCEPT_LANGUAGE="de",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["profiles"],
            "Eine Wiederherstellung benötigt ein Ziel: Die DR-Richtlinie nennt "
            "kein Profil.",
        )


class SuggestionTranslationTest(test.APITestCase):
    # Set by the borrowed setUp.
    environment: Any
    small: Any

    def setUp(self):
        # SuggestionsTest's freeze_time wraps its setUp to freeze the clock
        # and its tearDown to release it: borrowing one needs the other, or
        # every later test in the process runs on 2026-12-10.
        test_suggestions.SuggestionsTest.setUp(cast(Any, self))
        self.addCleanup(test_suggestions.SuggestionsTest.tearDown, self)
        deactivate_after(self)

    _offering: Any = test_suggestions.SuggestionsTest._offering
    _plan: Any = test_suggestions.SuggestionsTest._plan
    _component: Any = test_suggestions.SuggestionsTest._component
    _resource: Any = test_suggestions.SuggestionsTest._resource

    def test_a_suggestion_in_german(self):
        harku = self._offering("Harku", site="EE03")
        self._plan(harku, "Small", [("vm", BillingTypes.FIXED, "12")])
        self._component("db")
        self._resource("db-1", self.small)
        response = self.client.get(
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + "suggestions/",
            HTTP_ACCEPT_LANGUAGE="de",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        [suggestion] = [item for item in response.data if item["kind"] == "redundancy"]
        self.assertEqual(
            suggestion["title"], "db hat keine Kopie an einem anderen Standort"
        )
        self.assertEqual(
            suggestion["detail"], "Eine Kopie von db-1 auf Harku hinzufügen"
        )
        self.assertEqual(suggestion["changes"][0]["name"], "db-1 (Kopie)")
