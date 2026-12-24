import base64
import os

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from waldur_core.core.tests.helpers import present
from waldur_core.media import validators
from waldur_core.media.tests import ole
from waldur_core.media.validators import CertificateValidator

# A minimal PEM-encoded certificate bundle. The bytes only need to be
# detected as text/plain by libmagic, which is one of the allowed types.
PEM_CONTENT = b"""-----BEGIN CERTIFICATE-----
MIIBazCCARGgAwIBAgIUABCDEF1234567890abcdefghijklmnowDQYJKoZIhvcNAQEL
-----END CERTIFICATE-----
"""

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


class CertificateValidatorTest(TestCase):
    def test_pem_file_is_accepted(self):
        certificate = SimpleUploadedFile(
            "certificate.pem", PEM_CONTENT, content_type="application/x-pem-file"
        )
        # Should not raise: a ".pem" extension must be accepted.
        CertificateValidator(certificate)

    def test_uppercase_pem_extension_is_accepted(self):
        certificate = SimpleUploadedFile(
            "CERTIFICATE.PEM", PEM_CONTENT, content_type="application/x-pem-file"
        )
        CertificateValidator(certificate)

    def test_wrong_extension_is_rejected(self):
        certificate = SimpleUploadedFile(
            "certificate.txt", PEM_CONTENT, content_type="text/plain"
        )
        with self.assertRaises(ValidationError) as context:
            CertificateValidator(certificate)
        self.assertEqual(context.exception.code, "invalid_extension")


CHECKLIST_TESTS = os.path.join(
    os.path.dirname(__file__), "..", "..", "checklist", "tests"
)


WORD_DOC = os.path.join(os.path.dirname(__file__), "files", "word.doc")


def _word_doc():
    with open(WORD_DOC, "rb") as f:
        return f.read()


def _fixture(name):
    with open(os.path.join(CHECKLIST_TESTS, name), "rb") as f:
        return f.read()


class DocumentContentFormatTest(TestCase):
    def content_format(self, content, name="annex"):
        return validators.document_content_format(SimpleUploadedFile(name, content))

    def test_each_format_is_told_from_its_content(self):
        self.assertEqual(self.content_format(b"%PDF-1.4\n%%EOF\n"), "pdf")
        self.assertEqual(
            self.content_format(_fixture("minimal_word_file.docx")), "docx"
        )
        self.assertEqual(self.content_format(PNG), "png")
        self.assertEqual(self.content_format(JPEG), "jpeg")
        self.assertEqual(self.content_format(ole.compound_file()), "doc")

    def test_the_name_does_not_matter(self):
        self.assertEqual(
            self.content_format(_fixture("minimal_word_file.docx"), "annex.pdf"),
            "docx",
        )

    def test_a_compound_file_without_a_word_document_is_no_format(self):
        for stream in ("Workbook", "PowerPoint Document", "Foo"):
            with self.subTest(stream=stream):
                self.assertIsNone(self.content_format(ole.compound_file(stream)))

    def test_a_word_document_storage_is_not_the_stream(self):
        content = ole.compound_file("WordDocument", kind=ole.STORAGE)
        self.assertIsNone(self.content_format(content))

    def test_text_is_no_format(self):
        self.assertIsNone(self.content_format(b"just text"))


class OleRootEntriesTest(TestCase):
    def entries(self, content):
        return validators.ole_root_entries(SimpleUploadedFile("annex.doc", content))

    def test_lists_the_root_entries(self):
        self.assertEqual(self.entries(ole.compound_file()), {"WordDocument": 2})

    def test_leaves_the_file_at_its_start(self):
        upload = SimpleUploadedFile("annex.doc", ole.compound_file())
        validators.ole_root_entries(upload)
        self.assertEqual(upload.tell(), 0)

    def test_a_file_that_is_not_a_compound_file(self):
        self.assertIsNone(self.entries(b"%PDF-1.4\n%%EOF\n"))

    def test_a_truncated_compound_file(self):
        self.assertIsNone(self.entries(ole.compound_file()[:700]))

    def test_a_directory_chain_that_loops(self):
        # The directory sector links back to itself.
        self.assertIsNone(self.entries(ole.compound_file(next_directory=1)))

    def test_a_directory_chain_past_the_end(self):
        self.assertIsNone(self.entries(ole.compound_file(next_directory=40)))


PDF = b"%PDF-1.4\n%%EOF\n"


class DocumentValidatorContentTest(TestCase):
    """Every document upload's content must be the format its name says,
    not only some allowed format next to some allowed extension."""

    def validate(self, name, content, validator=validators.DocumentValidator):
        upload = SimpleUploadedFile(name, content)
        validator(upload)
        return upload

    def refusal(self, name, content, validator=validators.DocumentValidator):
        with self.assertRaises(ValidationError) as context:
            self.validate(name, content, validator)
        return context.exception

    def test_each_format_is_accepted_under_its_own_name(self):
        for name, content in (
            ("annex.pdf", PDF),
            ("annex.png", PNG),
            ("annex.jpg", JPEG),
            ("annex.jpeg", JPEG),
            ("annex.doc", ole.compound_file()),
            ("written-by-word.doc", _word_doc()),
            ("annex.docx", _fixture("minimal_word_file.docx")),
            ("ANNEX.PDF", PDF),
        ):
            with self.subTest(name=name):
                self.validate(name, content)

    def test_a_docx_renamed_pdf_is_refused(self):
        error = self.refusal("annex.pdf", _fixture("minimal_word_file.docx"))
        self.assertEqual(error.code, validators.MISMATCHED_DOCUMENT_CODE)
        self.assertEqual(
            error.messages,
            [
                "This file is named as a PDF file, but its content is a DOCX "
                "file. Save it in the format its extension names, or rename it."
            ],
        )

    def test_an_image_named_as_another_image_format_is_refused(self):
        error = self.refusal("annex.jpg", PNG)
        self.assertEqual(error.code, validators.MISMATCHED_DOCUMENT_CODE)

    def test_a_compound_file_that_is_not_a_word_document_is_refused_as_doc(self):
        # A compound file libmagic reports by its container type only; an
        # Excel workbook it names as such, and the type check refuses it.
        error = self.refusal("annex.doc", ole.compound_file("Foo"))
        self.assertEqual(error.code, validators.DISGUISED_DOCUMENT_CODE)
        self.assertEqual(
            error.messages,
            [
                "This file is not a valid DOC file: its content doesn't match "
                "its extension."
            ],
        )

    def test_a_narrowed_validator_refuses_the_mismatch_too(self):
        validator = validators.document_validator(["pdf", "docx"])
        error = self.refusal("annex.pdf", _fixture("minimal_word_file.docx"), validator)
        self.assertEqual(error.code, validators.MISMATCHED_DOCUMENT_CODE)

    def test_a_type_outside_the_list_is_still_refused_by_type(self):
        error = self.refusal("annex.pdf", b"just text")
        self.assertEqual(error.code, "invalid_type")

    def test_the_file_is_left_at_its_start(self):
        upload = self.validate("annex.doc", ole.compound_file())
        self.assertEqual(upload.tell(), 0)


class RealWordDocumentTest(TestCase):
    """A .doc a word processor wrote has a mini FAT, which the header lists
    between the directory and the DIFAT: reading it one field off refused
    every such file as not a Word document."""

    def test_its_root_holds_the_word_document_stream(self):
        with open(WORD_DOC, "rb") as f:
            self.assertIn("WordDocument", present(validators.ole_root_entries(f)))

    def test_it_is_a_doc(self):
        with open(WORD_DOC, "rb") as f:
            self.assertEqual(validators.document_content_format(f), "doc")


class ImageValidatorContentTest(TestCase):
    def test_an_image_under_another_image_extension_stays_accepted(self):
        # Image fields name no extensions, so they have no format to hold
        # the content to; a PNG saved as .jpg is common and harmless there.
        validators.ImageValidator(SimpleUploadedFile("logo.jpg", PNG))
