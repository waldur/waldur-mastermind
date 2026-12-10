import base64
import datetime
import hashlib
import json
import os
import shutil
import tempfile
from decimal import Decimal
from io import StringIO

import reversion
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db.models.fields.files import FieldFile
from django.test import TransactionTestCase
from rest_framework.test import APITestCase
from reversion.models import Revision, Version

from waldur_core.checklist.models import Answer, ChecklistCompletion
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.configuration.testing import override_config
from waldur_core.core.models import User
from waldur_core.media import utils as media_utils
from waldur_core.media.models import File
from waldur_core.structure.models import Customer, ExternalLink
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.demo_presets import media
from waldur_mastermind.feedback.models import (
    FeedbackAudienceRule,
    FeedbackCollector,
    FeedbackReport,
)
from waldur_mastermind.feedback.tests import factories as feedback_factories
from waldur_mastermind.invoices.models import Payment, PaymentProfile
from waldur_mastermind.invoices.tests import factories as invoices_factories
from waldur_mastermind.marketplace.catalog.models import (
    OfferingFile,
    OfferingGroup,
    Screenshot,
)
from waldur_mastermind.marketplace.models import Offering
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal.models import (
    CallDocument,
    Proposal,
    ProposalDocumentation,
)
from waldur_mastermind.proposal.tests import factories as proposal_factories

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA"
    "60e6kgAAAABJRU5ErkJggg=="
)
PDF = b"%PDF-1.4\n" + bytes(range(256)) * 400 + b"\n%%EOF\n"
SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg">'
    b'<script>alert(1)</script><circle r="4"/></svg>'
)


def _sha256(content):
    return hashlib.sha256(content).hexdigest()


class MediaTestMixin:
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.path = os.path.join(self.temp_dir, "export.json")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def export(self, *args):
        output = StringIO()
        call_command("export_structure", "-o", self.path, *args, stdout=output)
        return output.getvalue()

    def import_(self, *args):
        output = StringIO()
        call_command("import_structure", "-i", self.path, *args, stdout=output)
        return output.getvalue()

    def cleanup(self, *args):
        output = StringIO()
        call_command("cleanup_structure", *args, stdout=output)
        return output.getvalue()

    def exported(self):
        with open(self.path) as f:
            return json.load(f)

    def read(self, name):
        with default_storage.open(name) as fh:
            return fh.read()


class MediaRoundTripTest(MediaTestMixin, APITestCase):
    """One reference of each kind that the export carries."""

    def setUp(self):
        super().setUp()
        # A file field: the row holds the storage name.
        self.customer = structure_factories.CustomerFactory()
        self.customer.image = SimpleUploadedFile("logo.png", PNG, "image/png")
        self.customer.save()
        # The same content again, on another row.
        self.other_customer = structure_factories.CustomerFactory()
        self.other_customer.image = SimpleUploadedFile("same.png", PNG, "image/png")
        self.other_customer.save()

        self.proposal = proposal_factories.ProposalFactory()
        self.call = self.proposal.round.call
        self.call_document = CallDocument.objects.create(
            call=self.call, description="Terms"
        )
        self.call_document.file.save("terms.pdf", ContentFile(PDF), save=True)
        self.call.documents.add(self.call_document)
        self.proposal_document = ProposalDocumentation.objects.create(
            proposal=self.proposal
        )
        self.proposal_document.file.save(
            "plan.pdf", ContentFile(PDF + b"plan"), save=True
        )

        # A checklist file answer: the answer holds the file's uuid.
        question = checklist_factories.QuestionFactory(question_type="file")
        completion = ChecklistCompletion.objects.create(
            scope_content_type=ContentType.objects.get_for_model(Proposal),
            scope_object_id=self.proposal.id,
            checklist=question.checklist,
        )
        self.answer = checklist_factories.AnswerFactory(
            completion=completion,
            question=question,
            answer_data=question.process_file_answer(
                {"name": "cv.pdf", "content": base64.b64encode(PDF + b"cv").decode()}
            ),
        )

        # A markdown link: the text holds the file's uuid.
        self.markdown_image = media_utils.store_markdown_image(
            SimpleUploadedFile("pic.png", PNG + b"pic")
        )
        self.offering = marketplace_factories.OfferingFactory(
            full_description=f"![pic](/api/media/{self.markdown_image.uuid.hex}/)"
        )

        # Files the export must leave behind: one nothing points at, and one
        # of a row in a section the export does not write.
        self.orphan_name = default_storage.save("orphan.pdf", ContentFile(PDF + b"o"))
        self.unexported = ExternalLink.objects.create(
            name="Docs",
            link="https://example.com",
            image=SimpleUploadedFile("link.png", PNG + b"link", "image/png"),
        )

        self.before = {
            file.name: (file.uuid.hex, bytes(file.content), file.mime_type)
            for file in File.objects.all()
        }

    def carried_names(self):
        return {
            self.customer.image.name,
            self.other_customer.image.name,
            self.call_document.file.name,
            self.proposal_document.file.name,
            File.objects.get(uuid=self.answer.answer_data["stored_file_id"]).name,
            self.markdown_image.name,
        }

    def test_every_referenced_file_comes_back_as_it_was(self):
        carried = self.carried_names()
        self.export()
        self.cleanup()
        self.assertFalse(File.objects.filter(name__in=carried).exists())

        output = self.import_()

        self.assertNotIn("Refused file", output)
        self.assertNotIn("No file from the export", output)
        after = {
            file.name: (file.uuid.hex, bytes(file.content), file.mime_type)
            for file in File.objects.filter(name__in=carried)
        }
        self.assertEqual(after, {name: self.before[name] for name in carried})

        customer = Customer.objects.get(uuid=self.customer.uuid)
        self.assertEqual(customer.image.name, self.customer.image.name)
        self.assertEqual(self.read(customer.image.name), PNG)
        document = CallDocument.objects.get(uuid=self.call_document.uuid)
        self.assertEqual(self.read(document.file.name), PDF)
        self.assertIn(document, document.call.documents.all())
        proposal_document = ProposalDocumentation.objects.get(
            uuid=self.proposal_document.uuid
        )
        self.assertEqual(self.read(proposal_document.file.name), PDF + b"plan")
        answer = Answer.objects.get(uuid=self.answer.uuid)
        self.assertEqual(
            bytes(File.objects.get(uuid=answer.answer_data["stored_file_id"]).content),
            PDF + b"cv",
        )
        offering = Offering.objects.get(uuid=self.offering.uuid)
        self.assertIn(self.markdown_image.uuid.hex, offering.full_description)

    def test_the_media_endpoint_serves_the_same_bytes(self):
        url = self.customer.image.url
        self.export()
        self.cleanup()
        self.import_()

        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        content = (
            b"".join(response.streaming_content)
            if response.streaming
            else response.content
        )
        self.assertEqual(content, PNG)

    def test_only_referenced_files_are_exported(self):
        self.export()

        names = {entry["name"] for entry in self.exported()["media_files"]}

        self.assertEqual(names, self.carried_names())
        self.assertNotIn(self.orphan_name, names)
        self.assertNotIn(self.unexported.image.name, names)

    def test_identical_content_is_written_once(self):
        self.export()

        entries = self.exported()["media_files"]
        blobs = os.listdir(media.media_dir_for(self.path))

        self.assertEqual(len(entries), 6)
        self.assertEqual(len(blobs), 5)
        self.assertEqual(sorted(blobs), sorted({entry["sha256"] for entry in entries}))

    def test_rows_name_their_files(self):
        self.export()

        data = self.exported()
        (customer,) = [
            row for row in data["customers"] if row["uuid"] == self.customer.uuid.hex
        ]
        (document,) = data["call_documents"]
        self.assertEqual(customer["image"], self.customer.image.name)
        self.assertEqual(document["file"], self.call_document.file.name)

    def test_a_second_import_adds_no_files(self):
        self.export()
        self.cleanup()
        self.import_()
        count = File.objects.count()

        output = self.import_()

        self.assertEqual(File.objects.count(), count)
        self.assertNotIn("Refused file", output)

    def test_without_media_a_file_is_reported_not_made_up(self):
        self.export("--no-media")
        data = self.exported()
        self.assertNotIn("media_files", data)
        self.assertFalse(os.path.exists(media.media_dir_for(self.path)))
        self.cleanup()

        output = self.import_()

        document = CallDocument.objects.get(uuid=self.call_document.uuid)
        self.assertFalse(document.file)
        self.assertIn(
            f"No file from the export for reference {self.call_document.file.name}",
            output,
        )
        customer = Customer.objects.get(uuid=self.customer.uuid)
        self.assertFalse(customer.image)

    def test_a_name_held_here_by_another_file_is_not_linked(self):
        # Another portal's upload with the same name: names keep the
        # uploader's file name, so two portals can both hold one.
        name = self.call_document.file.name
        self.export()
        self.cleanup()
        theirs = File.objects.create(
            name=name,
            content=PDF + b"theirs",
            size=len(PDF) + 6,
            mime_type="application/pdf",
            hash=_sha256(PDF + b"theirs"),
        )

        output = self.import_()

        self.assertIn(f"Refused file {name}: stored under uuid", output)
        self.assertIn(f"No file from the export for reference {name}", output)
        document = CallDocument.objects.get(uuid=self.call_document.uuid)
        self.assertFalse(document.file)
        self.assertEqual(
            bytes(File.objects.get(name=name).content), bytes(theirs.content)
        )

    def test_links_in_any_uuid_form_are_found(self):
        uuid = self.markdown_image.uuid
        refs = media.References()
        refs.add_links(
            [f"see /api/media/{str(uuid).upper()}/ and /api/media/{uuid.hex}/"]
        )
        self.assertEqual(refs.uuids, {uuid.hex})

    def test_a_dry_run_imports_nothing_and_reports_nothing_missing(self):
        carried = self.carried_names()
        self.export()
        self.cleanup()

        output = self.import_("--dry-run")

        self.assertFalse(File.objects.filter(name__in=carried).exists())
        self.assertNotIn("No file from the export", output)
        self.assertNotIn("Refused file", output)


class MediaImportChecksTest(MediaTestMixin, APITestCase):
    """The import stores a file as exported, or refuses it."""

    def write(self, content, **entry):
        media_dir = media.media_dir_for(self.path)
        os.makedirs(media_dir, exist_ok=True)
        digest = _sha256(content)
        with open(os.path.join(media_dir, digest), "wb") as fh:
            fh.write(content)
        return {
            "uuid": "ab" * 16,
            "name": "file.png",
            "mime_type": "image/png",
            "size": len(content),
            "sha256": digest,
            **entry,
        }

    def run_import(self, *entries, update=False):
        return media.import_media(
            list(entries), media.media_dir_for(self.path), update=update, dry_run=False
        )

    def test_a_good_file_is_stored_as_exported(self):
        result = self.run_import(self.write(PNG, created="2024-01-02T03:04:05+00:00"))

        self.assertEqual((result.created, result.errors), (1, []))
        stored = File.objects.get(uuid="ab" * 16)
        self.assertEqual(
            (stored.name, bytes(stored.content), stored.mime_type, stored.hash),
            ("file.png", PNG, "image/png", _sha256(PNG)),
        )
        self.assertEqual(stored.created.year, 2024)

    def test_changed_content_is_refused(self):
        entry = self.write(PNG)
        with open(
            os.path.join(media.media_dir_for(self.path), entry["sha256"]), "ab"
        ) as fh:
            fh.write(b"x")
        entry["size"] += 1

        result = self.run_import(entry)

        self.assertEqual(result.created, 0)
        self.assertIn("does not match its sha256", result.errors[0])
        self.assertFalse(File.objects.exists())

    def test_a_wrong_size_is_refused(self):
        result = self.run_import(self.write(PNG, size=1))

        self.assertIn("size", result.errors[0])

    def test_a_path_in_place_of_a_digest_is_refused(self):
        result = self.run_import(self.write(PNG, sha256="../../etc/passwd"))

        self.assertIn("malformed sha256", result.errors[0])

    def test_content_of_another_type_than_exported_is_refused(self):
        result = self.run_import(self.write(PDF, mime_type="image/png"))

        self.assertIn("content is application/pdf", result.errors[0])
        self.assertFalse(File.objects.exists())

    def test_an_svg_with_a_script_is_refused(self):
        result = self.run_import(
            self.write(SVG, name="logo.svg", mime_type="image/svg+xml")
        )

        self.assertEqual(result.errors, ["logo.svg: SVG with a script"])
        self.assertFalse(File.objects.exists())

    def test_a_clean_svg_comes_back_byte_for_byte(self):
        name = default_storage.save("clean.svg", ContentFile(SVG))
        stored = File.objects.get(name=name)
        clean = bytes(stored.content)
        self.assertNotIn(b"<script", clean)
        entry = {
            "uuid": stored.uuid.hex,
            "name": name,
            "mime_type": stored.mime_type,
            "size": len(clean),
            "sha256": _sha256(clean),
        }
        self.write(clean)
        stored.delete()

        result = self.run_import(entry)

        self.assertEqual(result.errors, [])
        self.assertEqual(bytes(File.objects.get(name=name).content), clean)

    def test_one_refused_file_does_not_stop_the_others(self):
        result = self.run_import(
            self.write(PNG, sha256="nothex"),
            self.write(
                PDF, uuid="cd" * 16, name="doc.pdf", mime_type="application/pdf"
            ),
        )

        self.assertEqual(result.created, 1)
        self.assertEqual(len(result.errors), 1)

    def test_a_stored_file_with_other_content_is_kept_unless_updating(self):
        File.objects.create(
            uuid="ab" * 16,
            name="file.png",
            content=b"old",
            size=3,
            mime_type="image/png",
            hash=_sha256(b"old"),
        )
        entry = self.write(PNG)

        kept = self.run_import(entry)
        self.assertIn("stored with other content", kept.errors[0])
        self.assertEqual(bytes(File.objects.get(name="file.png").content), b"old")

        updated = self.run_import(entry, update=True)
        self.assertEqual(updated.updated, 1)
        self.assertEqual(bytes(File.objects.get(name="file.png").content), PNG)

    def test_a_name_stored_under_another_uuid_is_refused(self):
        File.objects.create(
            uuid="ef" * 16,
            name="file.png",
            content=PNG,
            size=len(PNG),
            mime_type="image/png",
            hash=_sha256(PNG),
        )

        result = self.run_import(self.write(PNG))

        self.assertIn("stored under uuid", result.errors[0])


class MediaCleanupTest(MediaTestMixin, APITestCase):
    def setUp(self):
        super().setUp()
        self.user = structure_factories.UserFactory()
        self.user.image = SimpleUploadedFile("me.png", PNG, "image/png")
        self.user.save()
        self.customer = structure_factories.CustomerFactory()
        self.customer.image = SimpleUploadedFile("org.png", PNG + b"org", "image/png")
        self.customer.save()
        self.orphan = default_storage.save("orphan.pdf", ContentFile(PDF))
        self.logo = default_storage.save("sidebar.png", ContentFile(PNG + b"logo"))
        self.linked = media_utils.store_markdown_image(
            SimpleUploadedFile("pic.png", PNG + b"pic")
        )
        self.user.description = f"![me](/api/media/{self.linked.uuid.hex}/)"
        self.user.save()

    def test_cleanup_deletes_the_files_nothing_points_at(self):
        customer_image = self.customer.image.name
        with override_config(SIDEBAR_LOGO=self.logo):
            output = self.cleanup("--skip-users")

            names = set(File.objects.values_list("name", flat=True))

        self.assertEqual(names, {self.user.image.name, self.logo, self.linked.name})
        self.assertNotIn(customer_image, names)
        self.assertNotIn(self.orphan, names)
        self.assertIn("Deleting unreferenced media files", output)

    def test_skip_media_keeps_them(self):
        self.cleanup("--skip-users", "--skip-media")

        self.assertTrue(File.objects.filter(name=self.orphan).exists())
        self.assertTrue(File.objects.filter(name=self.customer.image.name).exists())

    def test_a_dry_run_reports_and_deletes_nothing(self):
        count = File.objects.count()

        output = self.cleanup("--skip-users", "--dry-run")

        self.assertEqual(File.objects.count(), count)
        self.assertIn("unreferenced now", output)

    def test_a_cleanup_without_users_keeps_no_user_files(self):
        self.cleanup()

        self.assertFalse(User.objects.exists())
        self.assertFalse(File.objects.filter(name=self.user.image.name).exists())


class HistoryCleanupTest(MediaTestMixin, APITestCase):
    """Cleanup deletes the saved versions of the rows it deletes, and the
    history of a kept row keeps the files it names."""

    def save_version(self, instance):
        with reversion.create_revision():
            instance.save()

    def versions_of(self, instance):
        return Version.objects.get_for_object(instance).count()

    def test_the_history_of_deleted_rows_goes_and_of_kept_rows_stays(self):
        customer = structure_factories.CustomerFactory()
        self.save_version(customer)
        user = structure_factories.UserFactory()
        self.save_version(user)
        self.assertTrue(self.versions_of(customer))
        kept = self.versions_of(user)

        output = self.cleanup("--skip-users")

        self.assertFalse(
            Version.objects.filter(
                content_type=ContentType.objects.get_for_model(Customer),
                object_id=str(customer.pk),
            ).exists()
        )
        self.assertEqual(self.versions_of(user), kept)
        self.assertFalse(Revision.objects.filter(version__isnull=True).exists())
        self.assertIn("Deleting the history of deleted rows", output)

    def test_a_kept_rows_history_keeps_the_file_it_names(self):
        user = structure_factories.UserFactory()
        user.image = SimpleUploadedFile("old.png", PNG, "image/png")
        self.save_version(user)
        old = user.image.name
        user.image = SimpleUploadedFile("new.png", PNG + b"new", "image/png")
        self.save_version(user)

        self.cleanup("--skip-users")

        names = set(File.objects.values_list("name", flat=True))
        self.assertIn(old, names)
        self.assertIn(user.image.name, names)

    def test_a_deleted_rows_history_keeps_no_file(self):
        customer = structure_factories.CustomerFactory()
        customer.image = SimpleUploadedFile("old.png", PNG, "image/png")
        self.save_version(customer)
        old = customer.image.name
        customer.image = SimpleUploadedFile("new.png", PNG + b"new", "image/png")
        self.save_version(customer)

        self.cleanup("--skip-users")

        self.assertFalse(File.objects.filter(name=old).exists())


def snapshot(model, exclude=("id", "modified")):
    """Every row of ``model`` by uuid, with related rows named by uuid and
    files by storage name: comparable across a cleanup and an import, which
    give the rows new ids."""
    rows = {}
    for obj in model.objects.all():
        values = {}
        for field in model._meta.concrete_fields:
            if field.name in exclude:
                continue
            value = getattr(obj, field.name)
            if field.is_relation:
                value = value.uuid.hex if value is not None else None
            elif isinstance(value, FieldFile):
                value = value.name or None
            values[field.name] = value
        for field in model._meta.many_to_many:
            values[field.name] = sorted(
                related.uuid.hex for related in getattr(obj, field.name).all()
            )
        rows[obj.uuid.hex] = values
    return rows


class FileRowsRoundTripTest(MediaTestMixin, APITestCase):
    """The sections that carry rows with files: offering groups,
    screenshots and files, payments, and feedback."""

    MODELS = (
        OfferingGroup,
        Screenshot,
        OfferingFile,
        PaymentProfile,
        Payment,
        FeedbackCollector,
        FeedbackAudienceRule,
        FeedbackReport,
    )

    def setUp(self):
        super().setUp()
        customer = structure_factories.CustomerFactory()
        self.group = marketplace_factories.OfferingGroupFactory(
            customer=customer,
            description="Partitions of one cluster",
            icon=SimpleUploadedFile("group.png", PNG, "image/png"),
        )
        self.offering = marketplace_factories.OfferingFactory(
            customer=customer, offering_group=self.group
        )
        screenshot = marketplace_factories.ScreenshotFactory(
            offering=self.offering,
            image=SimpleUploadedFile("shot.png", PNG + b"shot", "image/png"),
        )
        Screenshot.objects.filter(pk=screenshot.pk).update(
            thumbnail=default_storage.save("thumb.png", ContentFile(PNG + b"t"))
        )
        marketplace_factories.OfferingFileFactory(
            offering=self.offering, file=SimpleUploadedFile("guide.pdf", PDF)
        )

        invoice = invoices_factories.InvoiceFactory(customer=customer)
        profile = invoices_factories.PaymentProfileFactory(
            organization=customer, attributes={"agreement_number": "A-1"}
        )
        invoices_factories.PaymentFactory(
            profile=profile,
            invoice=invoice,
            sum=Decimal("12.50"),
            date_of_payment=datetime.date(2025, 3, 4),
            proof=SimpleUploadedFile("proof.pdf", PDF + b"proof"),
        )

        author = structure_factories.UserFactory()
        staff = structure_factories.UserFactory(is_staff=True)
        collector = feedback_factories.FeedbackCollectorFactory()
        rule = FeedbackAudienceRule.objects.create(
            collector=collector, user_email_patterns=[".*@example.com"]
        )
        rule.customers.add(customer)
        rule.offerings.add(self.offering)
        rule.users.add(author)
        first = feedback_factories.FeedbackReportFactory(
            user=author,
            collector=collector,
            comment="The page is slow",
            state=FeedbackReport.States.TRIAGED,
            assignee=staff,
            tags=["performance"],
            screenshot=SimpleUploadedFile("report.png", PNG + b"r", "image/png"),
        )
        feedback_factories.FeedbackReportFactory(
            user=author,
            collector=collector,
            state=FeedbackReport.States.DUPLICATE,
            duplicate_of=first,
        )

        # A survey's rule is not exported and must outlive a cleanup.
        self.survey_rule = FeedbackAudienceRule.objects.create(
            survey=feedback_factories.FeedbackSurveyFactory(),
            user_email_patterns=[".*"],
        )

        self.before = {
            model: snapshot(model, ("id", "modified", "issue")) for model in self.MODELS
        }
        self.before[FeedbackAudienceRule].pop(self.survey_rule.uuid.hex)
        self.files = {file.name: bytes(file.content) for file in File.objects.all()}

    def test_the_rows_and_their_files_come_back_as_they_were(self):
        for model in self.MODELS:
            self.assertTrue(self.before[model], model)
        self.export()
        self.cleanup()
        for model in self.MODELS:
            if model is FeedbackAudienceRule:
                continue
            self.assertFalse(model.objects.exists(), model)

        output = self.import_()

        self.assertNotIn("Skipping", output)
        self.assertNotIn("No file from the export", output)
        self.assertNotIn("Refused file", output)
        after = {
            model: snapshot(model, ("id", "modified", "issue")) for model in self.MODELS
        }
        after[FeedbackAudienceRule].pop(self.survey_rule.uuid.hex)
        self.assertEqual(after, self.before)
        self.assertEqual(
            Offering.objects.get(uuid=self.offering.uuid).offering_group.uuid,
            self.group.uuid,
        )
        for row in after.values():
            for values in row.values():
                for name in values.values():
                    if isinstance(name, str) and name in self.files:
                        self.assertEqual(self.read(name), self.files[name])

    def rule_row(self, data):
        return next(
            row
            for row in data["feedback_audience_rules"]
            if row["uuid"] != self.survey_rule.uuid.hex
        )

    def test_a_rule_naming_someone_not_here_is_refused(self):
        self.export()
        self.cleanup()
        data = self.exported()
        self.rule_row(data)["user_uuids"].append("ab" * 16)
        with open(self.path, "w") as f:
            json.dump(data, f)

        output = self.import_()

        uuid = self.rule_row(data)["uuid"]
        self.assertIn(f"Skipping feedback_audience_rules {uuid}", output)
        self.assertFalse(FeedbackAudienceRule.objects.filter(uuid=uuid).exists())
        # Every other row came in.
        self.assertTrue(FeedbackReport.objects.exists())

    def test_a_skipped_rule_and_report_keep_their_links(self):
        self.export()
        rule = FeedbackAudienceRule.objects.get(
            uuid=self.rule_row(self.exported())["uuid"]
        )
        rule.users.clear()
        duplicate = FeedbackReport.objects.get(duplicate_of__isnull=False)
        FeedbackReport.objects.filter(pk=duplicate.pk).update(duplicate_of=None)

        self.import_()

        self.assertFalse(rule.users.exists())
        duplicate.refresh_from_db()
        self.assertIsNone(duplicate.duplicate_of)

    def test_a_row_the_database_refuses_does_not_undo_the_others(self):
        customer = PaymentProfile.objects.get().organization
        inactive = invoices_factories.PaymentProfileFactory(
            organization=customer, is_active=False
        )
        active = PaymentProfile.objects.exclude(pk=inactive.pk).get()
        self.export()
        # Swap which profile is active, as a later change here would: the
        # exported active profile now conflicts with the one active here.
        PaymentProfile.objects.filter(pk=active.pk).update(is_active=None)
        PaymentProfile.objects.filter(pk=inactive.pk).update(is_active=True)

        output = self.import_("--update")

        self.assertIn(f"Skipping payment_profiles {active.uuid.hex}", output)
        self.assertNotIn(f"Skipping payment_profiles {inactive.uuid.hex}", output)
        inactive.refresh_from_db()
        self.assertIsNone(inactive.is_active)

    def test_a_surveys_audience_rule_is_not_exported(self):
        self.export()

        exported = {rule["uuid"] for rule in self.exported()["feedback_audience_rules"]}
        self.assertNotIn(self.survey_rule.uuid.hex, exported)


class FastCleanupFeedbackTest(TransactionTestCase):
    """The fast cleanup truncates tables, which a test transaction refuses."""

    def test_it_deletes_feedback_and_payments(self):
        report = feedback_factories.FeedbackReportFactory()
        FeedbackAudienceRule.objects.create(
            collector=feedback_factories.FeedbackCollectorFactory(),
            user_email_patterns=[".*"],
        )
        invoices_factories.PaymentFactory()

        output = StringIO()
        call_command("cleanup_structure", "--fast", stdout=output)

        self.assertNotIn("Failed", output.getvalue())
        self.assertFalse(FeedbackReport.objects.filter(pk=report.pk).exists())
        self.assertFalse(FeedbackCollector.objects.exists())
        self.assertFalse(FeedbackAudienceRule.objects.exists())
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(PaymentProfile.objects.exists())


class FileSectionsCoverageTest(APITestCase):
    def test_every_model_with_files_is_carried_or_listed_as_not_exported(self):
        with_files = {
            model._meta.label
            for model in apps.get_models()
            if not model._meta.proxy and media.file_fields(model)
        }
        carried = set(media.FILE_SECTIONS.values())

        self.assertEqual(with_files - carried - media.NOT_EXPORTED, set())
        self.assertEqual(carried & media.NOT_EXPORTED, set())
        self.assertEqual(media.NOT_EXPORTED - with_files, set())

    def test_every_carried_section_is_one_the_export_writes(self):
        temp_dir = tempfile.mkdtemp()
        try:
            path = os.path.join(temp_dir, "export.json")
            call_command(
                "export_structure", "-o", path, "--no-media", stdout=StringIO()
            )
            with open(path) as f:
                sections = set(json.load(f))
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

        self.assertEqual(set(media.FILE_SECTIONS) - sections, set())
