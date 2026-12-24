"""Switching a mail off on one call, and the mail about an award's conditions.

A mail a call switches off is recorded and not sent, on that call only, and
one switched off for the whole portal stays off. Whoever an award was
accepted under conditions by is told them together with the applicant, once
the award may be known.
"""

import ast
import pathlib

from django.core import mail
from django.test import override_settings
from django.utils import timezone
from rest_framework import status, test

from waldur_core.core.tests.helpers import enable_notifications
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event, NotificationDelivery
from waldur_core.permissions.fixtures import OfferingRole
from waldur_core.structure.notifications import ProposalSection
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    call_transfer,
    models,
    notification_overrides,
    tasks,
    utils,
    workflow_description,
    workflow_diff,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    CallStates,
    ContributionOutcomes,
    OutcomeSets,
    RequestedOfferingStates,
    ResultsPublication,
    StepContributionStatuses,
    TransitionModes,
    WorkflowStepInstanceStatuses,
    WorkflowStepOutcomes,
)
from waldur_mastermind.proposal.tests import factories, fixtures
from waldur_mastermind.proposal.tests.test_awarded_resources import (
    AwardedResourcesBase,
)

WITHDRAWN = "proposal.proposal_withdrawn"
CONDITIONS = "proposal.award_conditions"


def proposal_notifications():
    return {
        name
        for name in vars(ProposalSection)
        if hasattr(getattr(ProposalSection, name), "context_model")
    }


# The mails of the proposals a call neither words nor switches off, and why.
NOT_OF_ONE_CALL = {
    "offering_team_digest": "One digest covers the work of several calls.",
    "proposal_manager_message": "Written and sent by a call manager by hand.",
}


class CatalogueTest(test.APITestCase):
    def test_every_mail_is_switched_by_a_call_or_left_out_for_a_reason(self):
        switchable = {t.mail_type for t in notification_overrides.switchable_types()}
        excluded = {
            **NOT_OF_ONE_CALL,
            **notification_overrides.NOT_SWITCHABLE,
        }
        self.assertFalse(switchable & set(excluded))
        self.assertEqual(switchable | set(excluded), proposal_notifications())

    def test_only_mail_no_call_switches_off_goes_past_deliver(self):
        """``deliver`` alone reads the call's switch."""
        tree = ast.parse(pathlib.Path(tasks.__file__).read_text())
        sent = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "broadcast_mail"
            ):
                event = node.args[1]
                sent.add(event.value if isinstance(event, ast.Constant) else "deliver")
        self.assertEqual(sent, {"deliver", *NOT_OF_ONE_CALL})

    def test_every_mail_about_a_call_names_it(self):
        """Without its call a mail is sent whatever the call switched off."""
        tree = ast.parse(pathlib.Path(tasks.__file__).read_text())
        nameless = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "id", "") == "Mail"
            and "call" not in {keyword.arg for keyword in node.keywords}
        ]
        self.assertEqual(nameless, [])

    def test_the_portals_wording_of_every_mail_is_a_valid_start(self):
        for definition in notification_overrides.MAIL_TYPES:
            with self.subTest(mail_type=definition.key):
                sources = notification_overrides.portal_sources(definition)
                notification_overrides.validate(definition, **sources)


class SettingsBase(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.call = self.fixture.call
        self.manager = self.fixture.call_manager

    def url(self, call=None):
        return factories.CallFactory.get_protected_url(
            call or self.call, "notification_settings"
        )

    def put(self, is_enabled, mail_type="proposal_withdrawn", user=None, call=None):
        self.client.force_authenticate(user or self.manager)
        return self.client.put(
            self.url(call),
            {"mail_type": mail_type, "is_enabled": is_enabled},
            format="json",
        )

    def switch_off(self, mail_type="proposal_withdrawn"):
        models.CallNotificationSetting.objects.create(
            call=self.call, mail_type=mail_type, is_enabled=False
        )

    def row(self, mail_type="proposal_withdrawn"):
        self.client.force_authenticate(self.manager)
        rows = self.client.get(self.url()).data
        return next(row for row in rows if row["mail_type"] == mail_type)

    def withdraw(self, proposal=None):
        tasks.notify_call_managers_about_withdrawn_proposal(
            (proposal or self.proposal).uuid.hex, self.manager.uuid.hex
        )


class SettingsApiTest(SettingsBase):
    def test_a_mail_is_on_until_the_call_switches_it_off(self):
        enable_notifications(WITHDRAWN)
        row = self.row()
        self.assertTrue(row["is_enabled"])
        self.assertTrue(row["enabled_by_portal"])
        self.assertIsNone(row["updated_by_name"])

        response = self.put(False)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(response.data["is_enabled"])
        row = self.row()
        self.assertFalse(row["is_enabled"])
        self.assertTrue(row["enabled_by_portal"])
        self.assertEqual(row["updated_by_name"], self.manager.full_name)

        self.put(True)
        self.assertTrue(self.row()["is_enabled"])
        self.assertEqual(models.CallNotificationSetting.objects.count(), 1)

    def test_it_says_when_the_portal_has_the_mail_off(self):
        row = self.row()
        self.assertTrue(row["is_enabled"])
        self.assertFalse(row["enabled_by_portal"])

    def test_step_mail_and_unknown_mail_are_refused(self):
        for mail_type in (
            "workflow_step_event",
            "proposal_manager_message",
            "offering_team_digest",
            "password_reset",
        ):
            with self.subTest(mail_type=mail_type):
                response = self.put(False, mail_type)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.CallNotificationSetting.objects.exists())

    def test_an_archived_call_is_read_only(self):
        self.call.state = CallStates.ARCHIVED
        self.call.save()
        self.assertEqual(self.put(False).status_code, status.HTTP_409_CONFLICT)
        self.assertFalse(models.CallNotificationSetting.objects.exists())
        self.assertTrue(self.row()["is_enabled"])

    def test_staff_switch_it_and_nobody_outside_the_call_does(self):
        staff = structure_factories.UserFactory(is_staff=True)
        self.assertEqual(self.put(False, user=staff).status_code, 200)
        stranger = fixtures.ProposalFixture().call_manager
        for user in (
            stranger,
            self.fixture.panel_member,
            self.fixture.proposal_creator,
            structure_factories.UserFactory(is_support=True),
        ):
            with self.subTest(user=user):
                self.assertIn(self.put(True, user=user).status_code, (403, 404))
        for user in (
            stranger,
            self.fixture.panel_member,
            self.fixture.proposal_creator,
        ):
            with self.subTest(reader=user):
                self.client.force_authenticate(user)
                self.assertIn(self.client.get(self.url()).status_code, (403, 404))
        self.assertFalse(self.row()["is_enabled"])


class SwitchedOffMailTest(SettingsBase):
    def setUp(self):
        super().setUp()
        enable_notifications(WITHDRAWN)

    def test_it_is_recorded_and_not_sent(self):
        self.withdraw()
        self.assertEqual(len(mail.outbox), 1)
        mail.outbox.clear()
        NotificationDelivery.objects.all().delete()

        self.switch_off()
        self.withdraw()
        self.assertEqual(mail.outbox, [])
        self.assertEqual(
            set(NotificationDelivery.objects.values_list("status", flat=True)),
            {NotificationDelivery.Status.DISABLED},
        )

    def test_another_call_still_sends_it(self):
        self.switch_off()
        other = fixtures.ProposalFixture()
        self.assertTrue(other.call_manager)
        self.withdraw(other.proposal)
        self.assertEqual(len(mail.outbox), 1)

    def test_a_mail_the_portal_has_off_is_not_switched_on_by_the_call(self):
        enable_notifications(WITHDRAWN)
        tasks.notification_overrides.Notification.objects.filter(key=WITHDRAWN).update(
            enabled=False
        )
        self.put(True)
        self.withdraw()
        self.assertEqual(mail.outbox, [])

    def test_the_call_words_a_mail_it_could_not_before(self):
        models.CallNotificationOverride.objects.create(
            call=self.call,
            mail_type="proposal_withdrawn",
            subject="Gone: {{ proposal_name }}",
            body_text="By {{ withdrawn_by }}.",
        )
        self.withdraw()
        self.assertEqual(mail.outbox[0].subject, f"Gone: {self.proposal.name}")


class InvitationWordingTest(SettingsBase):
    def test_a_call_switches_the_invitation_off_but_does_not_word_it(self):
        definition = notification_overrides.get_type("reviewer_invitation")
        self.assertTrue(notification_overrides.is_switchable("reviewer_invitation"))
        self.assertFalse(notification_overrides.is_worded(definition))
        self.client.force_authenticate(self.manager)
        listed = self.client.get(
            factories.CallFactory.get_protected_url(
                self.call, "notification_mail_types"
            )
        ).data
        self.assertNotIn("reviewer_invitation", {row["mail_type"] for row in listed})
        models.CallNotificationOverride.objects.create(
            call=self.call,
            mail_type="reviewer_invitation",
            subject="Mine",
            body_text="Mine",
        )
        self.assertIsNone(
            notification_overrides.active_override(self.call.pk, definition)
        )


class SettingsTravelTest(SettingsBase):
    def setUp(self):
        super().setUp()
        self.switch_off()
        # Switched off and on again: as if it never was.
        models.CallNotificationSetting.objects.create(
            call=self.call, mail_type="proposal_cancelled", is_enabled=True
        )
        self.call.contact_email = "access@ju.example"
        self.call.save()
        factories.RequestedOfferingFactory(
            call=self.call, contact_email="centre@hpc.example"
        )
        self.staff = structure_factories.UserFactory(is_staff=True)

    def assertSwitchedOff(self, call, *mail_types):
        self.assertEqual(notification_overrides.switched_off(call), set(mail_types))

    def test_export_and_import(self):
        document, _warnings = call_transfer.export_call(self.call)
        self.assertEqual(
            document["notification_settings"],
            [{"mail_type": "proposal_withdrawn", "is_enabled": False}],
        )
        self.assertNotIn("access@ju.example", str(document))
        self.assertNotIn("centre@hpc.example", str(document))

        document["notification_settings"].append(
            {"mail_type": "workflow_step_event", "is_enabled": False}
        )
        # Not taken from a document that names them all the same.
        document["call"]["contact_email"] = "someone@else.example"
        self.client.force_authenticate(self.staff)
        response = self.client.post(
            factories.CallFactory.get_protected_list_url("import_call"),
            {"manager": self.fixture.manager.uuid.hex, "call_data": document},
            format="json",
        )
        self.assertIn(response.status_code, (200, 201), response.data)
        call = models.Call.objects.latest("id")
        self.assertSwitchedOff(call, "proposal_withdrawn")
        self.assertEqual(call.contact_email, "")
        self.assertIn("workflow_step_event", str(response.data["warnings"]))

    def test_a_copy_keeps_them(self):
        copy = utils.duplicate_call(self.call, "Copy", self.staff)
        self.assertSwitchedOff(copy, "proposal_withdrawn")
        self.assertEqual(copy.contact_email, "access@ju.example")

    def test_the_description_and_the_diff_tell(self):
        document, _warnings = call_transfer.export_call(self.call)
        described = workflow_description.describe(document)
        rows = {row["event"]: row for row in described["notifications"]["always_sent"]}
        self.assertEqual(
            rows["proposal_withdrawn"]["switched_off"], ["proposal_withdrawn"]
        )
        self.assertEqual(rows["proposal_cancelled"]["switched_off"], [])
        earlier = {**document}
        earlier.pop("notification_settings")
        changes = workflow_diff.diff(earlier, document)["call"]
        self.assertEqual(
            [(c["field"], c["old"], c["new"]) for c in changes],
            [("notification_settings.proposal_withdrawn", True, False)],
        )


class ContactEmailTest(SettingsBase):
    def setUp(self):
        super().setUp()
        self.offering = factories.RequestedOfferingFactory(
            call=self.call, state=RequestedOfferingStates.ACCEPTED
        )

    def set_offering(self, value, user=None):
        self.client.force_authenticate(user or self.manager)
        base = factories.CallFactory.get_protected_url(self.call, "offerings")
        return self.client.post(
            f"{base}{self.offering.uuid.hex}/contact_email/",
            {"contact_email": value},
            format="json",
        )

    def test_the_contact_of_an_accepted_offering_is_set_and_emptied(self):
        response = self.set_offering("centre@hpc.example")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["contact_email"], "centre@hpc.example")
        self.assertEqual(self.set_offering("not an address").status_code, 400)
        self.assertEqual(
            self.set_offering("a@b.example\nBcc: x@y.example").status_code, 400
        )
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.contact_email, "centre@hpc.example")
        self.assertEqual(self.set_offering("").status_code, 200)
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.contact_email, "")

    def test_a_change_is_logged(self):
        self.client.force_authenticate(self.manager)
        response = self.client.patch(
            factories.CallFactory.get_protected_url(self.call),
            {"contact_email": "office@ju.example"},
        )
        self.assertEqual(response.status_code, 200, response.data)
        event = Event.objects.get(event_type=EventType.CALL_CONTACT_CHANGED)
        self.assertIn("office@ju.example", event.message)

    def test_who_may_set_it(self):
        for user in (
            fixtures.ProposalFixture().call_manager,
            self.fixture.proposal_creator,
            self.fixture.panel_member,
        ):
            with self.subTest(user=user):
                self.assertIn(
                    self.set_offering("x@y.example", user).status_code, (403, 404)
                )
        self.call.state = CallStates.ARCHIVED
        self.call.save()
        self.assertEqual(self.set_offering("x@y.example").status_code, 409)

    def test_the_public_call_shows_neither_address(self):
        self.call.contact_email = "access@ju.example"
        self.call.state = CallStates.ACTIVE
        self.call.save()
        self.set_offering("centre@hpc.example")
        self.client.force_authenticate(structure_factories.UserFactory())
        response = self.client.get(factories.CallFactory.get_public_url(self.call))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("access@ju.example", str(response.data))
        self.assertNotIn("centre@hpc.example", str(response.data))


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
class AwardConditionsTest(AwardedResourcesBase):
    def setUp(self):
        super().setUp()
        enable_notifications(CONDITIONS)
        self.call.contact_email = "access@ju.example"
        self.call.save()
        self.requested_offering.contact_email = "centre@hpc.example"
        self.requested_offering.save()
        self.assessment = self.assessment_step("technical_assessment")

    def assessment_step(self, key, **extra):
        call_step = factories.CallWorkflowStepFactory(
            call=self.call,
            step=key,
            contributor_source="requested_offering_team",
            outcome_set=OutcomeSets.PER_OFFERING,
            **{"applicant_visible": True, **extra},
        )
        return factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal,
            call_step=call_step,
            step=key,
            status=WorkflowStepInstanceStatuses.COMPLETED,
            completed_at=timezone.now(),
            order=self.admin_instance.order,
        )

    def assess(
        self,
        requested_offering=None,
        outcome=ContributionOutcomes.CONDITIONALLY_ACCEPTED,
        conditions="Port the code to GPUs.",
        instance=None,
        **extra,
    ):
        return factories.StepContributionFactory(
            proposal_step=instance or self.assessment,
            requested_offering=requested_offering or self.requested_offering,
            status=StepContributionStatuses.SUBMITTED,
            outcome=outcome,
            conditions=conditions,
            **extra,
        )

    def request_other(self):
        factories.RequestedResourceFactory(
            proposal=self.proposal,
            requested_offering=self.other_requested_offering,
            resource=None,
            limits={"cpu": 10},
            attributes={"name": "other"},
        )

    def award(self, outcome=WorkflowStepOutcomes.APPROVED):
        self._start_allocation()
        self.assertEqual(mail.outbox, [])
        with self.captureOnCommitCallbacks(execute=True):
            self._decide(outcome=outcome)

    def test_applicant_and_centre_are_told_together_and_the_office_copied(self):
        self.assess()
        self.award()
        (sent,) = mail.outbox
        self.assertEqual(
            sent.to, [self.proposal.created_by.email, "centre@hpc.example"]
        )
        self.assertEqual(sent.cc, ["access@ju.example"])
        self.assertIn("Port the code to GPUs.", sent.body)
        self.assertIn(self.offering.name, sent.subject)
        self.assertIn("centre@hpc.example", sent.body)

    def test_one_mail_per_offering_accepted_conditionally(self):
        self.request_other()
        self.assess()
        self.assess(self.other_requested_offering, conditions="Train the team.")
        self.award()
        self.assertEqual(len(mail.outbox), 2)
        for sent in mail.outbox:
            self.assertNotEqual(
                "Port the code" in sent.body, "Train the team." in sent.body
            )

    def test_without_a_contact_the_offerings_managers_are_told(self):
        self.requested_offering.contact_email = ""
        self.requested_offering.save()
        self.call.contact_email = ""
        self.call.save()
        manager = structure_factories.UserFactory()
        self.offering.add_user(manager, OfferingRole.MANAGER)
        self.assess()
        self.award()
        (sent,) = mail.outbox
        self.assertEqual(sent.to, [self.proposal.created_by.email, manager.email])
        self.assertEqual(sent.cc, [])

    def test_nothing_is_sent_without_conditions(self):
        self.assess(outcome=ContributionOutcomes.ACCEPTED, conditions="")
        self.award()
        self.assertEqual(mail.outbox, [])

    def test_nothing_is_sent_when_the_proposal_is_not_awarded(self):
        self.assess()
        self.award(outcome=WorkflowStepOutcomes.DECLINED)
        self.assertEqual(mail.outbox, [])

    def test_an_offering_not_awarded_is_left_out(self):
        self.assess(self.other_requested_offering)
        self.award()
        self.assertEqual(mail.outbox, [])

    def test_a_withdrawn_assessment_sets_no_condition(self):
        contribution = self.assess()
        contribution.status = StepContributionStatuses.WITHDRAWN
        contribution.save()
        self.award()
        self.assertEqual(mail.outbox, [])

    def test_an_additional_assessment_not_picked_sets_no_condition(self):
        self.assess(outcome=ContributionOutcomes.ACCEPTED, conditions="")
        self.assess(is_additional=True)
        self.award()
        self.assertEqual(mail.outbox, [])

    def test_the_conditions_are_those_of_the_picked_assessment(self):
        self.assess(conditions="Not the one that stands.")
        self.assess(is_additional=True, is_picked=True)
        self.award()
        (sent,) = mail.outbox
        self.assertIn("Port the code to GPUs.", sent.body)
        self.assertNotIn("Not the one that stands.", sent.body)

    def test_a_later_step_accepting_outright_settles_the_conditions(self):
        self.assess()
        utils.prefill_awarded_resources(self.proposal)
        self.assertEqual(len(tasks.award_conditions_mails(self.proposal)), 1)
        self.assess_again(stage=9)
        self.assertEqual(tasks.award_conditions_mails(self.proposal), [])

    def assess_again(self, stage):
        utils.prefill_awarded_resources(self.proposal)
        beside = self.assessment_step("emulation_assessment")
        models.ProposalWorkflowStepInstance.objects.filter(
            pk=self.assessment.pk
        ).update(stage=8)
        beside.stage = stage
        beside.order += 1
        beside.save()
        self.assess(
            outcome=ContributionOutcomes.ACCEPTED, conditions="", instance=beside
        )

    def test_a_step_beside_it_accepting_outright_settles_nothing(self):
        self.assess()
        self.assess_again(stage=8)
        self.assertEqual(len(tasks.award_conditions_mails(self.proposal)), 1)

    def test_conditions_of_an_internal_step_stay_with_the_call_team(self):
        self.assessment.call_step.applicant_visible = False
        self.assessment.call_step.save()
        self.assess()
        self.award()
        self.assertEqual(mail.outbox, [])

    def show_decision(self, visible, transition_mode=TransitionModes.MANUAL):
        self.call.workflow_steps.filter(is_allocation_decision=True).update(
            applicant_visible=visible, transition_mode=transition_mode
        )

    def test_a_parked_decision_the_applicant_does_not_see_is_not_told(self):
        self.show_decision(False)
        self.assess()
        self.award()
        self.assertEqual(mail.outbox, [])
        self.proposal.refresh_from_db()
        with self.captureOnCommitCallbacks(execute=True):
            workflow_service.advance_step(self.proposal, self.fixture.staff)
        self.assertEqual(len(mail.outbox), 1)

    def test_a_decision_the_applicant_sees_is_told_once(self):
        self.show_decision(True)
        self.assess()
        self.award()
        self.assertEqual(len(mail.outbox), 1)
        self.proposal.refresh_from_db()
        with self.captureOnCommitCallbacks(execute=True):
            workflow_service.advance_step(self.proposal, self.fixture.staff)
        self.assertEqual(len(mail.outbox), 1)

    def test_the_call_switches_it_off(self):
        models.CallNotificationSetting.objects.create(
            call=self.call, mail_type="award_conditions", is_enabled=False
        )
        self.assess()
        self.award()
        self.assertEqual(mail.outbox, [])

    def test_a_held_decision_tells_nothing_until_it_is_released(self):
        self.call.publish_results = ResultsPublication.WITH_ROUND
        self.call.save()
        self.assess()
        self.award()
        self.assertTrue(self.proposal.decision_held)
        self.assertEqual(mail.outbox, [])
        with self.captureOnCommitCallbacks(execute=True):
            workflow_service.release_held_decision(self.proposal)
        self.assertEqual(len(mail.outbox), 1)
