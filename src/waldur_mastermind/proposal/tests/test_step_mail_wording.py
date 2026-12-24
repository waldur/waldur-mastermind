"""A step's own wording of the step mail, the check of the names a wording
uses, mailing a preview to oneself, and copying a call's wording.

The call words its step mail once for every step; a step may word it for
itself, sent in place of the call's for that step only.
"""

from django.core import mail
from django.test import override_settings
from django.utils import timezone
from rest_framework import status, test

from waldur_core.core.models import Notification
from waldur_core.core.tests.helpers import ApiTestCaseHost, present
from waldur_core.permissions.fixtures import CallRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    call_transfer,
    models,
    notification_overrides,
    tasks,
    utils,
    workflow_description,
    workflow_versions,
)
from waldur_mastermind.proposal.enums import (
    NotificationRuleRecipients,
    NotificationRuleTriggers,
)
from waldur_mastermind.proposal.tests import factories, fixtures
from waldur_mastermind.proposal.tests.test_step_event_mail_visibility import REASON
from waldur_mastermind.proposal.tests.test_step_inputs import StepInputsTestMixin
from waldur_mastermind.proposal.tests.test_workflow_dry_run import DryRunMixin

APPLICANT = notification_overrides.STEP_EVENT_APPLICANT
CALL_TEAM = notification_overrides.STEP_EVENT_CALL_TEAM


def check(definition, body, subject="Subject"):
    notification_overrides.validate(definition, subject, body, "")


class VariableCheckTest(test.APITestCase):
    def assertUnknown(self, body, *names, definition=CALL_TEAM):
        with self.assertRaises(notification_overrides.OverrideError) as caught:
            check(definition, body)
        message = caught.exception.errors["body_text"][0]
        for name in names:
            self.assertIn(name, message)

    def test_a_misspelt_name_is_refused(self):
        self.assertUnknown("Dear {{ propsal_name }}", "propsal_name")

    def test_a_name_in_a_branch_the_example_never_takes_is_refused(self):
        self.assertUnknown(
            '{% if trigger == "step_expired" %}{{ stp_name }}{% endif %}', "stp_name"
        )

    def test_names_in_conditions_loops_and_filter_arguments_are_checked(self):
        self.assertUnknown("{% if not nothing_here %}x{% endif %}", "nothing_here")
        self.assertUnknown("{% for x in no_list %}{{ x }}{% endfor %}", "no_list")
        self.assertUnknown("{{ deadline|default:fallback }}", "fallback")
        self.assertUnknown("{% firstof outcome nope %}", "nope")

    def test_a_key_a_mapping_does_not_have_is_refused(self):
        self.assertUnknown("{{ counts.submited }}", "counts.submited")

    def test_the_mail_types_variables_and_what_the_template_binds_pass(self):
        check(
            CALL_TEAM,
            "{% for request in submitted_requests %}{{ request.step_name }}"
            "{{ forloop.counter }}{% endfor %}"
            "{% with name=step_name %}{{ name|upper }}{% endwith %}"
            "{% if outcome == None or is_applicant == False %}{% endif %}"
            "{{ counts.submitted }} {{ step_key }}"
            "{% filter lower %}{{ proposal_name }}{% endfilter %}",
        )

    def test_every_count_and_a_mappings_methods_pass(self):
        check(
            CALL_TEAM,
            "{{ counts.invited }} {{ counts.accepted }} {{ counts.declined }} "
            "{{ counts.reports_submitted }} of {{ counts.reports_expected }}"
            "{% for name, n in counts.items %}{{ name }}={{ n }}{% endfor %}"
            "{% for name in counts.keys %}{{ name }}{% endfor %}"
            "{% for n in counts.values %}{{ n }}{% endfor %}",
        )

    def test_a_name_bound_by_a_block_is_unknown_outside_it(self):
        self.assertUnknown("{% with n=step_name %}{% endwith %}{{ n }}", "n")
        self.assertUnknown("{% for r in submitted_requests %}{% endfor %}{{ r }}", "r")
        self.assertUnknown(
            "{% for r in submitted_requests %}{% empty %}{{ r }}{% endfor %}", "r"
        )
        # An ``as`` name from its tag on, not before.
        check(CALL_TEAM, "{% firstof outcome step_name as x %}{{ x }}")
        self.assertUnknown("{{ x }}{% firstof outcome step_name as x %}", "x")

    def test_a_key_a_loop_item_does_not_have_is_refused(self):
        self.assertUnknown(
            "{% for r in submitted_requests %}{{ r.step_nme }}{% endfor %}",
            "r.step_nme",
        )

    def test_the_applicant_wording_may_name_what_reaches_it_empty(self):
        # The portal's one template words every audience: what the
        # applicant's mail does not carry renders empty there.
        check(APPLICANT, "{% if outcome %}{{ outcome_reason }}{% endif %}")

    def test_another_mail_types_variables_are_refused(self):
        self.assertUnknown("{{ reviewer_name }}", "reviewer_name")

    def test_every_portal_wording_passes(self):
        for definition in notification_overrides.MAIL_TYPES:
            with self.subTest(key=definition.key):
                sources = notification_overrides.portal_sources(definition)
                notification_overrides.validate(
                    definition,
                    sources["subject"],
                    sources["body_text"],
                    sources["body_html"],
                )

    def test_an_import_keeps_wording_with_unknown_names(self):
        notification_overrides.validate(
            CALL_TEAM, "s", "{{ propsal_name }}", "", check_names=False
        )


class StepWordingApiMixin(ApiTestCaseHost):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.manager = self.fixture.call_manager
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.step = self.call.workflow_steps.order_by("order").first()

    def url(self, action="notification_overrides", call=None):
        return factories.CallFactory.get_protected_url(call or self.call, action)

    def post(self, user=None, **extra):
        self.client.force_authenticate(user or self.manager)
        data = {
            "mail_type": "workflow_step_event",
            "variant": "call_team",
            "subject": "On {{ step_name }}",
            "body_text": "Body of {{ proposal_name }}",
            **extra,
        }
        return self.client.post(self.url(), data, format="json")


class StepWordingApiTest(StepWordingApiMixin, test.APITestCase):
    def test_a_step_is_worded_apart_from_the_call(self):
        response = self.post()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertIsNone(response.data["step"])
        response = self.post(step=self.step.key, subject="Own {{ step_name }}")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["step"], self.step.key)
        self.assertEqual(response.data["step_name"], self.step.name)
        # Saving again rewords the step's, not the call's.
        response = self.post(step=self.step.key, subject="Again {{ step_name }}")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        overrides = self.call.notification_overrides
        self.assertEqual(overrides.count(), 2)
        self.assertEqual(
            overrides.get(workflow_step=self.step).subject, "Again {{ step_name }}"
        )
        self.assertEqual(
            overrides.get(workflow_step__isnull=True).subject, "On {{ step_name }}"
        )

    def test_the_mail_types_list_the_steps_wording(self):
        self.post(step=self.step.key)
        self.client.force_authenticate(self.manager)
        rows = {
            r["key"]: r
            for r in self.client.get(self.url("notification_mail_types")).data
        }
        team = rows["workflow_step_event:call_team"]
        self.assertIsNone(team["override"])
        self.assertEqual([o["step"] for o in team["step_overrides"]], [self.step.key])
        self.assertEqual(rows["review_assigned"]["step_overrides"], [])

    def test_only_the_step_mail_of_a_step_of_the_call_is_worded_per_step(self):
        response = self.post(
            mail_type="review_assigned", variant="", step=self.step.key
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("step", response.data)
        other_step = fixtures.ProposalFixture().call.workflow_steps.first()
        other_step.key = "only_elsewhere"
        other_step.save()
        response = self.post(step="only_elsewhere")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("step", response.data)
        self.assertFalse(models.CallNotificationOverride.objects.exists())

    def test_the_step_of_a_wording_cannot_be_changed(self):
        uuid = self.post(step=self.step.key).data["uuid"]
        self.client.force_authenticate(self.manager)
        response = self.client.patch(
            f"{self.url()}{uuid}/", {"step": None}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("step", response.data)
        response = self.client.patch(
            f"{self.url()}{uuid}/", {"enabled": False}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["step"], self.step.key)

    def test_an_unknown_name_is_refused_with_the_name(self):
        response = self.post(body_text="Dear {{ propsal_name }}")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("propsal_name", response.data["body_text"][0])
        self.assertFalse(models.CallNotificationOverride.objects.exists())

    def test_wording_saved_before_the_check_can_be_switched_off(self):
        # Saved earlier, or imported: names the check would now refuse.
        override = models.CallNotificationOverride.objects.create(
            call=self.call,
            mail_type="workflow_step_event",
            variant="call_team",
            workflow_step=self.step,
            subject="On {{ step_name }}",
            body_text="Body of {{ legacy_var }}",
        )
        self.client.force_authenticate(self.manager)
        response = self.client.patch(
            f"{self.url()}{override.uuid}/", {"enabled": False}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # The editor saves the whole wording: unchanged fields pass.
        response = self.post(
            step=self.step.key,
            body_text="Body of {{ legacy_var }}",
            enabled=True,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # A field that changes is checked whole.
        response = self.post(
            step=self.step.key, body_text="Now {{ legacy_var }} {{ step_name }}"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("legacy_var", response.data["body_text"][0])
        # Compared with the wording of its own scope: the call has none.
        response = self.post(body_text="Body of {{ legacy_var }}")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_deleting_the_step_deletes_its_wording(self):
        self.post(step=self.step.key)
        self.step.delete()
        self.assertFalse(models.CallNotificationOverride.objects.exists())

    def test_a_step_wording_records_a_cosmetic_version(self):
        workflow_versions.ensure_baseline(self.call)
        with self.captureOnCommitCallbacks(execute=True):
            self.post()
        with self.captureOnCommitCallbacks(execute=True):
            self.post(step=self.step.key)
        versions = list(workflow_versions.owner_versions(self.call).order_by("number"))
        self.assertEqual(len(versions), 3)
        self.assertEqual(versions[-1].summary["cosmetic"], 1)
        self.assertEqual(versions[-1].summary["behaviour"], 0)


class CopyTest(StepWordingApiMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.post(subject="Call {{ step_name }}")
        self.post(step=self.step.key, subject="Step {{ step_name }}")

    def wording_of(self, call):
        return sorted(
            (o.workflow_step.key if o.workflow_step else "", o.subject)
            for o in call.notification_overrides.select_related("workflow_step")
        )

    def test_a_duplicate_carries_the_calls_and_the_steps_wording(self):
        copy = utils.duplicate_call(self.call, "Copy", self.staff)
        self.assertEqual(self.wording_of(copy), self.wording_of(self.call))
        step_wording = copy.notification_overrides.get(workflow_step__isnull=False)
        self.assertEqual(step_wording.workflow_step.call, copy)

    def test_a_duplicate_without_the_steps_carries_the_calls_only(self):
        copy = utils.duplicate_call(
            self.call, "Copy", self.staff, sections={"copy_workflow_steps": False}
        )
        self.assertEqual(self.wording_of(copy), [("", "Call {{ step_name }}")])

    def test_export_and_import_carry_the_steps_wording(self):
        document, _ = call_transfer.export_call(self.call)
        steps = [o.get("step") for o in document["notification_overrides"]]
        self.assertEqual(sorted(filter(None, steps)), [self.step.key])
        call, _, warnings = call_transfer.import_call(
            document, self.call.manager, self.staff
        )
        self.assertEqual(warnings, [])
        self.assertEqual(self.wording_of(call), self.wording_of(self.call))

        description = workflow_description.describe_call(call)
        self.assertIn(
            f"workflow_step_event:call_team@{self.step.key}",
            description["notifications"]["customised"],
        )
        by_step = {s["key"]: s for s in description["steps"]}
        for rule in by_step[self.step.key]["notifications"]:
            self.assertEqual(rule["step_customised"], rule["variant"] == "call_team")

    def test_an_import_leaves_out_wording_of_a_step_the_call_lacks(self):
        document, _ = call_transfer.export_call(self.call)
        for entry in document["notification_overrides"]:
            if entry.get("step"):
                entry["step"] = "no_such_step"
        document["notification_overrides"].append(
            {
                "mail_type": "review_assigned",
                "step": self.step.key,
                "subject": "s",
                "body_text": "b",
            }
        )
        call, _, warnings = call_transfer.import_call(
            document, self.call.manager, self.staff
        )
        self.assertEqual(len(warnings), 2, warnings)
        self.assertEqual(self.wording_of(call), [("", "Call {{ step_name }}")])


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
class StepWordingSendingTest(StepInputsTestMixin, test.APITestCase):
    """The step mail as sent: in its step's wording, else in the call's."""

    def setUp(self):
        super().setUp()
        Notification.objects.update_or_create(
            key="proposal.workflow_step_event", defaults={"enabled": True}
        )
        self.reach_consolidated_step()
        self.step_instance = self.instance(self.consolidated_step)
        self.step_instance.outcome = "done"
        self.step_instance.outcome_reason = REASON
        self.step_instance.completed_at = timezone.now()
        self.step_instance.save()
        models.CallWorkflowStepNotificationRule.objects.filter(
            workflow_step__call=self.call
        ).delete()
        models.CallWorkflowStepNotificationRule.objects.create(
            workflow_step=self.consolidated_step,
            trigger=NotificationRuleTriggers.STEP_COMPLETED,
            recipient=NotificationRuleRecipients.CALL_MANAGERS,
        )

    def word(self, step=None, subject="Call wording", enabled=True):
        return models.CallNotificationOverride.objects.create(
            call=self.call,
            mail_type="workflow_step_event",
            variant="call_team",
            workflow_step=step,
            subject=subject,
            body_text="{{ step_key }}: {{ outcome_reason }}",
            enabled=enabled,
        )

    def sent_subject(self):
        mail.outbox = []
        tasks.notify_workflow_step_event(
            self.step_instance.uuid.hex, NotificationRuleTriggers.STEP_COMPLETED
        )
        [message] = [m for m in mail.outbox if self.manager.email in m.to]
        return message

    def test_the_steps_wording_is_sent_in_place_of_the_calls(self):
        self.word()
        self.word(step=self.consolidated_step, subject="Own wording")
        message = self.sent_subject()
        self.assertEqual(message.subject, "Own wording")
        self.assertIn(f"{self.consolidated_step.key}: {REASON}", message.body)

    def test_another_steps_wording_leaves_this_step_to_the_calls(self):
        self.word()
        self.word(step=self.review_step, subject="Review wording")
        self.assertEqual(self.sent_subject().subject, "Call wording")

    def test_a_step_wording_switched_off_gives_way_to_the_calls(self):
        self.word()
        self.word(step=self.consolidated_step, subject="Own", enabled=False)
        self.assertEqual(self.sent_subject().subject, "Call wording")

    def test_without_the_calls_a_step_wording_off_gives_way_to_the_portals(self):
        self.word(step=self.consolidated_step, subject="Own", enabled=False)
        self.assertIn("has been completed", self.sent_subject().body)


class StepWordingPreviewTest(DryRunMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.call = self.import_template("regular_access")
        self.manager = structure_factories.UserFactory()
        self.call.add_user(self.manager, CallRole.MANAGER)
        steps = list(self.call.workflow_steps.order_by("order"))
        self.first, self.second = steps[0], steps[1]
        for step, subject in ((None, "Call {{ step_name }}"), (self.first, "Own")):
            models.CallNotificationOverride.objects.create(
                call=self.call,
                mail_type="workflow_step_event",
                variant="call_team",
                workflow_step=step,
                subject=subject,
                body_text="Body",
            )

    def preview(self, **params):
        self.client.force_authenticate(self.manager)
        return self.client.get(
            factories.CallFactory.get_protected_url(self.call, "notification_preview"),
            params,
        )

    def cell(self, step):
        return self.preview(
            step=step.key,
            trigger=NotificationRuleTriggers.STEP_STARTED,
            recipient=NotificationRuleRecipients.CALL_MANAGERS,
        )

    def test_a_steps_cell_previews_in_its_wording(self):
        response = self.cell(self.first)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["subject"], "Own")
        self.assertEqual(response.data["source"], "step")
        second = self.cell(self.second).data
        self.assertEqual(second["subject"], f"Call {self.second.name}")
        self.assertEqual(second["source"], "call")

    def test_a_draft_of_a_steps_wording_says_so(self):
        self.client.force_authenticate(self.manager)
        url = factories.CallFactory.get_protected_url(
            self.call, "notification_preview_draft"
        )
        cell = {
            "step": self.first.key,
            "trigger": NotificationRuleTriggers.STEP_STARTED,
            "recipient": NotificationRuleRecipients.CALL_MANAGERS,
            "subject": "Draft",
            "body_text": "Body",
        }
        response = self.client.post(url, {**cell, "for_step": True}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["source"], "step")
        response = self.client.post(url, cell, format="json")
        self.assertEqual(response.data["source"], "call")

    def test_a_draft_of_wording_saved_before_the_check_previews(self):
        self.call.notification_overrides.filter(workflow_step__isnull=True).update(
            body_text="Body {{ legacy_var }}"
        )
        self.client.force_authenticate(self.manager)
        url = factories.CallFactory.get_protected_url(
            self.call, "notification_preview_draft"
        )
        draft = {
            "step": self.first.key,
            "trigger": NotificationRuleTriggers.STEP_STARTED,
            "recipient": NotificationRuleRecipients.CALL_MANAGERS,
            "subject": "Call {{ step_name }}",
            "body_text": "Body {{ legacy_var }}",
        }
        response = self.client.post(url, draft, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # The step's own wording differs: there the name is new.
        response = self.client.post(url, {**draft, "for_step": True}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("legacy_var", str(response.data))

    def test_the_mail_type_previews_in_the_calls_wording(self):
        response = self.preview(mail_type="workflow_step_event", variant="call_team")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["subject"].startswith("Call "))


class SendToMeTest(DryRunMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.call = self.import_template("regular_access")
        self.manager = structure_factories.UserFactory(email="manager@example.com")
        self.call.add_user(self.manager, CallRole.MANAGER)
        self.first_step = present(self.call.workflow_steps.order_by("order").first())

    def send(self, user=None, **data):
        self.client.force_authenticate(user or self.manager)
        mail.outbox = []
        return self.client.post(
            factories.CallFactory.get_protected_url(
                self.call, "notification_preview_send"
            ),
            data,
            format="json",
        )

    def test_the_preview_is_mailed_to_the_requester_only(self):
        response = self.send(
            step=self.first_step.key,
            trigger=NotificationRuleTriggers.STEP_STARTED,
            recipient=NotificationRuleRecipients.CALL_MANAGERS,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["sent"])
        self.assertEqual(response.data["email"], "manager@example.com")
        [message] = mail.outbox
        self.assertEqual(message.to, ["manager@example.com"])
        self.assertEqual(message.cc, [])
        self.assertEqual(message.bcc, [])
        self.assertTrue(message.subject.startswith("[Preview] "))
        self.assertIn(self.first_step.name, message.subject)

    def test_a_draft_is_mailed_as_drafted(self):
        response = self.send(
            mail_type="review_assigned",
            subject="Draft for {{ proposal_name }}",
            body_text="Hello {{ reviewer_name }}",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        [message] = mail.outbox
        self.assertTrue(message.subject.startswith("[Preview] Draft for "))
        response = self.send(
            mail_type="review_assigned", subject="s", body_text="{{ nobody }}"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("body_text", response.data)
        self.assertEqual(mail.outbox, [])

    def test_nothing_is_sent_without_an_address(self):
        self.manager.email = ""
        self.manager.save()
        response = self.send(mail_type="review_assigned")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(mail.outbox, [])

    def test_only_those_who_may_update_the_call_send_it(self):
        support = structure_factories.UserFactory(is_support=True)
        response = self.send(user=support, mail_type="review_assigned")
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.assertEqual(mail.outbox, [])
