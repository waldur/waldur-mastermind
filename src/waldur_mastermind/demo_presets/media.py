"""The files a structure export carries.

Waldur keeps every uploaded file as a row of ``media_file``
(``waldur_core.media.storage.DatabaseStorage``). Other rows point at it in
four ways:

- a file or image field holds its storage ``name``;
- a checklist file answer holds its ``uuid`` as ``stored_file_id``;
- markdown text links it as ``/api/media/<uuid>/``;
- an image setting (``waldur_core.configuration``) holds its ``name``.

The export carries the referenced ``media_file`` rows with their ``name`` and
``uuid``, so every reference resolves again after an import without code for
any one model. The JSON lists each file; its bytes go beside the JSON, one
file per distinct content, named by its SHA-256.

Export and import never change a file: the import stores the exported bytes
and metadata as they are, or refuses the file and says why.
"""

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from itertools import batched
from typing import cast

import magic
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db.models import CharField, FileField, JSONField, Q, TextField
from django.db.models.functions import Cast
from django.utils.dateparse import parse_datetime
from reversion.models import Version

from waldur_core.checklist.enums import QuestionTypes
from waldur_core.checklist.models import Answer
from waldur_core.configuration import config, registry
from waldur_core.media.models import File
from waldur_core.media.storage import has_scripts

# The endpoint takes any form a uuid parses from: hex or dashed, any case.
MEDIA_LINK = re.compile(
    r"/api/media/([0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?"
    r"[0-9a-fA-F]{4}-?[0-9a-fA-F]{12})/"
)
SHA256 = re.compile(r"^[0-9a-f]{64}$")
UUID_HEX = re.compile(r"^[0-9a-f]{32}$")
SVG_TYPES = ("image/svg", "image/svg+xml")
FILE_QUESTION_TYPES = (QuestionTypes.FILE, QuestionTypes.MULTIPLE_FILES)
CONSTANCE_IMAGE_TYPES = ("image_field", "multilingual_image_field")
BATCH_SIZE = 1000

# The export sections whose rows carry file fields, with the model of their
# rows. A file field of any other model is either in a section the export
# does not write, or listed in NOT_EXPORTED below (test_media checks both).
FILE_SECTIONS = {
    "users": "core.User",
    "customers": "structure.Customer",
    "service_providers": "marketplace.ServiceProvider",
    "projects": "structure.Project",
    "category_groups": "marketplace.CategoryGroup",
    "categories": "marketplace.Category",
    "offering_groups": "marketplace.OfferingGroup",
    "offerings": "marketplace.Offering",
    "screenshots": "marketplace.Screenshot",
    "offering_files": "marketplace.OfferingFile",
    "orders": "marketplace.Order",
    "payments": "invoices.Payment",
    "feedback_reports": "feedback.FeedbackReport",
    "openstack_service_settings": "structure.ServiceSettings",
    "call_managing_organisations": "proposal.CallManagingOrganisation",
    "calls": "proposal.Call",
    "call_documents": "proposal.CallDocument",
    "rounds": "proposal.Round",
    "requested_resources": "proposal.RequestedResource",
    "proposal_documentation": "proposal.ProposalDocumentation",
}

# Models with files whose rows the export does not write yet. Their files
# follow from the references once a section writes their rows.
NOT_EXPORTED = {
    "matrix_chat.MatrixHistoryExport",
    "onboarding.OnboardingJustificationDocumentation",
    "proposal.RoundMeetingNoteDocument",
    "structure.ExternalLink",
    "support.Attachment",
    "support.TemplateAttachment",
    "waldur_rancher.Template",
}


def file_fields(model) -> list[str]:
    return [f.name for f in model._meta.get_fields() if isinstance(f, FileField)]


def media_dir_for(json_path: str) -> str:
    """Where the files of the export at ``json_path`` go: beside it, named
    after it (``export.json`` -> ``export.media``)."""
    return os.path.splitext(json_path)[0] + ".media"


def _uuid_hex(value) -> str:
    return str(value).replace("-", "").lower()


def stored_file_ids(answer_data) -> Iterator[str]:
    """The media uuids a checklist file answer holds."""
    items = answer_data if isinstance(answer_data, list) else [answer_data]
    for item in items:
        if isinstance(item, dict) and item.get("stored_file_id"):
            yield _uuid_hex(item["stored_file_id"])


def _strings(value) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _strings(item)


@dataclass
class References:
    """Media files pointed at by storage name or by uuid."""

    names: set[str] = field(default_factory=set)
    uuids: set[str] = field(default_factory=set)

    def add_links(self, texts: Iterable[str]):
        for text in texts:
            if "/api/media/" in text:
                self.uuids.update(_uuid_hex(link) for link in MEDIA_LINK.findall(text))

    def files(self):
        """The ``media_file`` rows referenced, in batches, without content."""
        for names in batched(sorted(self.names), BATCH_SIZE):
            yield from File.objects.filter(name__in=names).defer("content")
        for uuids in batched(sorted(self.uuids), BATCH_SIZE):
            yield from (
                File.objects.filter(uuid__in=uuids)
                .exclude(name__in=self.names)
                .defer("content")
            )

    def missing(self) -> list[str]:
        """The references no ``media_file`` row answers, for a report."""
        found_names, found_uuids = set(), set()
        for names in batched(sorted(self.names), BATCH_SIZE):
            found_names.update(
                File.objects.filter(name__in=names).values_list("name", flat=True)
            )
        for uuids in batched(sorted(self.uuids), BATCH_SIZE):
            found_uuids.update(
                uuid.hex
                for uuid in File.objects.filter(uuid__in=uuids).values_list(
                    "uuid", flat=True
                )
            )
        return sorted(self.names - found_names) + sorted(
            f"/api/media/{uuid}/" for uuid in self.uuids - found_uuids
        )


# Export


def add_file_names(data: dict):
    """Write each exported row's file fields as the storage names they hold
    (``None`` when empty)."""
    for section, label in FILE_SECTIONS.items():
        rows = data.get(section) or []
        if not rows:
            continue
        model = apps.get_model(label)
        fields = file_fields(model)
        names = {}
        for uuids in batched([row["uuid"] for row in rows], BATCH_SIZE):
            for values in model._meta.base_manager.filter(uuid__in=uuids).values(
                "uuid", *fields
            ):
                names[values.pop("uuid").hex] = values
        for row in rows:
            values = names.get(_uuid_hex(row["uuid"]), {})
            for name in fields:
                row[name] = values.get(name) or None


def references_in(data: dict) -> References:
    """The media files the rows of an export point at."""
    refs = References()
    for section, label in FILE_SECTIONS.items():
        fields = file_fields(apps.get_model(label))
        for row in data.get(section) or []:
            refs.names.update(row[name] for name in fields if row.get(name))
    for answer in data.get("answers") or []:
        refs.uuids.update(stored_file_ids(answer.get("answer_data")))
    refs.add_links(
        _strings({key: value for key, value in data.items() if key != "media_files"})
    )
    return refs


def export_media(refs: References, media_dir: str) -> list[dict]:
    """Write the files ``refs`` names into ``media_dir``, one file per
    distinct content named by its SHA-256, and return their list.

    Content is read a file at a time, so a large export holds one file in
    memory, not all of them."""
    os.makedirs(media_dir, mode=0o700, exist_ok=True)
    entries = []
    for stub in refs.files():
        content = bytes(File.objects.values_list("content", flat=True).get(pk=stub.pk))
        digest = hashlib.sha256(content).hexdigest()
        path = os.path.join(media_dir, digest)
        if not os.path.exists(path):
            # A fresh temporary file, created exclusively with mode 0600: a
            # fixed name could be a link someone placed in the folder, and the
            # files are as private as the rows that hold them.
            fd, partial = tempfile.mkstemp(dir=media_dir, prefix=".partial-")
            try:
                with os.fdopen(fd, "wb") as out:
                    out.write(content)
                os.replace(partial, path)
            except BaseException:
                if os.path.exists(partial):
                    os.unlink(partial)
                raise
        entries.append(
            {
                "uuid": stub.uuid.hex,
                "name": stub.name,
                "mime_type": stub.mime_type,
                "size": len(content),
                "sha256": digest,
                "created": stub.created.isoformat() if stub.created else None,
            }
        )
    return sorted(entries, key=lambda entry: entry["name"])


# Import


@dataclass
class MediaImportResult:
    created: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)
    # The files stored as the export describes them: under its uuid and its
    # name, with its content. Only these are linked to rows.
    accepted: "References" = field(default_factory=lambda: References())


def _read_checked(entry: dict, media_dir: str) -> bytes:
    """The bytes of ``entry``, or ValueError naming why they are refused."""
    if not isinstance(entry, dict):
        raise ValueError(f"malformed entry {entry!r:.80}")
    uuid = _uuid_hex(entry.get("uuid", ""))
    digest = entry.get("sha256", "")
    if not UUID_HEX.match(uuid):
        raise ValueError(f"malformed uuid {entry.get('uuid')!r}")
    if not isinstance(digest, str) or not SHA256.match(digest):
        # Only a hex digest ever names a path: a name from the file could
        # point anywhere on disk.
        raise ValueError(f"malformed sha256 {digest!r}")
    name = entry.get("name")
    if not name or not isinstance(name, str):
        raise ValueError("no name")
    name_field = File._meta.get_field("name")
    if len(name) > cast("int", cast("CharField", name_field).max_length):
        raise ValueError("name too long")
    path = os.path.join(media_dir, digest)
    try:
        with open(path, "rb") as fh:
            content = fh.read()
    except FileNotFoundError:
        raise ValueError(f"content {digest} is not in {media_dir}")
    if len(content) != entry.get("size"):
        raise ValueError(f"size {len(content)} differs from {entry.get('size')}")
    if hashlib.sha256(content).hexdigest() != digest:
        raise ValueError("content does not match its sha256")
    sniffed = magic.from_buffer(content[:1024], mime=True)
    if sniffed != entry.get("mime_type"):
        raise ValueError(
            f"content is {sniffed}, but the export says {entry.get('mime_type')}"
        )
    if sniffed in SVG_TYPES and has_scripts(content):
        # Uploads strip SVG scripts, so a file uploaded through Waldur has
        # none: this one was changed outside it or uploaded before the strip.
        raise ValueError("SVG with a script")
    return content


def import_media(
    entries: list[dict], media_dir: str, *, update: bool, dry_run: bool
) -> MediaImportResult:
    """Store each file of an export with its uuid, name, type and bytes as
    exported, or refuse it. One refused file does not stop the others."""
    result = MediaImportResult()
    for entry in entries:
        label = (
            (entry.get("name") or entry.get("uuid")) if isinstance(entry, dict) else "?"
        )
        try:
            content = _read_checked(entry, media_dir)
        except ValueError as e:
            result.errors.append(f"{label}: {e}")
            continue
        uuid, name, digest = _uuid_hex(entry["uuid"]), entry["name"], entry["sha256"]
        by_name = File.objects.filter(name=name).defer("content").first()
        by_uuid = File.objects.filter(uuid=uuid).defer("content").first()
        if by_uuid and by_uuid.name != name:
            result.errors.append(f"{label}: uuid {uuid} holds {by_uuid.name}")
            continue
        if by_name and by_name.uuid.hex != uuid:
            # A link or answer by uuid would not reach this file.
            result.errors.append(f"{label}: stored under uuid {by_name.uuid.hex}")
            continue
        if by_name and by_name.hash == digest:
            result.skipped += 1
            result.accepted.names.add(name)
            result.accepted.uuids.add(uuid)
            continue
        if by_name and not update:
            result.errors.append(f"{label}: stored with other content")
            continue
        values = {
            "content": content,
            "size": len(content),
            "mime_type": entry["mime_type"],
            "hash": digest,
        }
        if by_name:
            if not dry_run:
                File.objects.filter(pk=by_name.pk).update(**values)
            result.updated += 1
            result.accepted.names.add(name)
            result.accepted.uuids.add(uuid)
            continue
        if not dry_run:
            File.objects.create(uuid=uuid, name=name, **values)
            created = parse_datetime(entry.get("created") or "")
            if created:
                File.objects.filter(uuid=uuid).update(created=created)
        result.created += 1
        result.accepted.names.add(name)
        result.accepted.uuids.add(uuid)
    return result


def restore_file_names(
    data: dict, accepted: References, *, update: bool, skip=()
) -> int:
    """Point each imported row's file fields at the files the export names,
    except in the ``skip`` sections, and return how many fields were set.

    Only names of ``accepted`` files are set: those the import stored or
    found stored as the export describes them. A name held here by another
    file (one of this portal's uploads, say) is left unset: set, the row
    would show that file, and grant its readers access to it. Rows keep a
    file they already have unless ``update`` is given."""
    linked = 0
    for section, label in FILE_SECTIONS.items():
        rows = data.get(section) or []
        if not rows or section in skip:
            continue
        model = apps.get_model(label)
        for row in rows:
            for name in file_fields(model):
                value = row.get(name)
                if not value or value not in accepted.names:
                    continue
                rows_to_set = model._meta.base_manager.filter(uuid=row["uuid"]).exclude(
                    **{name: value}
                )
                if not update:
                    rows_to_set = rows_to_set.filter(
                        Q(**{name: ""}) | Q(**{f"{name}__isnull": True})
                    )
                linked += rows_to_set.update(**{name: value})
    return linked


def unanswered(refs: References, accepted: References) -> list[str]:
    """The references of an import no ``accepted`` file answers, for a
    report."""
    return sorted(refs.names - accepted.names) + sorted(
        f"/api/media/{uuid}/" for uuid in refs.uuids - accepted.uuids
    )


# Cleanup


def _constance_references(refs: References):
    for key in registry.definitions():
        if registry.is_secret(key):
            continue
        value = getattr(config, key, None)
        texts = list(_strings(value))
        refs.add_links(texts)
        if registry.field_type(key) in CONSTANCE_IMAGE_TYPES:
            refs.names.update(text for text in texts if text)


def references_in_database() -> References:
    """Every media file a row of the database or a setting points at."""
    refs = References()
    for model in apps.get_models():
        if model._meta.proxy or model is File:
            continue
        manager = model._meta.base_manager
        for name in file_fields(model):
            refs.names.update(
                manager.exclude(**{name: ""})
                .exclude(**{f"{name}__isnull": True})
                .values_list(name, flat=True)
                .distinct()
            )
        for column in model._meta.concrete_fields:
            if not isinstance(column, CharField | TextField | JSONField):
                continue
            # Read as the stored text: a field that encodes its value (JSON
            # kept in a text column, ciphertext) would encode the pattern too.
            refs.add_links(
                manager.annotate(_text=Cast(column.attname, TextField()))
                .filter(_text__contains="/api/media/")
                .values_list("_text", flat=True)
                .iterator(chunk_size=BATCH_SIZE)
            )
    for answer_data in Answer.objects.filter(
        question__question_type__in=FILE_QUESTION_TYPES
    ).values_list("answer_data", flat=True):
        refs.uuids.update(stored_file_ids(answer_data))
    _version_references(refs)
    _constance_references(refs)
    return refs


def _version_references(refs: References):
    """The files the saved versions (django-reversion) of rows name in their
    file fields: restoring a version brings the file back with it. Links in
    a version's text are found with every other text column."""
    for content_type_id in (
        Version.objects.values_list("content_type_id", flat=True).order_by().distinct()
    ):
        model = ContentType.objects.get_for_id(content_type_id).model_class()
        fields = file_fields(model) if model is not None else []
        if not fields:
            continue
        for serialized in (
            Version.objects.filter(content_type_id=content_type_id)
            .values_list("serialized_data", flat=True)
            .iterator(chunk_size=BATCH_SIZE)
        ):
            try:
                records = json.loads(serialized)
            except (TypeError, ValueError):
                continue
            for record in records if isinstance(records, list) else []:
                values = record.get("fields", {}) if isinstance(record, dict) else {}
                refs.names.update(
                    values[name]
                    for name in fields
                    if isinstance(values.get(name), str) and values[name]
                )


def unreferenced_media() -> tuple[list[int], int]:
    """The ``media_file`` rows nothing points at: their ids and total size."""
    refs = references_in_database()
    ids, size = [], 0
    for pk, name, uuid, file_size in File.objects.values_list(
        "pk", "name", "uuid", "size"
    ).iterator():
        if name in refs.names or uuid.hex in refs.uuids:
            continue
        ids.append(pk)
        size += file_size
    return ids, size


def delete_media(ids: list[int]):
    for batch in batched(ids, BATCH_SIZE):
        File.objects.filter(pk__in=batch).delete()
