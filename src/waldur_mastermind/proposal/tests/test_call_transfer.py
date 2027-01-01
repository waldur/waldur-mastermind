import base64
from datetime import timedelta
from decimal import Decimal

import yaml
from ddt import data, ddt
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework import status, test
from rest_framework.exceptions import ValidationError

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist import utils as checklist_utils
from waldur_core.checklist.enums import ChecklistTypes, QuestionTypes
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.core import yaml_utils
from waldur_core.core.tests.helpers import present
from waldur_core.media import models as media_models
from waldur_core.permissions.fixtures import CallRole
from waldur_core.permissions.tests.factories import rename_role
from waldur_mastermind.proposal import call_transfer, models, serializers
from waldur_mastermind.proposal.enums import (
    CallStates,
    NotificationRuleRecipients,
    NotificationRuleTriggers,
    OrderAuthors,
    RequestedOfferingStates,
)
from waldur_mastermind.proposal.tests import fixtures

from . import factories


def _without_document_filenames(export_data):
    # Storage may rename an uploaded file to avoid a collision, so the round
    # trip compares document content and description, not the stored name.
    for document in export_data.get("documents", []):
        document.pop("filename", None)
    return export_data


def _keys(value):
    if isinstance(value, dict):
        return set(value).union(*(_keys(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_keys(v) for v in value))
    return set()


@ddt
class CallTransferTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.call.add_user(self.fixture.call_manager, CallRole.MANAGER)
        self.call.description = "Call for compute time"
        self.call.fixed_duration_in_days = 365
        self.call.proposal_slug_template = "{call_slug}-{round_slug}-{seq}"
        self.call.backend_id = "HPC-2026"
        self.call.compliance_checklist = checklist_factories.ChecklistFactory(
            name="Export control", checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE
        )
        self.call.save()

        first_round = self.fixture.round
        factories.RoundFactory(
            call=self.call,
            start_time=first_round.cutoff_time + timedelta(days=1),
            cutoff_time=first_round.cutoff_time + timedelta(days=30),
        )
        self.requested_offering = factories.RequestedOfferingFactory(call=self.call)
        factories.CallResourceTemplateFactory(
            call=self.call, requested_offering=self.requested_offering
        )
        # Replace the mappings a new call is seeded with.
        self.call.proposalprojectrolemapping_set.all().delete()
        factories.ProposalProjectRoleMappingFactory(call=self.call)

        document = models.CallDocument(call=self.call, description="Guidelines")
        document.file.save("guidelines.pdf", ContentFile(b"%PDF-1.4 guidelines"))
        self.call.documents.add(document)

        step = self.call.workflow_steps.get(key="administrative_check")
        step.duration_in_days = 5
        step.save()
        step.criteria.create(name="Eligibility", order=1)
        step.notification_rules.all().delete()
        step.notification_rules.create(
            trigger=NotificationRuleTriggers.DEADLINE_APPROACHING,
            recipient=NotificationRuleRecipients.RESPONSIBLE_ROLE,
            days_before=2,
        )

        models.CallCOIConfiguration.objects.update_or_create(
            call=self.call, defaults={"coauthorship_lookback_years": 7}
        )

    def export(self, user="staff", call=None, **flags):
        self.client.force_authenticate(getattr(self.fixture, user))
        url = factories.CallFactory.get_protected_url(call or self.call, "export_call")
        return self.client.post(url, flags, format="json")

    def import_(self, call_data, user="staff", manager=None, **params):
        self.client.force_authenticate(getattr(self.fixture, user))
        url = factories.CallFactory.get_protected_list_url("import_call")
        payload = {
            "manager": (manager or self.fixture.manager).uuid.hex,
            "call_data": call_data,
            **params,
        }
        return self.client.post(url, payload, format="json")

    @data("staff", "call_manager", "call_organizer_user")
    def test_user_can_export_call(self, user):
        response = self.export(user)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["call_name"], self.call.name)

    def test_owner_sees_but_can_not_export_call(self):
        response = self.export("owner")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_unrelated_user_can_not_export_call(self):
        response = self.export("user")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_export_carries_no_identifiers_or_people(self):
        factories.ProposalFactory(round=self.call.round_set.first())
        export_data = self.export().data["export_data"]

        dumped = yaml.safe_dump(export_data)
        for identifier in (
            self.call.uuid.hex,
            self.call.created_by.uuid.hex,
            self.requested_offering.offering.uuid.hex,
        ):
            self.assertNotIn(identifier, dumped)
        self.assertFalse(
            _keys(export_data)
            & {"uuid", "created_by", "approved_by", "panel_chair", "order_author_user"}
        )
        self.assertNotIn("proposals", export_data)
        self.assertIn(
            {
                "name": self.requested_offering.offering.name,
                "provider_name": present(
                    self.requested_offering.offering.customer
                ).name,
            },
            [ro["offering"] for ro in export_data["requested_offerings"]],
        )
        self.assertEqual(
            base64.b64decode(export_data["documents"][0]["content"]),
            b"%PDF-1.4 guidelines",
        )

    def test_round_trip_through_yaml(self):
        exported = self.export().data["export_data"]

        response = self.import_(yaml.safe_dump(exported))
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["warnings"], [])

        new_call = models.Call.objects.get(uuid=response.data["call_uuid"])
        self.assertNotEqual(new_call.pk, self.call.pk)
        self.assertEqual(new_call.state, CallStates.DRAFT)
        self.assertEqual(new_call.created_by, self.fixture.staff)
        self.assertEqual(new_call.compliance_checklist, self.call.compliance_checklist)
        requested = new_call.requestedoffering_set.get(
            offering=self.requested_offering.offering,
            plan__name=present(self.requested_offering.plan).name,
        )
        self.assertEqual(requested.state, RequestedOfferingStates.REQUESTED)
        self.assertEqual(requested.plan, self.requested_offering.plan)

        reexported = self.export(call=new_call).data["export_data"]
        self.assertEqual(
            _without_document_filenames(reexported),
            _without_document_filenames(exported),
        )

    def test_project_name_template_travels_with_the_call(self):
        self.call.project_name_template = "{call_prefix}: {proposal_name}"
        self.call.save()
        exported = self.export().data["export_data"]

        response = self.import_(exported)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        new_call = models.Call.objects.get(uuid=response.data["call_uuid"])
        self.assertEqual(
            new_call.project_name_template, "{call_prefix}: {proposal_name}"
        )

    def test_project_description_template_travels_with_the_call(self):
        template = "{proposal_summary}\n\nCall: {call_name}"
        self.call.project_description_template = template
        self.call.save()
        exported = self.export().data["export_data"]

        response = self.import_(exported)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        new_call = models.Call.objects.get(uuid=response.data["call_uuid"])
        self.assertEqual(new_call.project_description_template, template)

    def test_contribution_settings_travel_with_the_call(self):
        step = self.call.workflow_steps.get(key="technical_assessment")
        step.contributor_source = "requested_offering_team"
        step.per_requested_offering = True
        step.outcome_set = "per_offering"
        step.on_negative = "continue"
        step.min_contributions = 1
        step.allows_conditional_acceptance = False
        step.save()
        exported = self.export().data["export_data"]

        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        copied = models.CallWorkflowStep.objects.get(
            call__uuid=response.data["call_uuid"], key="technical_assessment"
        )
        for field in (
            "contributor_source",
            "per_requested_offering",
            "outcome_set",
            "on_negative",
            "min_contributions",
            "allows_conditional_acceptance",
        ):
            self.assertEqual(getattr(copied, field), getattr(step, field), field)

    def test_min_reviewers_of_an_older_export_is_read(self):
        exported = self.export().data["export_data"]
        for step in exported["workflow_steps"]:
            if step["key"] == "expert_review":
                step["min_reviewers"] = step.pop("min_contributions")
                step["min_reviewers"] = 2
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["warnings"], [])
        copied = models.CallWorkflowStep.objects.get(
            call__uuid=response.data["call_uuid"], key="expert_review"
        )
        self.assertEqual(copied.min_contributions, 2)

    def test_import_can_rename_call(self):
        exported = self.export().data["export_data"]
        response = self.import_(exported, name="Autumn call")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["call_name"], "Autumn call")

    def test_unticked_section_is_left_out_of_export(self):
        export_data = self.export(include_rounds=False, include_offerings=False).data[
            "export_data"
        ]
        self.assertNotIn("rounds", export_data)
        self.assertNotIn("requested_offerings", export_data)
        self.assertIn("workflow_steps", export_data)

    def test_unticked_section_is_ignored_on_import(self):
        exported = self.export().data["export_data"]
        response = self.import_(
            exported, import_rounds=False, import_workflow_steps=False
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertNotIn("rounds", response.data["imported_sections"])
        new_call = models.Call.objects.get(uuid=response.data["call_uuid"])
        self.assertEqual(new_call.round_set.count(), 0)
        # Only the steps seeded on creation, with their default settings.
        step = new_call.workflow_steps.get(key="administrative_check")
        self.assertNotEqual(step.duration_in_days, 5)
        self.assertFalse(step.criteria.exists())

    def test_order_author_warning_names_the_renamed_call_manager(self):
        models.Call.objects.filter(pk=self.call.pk).update(
            order_author=OrderAuthors.SPECIFIC_USER
        )
        exported = self.export().data["export_data"]
        rename_role(CallRole.MANAGER, "Programme officer")
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(
            any(
                "attributed to the Programme officer instead" in warning
                for warning in response.data["warnings"]
            ),
            response.data["warnings"],
        )

    def test_unresolved_offering_is_skipped_with_warning(self):
        exported = self.export().data["export_data"]
        for requested in exported["requested_offerings"]:
            requested["offering"]["name"] = "No such offering"

        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            len(response.data["warnings"]), len(exported["requested_offerings"])
        )
        for warning in response.data["warnings"]:
            self.assertIn("No such offering", warning)
        new_call = models.Call.objects.get(uuid=response.data["call_uuid"])
        self.assertFalse(new_call.requestedoffering_set.exists())
        self.assertEqual(new_call.round_set.count(), self.call.round_set.count())

    def test_ambiguous_checklist_is_skipped_with_warning(self):
        checklist_factories.ChecklistFactory(
            name="Export control", checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE
        )
        response = self.import_(self.export().data["export_data"])
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertIn("more than one", response.data["warnings"][0])
        new_call = models.Call.objects.get(uuid=response.data["call_uuid"])
        self.assertIsNone(new_call.compliance_checklist)

    def test_unknown_field_is_ignored_with_warning(self):
        exported = self.export().data["export_data"]
        exported["call"]["field_from_newer_portal"] = True
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertIn("field_from_newer_portal", response.data["warnings"][0])

    def test_the_tracks_of_an_older_document_are_ignored_with_a_warning(self):
        exported = self.export().data["export_data"]
        self.assertNotIn("tracks", exported)
        exported["tracks"] = [
            {"key": "industry", "name": "Industry", "description": "", "order": 0}
        ]
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(
            any("tracks" in warning for warning in response.data["warnings"]),
            response.data["warnings"],
        )

    def test_call_organizer_can_import_into_own_organisation(self):
        response = self.import_(
            self.export().data["export_data"], user="call_organizer_user"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    @data("call_manager", "owner", "user")
    def test_user_without_create_call_can_not_import(self, user):
        response = self.import_(self.export().data["export_data"], user=user)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_malformed_yaml_is_rejected(self):
        response = self.import_("call: [unclosed")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_yaml_alias_expansion_is_rejected_before_it_expands(self):
        # Nine levels of nine aliases each: a few hundred bytes that expand
        # to 9**9 nodes once loaded and stored as JSON.
        lines = ['a0: &a0 ["x"]']
        for level in range(1, 10):
            refs = ", ".join([f"*a{level - 1}"] * 9)
            lines.append(f"a{level}: &a{level} [{refs}]")
        bomb = (
            "\n".join(lines) + "\ncoi_configuration:\n  recusal_required_types: *a9\n"
        )
        self.assertLess(len(bomb), 1024)
        calls_before = models.Call.objects.count()
        started = timezone.now()
        response = self.import_(bomb)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("aliases are not supported", str(response.data["call_data"]))
        self.assertLess(timezone.now() - started, timedelta(seconds=5))
        self.assertEqual(models.Call.objects.count(), calls_before)

    def test_a_yaml_anchor_alone_is_rejected(self):
        response = self.import_("schema_version: &v 1\n")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("call_data", response.data)

    def test_an_oversized_call_document_is_rejected(self):
        exported = self.export().data["export_data"]
        exported["call"]["description"] = "x" * serializers.CALL_DATA_MAX_BYTES
        response = self.import_(yaml.safe_dump(exported))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("larger than", str(response.data["call_data"]))
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("larger than", str(response.data["call_data"]))

    def test_an_export_round_trips_through_the_alias_free_loader(self):
        exported = self.export().data["export_data"]
        self.assertEqual(
            yaml_utils.load_yaml(yaml.safe_dump(exported)),
            yaml.safe_load(yaml.safe_dump(exported)),
        )

    def test_unknown_schema_version_is_rejected(self):
        exported = self.export().data["export_data"]
        exported["schema_version"] = 99
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_invalid_value_rolls_back_whole_import(self):
        exported = self.export().data["export_data"]
        exported["rounds"][0]["start_time"] = "not a date"
        calls_before = models.Call.objects.count()

        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(models.Call.objects.count(), calls_before)

    def test_an_error_on_no_field_is_named_as_such(self):
        exported = self.export().data["export_data"]
        # A second template of the same name breaks (call, name).
        index, offering = next(
            (index, offering)
            for index, offering in enumerate(exported["requested_offerings"])
            if offering["resource_templates"]
        )
        templates = offering["resource_templates"]
        templates.append(dict(templates[0]))
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "non_field_errors",
            response.data[
                f"requested_offerings[{index}].resource_templates[{len(templates) - 1}]"
            ],
        )

    def test_missing_required_field_is_rejected(self):
        exported = self.export().data["export_data"]
        del exported["rounds"][0]["start_time"]
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("start_time", response.data["rounds[0]"])

    @data(
        ("compliance_checklist", "Export control"),
        ("rounds", {"start_time": "2026-01-01T00:00:00Z"}),
        ("requested_offerings", ["not a mapping"]),
    )
    def test_malformed_reference_is_rejected(self, case):
        key, value = case
        exported = self.export().data["export_data"]
        exported[key] = value
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_duplicate_criterion_is_rejected(self):
        exported = self.export().data["export_data"]
        step = next(
            s for s in exported["workflow_steps"] if s["key"] == "administrative_check"
        )
        step["criteria"].append(dict(step["criteria"][0]))
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_model_rules_are_enforced(self):
        exported = self.export().data["export_data"]
        exported["matching_configuration"] = {
            "keyword_weight": 0.9,
            "text_weight": 0.5,
        }
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("matching_configuration", response.data)

    def test_round_cutoff_before_start_is_rejected(self):
        exported = self.export().data["export_data"]
        exported["rounds"][0]["cutoff_time"] = "2020-01-01T00:00:00+00:00"
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_unreadable_document_is_left_out_of_export_with_warning(self):
        document = self.call.documents.get()
        default_storage.delete(document.file.name)

        response = self.export()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["export_data"]["documents"], [])
        self.assertEqual(len(response.data["warnings"]), 1)
        self.assertIn("guidelines", response.data["warnings"][0])

    def test_failed_import_leaves_no_stored_file(self):
        exported = self.export().data["export_data"]
        exported["documents"].append({"filename": "x.pdf", "content": "not base64!"})
        stored_before = media_models.File.objects.count()

        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(media_models.File.objects.count(), stored_before)

    def test_skipped_sections_are_not_reported_as_imported(self):
        exported = self.export().data["export_data"]
        exported["compliance_checklist"]["name"] = "No such checklist"
        for requested in exported["requested_offerings"]:
            requested["offering"]["provider_name"] = "No such provider"

        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertNotIn("compliance_checklist", response.data["imported_sections"])
        self.assertNotIn("offerings", response.data["imported_sections"])
        self.assertIn("rounds", response.data["imported_sections"])

    def test_reference_code_travels_with_the_call(self):
        exported = self.export().data["export_data"]
        self.assertEqual(exported["call"]["reference_code"], "HPC-2026")
        self.assertNotIn("backend_id", exported["call"])

        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["warnings"], [])
        new_call = models.Call.objects.get(uuid=response.data["call_uuid"])
        self.assertEqual(new_call.backend_id, "HPC-2026")

    def test_overlong_reference_code_is_rejected(self):
        exported = self.export().data["export_data"]
        exported["call"]["reference_code"] = "x" * 1000
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("call.reference_code", response.data)


class RefusalMessageTest(SimpleTestCase):
    """The errors name what they are about by its position in the document."""

    document = {
        "call": {"name": "Autumn call"},
        "proposal_roles": [{"key": "chair"}],
        "workflow_steps": [
            {"key": "check", "name": "Check"},
            {
                "key": "panel",
                "name": "Panel meeting",
                "description": "Long text",
                "notification_rules": [{"trigger": "step_started"}],
                "input_steps": ["check"],
            },
        ],
        "checklists": [{"name": "Report", "questions": [{"description": "Q" * 90}]}],
    }

    def message(self, detail):
        return call_transfer.refusal_message(self.document, ValidationError(detail))

    def test_names_the_step_and_the_field(self):
        self.assertEqual(
            self.message({"workflow_steps[1]": {"round_scoped": ["No cut-off."]}}),
            "Panel meeting → Round scoped: No cut-off.",
        )

    def test_leaves_out_what_names_no_field(self):
        self.assertEqual(
            self.message({"workflow_steps[0]": {"non_field_errors": ["Refused."]}}),
            "Check: Refused.",
        )

    def test_shortens_a_long_question(self):
        self.assertEqual(
            self.message({"checklists[0].questions[0]": ["Refused."]}),
            f"Report → {'Q' * 59}…: Refused.",
        )

    def test_names_the_list_of_an_entry_without_a_name(self):
        self.assertEqual(
            self.message({"proposal_roles[0].name": "This field is required."}),
            "Proposal roles → Name: This field is required.",
        )
        # Not to be read as a setting of the step itself.
        self.assertEqual(
            self.message(
                {"workflow_steps[1].notification_rules[0].is_enabled": ["No."]}
            ),
            "Panel meeting → Notification rules → Is enabled: No.",
        )
        self.assertEqual(
            self.message({"workflow_steps[1].input_steps[0]": "No such step."}),
            "Panel meeting → Input steps: No such step.",
        )

    def test_names_a_part_of_the_call(self):
        self.assertEqual(
            self.message({"call": {"external_url": ["Enter a valid URL."]}}),
            "Call → External url: Enter a valid URL.",
        )

    def test_a_message_about_nothing_in_particular_stands_alone(self):
        self.assertEqual(self.message("Refused."), "Refused.")


class CallTransferSectionFlagsTest(test.APITestCase):
    def test_every_section_has_an_export_and_an_import_flag(self):
        export_flags = {
            name.removeprefix("include_")
            for name in serializers.CallExportParametersSerializer().fields.keys()
        }
        import_flags = {
            name.removeprefix("import_")
            for name in serializers.CallImportParametersSerializer().fields.keys()
            if name.startswith("import_")
        }
        self.assertEqual(export_flags, set(call_transfer.SECTIONS))
        self.assertEqual(import_flags, set(call_transfer.SECTIONS))


@ddt
class CallTransferFormsTest(test.APITestCase):
    """The evaluation forms of the steps travel with the call."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.form = checklist_factories.ChecklistFactory(
            name="Panel report", checklist_type=ChecklistTypes.WORKFLOW_STEP
        )
        self.verdict = checklist_factories.QuestionFactory(
            checklist=self.form,
            order=1,
            description="Verdict",
            question_type=QuestionTypes.SINGLE_SELECT,
            required=True,
            operator="in",
            review_answer_value=[],
        )
        self.options = [
            checklist_factories.QuestionOptionFactory(
                question=self.verdict, label=label, order=index
            )
            for index, label in enumerate(["Accept", "Revise", "Decline"])
        ]
        # A review trigger names an option, as an answer does.
        self.verdict.review_answer_value = [self.options[2].uuid.hex]
        self.verdict.save()
        self.revisions = checklist_factories.QuestionFactory(
            checklist=self.form,
            order=2,
            description="Revisions needed",
            question_type=QuestionTypes.RICH_TEXT,
            operator="",
            rich_text_char_limit=2000,
            rich_text_toolbar_level="minimal",
        )
        checklist_factories.QuestionDependencyFactory(
            question=self.revisions,
            depends_on_question=self.verdict,
            required_answer_value=[self.options[1].uuid.hex],
            operator="in",
        )
        checklist_factories.QuestionFactory(
            checklist=self.form,
            order=3,
            description="Score",
            question_type=QuestionTypes.RATING,
            operator="",
            min_value=1,
            max_value=5,
        )
        checklist_factories.QuestionFactory(
            checklist=self.form,
            order=4,
            description="Annex",
            question_type=QuestionTypes.FILE,
            operator="",
            allowed_file_types=[".pdf"],
            max_file_size_mb=5,
        )
        self.step = self.call.workflow_steps.get(key="administrative_check")
        self.step.checklist = self.form
        self.step.save()

    def export(self, call=None):
        data, warnings = call_transfer.export_call(call or self.call)
        self.assertEqual(warnings, [])
        return data

    def import_(self, call_data):
        self.client.force_authenticate(self.fixture.staff)
        return self.client.post(
            factories.CallFactory.get_protected_list_url("import_call"),
            {"manager": self.fixture.manager.uuid.hex, "call_data": call_data},
            format="json",
        )

    def imported_call(self, call_data, warnings=()):
        response = self.import_(call_data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["warnings"], list(warnings))
        return models.Call.objects.get(uuid=response.data["call_uuid"])

    def test_export_carries_the_form_definition(self):
        exported = self.export()
        self.assertEqual(exported["schema_version"], call_transfer.SCHEMA_VERSION)
        step = next(
            s for s in exported["workflow_steps"] if s["key"] == "administrative_check"
        )
        self.assertEqual(
            step["checklist"],
            {"name": "Panel report", "checklist_type": ChecklistTypes.WORKFLOW_STEP},
        )
        [form] = exported["checklists"]
        self.assertEqual(form["name"], "Panel report")
        verdict, revisions, score, annex = form["questions"]
        self.assertEqual(
            [o["label"] for o in verdict["options"]], ["Accept", "Revise", "Decline"]
        )
        # Options are named by label, never by their identifiers here.
        self.assertEqual(verdict["review_answer_value"], ["Decline"])
        self.assertEqual(
            revisions["dependencies"],
            [{"depends_on": 0, "operator": "in", "required_answer_value": ["Revise"]}],
        )
        self.assertEqual(revisions["rich_text_char_limit"], 2000)
        self.assertEqual(
            (Decimal(score["min_value"]), Decimal(score["max_value"])), (1, 5)
        )
        self.assertEqual(annex["allowed_file_types"], [".pdf"])
        self.assertFalse(_keys(form) & {"uuid", "checklist", "question"})
        dumped = yaml.safe_dump(exported)
        for option in self.options:
            self.assertNotIn(option.uuid.hex, dumped)

    def test_round_trip_gives_the_call_its_own_form(self):
        exported = self.export()
        new_call = self.imported_call(yaml.safe_dump(exported))

        form = new_call.workflow_steps.get(key="administrative_check").checklist
        self.assertNotEqual(form, self.form)
        self.assertEqual(form.checklist_type, ChecklistTypes.WORKFLOW_STEP)
        verdict, revisions, score, annex = form.questions.order_by("order")
        self.assertEqual(
            list(verdict.question_options.values_list("label", flat=True)),
            ["Accept", "Revise", "Decline"],
        )
        decline = verdict.question_options.get(label="Decline")
        self.assertEqual(verdict.review_answer_value, [decline.uuid.hex])
        dependency = revisions.dependencies.get()
        self.assertEqual(dependency.depends_on_question, verdict)
        self.assertEqual(
            dependency.required_answer_value,
            [verdict.question_options.get(label="Revise").uuid.hex],
        )
        self.assertEqual(revisions.rich_text_toolbar_level, "minimal")
        self.assertEqual((score.min_value, score.max_value), (1, 5))
        self.assertEqual(annex.max_file_size_mb, 5)

        # Exported again, the copy reads as the original, under its own name.
        reexported = self.export(new_call)
        for document in (exported, reexported):
            for step in document["workflow_steps"]:
                if step["checklist"]:
                    step["checklist"]["name"] = "*"
            for checklist in document["checklists"]:
                checklist["name"] = "*"
        self.assertEqual(reexported["checklists"], exported["checklists"])

    def test_editing_the_copy_leaves_the_original_alone(self):
        new_call = self.imported_call(self.export())
        form = new_call.workflow_steps.get(key="administrative_check").checklist
        form.questions.filter(description="Score").delete()
        self.assertTrue(self.form.questions.filter(description="Score").exists())

    def test_form_name_clash_adds_the_call_name(self):
        exported = self.export()
        # The original keeps its name; a copy can not take it.
        first = self.imported_call(exported)
        second = self.imported_call(exported)
        first_form = first.workflow_steps.get(key="administrative_check").checklist
        second_form = second.workflow_steps.get(key="administrative_check").checklist
        self.assertEqual(first_form.name, f"Panel report ({first.name})")
        self.assertEqual(second_form.name, f"Panel report ({second.name}, 2)")

    def test_a_copy_exports_under_the_form_name(self):
        copy = self.imported_call(self.export())
        form = copy.workflow_steps.get(key="administrative_check").checklist
        self.assertEqual(form.name, f"Panel report ({copy.name})")
        exported = self.export(copy)
        [definition] = exported["checklists"]
        self.assertEqual(definition["name"], "Panel report")
        step = next(
            s for s in exported["workflow_steps"] if s["key"] == "administrative_check"
        )
        self.assertEqual(step["checklist"]["name"], "Panel report")
        # Imported again, the copy of the copy gains one call name, not two.
        again = self.imported_call(exported)
        form = again.workflow_steps.get(key="administrative_check").checklist
        self.assertEqual(form.name, f"Panel report ({again.name}, 2)")

    def use_another_form(self, name):
        """A second step form of the call."""
        step = self.call.workflow_steps.get(key="technical_assessment")
        step.checklist = checklist_factories.ChecklistFactory(
            name=name, checklist_type=ChecklistTypes.WORKFLOW_STEP
        )
        step.save()

    def form_names(self, call):
        """The names a document gives the forms, after checking that the steps
        name them the same way."""
        exported = self.export(call)
        names = {
            step["key"]: step["checklist"]["name"]
            for step in exported["workflow_steps"]
            if step["checklist"]
        }
        self.assertCountEqual(
            names.values(), [c["name"] for c in exported["checklists"]]
        )
        return names

    def test_a_form_and_its_copy_in_one_call_keep_their_names(self):
        copy_name = f"Panel report ({self.call.name})"
        self.use_another_form(copy_name)
        self.assertEqual(
            self.form_names(self.call),
            {
                "administrative_check": "Panel report",
                "technical_assessment": copy_name,
            },
        )
        new_call = self.imported_call(self.export())
        self.assertEqual(
            new_call.workflow_steps.filter(checklist__isnull=False)
            .values("checklist")
            .distinct()
            .count(),
            2,
        )

    def test_the_form_made_first_may_be_the_copy(self):
        self.form.name = f"Panel report ({self.call.name})"
        self.form.save()
        self.use_another_form("Panel report")
        self.assertEqual(
            self.form_names(self.call),
            {
                "administrative_check": self.form.name,
                "technical_assessment": "Panel report",
            },
        )

    def test_two_copies_of_a_form_are_told_apart(self):
        self.form.name = f"Panel report ({self.call.name})"
        self.form.save()
        self.use_another_form(f"Panel report ({self.call.name}, 2)")
        self.assertEqual(
            self.form_names(self.call),
            {
                "administrative_check": "Panel report",
                "technical_assessment": f"Panel report ({self.call.name}, 2)",
            },
        )

    def test_two_forms_renamed_alike_are_numbered(self):
        self.use_another_form("Panel report")
        self.assertEqual(
            self.form_names(self.call),
            {
                "administrative_check": "Panel report",
                "technical_assessment": "Panel report (2)",
            },
        )
        self.imported_call(self.export())

    def test_a_question_reading_another_form_names_it_as_the_document_does(self):
        copy_name = f"Panel report ({self.call.name})"
        self.use_another_form(copy_name)
        other = self.call.workflow_steps.get(key="technical_assessment").checklist
        source = checklist_factories.QuestionFactory(
            checklist=other, operator="", question_type=QuestionTypes.TEXT_INPUT
        )
        self.revisions.question_type = QuestionTypes.TEXT_INPUT
        self.revisions.prefill_from = source
        self.revisions.save()
        form = next(
            c for c in self.export()["checklists"] if c["name"] == "Panel report"
        )
        self.assertEqual(
            form["questions"][1]["prefill_from"]["form"]["name"], copy_name
        )

    def test_unused_form_name_is_kept(self):
        exported = self.export()
        self.step.checklist = None
        self.step.save()
        self.form.delete()
        new_call = self.imported_call(exported)
        form = new_call.workflow_steps.get(key="administrative_check").checklist
        self.assertEqual(form.name, "Panel report")

    def test_steps_sharing_a_form_share_the_copy(self):
        other = self.call.workflow_steps.get(key="technical_assessment")
        other.checklist = self.form
        other.save()
        exported = self.export()
        self.assertEqual(len(exported["checklists"]), 1)
        new_call = self.imported_call(exported)
        forms = set(
            new_call.workflow_steps.filter(
                key__in=["administrative_check", "technical_assessment"]
            ).values_list("checklist", flat=True)
        )
        self.assertEqual(len(forms), 1)
        self.assertNotIn(self.form.pk, forms)

    @data(1, 2)
    def test_older_document_binds_the_form_by_name(self, version):
        exported = self.export()
        exported["schema_version"] = version
        del exported["checklists"]
        checklists_before = checklist_models.Checklist.objects.count()

        new_call = self.imported_call(exported)
        self.assertEqual(
            new_call.workflow_steps.get(key="administrative_check").checklist,
            self.form,
        )
        self.assertEqual(checklist_models.Checklist.objects.count(), checklists_before)

    def test_older_document_naming_an_unknown_form_is_imported_without_it(self):
        exported = self.export()
        del exported["checklists"]
        self.form.name = "Renamed"
        self.form.save()
        new_call = self.imported_call(
            exported,
            warnings=[
                "Workflow step checklist 'Panel report' was not found on "
                "this portal, skipped."
            ],
        )
        self.assertIsNone(
            new_call.workflow_steps.get(key="administrative_check").checklist
        )

    def test_form_no_step_uses_is_skipped_with_warning(self):
        exported = self.export()
        exported["checklists"].append(
            {**exported["checklists"][0], "name": "Spare form"}
        )
        checklists_before = checklist_models.Checklist.objects.count()
        self.imported_call(
            exported,
            warnings=["Form 'Spare form' is used by no workflow step, skipped."],
        )
        self.assertEqual(
            checklist_models.Checklist.objects.count(), checklists_before + 1
        )

    def test_question_types_and_options_are_checked(self):
        cases = [
            # Not a question type.
            ({"question_type": "essay"}, "checklists[0].questions[0]"),
            # Names an option the question does not have.
            (
                {"review_answer_value": ["Maybe"]},
                "checklists[0].questions[0].review_answer_value",
            ),
            # A field of another question type.
            ({"rich_text_char_limit": 10}, "checklists[0].questions[0]"),
        ]
        for change, key in cases:
            with self.subTest(change=change):
                exported = self.export()
                exported["checklists"][0]["questions"][0].update(change)
                response = self.import_(exported)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(key, response.data)

    def test_alias_and_autofill_source_round_trip(self):
        self.verdict.export_alias = "verdict"
        self.verdict.save()
        checklist_factories.QuestionFactory(
            checklist=self.form,
            order=5,
            description="Your name",
            question_type=QuestionTypes.TEXT_INPUT,
            operator="",
            autofill_source="full_name",
        )
        exported = self.export()
        questions = exported["checklists"][0]["questions"]
        self.assertEqual(questions[0]["export_alias"], "verdict")
        self.assertEqual(questions[-1]["autofill_source"], "full_name")

        new_call = self.imported_call(yaml.safe_dump(exported))

        form = new_call.workflow_steps.get(key="administrative_check").checklist
        verdict = form.questions.get(description="Verdict")
        self.assertEqual(verdict.export_alias, "verdict")
        name = form.questions.get(description="Your name")
        self.assertEqual(name.autofill_source, "full_name")

    def test_confirmation_round_trips(self):
        agreed = checklist_factories.QuestionFactory(
            checklist=self.form,
            order=5,
            description="I agree",
            question_type=QuestionTypes.CONFIRMATION,
            required=True,
            operator="equals",
            review_answer_value=True,
        )
        checklist_factories.QuestionDependencyFactory(
            question=checklist_factories.QuestionFactory(
                checklist=self.form, order=6, description="Signed by", operator=""
            ),
            depends_on_question=agreed,
            operator="equals",
            required_answer_value=True,
        )

        new_call = self.imported_call(yaml.safe_dump(self.export()))

        form = new_call.workflow_steps.get(key="administrative_check").checklist
        self.assertNotEqual(form.pk, self.form.pk)
        agreed = form.questions.get(description="I agree")
        self.assertEqual(agreed.question_type, QuestionTypes.CONFIRMATION)
        self.assertTrue(agreed.required)
        self.assertIs(agreed.review_answer_value, True)
        dependency = form.questions.get(description="Signed by").dependencies.get()
        self.assertEqual(dependency.depends_on_question, agreed)
        self.assertIs(dependency.required_answer_value, True)

    def test_hidden_from_applicant_round_trips(self):
        # A question depending on a hidden one is hidden with it.
        self.form.questions.update(hidden_from_applicant=True)
        exported = self.export()
        questions = exported["checklists"][0]["questions"]
        self.assertTrue(questions[0]["hidden_from_applicant"])

        new_call = self.imported_call(yaml.safe_dump(exported))

        form = new_call.workflow_steps.get(key="administrative_check").checklist
        self.assertTrue(form.questions.get(description="Verdict").hidden_from_applicant)

    def test_a_shown_question_cannot_depend_on_a_hidden_one(self):
        exported = self.export()
        exported["checklists"][0]["questions"][0]["hidden_from_applicant"] = True

        response = self.import_(exported)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("checklists[0].questions[1].dependencies[0]", str(response.data))

    def test_alias_and_autofill_source_are_checked(self):
        cases = [
            # Taken by another question of the form.
            ({"export_alias": "verdict"}, 1),
            # Not a slug.
            ({"export_alias": "the verdict"}, 0),
            # Not a text question.
            ({"autofill_source": "email"}, 0),
        ]
        for change, index in cases:
            with self.subTest(change=change):
                exported = self.export()
                questions = exported["checklists"][0]["questions"]
                questions[0]["export_alias"] = "verdict"
                questions[index].update(change)
                response = self.import_(exported)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(f"checklists[0].questions[{index}]", str(response.data))

    def test_dependency_must_name_a_question_and_an_option(self):
        cases = [
            ({"depends_on": 9}, "depends_on"),
            ({"depends_on": 1}, ""),
            ({"required_answer_value": ["Maybe"]}, "required_answer_value"),
            # Not an operator of this portal.
            ({"operator": "greater_than"}, ""),
        ]
        for change, field in cases:
            with self.subTest(change=change):
                exported = self.export()
                exported["checklists"][0]["questions"][1]["dependencies"][0].update(
                    change
                )
                response = self.import_(exported)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                key = "checklists[0].questions[1].dependencies[0]"
                self.assertIn(f"{key}.{field}" if field else key, response.data)

    def test_not_empty_dependency_needs_no_value(self):
        exported = self.export()
        dependency = exported["checklists"][0]["questions"][1]["dependencies"][0]
        dependency["operator"] = "not_empty"
        del dependency["required_answer_value"]

        new_call = self.imported_call(exported)
        form = new_call.workflow_steps.get(key="administrative_check").checklist
        imported = form.questions.get(description="Revisions needed").dependencies.get()
        self.assertEqual(imported.operator, "not_empty")
        self.assertEqual(imported.required_answer_value, [])

    def test_not_empty_dependency_ignores_its_value(self):
        exported = self.export()
        dependency = exported["checklists"][0]["questions"][1]["dependencies"][0]
        dependency["operator"] = "not_empty"
        dependency["required_answer_value"] = ["Maybe"]

        new_call = self.imported_call(exported)
        form = new_call.workflow_steps.get(key="administrative_check").checklist
        imported = form.questions.get(description="Revisions needed").dependencies.get()
        self.assertEqual(imported.required_answer_value, [])

    def test_dependency_needs_a_value_unless_not_empty(self):
        # A boolean condition takes None as a value, but the column does not.
        consent = checklist_factories.QuestionFactory(
            checklist=self.form,
            order=5,
            description="Consent",
            question_type=QuestionTypes.BOOLEAN,
            operator="",
        )
        checklist_factories.QuestionDependencyFactory(
            question=self.revisions,
            depends_on_question=consent,
            required_answer_value=True,
            operator="equals",
        )
        exported = self.export()
        dependencies = exported["checklists"][0]["questions"][1]["dependencies"]
        index = next(i for i, d in enumerate(dependencies) if d["depends_on"] == 4)
        del dependencies[index]["required_answer_value"]

        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            f"checklists[0].questions[1].dependencies[{index}]", response.data
        )

    def test_only_workflow_step_forms_can_be_defined(self):
        exported = self.export()
        exported["checklists"][0]["checklist_type"] = ChecklistTypes.PROJECT_COMPLIANCE
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("checklists[0].checklist_type", response.data)

    def test_failed_import_leaves_no_form(self):
        exported = self.export()
        exported["checklists"][0]["questions"][3]["question_type"] = "essay"
        checklists_before = checklist_models.Checklist.objects.count()
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(checklist_models.Checklist.objects.count(), checklists_before)

    def test_review_operator_without_a_value_does_not_block_import(self):
        # Forms made outside the checklist admin API may keep an operator
        # with nothing to compare against; it triggers nothing either way.
        checklist_factories.QuestionFactory(
            checklist=self.form, order=5, description="Notes", operator="contains"
        )
        new_call = self.imported_call(self.export())
        form = new_call.workflow_steps.get(key="administrative_check").checklist
        self.assertTrue(form.questions.filter(description="Notes").exists())

    def _add_repeating_group(self):
        # Ordered after its questions, so the export must move it ahead of them.
        group = checklist_factories.QuestionFactory(
            checklist=self.form,
            order=9,
            description="Codes",
            question_type=QuestionTypes.REPEATING_GROUP,
            operator="",
            min_items=1,
            max_items=5,
        )
        checklist_factories.QuestionFactory(
            checklist=self.form,
            parent=group,
            order=0,
            description="Code name",
            question_type=QuestionTypes.TEXT_INPUT,
            operator="",
            required=True,
        )
        kind = checklist_factories.QuestionFactory(
            checklist=self.form,
            parent=group,
            order=1,
            description="Kind",
            question_type=QuestionTypes.SINGLE_SELECT,
            operator="",
        )
        checklist_factories.QuestionOptionFactory(question=kind, label="GPU")
        return group

    def test_repeating_group_travels_with_its_questions(self):
        self._add_repeating_group()
        exported = self.export()
        questions = exported["checklists"][0]["questions"]
        names = [q["description"] for q in questions]
        group_position = names.index("Codes")
        self.assertEqual(
            names[group_position : group_position + 3], ["Codes", "Code name", "Kind"]
        )
        self.assertEqual(questions[group_position + 1]["parent"], group_position)
        self.assertNotIn("parent", questions[group_position])

        new_call = self.imported_call(exported)
        form = new_call.workflow_steps.get(key="administrative_check").checklist
        group = form.questions.get(description="Codes")
        self.assertEqual(group.max_items, 5)
        self.assertEqual(
            [(c.description, c.required) for c in group.get_children()],
            [("Code name", True), ("Kind", False)],
        )
        self.assertEqual(
            [o.label for o in group.get_children()[1].question_options.all()],
            ["GPU"],
        )

    def test_rule_from_a_question_of_a_group_travels(self):
        group = self._add_repeating_group()
        kind = group.get_children()[1]
        # On a question placed after the group, so it is created later.
        gpus = checklist_factories.QuestionFactory(
            checklist=self.form,
            order=10,
            description="Uses GPUs",
            question_type=QuestionTypes.BOOLEAN,
            operator="",
        )
        checklist_factories.QuestionDependencyFactory(
            question=kind,
            depends_on_question=gpus,
            required_answer_value=True,
            operator="equals",
        )
        exported = self.export()
        questions = exported["checklists"][0]["questions"]
        names = [q["description"] for q in questions]
        self.assertGreater(names.index("Uses GPUs"), names.index("Kind"))
        self.assertEqual(
            questions[names.index("Kind")]["dependencies"],
            [
                {
                    "depends_on": names.index("Uses GPUs"),
                    "operator": "equals",
                    "required_answer_value": True,
                }
            ],
        )

        new_call = self.imported_call(exported)
        form = new_call.workflow_steps.get(key="administrative_check").checklist
        imported_kind = form.questions.get(description="Kind")
        self.assertEqual(imported_kind.parent.description, "Codes")
        dependency = imported_kind.dependencies.get()
        self.assertEqual(
            dependency.depends_on_question, form.questions.get(description="Uses GPUs")
        )
        self.assertEqual(
            (dependency.operator, dependency.required_answer_value), ("equals", True)
        )

    def test_rule_between_questions_of_a_group_travels(self):
        group = self._add_repeating_group()
        code, kind = group.get_children()
        gpu = kind.question_options.get()
        checklist_factories.QuestionDependencyFactory(
            question=code,
            depends_on_question=kind,
            required_answer_value=[gpu.uuid.hex],
            operator="in",
        )
        exported = self.export()
        questions = exported["checklists"][0]["questions"]
        names = [q["description"] for q in questions]
        self.assertEqual(
            questions[names.index("Code name")]["dependencies"],
            [
                {
                    "depends_on": names.index("Kind"),
                    "operator": "in",
                    "required_answer_value": ["GPU"],
                }
            ],
        )

        new_call = self.imported_call(exported)
        form = new_call.workflow_steps.get(key="administrative_check").checklist
        imported_kind = form.questions.get(description="Kind")
        dependency = form.questions.get(description="Code name").dependencies.get()
        self.assertEqual(dependency.depends_on_question, imported_kind)
        self.assertEqual(
            dependency.required_answer_value,
            [imported_kind.question_options.get().uuid.hex],
        )

    def test_rule_on_a_question_of_a_group_from_outside_it_is_refused(self):
        self._add_repeating_group()
        checklist_factories.QuestionFactory(
            checklist=self.form,
            order=10,
            description="Notes",
            question_type=QuestionTypes.TEXT_INPUT,
            operator="",
        )
        exported = self.export()
        questions = exported["checklists"][0]["questions"]
        names = [q["description"] for q in questions]
        questions[names.index("Notes")]["dependencies"] = [
            {"depends_on": names.index("Code name"), "operator": "not_empty"}
        ]
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            f"checklists[0].questions[{names.index('Notes')}].dependencies[0]",
            response.data,
        )

    def _add_column_rules(self):
        group = self._add_repeating_group()
        code, kind = group.get_children()
        share = checklist_factories.QuestionFactory(
            checklist=self.form,
            parent=group,
            order=2,
            description="Share",
            question_type=QuestionTypes.NUMBER,
            min_value=0,
            operator="",
        )
        group.column_totals = [{"question": share.uuid.hex, "max": 100, "exact": True}]
        group.unique_columns = [kind.uuid.hex, code.uuid.hex]
        group.save()
        return group

    def test_rules_across_rows_travel_by_position(self):
        self._add_column_rules()
        exported = self.export()
        questions = exported["checklists"][0]["questions"]
        names = [q["description"] for q in questions]
        group_entry = questions[names.index("Codes")]
        self.assertEqual(
            group_entry["column_totals"],
            [{"question": names.index("Share"), "max": 100, "exact": True}],
        )
        self.assertEqual(
            group_entry["unique_columns"],
            [names.index("Kind"), names.index("Code name")],
        )

        new_call = self.imported_call(exported)
        form = new_call.workflow_steps.get(key="administrative_check").checklist
        group = form.questions.get(description="Codes")
        self.assertEqual(
            group.column_totals,
            [
                {
                    "question": form.questions.get(description="Share").uuid.hex,
                    "max": 100,
                    "exact": True,
                }
            ],
        )
        self.assertEqual(
            group.unique_columns,
            [
                form.questions.get(description="Kind").uuid.hex,
                form.questions.get(description="Code name").uuid.hex,
            ],
        )

    def _position(self, exported, description):
        questions = exported["checklists"][0]["questions"]
        return [q["description"] for q in questions].index(description)

    def _require_code_name_for_kind(self):
        group = self._add_repeating_group()
        code, kind = group.get_children()
        code.required = False
        code.required_when_question = kind
        code.required_when_operator = "in"
        code.required_when_value = [kind.question_options.first().uuid.hex]
        code.save()
        return code, kind

    def test_condition_that_makes_a_question_required_travels_by_position(self):
        code, kind = self._require_code_name_for_kind()
        label = kind.question_options.first().label
        exported = self.export()
        questions = exported["checklists"][0]["questions"]
        entry = questions[self._position(exported, "Code name")]
        self.assertEqual(
            entry["required_when_question"], self._position(exported, "Kind")
        )
        self.assertEqual(entry["required_when_operator"], "in")
        self.assertEqual(entry["required_when_value"], [label])
        # Only a question with one carries it.
        self.assertFalse(
            {"required_when_question", "required_when_operator", "required_when_value"}
            & set(questions[self._position(exported, "Kind")])
        )

        new_call = self.imported_call(exported)
        form = new_call.workflow_steps.get(key="administrative_check").checklist
        imported = form.questions.get(description="Code name")
        new_kind = form.questions.get(description="Kind")
        self.assertEqual(imported.required_when_question, new_kind)
        self.assertEqual(imported.required_when_operator, "in")
        self.assertEqual(
            imported.required_when_value,
            [new_kind.question_options.get(label=label).uuid.hex],
        )

    def test_condition_the_administration_refuses_is_refused(self):
        self._require_code_name_for_kind()
        for values in (
            {"required_when_question": 99},
            {"required_when_question": True},
            {"required_when_operator": "contains"},
            {"required_when_operator": ""},
            {"required_when_value": ["No such option"]},
            {"required": True},
        ):
            with self.subTest(values=values):
                document = self.export()
                position = self._position(document, "Code name")
                document["checklists"][0]["questions"][position].update(values)
                response = self.import_(document)
                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST, response.data
                )

    def _add_sum(self):
        """An overall score that adds up two criterion scores, listed after
        it, one of them a select whose options are numbers."""
        total = checklist_factories.QuestionFactory(
            checklist=self.form,
            order=20,
            description="Overall score",
            question_type=QuestionTypes.NUMBER,
            operator="",
        )
        excellence = checklist_factories.QuestionFactory(
            checklist=self.form,
            order=21,
            description="Excellence",
            question_type=QuestionTypes.SINGLE_SELECT,
            operator="",
        )
        for label in ("0", "2.5", "5"):
            checklist_factories.QuestionOptionFactory(question=excellence, label=label)
        impact = checklist_factories.QuestionFactory(
            checklist=self.form,
            order=22,
            description="Impact",
            question_type=QuestionTypes.RATING,
            operator="",
            min_value=0,
            max_value=5,
        )
        total.sum_of.set([excellence, impact])
        return total

    def test_a_sum_travels_by_position(self):
        self._add_sum()
        exported = self.export()
        questions = exported["checklists"][0]["questions"]
        entry = questions[self._position(exported, "Overall score")]
        self.assertEqual(
            entry["sum_of"],
            sorted(
                [
                    self._position(exported, "Excellence"),
                    self._position(exported, "Impact"),
                ]
            ),
        )
        # Only a sum carries it.
        self.assertNotIn("sum_of", questions[self._position(exported, "Impact")])

        new_call = self.imported_call(exported)
        form = new_call.workflow_steps.get(key="administrative_check").checklist
        imported = form.questions.get(description="Overall score")
        self.assertEqual(
            set(imported.sum_of.values_list("description", flat=True)),
            {"Excellence", "Impact"},
        )

    def test_a_sum_the_administration_refuses_is_refused(self):
        self._add_sum()
        for case in ("no such question", "not a position", "itself"):
            with self.subTest(case=case):
                document = self.export()
                position = self._position(document, "Overall score")
                entry = document["checklists"][0]["questions"][position]
                entry["sum_of"] = {
                    "no such question": [99],
                    "not a position": [True],
                    "itself": [position],
                }[case]
                response = self.import_(document)
                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST, response.data
                )

    def test_a_sum_over_an_answer_hidden_from_the_applicant_is_refused(self):
        self._add_sum()
        for case in ("required", "hidden input"):
            with self.subTest(case=case):
                document = self.export()
                questions = document["checklists"][0]["questions"]
                if case == "required":
                    questions[self._position(document, "Overall score")]["required"] = (
                        True
                    )
                else:
                    questions[self._position(document, "Impact")][
                        "hidden_from_applicant"
                    ] = True
                response = self.import_(document)
                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST, response.data
                )
                self.assertIn(
                    "cannot be required" if case == "required" else "hidden",
                    str(response.data),
                )

    def test_a_minimum_count_travels_with_the_condition(self):
        group = self._add_repeating_group()
        kind = group.get_children()[1]
        tags = checklist_factories.QuestionFactory(
            checklist=self.form,
            parent=group,
            order=2,
            description="Tags",
            question_type=QuestionTypes.MULTI_SELECT,
            operator="",
            min_selections=2,
            required_when_question=kind,
            required_when_operator="not_empty",
        )
        for label in ("A", "B"):
            checklist_factories.QuestionOptionFactory(question=tags, label=label)
        new_call = self.imported_call(self.export())
        form = new_call.workflow_steps.get(key="administrative_check").checklist
        imported = form.questions.get(description="Tags")
        self.assertEqual(imported.min_selections, 2)
        self.assertEqual(
            imported.required_when_question, form.questions.get(description="Kind")
        )

    def test_text_length_and_whole_numbers_travel(self):
        for order, (description, values) in enumerate(
            (
                (
                    "Abstract",
                    {
                        "question_type": QuestionTypes.TEXT_AREA,
                        "min_length": 200,
                        "max_length": 2500,
                    },
                ),
                (
                    "Nodes",
                    {"question_type": QuestionTypes.NUMBER, "integer_only": True},
                ),
            )
        ):
            checklist_factories.QuestionFactory(
                checklist=self.form,
                description=description,
                order=20 + order,
                operator="",
                **values,
            )
        new_call = self.imported_call(self.export())
        form = new_call.workflow_steps.get(key="administrative_check").checklist
        abstract = form.questions.get(description="Abstract")
        self.assertEqual((abstract.min_length, abstract.max_length), (200, 2500))
        self.assertTrue(form.questions.get(description="Nodes").integer_only)

    def test_a_rule_that_no_longer_holds_is_not_exported(self):
        group = self._add_column_rules()
        share = group.get_children()[2]
        share.question_type = QuestionTypes.TEXT_INPUT
        share.min_value = None
        share.save()
        exported = self.export()
        questions = exported["checklists"][0]["questions"]
        names = [q["description"] for q in questions]
        group_entry = questions[names.index("Codes")]
        self.assertNotIn("column_totals", group_entry)
        self.assertEqual(len(group_entry["unique_columns"]), 2)
        self.assertNotIn("unique_columns", questions[names.index("Kind")])
        self.imported_call(exported)

    def test_a_huge_total_in_a_document_is_refused(self):
        self._add_column_rules()
        exported = self.export()
        questions = exported["checklists"][0]["questions"]
        names = [q["description"] for q in questions]
        questions[names.index("Codes")]["column_totals"][0]["max"] = 10**400
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_rule_across_rows_must_name_a_question_of_the_group(self):
        self._add_column_rules()
        exported = self.export()
        questions = exported["checklists"][0]["questions"]
        names = [q["description"] for q in questions]
        group_position = names.index("Codes")
        for field, value in (
            ("unique_columns", [group_position]),
            ("unique_columns", [99]),
            ("column_totals", [{"question": names.index("Kind"), "max": 1}]),
        ):
            with self.subTest(field=field, value=value):
                document = self.export()
                document["checklists"][0]["questions"][group_position][field] = value
                response = self.import_(document)
                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST, response.data
                )

    def test_question_of_a_group_must_name_an_earlier_group(self):
        self._add_repeating_group()
        for parent in (99, 0):
            with self.subTest(parent=parent):
                exported = self.export()
                questions = exported["checklists"][0]["questions"]
                child = next(q for q in questions if q.get("parent") is not None)
                child["parent"] = parent
                response = self.import_(exported)
                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST, response.data
                )

    def _add_section(self):
        # The section comes after the question it holds, so an import must
        # place the question once every question of the form exists.
        section = checklist_factories.QuestionFactory(
            checklist=self.form,
            order=7,
            description="Team",
            question_type=QuestionTypes.SECTION,
            operator="",
        )
        checklist_factories.QuestionFactory(
            checklist=self.form,
            order=6,
            description="Lead",
            question_type=QuestionTypes.TEXT_INPUT,
            operator="",
            required=True,
            section=section,
        )
        checklist_factories.QuestionFactory(
            checklist=self.form,
            order=0,
            description="Panel report",
            question_type=QuestionTypes.TITLE,
            operator="",
        )
        checklist_factories.QuestionDependencyFactory(
            question=section,
            depends_on_question=self.verdict,
            required_answer_value=[self.options[0].uuid.hex],
            operator="in",
        )
        return section

    def test_layout_elements_and_sections_travel_with_the_form(self):
        self._add_section()
        exported = self.export()
        questions = exported["checklists"][0]["questions"]
        names = [q["description"] for q in questions]
        lead = questions[names.index("Lead")]
        self.assertEqual(lead["section"], names.index("Team"))
        self.assertNotIn("section", questions[names.index("Team")])

        new_call = self.imported_call(exported)
        form = new_call.workflow_steps.get(key="administrative_check").checklist
        section = form.questions.get(description="Team")
        self.assertEqual(section.question_type, QuestionTypes.SECTION)
        self.assertEqual(
            [q.description for q in section.section_questions.all()], ["Lead"]
        )
        self.assertEqual(
            form.questions.get(description="Panel report").question_type,
            QuestionTypes.TITLE,
        )
        [dependency] = section.dependencies.all()
        self.assertEqual(dependency.depends_on_question.description, "Verdict")

    def test_section_of_another_form_is_left_out_of_the_export(self):
        self._add_section()
        # Saved directly: the admin API keeps a question and its section together.
        stray = checklist_factories.QuestionFactory(
            question_type=QuestionTypes.SECTION, operator=""
        )
        self.form.questions.filter(description="Lead").update(section=stray)
        questions = self.export()["checklists"][0]["questions"]
        lead = next(q for q in questions if q["description"] == "Lead")
        self.assertNotIn("section", lead)

    def test_question_must_name_a_section_of_the_form(self):
        self._add_section()
        exported = self.export()
        questions = exported["checklists"][0]["questions"]
        names = [q["description"] for q in questions]
        for section in (99, names.index("Verdict"), True):
            with self.subTest(section=section):
                questions[names.index("Lead")]["section"] = section
                response = self.import_(exported)
                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST, response.data
                )

    def test_condition_looping_through_a_section_is_refused(self):
        self._add_section()
        exported = self.export()
        questions = exported["checklists"][0]["questions"]
        names = [q["description"] for q in questions]
        # Team is shown for a Verdict; a Verdict shown only once Lead, inside
        # Team, has an answer would wait on itself.
        questions[names.index("Verdict")]["dependencies"] = [
            {"depends_on": names.index("Lead"), "operator": "not_empty"}
        ]
        response = self.import_(exported)
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn("depend on itself", str(response.data))

    def test_required_layout_element_is_refused(self):
        self._add_section()
        exported = self.export()
        questions = exported["checklists"][0]["questions"]
        title = next(q for q in questions if q["question_type"] == "title")
        title["required"] = True
        response = self.import_(exported)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def _replay(self):
        # As a dry run copies the call: its export, imported in its place.
        document, _ = call_transfer.export_call(
            self.call, {"documents": False, "rounds": False, "offerings": False}
        )
        call, _, _ = call_transfer.import_call(
            document,
            self.call.manager,
            self.fixture.staff,
            name=self.call.name,
            forms_of=self.call,
        )
        return call

    def test_settings_of_an_earlier_type_are_left_out(self):
        # Forms changed before #1592 keep the settings of the old type.
        checklist_models.Question.objects.filter(
            description__in=["Revisions needed", "Score", "Annex"]
        ).update(question_type=QuestionTypes.TEXT_INPUT)
        checklist_factories.QuestionFactory(
            checklist=self.form,
            order=5,
            description="Agreement",
            question_type=QuestionTypes.TEXT_AREA,
            operator="",
            likert_scale_length=5,
            likert_low_label="Disagree",
            likert_allow_na=True,
        )

        exported = self.export()

        questions = exported["checklists"][0]["questions"]
        for question in questions:
            self.assertFalse(
                set(question)
                & checklist_utils.unused_type_fields(question["question_type"])
            )
        new_call = self.imported_call(yaml.safe_dump(exported))
        form = new_call.workflow_steps.get(key="administrative_check").checklist
        score = form.questions.get(description="Score")
        self.assertIsNone(score.min_value)
        self.assertEqual(form.questions.get(description="Annex").allowed_file_types, [])
        self.assertTrue(self._replay())

    def _change_type(self, question):
        return self.client.patch(
            checklist_factories.QuestionFactory.get_admin_url(question),
            {"question_type": QuestionTypes.TEXT_INPUT},
            format="json",
        )

    def test_form_with_a_changed_type_can_be_replayed(self):
        self.client.force_authenticate(self.fixture.staff)
        # The condition of "Revisions needed" names an option of the verdict.
        response = self._change_type(self.verdict)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.revisions.dependencies.all().delete()
        # The verdict's review trigger names an option too; it is cleared.
        for question in self.form.questions.all():
            response = self._change_type(question)
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        self.assertTrue(self._replay())
        self.imported_call(self.export())

    def test_triggers_with_the_default_operator_travel(self):
        checklist_factories.QuestionFactory(
            checklist=self.form,
            order=5,
            description="Budget",
            question_type=QuestionTypes.NUMBER,
            operator="equals",
            review_answer_value=3,
        )
        checklist_factories.QuestionFactory(
            checklist=self.form,
            order=6,
            description="Funded?",
            question_type=QuestionTypes.BOOLEAN,
            operator="",
            guidance_operator="equals",
            guidance_answer_value=True,
            always_show_guidance=False,
        )

        new_call = self.imported_call(self.export())

        form = new_call.workflow_steps.get(key="administrative_check").checklist
        budget = form.questions.get(description="Budget")
        self.assertEqual((budget.operator, budget.review_answer_value), ("equals", 3))
        funded = form.questions.get(description="Funded?")
        self.assertEqual(
            (funded.guidance_operator, funded.guidance_answer_value), ("equals", True)
        )
        self.assertFalse(funded.always_show_guidance)
        self.assertTrue(self._replay())

    def test_trigger_with_the_default_operator_is_checked(self):
        exported = self.export()
        revisions = exported["checklists"][0]["questions"][1]
        # A rich text answer can't equal anything.
        revisions.update(operator="equals", review_answer_value="Yes")

        response = self.import_(exported)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Operator 'equals' is not valid", str(response.data))
