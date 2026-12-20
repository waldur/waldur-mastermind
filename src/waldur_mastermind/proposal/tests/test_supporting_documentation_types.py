"""A call can restrict the formats of supporting documents."""

import base64
import io
import os
import zipfile
from unittest import mock

import yaml
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import status, test

from waldur_core.media.tests import ole
from waldur_core.permissions.fixtures import CallRole, ProposalRole
from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.enums import ProposalStates
from waldur_mastermind.proposal.tests import factories, fixtures

CHECKLIST_TESTS = os.path.join(
    os.path.dirname(__file__), "..", "..", "..", "waldur_core", "checklist", "tests"
)


def _pdf(name="annex.pdf"):
    return SimpleUploadedFile(name, b"%PDF-1.4\n%%EOF\n")


def _docx(name="annex.docx"):
    with open(os.path.join(CHECKLIST_TESTS, "minimal_word_file.docx"), "rb") as f:
        return SimpleUploadedFile(name, f.read())


def _png(name="annex.png"):
    return SimpleUploadedFile(
        name,
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA"
            "60e6kgAAAABJRU5ErkJggg=="
        ),
    )


def _jpeg(name="annex.jpg"):
    return SimpleUploadedFile(
        name,
        b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9",
    )


def _odt(name="annex.odt"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        # Stored first and uncompressed, as the format requires.
        archive.writestr(
            zipfile.ZipInfo("mimetype"), "application/vnd.oasis.opendocument.text"
        )
        archive.writestr("content.xml", "<office:document-content/>")
    return SimpleUploadedFile(name, buffer.getvalue())


def _doc(name="annex.doc", stream="WordDocument"):
    return SimpleUploadedFile(name, ole.compound_file(stream))


EVERY_FORMAT = ["pdf", "png", "jpeg", "doc", "docx", "odt"]


def restrict(call, formats):
    """Write the config row directly: the API refuses to narrow the formats
    of a call that already has proposals, which ConfigurationTest covers."""
    models.CallProposalFieldConfig.objects.filter(call=call).update(
        supporting_documentation_types=formats
    )
    # The reverse one-to-one cache would still hold the old row.
    call.refresh_from_db()


class AttachTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.url = factories.ProposalFactory.get_url(
            self.proposal, action="attach_document"
        )
        self.client.force_authenticate(self.fixture.staff)

    def attach(self, upload):
        return self.client.post(self.url, {"file": upload}, format="multipart")

    def test_a_call_without_the_setting_accepts_every_format(self):
        self.assertEqual(self.attach(_pdf()).status_code, status.HTTP_200_OK)
        self.assertEqual(self.attach(_docx()).status_code, status.HTTP_200_OK)
        self.assertEqual(self.proposal.proposaldocumentation_set.count(), 2)

    def test_pdf_only_refuses_a_docx(self):
        restrict(self.proposal.round.call, ["pdf"])

        response = self.attach(_docx())

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            [str(message) for message in response.data["file"]],
            ["This call accepts supporting documents only as PDF."],
        )
        self.assertFalse(self.proposal.proposaldocumentation_set.exists())

    def test_the_refusal_names_every_accepted_format(self):
        restrict(self.proposal.round.call, ["pdf", "odt"])

        response = self.attach(_docx())

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "This call accepts supporting documents only as PDF, ODT.",
            str(response.data["file"]),
        )

    def test_pdf_only_refuses_a_docx_renamed_to_pdf(self):
        restrict(self.proposal.round.call, ["pdf"])

        response = self.attach(_docx("annex.pdf"))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # Its name is an accepted format, so the refusal is about its content,
        # in the words every document upload uses for it.
        self.assertEqual(
            [str(message) for message in response.data["file"]],
            [
                "This file is named as a PDF file, but its content is a DOCX "
                "file. Save it in the format its extension names, or rename it."
            ],
        )
        self.assertFalse(self.proposal.proposaldocumentation_set.exists())

    def test_pdf_only_accepts_a_pdf(self):
        restrict(self.proposal.round.call, ["pdf"])

        response = self.attach(_pdf())

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.proposal.proposaldocumentation_set.count(), 1)

    def test_a_call_without_the_setting_refuses_a_docx_renamed_to_pdf(self):
        response = self.attach(_docx("annex.pdf"))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            [str(message) for message in response.data["file"]],
            [
                "This file is named as a PDF file, but its content is a DOCX "
                "file. Save it in the format its extension names, or rename it."
            ],
        )
        self.assertFalse(self.proposal.proposaldocumentation_set.exists())

    def test_pdf_and_docx_refuse_a_docx_renamed_to_pdf(self):
        restrict(self.proposal.round.call, ["pdf", "docx"])

        response = self.attach(_docx("annex.pdf"))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            [str(message) for message in response.data["file"]],
            [
                "This file is named as a PDF file, but its content is a DOCX "
                "file. Save it in the format its extension names, or rename it."
            ],
        )
        self.assertFalse(self.proposal.proposaldocumentation_set.exists())

    def test_pdf_and_png_refuse_a_png_named_pdf(self):
        restrict(self.proposal.round.call, ["pdf", "png"])

        response = self.attach(_png("annex.pdf"))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "This file is named as a PDF file, but its content is a PNG file.",
            str(response.data["file"]),
        )
        self.assertFalse(self.proposal.proposaldocumentation_set.exists())

    def test_every_format_is_accepted_under_its_own_name(self):
        uploads = [_pdf(), _png(), _jpeg(), _doc(), _docx(), _odt()]
        for formats in (EVERY_FORMAT, []):
            restrict(self.proposal.round.call, formats)
            self.proposal.proposaldocumentation_set.all().delete()
            for upload in uploads:
                upload.seek(0)
                with self.subTest(formats=formats, name=upload.name):
                    response = self.attach(upload)
                    self.assertEqual(
                        response.status_code, status.HTTP_200_OK, response.data
                    )

    def test_a_compound_file_that_is_not_a_word_document_is_refused_as_doc(self):
        # An installer or other compound file libmagic reports by its
        # container type, and an Excel workbook, both renamed .doc.
        for formats in (["doc"], ["doc", "pdf"], []):
            restrict(self.proposal.round.call, formats)
            for stream in ("Foo", "Workbook"):
                with self.subTest(formats=formats, stream=stream):
                    response = self.attach(_doc(stream=stream))

                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self.proposal.proposaldocumentation_set.exists())

    def test_doc_names_the_format_a_non_word_compound_file_is_not(self):
        restrict(self.proposal.round.call, ["doc", "pdf"])

        response = self.attach(_doc(stream="Foo"))

        self.assertEqual(
            [str(message) for message in response.data["file"]],
            [
                "This file is not a valid DOC file: its content doesn't match "
                "its extension."
            ],
        )

    def test_doc_only_accepts_a_word_document(self):
        restrict(self.proposal.round.call, ["doc"])

        response = self.attach(_doc())

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.proposal.proposaldocumentation_set.count(), 1)

    def test_a_format_outside_the_global_list_stays_refused(self):
        restrict(self.proposal.round.call, ["pdf"])
        svg = SimpleUploadedFile(
            "annex.svg", b"<svg xmlns='http://www.w3.org/2000/svg'/>"
        )

        response = self.attach(svg)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # The global check refuses it first, in its own words.
        self.assertIn("is not allowed", str(response.data["file"]))


@mock.patch(
    "waldur_mastermind.proposal.views.tasks.notify_user_about_proposal_state_update.delay"
)
class SubmitTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.call = self.proposal.round.call
        self.proposal.add_user(self.proposal.created_by, ProposalRole.MANAGER)
        # The no-workflow submission path: DRAFT -> SUBMITTED.
        models.CallWorkflowStep.objects.filter(call=self.call).delete()
        models.ProposalDocumentation.objects.create(
            proposal=self.proposal, file=_docx("budget.docx")
        )
        self.client.force_authenticate(self.fixture.staff)

    def submit(self):
        return self.client.post(
            factories.ProposalFactory.get_url(self.proposal, "submit")
        )

    def can_submit(self):
        response = self.client.get(factories.ProposalFactory.get_url(self.proposal))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data["can_submit"]

    def test_a_document_in_a_format_no_longer_accepted_is_refused(self, _notify):
        restrict(self.call, ["pdf"])

        verdict = self.can_submit()
        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        message = (
            "This call accepts supporting documents only as PDF; remove budget.docx."
        )
        self.assertIn(message, response.data)
        self.assertEqual(
            verdict,
            {
                "can_submit": False,
                "error": message,
                "code": None,
                "unanswered_questions": None,
            },
        )
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.DRAFT)

    def test_a_document_in_an_accepted_format_submits(self, _notify):
        restrict(self.call, ["pdf", "docx"])

        self.assertEqual(
            self.can_submit(),
            {
                "can_submit": True,
                "error": None,
                "code": None,
                "unanswered_questions": None,
            },
        )
        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_call_without_the_setting_submits(self, _notify):
        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_document_without_a_file_is_ignored(self, _notify):
        models.ProposalDocumentation.objects.create(proposal=self.proposal, file=None)
        restrict(self.call, ["docx"])

        self.assertEqual(self.proposal.disallowed_supporting_documents(), [])
        self.assertEqual(
            self.can_submit(),
            {
                "can_submit": True,
                "error": None,
                "code": None,
                "unanswered_questions": None,
            },
        )

    def test_a_proposal_list_reports_the_refusal(self, _notify):
        restrict(self.call, ["pdf"])

        response = self.client.get(factories.ProposalFactory.get_list_url())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        [row] = [r for r in response.data if r["uuid"] == self.proposal.uuid.hex]
        self.assertFalse(row["can_submit"]["can_submit"])
        self.assertIn("remove budget.docx", row["can_submit"]["error"])


class ConfigurationTest(test.APITestCase):
    """The fixture's call already has proposals; ``new_call`` has none."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.call.add_user(self.fixture.call_manager, CallRole.MANAGER)

    def patch(self, formats, user="call_manager", call=None):
        self.client.force_authenticate(getattr(self.fixture, user))
        return self.client.patch(
            factories.CallFactory.get_protected_url(call or self.call),
            {"proposal_field_config": {"supporting_documentation_types": formats}},
            format="json",
        )

    def stored(self, call=None):
        return models.CallProposalFieldConfig.objects.get(
            call=call or self.call
        ).supporting_documentation_types

    def test_a_new_call_accepts_every_format(self):
        self.assertEqual(self.stored(factories.CallFactory()), [])

    def test_formats_are_stored_once_each_in_a_fixed_order(self):
        call = self.fixture.new_call

        response = self.patch(["docx", "pdf", "docx"], user="staff", call=call)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.stored(call), ["pdf", "docx"])
        self.assertEqual(
            response.data["proposal_field_config"]["supporting_documentation_types"],
            ["pdf", "docx"],
        )

    def test_an_unknown_format_is_refused(self):
        call = self.fixture.new_call

        response = self.patch(["pdf", "svg"], user="staff", call=call)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.stored(call), [])

    def test_narrowing_is_refused_once_the_call_has_proposals(self):
        response = self.patch(["pdf"])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "This call already has proposals, which may hold documents in the "
            "formats you removed. Formats can be added but not removed; to "
            "accept fewer formats, duplicate the call.",
            str(response.data),
        )
        self.assertEqual(self.stored(), [])

    def test_widening_is_accepted_with_proposals(self):
        restrict(self.call, ["pdf"])

        response = self.patch(["pdf", "docx"])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.stored(), ["pdf", "docx"])

        response = self.patch([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.stored(), [])

    def test_dropping_a_format_is_refused_with_proposals(self):
        restrict(self.call, ["pdf", "docx"])

        response = self.patch(["pdf"])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.stored(), ["pdf", "docx"])


class CopyTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        restrict(self.call, ["pdf", "odt"])
        self.client.force_authenticate(self.fixture.staff)

    def test_duplicate_keeps_the_formats(self):
        response = self.client.post(
            factories.CallFactory.get_protected_url(self.call, "duplicate"),
            {"name": "Copy of the call"},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        config = models.CallProposalFieldConfig.objects.get(
            call__uuid=response.data["uuid"]
        )
        self.assertEqual(config.supporting_documentation_types, ["pdf", "odt"])

    def export(self):
        response = self.client.post(
            factories.CallFactory.get_protected_url(self.call, "export_call"),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data["export_data"]

    def import_(self, exported):
        return self.client.post(
            factories.CallFactory.get_protected_list_url("import_call"),
            {
                "manager": self.fixture.manager.uuid.hex,
                "call_data": yaml.safe_dump(exported),
            },
            format="json",
        )

    def test_export_and_import_keep_the_formats(self):
        exported = self.export()
        self.assertEqual(
            exported["proposal_field_config"]["supporting_documentation_types"],
            ["pdf", "odt"],
        )

        response = self.import_(exported)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        config = models.CallProposalFieldConfig.objects.get(
            call__uuid=response.data["call_uuid"]
        )
        self.assertEqual(config.supporting_documentation_types, ["pdf", "odt"])

    def test_an_export_without_the_setting_accepts_every_format(self):
        exported = self.export()
        del exported["proposal_field_config"]["supporting_documentation_types"]

        response = self.import_(exported)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        config = models.CallProposalFieldConfig.objects.get(
            call__uuid=response.data["call_uuid"]
        )
        self.assertEqual(config.supporting_documentation_types, [])

    def test_an_unknown_format_is_refused_on_import(self):
        exported = self.export()
        exported["proposal_field_config"]["supporting_documentation_types"] = ["exe"]

        response = self.import_(exported)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Unknown document formats: exe", str(response.data))

    def test_a_format_that_is_not_a_string_is_refused_on_import(self):
        for formats in ([["pdf"]], [{"a": 1}], [1]):
            with self.subTest(formats=formats):
                exported = self.export()
                exported["proposal_field_config"]["supporting_documentation_types"] = (
                    formats
                )

                response = self.import_(exported)

                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST, response.data
                )
                self.assertIn("must be a string", str(response.data))

    def test_null_formats_are_refused_on_import(self):
        exported = self.export()
        exported["proposal_field_config"]["supporting_documentation_types"] = None

        response = self.import_(exported)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("A list of document formats is expected", str(response.data))
