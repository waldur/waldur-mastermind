"""A call's own labels of the Project details fields and of the panel."""

import yaml
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase
from rest_framework import status, test

from waldur_core.logging.models import Event
from waldur_core.structure.tests.factories import ScienceSubDomainFactory
from waldur_mastermind.proposal import (
    activity,
    exports,
    models,
    panel_assignment_summary,
    panel_exports,
    proposal_pdf,
    tasks,
    workflow_diff,
)
from waldur_mastermind.proposal.enums import (
    PROPOSAL_LABEL_MAX_LENGTH,
    PROPOSAL_LABELLED_FIELDS,
    ChangeRequestParts,
    ProposalFieldStates,
    WorkflowChangeKinds,
)
from waldur_mastermind.proposal.tests import factories, fixtures
from waldur_mastermind.proposal.tests.test_supporting_documentation_types import _png

LABELS = {
    "name": "Proposal ID",
    "project_summary": "Summary (abstract)",
    "science_fields": "Research field",
    "panel": "Domain Panel",
}


def set_labels(call, labels):
    models.CallProposalFieldConfig.objects.filter(call=call).update(labels=labels)
    return models.Call.objects.get(pk=call.pk)


class CleanLabelsTest(SimpleTestCase):
    def test_every_project_details_field_and_the_panel_take_a_label(self):
        labels = {name: f"Own {name}" for name in PROPOSAL_LABELLED_FIELDS}
        self.assertEqual(len(labels), 7)
        self.assertEqual(models.clean_proposal_field_labels(labels), labels)

    def test_blank_labels_are_dropped_and_spaces_collapsed(self):
        self.assertEqual(
            models.clean_proposal_field_labels(
                {"name": "  ", "description": "\u200b", "panel": " Domain \n Panel "}
            ),
            {"panel": "Domain Panel"},
        )

    def test_what_is_no_label_is_refused(self):
        for labels in (
            None,
            ["Panel"],
            {"round": "Cut-off"},
            {"panel": 1},
            {"panel": "x" * (PROPOSAL_LABEL_MAX_LENGTH + 1)},
        ):
            with self.subTest(labels=labels):
                with self.assertRaises(ValidationError):
                    models.clean_proposal_field_labels(labels)


class LabelsApiTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.proposal.round.call
        self.url = factories.CallFactory.get_protected_url(self.call)
        self.client.force_authenticate(self.fixture.call_manager)

    def patch_labels(self, labels):
        return self.client.patch(
            self.url, {"proposal_field_config": {"labels": labels}}, format="json"
        )

    def stored(self):
        return models.CallProposalFieldConfig.objects.get(call=self.call).labels

    def test_a_call_with_proposals_can_be_labelled(self):
        response = self.patch_labels(LABELS)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.stored(), LABELS)
        self.assertEqual(response.data["proposal_field_config"]["labels"], LABELS)

    def test_a_change_touches_only_the_labels_it_names(self):
        self.patch_labels(LABELS)

        response = self.patch_labels({"panel": "", "description": "Case"})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        expected = {**LABELS, "description": "Case"}
        del expected["panel"]
        self.assertEqual(self.stored(), expected)

    def test_changing_a_state_keeps_the_labels(self):
        self.patch_labels(LABELS)

        self.client.patch(
            self.url,
            {"proposal_field_config": {"field_description": "hidden"}},
            format="json",
        )

        self.assertEqual(self.stored(), LABELS)

    def test_a_label_too_long_is_refused(self):
        response = self.patch_labels({"panel": "x" * (PROPOSAL_LABEL_MAX_LENGTH + 1)})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.stored(), {})

    def test_an_applicant_reads_the_labels_on_the_public_call(self):
        self.patch_labels(LABELS)
        self.client.force_authenticate(self.fixture.proposal_creator)

        response = self.client.get(factories.CallFactory.get_public_url(self.call))

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["proposal_field_config"]["labels"], LABELS)

    def test_an_applicant_cannot_set_them(self):
        self.client.force_authenticate(self.fixture.proposal_creator)

        response = self.patch_labels(LABELS)

        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.assertEqual(self.stored(), {})


class CopiedLabelsTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = set_labels(self.fixture.call, LABELS)
        self.client.force_authenticate(self.fixture.staff)

    def test_a_duplicate_keeps_them(self):
        response = self.client.post(
            factories.CallFactory.get_protected_url(self.call, "duplicate"),
            {"name": "Copy of the call"},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        copy = models.Call.objects.get(uuid=response.data["uuid"])
        self.assertEqual(models.CallProposalFieldConfig.labels_for_call(copy), LABELS)

    def import_with(self, labels):
        exported = self.client.post(
            factories.CallFactory.get_protected_url(self.call, "export_call"), {}
        ).data["export_data"]
        exported = yaml.safe_load(exported) if isinstance(exported, str) else exported
        self.assertEqual(exported["proposal_field_config"]["labels"], LABELS)
        exported["proposal_field_config"]["labels"] = labels
        return self.client.post(
            factories.CallFactory.get_protected_list_url("import_call"),
            {
                "manager": self.fixture.manager.uuid.hex,
                "call_data": yaml.safe_dump(exported),
            },
            format="json",
        )

    def test_an_export_and_import_keep_them(self):
        response = self.import_with(LABELS)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        copy = models.Call.objects.get(uuid=response.data["call_uuid"])
        self.assertEqual(models.CallProposalFieldConfig.labels_for_call(copy), LABELS)

    def test_an_import_refuses_what_is_no_label(self):
        for labels in ({"round": "Cut-off"}, None, ["Panel"]):
            with self.subTest(labels=labels):
                response = self.import_with(labels)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_label_is_a_cosmetic_difference(self):
        self.assertEqual(
            workflow_diff._kind("proposal_field_config.labels"),
            WorkflowChangeKinds.COSMETIC,
        )


class LabelledOutputTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.plain = self.proposal.round.call

    def labelled(self):
        call = set_labels(self.plain, LABELS)
        self.proposal = models.Proposal.objects.get(pk=self.proposal.pk)
        return call

    def proposal_header(self, call):
        return next(
            exports.proposal_rows(
                exports.CallExportSchema(call), exports.proposal_queryset(call)
            )
        )

    def test_exports_without_labels_are_headed_as_before(self):
        header = self.proposal_header(self.plain)
        self.assertEqual(
            header[: len(exports.PROPOSAL_HEADERS)], exports.PROPOSAL_HEADERS
        )
        self.assertEqual(
            next(panel_assignment_summary.export_rows(self.plain, {})),
            panel_assignment_summary.EXPORT_HEADERS,
        )

    def test_the_proposal_export_uses_the_labels(self):
        header = self.proposal_header(self.labelled())

        # The name's label repeats the header of the proposal's ID.
        self.assertEqual(header[:2], ["Proposal ID", "Proposal ID (2)"])
        self.assertIn("Research field", header)
        self.assertNotIn("Science fields", header)
        self.assertEqual(len(header), len(set(header)))

    def test_the_request_sheet_uses_the_labels(self):
        call = self.labelled()
        header = next(exports.request_rows(call, exports.proposal_queryset(call)))
        self.assertEqual(header[:2], ["Proposal ID", "Proposal ID (2)"])

    def test_the_panel_exports_use_the_labels(self):
        call = self.labelled()

        sheet = panel_exports.PanelSheetSchema(call).header()
        self.assertEqual(sheet[:2], ["Proposal ID", "Proposal ID (2)"])
        self.assertIn("Research field", sheet)

        summary = next(panel_assignment_summary.export_rows(call, {}))
        self.assertIn("Domain Panel", summary)
        self.assertNotIn("Panel", summary)

        evaluations = exports.field_headers(
            call, [c.header for c in panel_exports.EVALUATION_COLUMNS]
        )
        self.assertIn("Domain Panel", evaluations)

    def test_the_pdf_uses_the_labels(self):
        proposal = {
            "panel_name": "Physics",
            "project_summary": "Short",
            "description": "Long",
        }
        facts, summary, description = proposal_pdf._application(proposal, LABELS)
        self.assertIn(
            {"label": "Domain Panel", "value": "Physics"},
            facts["facts"],
        )
        self.assertEqual(summary["heading"], "Summary (abstract)")
        self.assertEqual(description["heading"], "Description")

    def test_mail_names_the_unlocked_fields_by_their_labels(self):
        part = ChangeRequestParts.field("project_summary")
        self.assertEqual(tasks.part_label(part, self.plain), "project summary")
        self.assertEqual(
            tasks.part_label(ChangeRequestParts.DOCUMENTS, self.plain), "documents"
        )

        call = self.labelled()
        self.assertEqual(tasks.part_label(part, call), "Summary (abstract)")
        call = set_labels(call, {"supporting_documentation": "Annexes"})
        self.assertEqual(
            tasks.part_label(ChangeRequestParts.DOCUMENTS, call), "Annexes"
        )

    def test_the_submission_message_names_the_field_by_its_label(self):
        required = ProposalFieldStates.REQUIRED
        self.assertEqual(
            str(self.proposal.science_fields_error(required)),
            "Science fields are required.",
        )
        self.labelled()
        self.assertEqual(
            str(self.proposal.science_fields_error(required)),
            '"Research field" is required.',
        )
        annotated = models.Proposal.objects.annotate(
            **models.can_submit_annotations()
        ).get(pk=self.proposal.pk)
        self.assertEqual(
            str(annotated.science_fields_error(required)),
            '"Research field" is required.',
        )

    def test_the_documents_messages_name_the_field_by_its_label(self):
        messages = {
            models.supporting_documents_shortfall_message: (
                (2, 0),
                '"Annexes" needs at least 2 documents; 0 attached.',
            ),
            models.disallowed_supporting_documents_message: (
                (["a.png"], ["pdf"]),
                '"Annexes" accepts documents only as PDF; remove a.png.',
            ),
            models.supporting_document_format_message: (
                (["pdf"],),
                '"Annexes" accepts documents only as PDF.',
            ),
            models.supporting_document_pages_message: (
                ("a.pdf", 4, 3),
                'The document “a.pdf” has 4 pages; "Annexes" accepts at most 3.',
            ),
        }
        for message, (args, expected) in messages.items():
            with self.subTest(message=message.__name__):
                self.assertEqual(str(message(*args, "Annexes")), expected)

    def test_missing_documents_are_reported_under_the_label(self):
        models.CallProposalFieldConfig.objects.filter(call=self.plain).update(
            field_supporting_documentation=ProposalFieldStates.REQUIRED,
            labels={"supporting_documentation": "Annexes"},
        )
        expected = '"Annexes" needs at least 1 document; 0 attached.'
        proposals = models.Proposal.objects
        for queryset in (
            proposals.all(),
            proposals.annotate(**models.can_submit_annotations()),
        ):
            proposal = queryset.get(pk=self.proposal.pk)
            self.assertEqual(str(proposal.supporting_documents_error()), expected)

    def test_an_upload_and_the_shares_are_refused_under_the_labels(self):
        self.client.force_authenticate(self.fixture.staff)
        models.CallProposalFieldConfig.objects.filter(call=self.plain).update(
            supporting_documentation_types=["pdf"],
            labels={"supporting_documentation": "Annexes", "science_fields": "Topics"},
        )

        response = self.client.post(
            factories.ProposalFactory.get_url(self.proposal, "attach_document"),
            {"file": _png()},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('"Annexes" accepts documents only as PDF.', response.data["file"])

        response = self.client.post(
            factories.ProposalFactory.get_url(self.proposal, "update_project_details"),
            {
                "name": self.proposal.name,
                "science_fields": [
                    {"sub_domain": ScienceSubDomainFactory().uuid.hex, "share": 60}
                    for _ in range(2)
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            'The shares given under "Topics" total 120%, over 100%.', str(response.data)
        )

    def test_the_panel_event_uses_the_label(self):
        self.labelled()
        activity.log_panel_changed(self.proposal, None, self.fixture.staff)
        event = Event.objects.filter(event_type="proposal_panel_changed").latest("id")
        self.assertTrue(event.message.startswith("Domain Panel of "), event.message)
