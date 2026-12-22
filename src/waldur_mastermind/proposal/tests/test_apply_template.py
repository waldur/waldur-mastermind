"""Replacing a call's workflow with a call template's."""

import datetime

from django.utils import timezone
from rest_framework import status, test

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.enums import ChecklistTypes
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    call_templates,
    call_transfer,
    models,
    notification_overrides,
    workflow_versions,
)
from waldur_mastermind.proposal.enums import (
    AllocationTimes,
    CallStates,
    EvaluationStart,
)
from waldur_mastermind.proposal.tests import factories, fixtures

Reasons = models.WorkflowVersion.Reasons
WORKFLOW_SECTIONS = ("proposal_roles", "workflow_steps", "checklists")


def make_template(name="rapid_access", document=None, **kwargs):
    values = {
        "name": name,
        "document": document or call_templates.load(name),
        "schema_version": 3,
        "is_published": True,
        **kwargs,
    }
    template = models.CallTemplate.objects.create(**values)
    workflow_versions.record(template)
    return template


def workflow_of(call):
    document = workflow_versions.call_document(call)
    return {section: document[section] for section in WORKFLOW_SECTIONS}


class ApplyTemplateTestCase(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.manager = self.fixture.manager
        self.user = self.fixture.call_organizer_user
        self.call = self.create_call()
        self.client.force_authenticate(self.user)

    def create_call(self, **kwargs):
        return factories.CallFactory(
            manager=self.manager, **{"state": CallStates.DRAFT, **kwargs}
        )

    def apply(self, template, call=None, **data):
        return self.client.post(
            factories.CallFactory.get_protected_url(
                call or self.call, "apply_template"
            ),
            {"template": template.uuid.hex, **data},
            format="json",
        )

    def assert_applied(self, response):
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.call.refresh_from_db()

    def assert_refused(self, response, text):
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn(text, str(response.data))


class WorkflowTest(ApplyTemplateTestCase):
    def test_every_template_gives_the_workflow_importing_it_gives(self):
        for name in call_templates.names():
            with self.subTest(template=name):
                template = make_template(name)
                imported, _, _ = call_transfer.import_call(
                    template.document, self.manager, self.fixture.staff, name="New"
                )
                call = self.create_call()
                # Settings a template may leave out must not carry over.
                call.workflow_steps.update(duration_in_days=77, blind_review=True)
                models.CallProposalRole.objects.create(
                    call=call, key="old_role", name="Old role"
                )
                # A user each: applying is throttled per user.
                self.client.force_authenticate(
                    structure_factories.UserFactory(is_staff=True)
                )
                response = self.apply(template, call, set_evaluation_start=True)
                self.assertEqual(
                    response.status_code, status.HTTP_200_OK, response.data
                )
                self.assertEqual(response.data["warnings"], [])
                self.assertEqual(workflow_of(call), workflow_of(imported))

    def test_applying_twice_leaves_no_copies_of_the_forms(self):
        template = make_template("rapid_access")
        self.assert_applied(self.apply(template))
        forms = set(self.call.owned_forms.values_list("checklist__name", flat=True))
        self.assertTrue(forms)
        before = checklist_models.Checklist.objects.count()
        workflow = workflow_of(self.call)
        self.assert_applied(self.apply(template))
        self.assertEqual(checklist_models.Checklist.objects.count(), before)
        self.assertEqual(
            set(self.call.owned_forms.values_list("checklist__name", flat=True)), forms
        )
        self.assertEqual(workflow_of(self.call), workflow)

    def test_the_rest_of_the_call_stays(self):
        form = checklist_models.Checklist.objects.create(
            name="Application", checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE
        )
        self.call.compliance_checklist = form
        self.call.review_score_max = 7
        self.call.save()
        call_round = factories.RoundFactory(call=self.call)
        offering = factories.RequestedOfferingFactory(call=self.call)
        name = self.call.name
        response = self.apply(make_template())
        self.assert_applied(response)
        self.assertEqual(self.call.name, name)
        self.assertEqual(self.call.compliance_checklist, form)
        self.assertEqual(self.call.review_score_max, 7)
        self.assertEqual(self.call.round_set.get(), call_round)
        self.assertEqual(self.call.requestedoffering_set.get(), offering)
        settings = {c["field"]: c for c in response.data["settings"]}
        self.assertIn("review_score_max", settings)
        self.assertEqual(settings["budget_enforcement"]["old"], "hard")
        self.assertEqual(settings["budget_enforcement"]["new"], "soft")
        self.assertNotIn("name", settings)
        self.assertNotIn("description", settings)

    def test_step_wording_is_the_templates_and_call_wording_stays(self):
        template = make_template()
        # A step both have.
        key = "allocation_decision"
        mail = {"mail_type": notification_overrides.STEP_EVENT_MAIL}
        variant = next(
            d.variant
            for d in notification_overrides.MAIL_TYPES
            if d.mail_type == mail["mail_type"]
        )
        mail["variant"] = variant
        for subject, step in (
            ("Our call", None),
            ("Our step", self.call.workflow_steps.get(key=key)),
        ):
            models.CallNotificationOverride.objects.create(
                call=self.call,
                workflow_step=step,
                subject=subject,
                body_text="Text",
                **mail,
            )
        template.document["notification_overrides"] = [
            {**mail, "subject": "Its call", "body_text": "Text", "step": None},
            {**mail, "subject": "Its step", "body_text": "Text", "step": key},
        ]
        template.save()
        response = self.apply(template)
        self.assert_applied(response)
        self.assertEqual(response.data["warnings"], [])
        self.assertCountEqual(
            self.call.notification_overrides.values_list(
                "subject", "workflow_step__key"
            ),
            [("Our call", None), ("Its step", key)],
        )


class RoundDatesTest(ApplyTemplateTestCase):
    def test_dates_stay_for_steps_the_template_has_and_others_are_reported(self):
        call_round = factories.RoundFactory(call=self.call)
        template = make_template()
        keys = {s["key"] for s in template.document["workflow_steps"]}
        kept = self.call.workflow_steps.filter(key__in=keys).first()
        lost = self.call.workflow_steps.exclude(key__in=keys).first()
        due_at = timezone.now() + datetime.timedelta(days=40)
        kept_step = models.RoundStep.objects.create(
            round=call_round, call_step=kept, due_at=due_at
        )
        models.RoundStep.objects.create(
            round=call_round, call_step=lost, duration_in_days=3
        )
        response = self.apply(template)
        self.assert_applied(response)
        round_step = call_round.steps.get()
        self.assertEqual(round_step.uuid, kept_step.uuid)
        self.assertEqual(round_step.due_at, due_at)
        self.assertEqual(round_step.call_step.key, kept.key)
        self.assertEqual(round_step.call_step.call, self.call)
        self.assertEqual(len(response.data["warnings"]), 1)
        self.assertIn(lost.name, response.data["warnings"][0])
        self.assertTrue(
            response.data["warnings"][0].startswith(f"{call_round.name} had its own")
        )


class OldFormsTest(ApplyTemplateTestCase):
    def setUp(self):
        super().setUp()
        self.form = checklist_models.Checklist.objects.create(
            name="Old form",
            checklist_type=ChecklistTypes.WORKFLOW_STEP,
            organization=self.manager.customer,
        )
        self.step = self.call.workflow_steps.first()
        self.step.checklist = self.form
        self.step.save()

    def own(self):
        models.CallOwnedForm.objects.create(call=self.call, checklist=self.form)

    def form_exists(self):
        return checklist_models.Checklist.objects.filter(pk=self.form.pk).exists()

    def test_an_own_unused_form_is_deleted(self):
        self.own()
        self.assert_applied(self.apply(make_template()))
        self.assertFalse(self.form_exists())

    def test_a_shared_form_stays(self):
        self.assert_applied(self.apply(make_template()))
        self.assertTrue(self.form_exists())

    def test_an_own_form_another_call_uses_stays(self):
        self.own()
        self.create_call().workflow_steps.filter(key=self.step.key).update(
            checklist=self.form
        )
        self.assert_applied(self.apply(make_template()))
        self.assertTrue(self.form_exists())

    def test_an_own_form_with_answers_stays(self):
        self.own()
        checklist_models.ChecklistCompletion.objects.create(
            scope=self.step, checklist=self.form
        )
        self.assert_applied(self.apply(make_template()))
        self.assertTrue(self.form_exists())


class EvaluationStartTest(ApplyTemplateTestCase):
    def setUp(self):
        super().setUp()
        # Its panel meeting runs once per round.
        self.template = make_template("single_panel_review")

    def test_refused_until_the_change_is_agreed_to(self):
        workflow = workflow_of(self.call)
        response = self.apply(self.template)
        self.assert_refused(response, "cut-off")
        self.assertIn("set_evaluation_start", response.data)
        self.call.refresh_from_db()
        self.assertIsNone(self.call.template)
        self.assertEqual(self.call.evaluation_start, EvaluationStart.ON_SUBMISSION)
        self.assertEqual(workflow_of(self.call), workflow)

    def test_changed_when_agreed_to(self):
        response = self.apply(self.template, set_evaluation_start=True)
        self.assert_applied(response)
        self.assertTrue(response.data["evaluation_start_changed"])
        self.assertEqual(self.call.evaluation_start, EvaluationStart.AT_CUTOFF)

    def test_a_call_starting_at_the_cutoff_needs_no_agreement(self):
        self.call.evaluation_start = EvaluationStart.AT_CUTOFF
        self.call.save()
        response = self.apply(self.template)
        self.assert_applied(response)
        self.assertFalse(response.data["evaluation_start_changed"])

    def test_never_changed_for_a_template_that_does_not_need_it(self):
        response = self.apply(make_template(), set_evaluation_start=True)
        self.assert_applied(response)
        self.assertFalse(response.data["evaluation_start_changed"])
        self.assertEqual(self.call.evaluation_start, EvaluationStart.ON_SUBMISSION)

    def test_refused_with_a_round_without_a_cutoff(self):
        factories.RoundFactory(call=self.call, cutoff_time=None)
        response = self.apply(self.template, set_evaluation_start=True)
        self.assert_refused(response, "round without one")
        self.call.refresh_from_db()
        self.assertEqual(self.call.evaluation_start, EvaluationStart.ON_SUBMISSION)

    def test_an_open_ended_round_refuses_allocation_on_a_fixed_date(self):
        factories.RoundFactory(call=self.call, cutoff_time=None)
        template = make_template()
        for step in template.document["workflow_steps"]:
            if step.get("is_allocation_decision"):
                step["allocation_time"] = AllocationTimes.FIXED_DATE
        template.save()
        self.assert_refused(self.apply(template), "fixed date")


class RefusalTest(ApplyTemplateTestCase):
    def test_refused_once_the_call_has_a_draft(self):
        factories.ProposalFactory(round=factories.RoundFactory(call=self.call))
        self.assert_refused(self.apply(make_template()), "already has proposals")

    def test_refused_on_an_archived_call(self):
        self.call.state = CallStates.ARCHIVED
        self.call.save()
        self.assert_refused(self.apply(make_template()), "archived")

    def test_an_active_call_that_could_not_run_is_refused(self):
        self.call.state = CallStates.ACTIVE
        self.call.save()
        template = make_template()
        for step in template.document["workflow_steps"]:
            if step.get("is_allocation_decision"):
                step["is_allocation_decision"] = False
                step["decides_automatically"] = False
        template.save()
        workflow = workflow_of(self.call)
        self.assert_refused(self.apply(template), "The call is active")
        self.assertEqual(workflow_of(self.call), workflow)

    def test_the_refusal_names_the_steps_that_could_not_run(self):
        self.call.state = CallStates.ACTIVE
        self.call.save()
        template = make_template("regular_access")
        response = self.apply(template, set_evaluation_start=True)
        self.assert_refused(response, "The call is active")
        messages = [m for m in response.data["template"] if "panel chair" in m]
        names = [
            step["name"]
            for step in template.document["workflow_steps"]
            if any(m.startswith(f"{step['name']}: ") for m in messages)
        ]
        self.assertGreater(len(messages), 1)
        self.assertEqual(len(names), len(messages))

    def test_an_active_call_that_can_run_is_changed(self):
        call_round = factories.RoundFactory(call=self.call)
        factories.RequestedOfferingFactory(
            call=self.call, state=models.RequestedOffering.States.ACCEPTED
        )
        self.call.state = CallStates.ACTIVE
        self.call.save()
        self.assert_applied(self.apply(make_template()))
        self.assertEqual(self.call.state, CallStates.ACTIVE)
        self.assertEqual(self.call.round_set.get(), call_round)

    def test_who_may_apply(self):
        template = make_template()
        for user in (self.user, self.fixture.staff, self.fixture.call_manager):
            self.client.force_authenticate(user)
            call = self.fixture.call if user == self.fixture.call_manager else self.call
            response = self.apply(template, call)
            # The fixture's call has a proposal: past the permission check.
            self.assertIn(response.status_code, (200, 400), response.data)
        for user in (self.fixture.user, structure_factories.UserFactory()):
            self.client.force_authenticate(user)
            self.assertIn(self.apply(template).status_code, (403, 404))

    def test_only_staff_apply_an_unpublished_template(self):
        template = make_template(is_published=False)
        self.assert_refused(self.apply(template), "template")
        self.client.force_authenticate(self.fixture.staff)
        self.assert_applied(self.apply(template))


class VersionsTest(ApplyTemplateTestCase):
    def diff(self):
        response = self.client.get(
            factories.CallFactory.get_protected_url(self.call, "workflow-diff")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def test_the_call_is_compared_with_the_template_applied_last(self):
        first = make_template("rapid_access")
        response = self.client.post(
            factories.CallFactory.get_protected_list_url("import_call"),
            {"manager": self.manager.uuid.hex, "template": first.uuid.hex},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.call = models.Call.objects.get(uuid=response.data["call_uuid"])
        second = make_template("beamtime_rapid")
        response = self.apply(second)
        self.assert_applied(response)
        self.assertEqual(response.data["template_uuid"], second.uuid.hex)
        self.assertEqual((self.call.template, self.call.template_version), (second, 1))
        found = workflow_versions.baseline(self.call)
        self.assertEqual(found.reason, Reasons.APPLIED_TEMPLATE)
        self.assertEqual(found.document, second.document)
        self.assertEqual(found.created_by, self.user)
        diff = self.diff()
        self.assertEqual(diff["template"]["name"], second.name)
        self.assertEqual(diff["changes"]["steps"], [])
        self.assertEqual(diff["changes"]["proposal_roles"], [])
        self.assertEqual(diff["changes"]["forms"], [])

    def test_the_workflow_before_is_kept_as_a_version(self):
        self.call.refresh_from_db()
        before = workflow_versions.call_document(self.call)
        self.assert_applied(self.apply(make_template()))
        versions = list(workflow_versions.owner_versions(self.call))
        self.assertEqual(
            [v.reason for v in versions],
            [Reasons.IMPORTED, Reasons.APPLIED_TEMPLATE, Reasons.IMPORTED],
        )
        self.assertEqual(versions[0].document_hash, models.document_hash(before))
        self.assertEqual(
            versions[-1].document_hash,
            models.document_hash(workflow_versions.call_document(self.call)),
        )

    def test_a_template_equal_to_the_call_still_becomes_the_baseline(self):
        self.assert_applied(self.apply(make_template()))
        document = workflow_versions.call_document(self.call)
        template = make_template("own", document=document)
        self.assert_applied(self.apply(template))
        found = workflow_versions.baseline(self.call)
        self.assertEqual(found.reason, Reasons.APPLIED_TEMPLATE)
        self.assertEqual(found.document, template.document)
        self.assertEqual(self.diff()["changes"]["summary"]["behaviour"], 0)
