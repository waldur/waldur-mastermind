import os
import struct

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils.deconstruct import deconstructible
from django.utils.translation import gettext_lazy as _

# max bytes to read for file type detection
READ_SIZE = 5 * (1024 * 1024)  # 5MB


@deconstructible
class FileTypeValidator:
    """
    File type validator for validating mimetypes and extensions

    Args:
        allowed_types (list): list of acceptable mimetypes e.g; ['image/jpeg', 'application/pdf']
                    see https://www.iana.org/assignments/media-types/media-types.xhtml
        allowed_extensions (list, optional): list of allowed file extensions e.g; ['.jpeg', '.pdf', '.docx']
    """

    type_message = _(
        "File type '%(detected_type)s' is not allowed. "
        "Allowed types are: '%(allowed_types)s'."
    )

    extension_message = _(
        "File extension '%(extension)s' is not allowed. "
        "Allowed extensions are: '%(allowed_extensions)s'."
    )

    invalid_message = _(
        "Allowed type '%(allowed_type)s' is not a valid type. "
        "See https://www.iana.org/assignments/media-types/media-types.xhtml"
    )

    def __init__(self, allowed_types, allowed_extensions=()):
        self.input_allowed_types = allowed_types
        self.allowed_mimes = self._normalize(allowed_types)
        self.allowed_exts = allowed_extensions

    def __call__(self, fileobj):
        import magic

        detected_type = magic.from_buffer(fileobj.read(READ_SIZE), mime=True)
        root, extension = os.path.splitext(fileobj.name.lower())

        # seek back to start so a valid file could be read
        # later without resetting the position
        fileobj.seek(0)

        if (
            detected_type not in self.allowed_mimes
            and detected_type.split("/")[0] not in self.allowed_mimes
        ):
            raise ValidationError(
                message=self.type_message,
                params={
                    "detected_type": detected_type,
                    "allowed_types": ", ".join(self.input_allowed_types),
                },
                code="invalid_type",
            )

        if self.allowed_exts and (extension not in self.allowed_exts):
            raise ValidationError(
                message=self.extension_message,
                params={
                    "extension": extension,
                    "allowed_extensions": ", ".join(self.allowed_exts),
                },
                code="invalid_extension",
            )

        if self.allowed_exts:
            self._check_content_matches_extension(fileobj, detected_type)

    def _check_content_matches_extension(self, fileobj, detected_type):
        """Each check above compares the content and the name against the
        allowed lists on its own, so a DOCX renamed .pdf passes a validator
        that allows both. Where the name and the content are both document
        formats, they must be the same one.

        Only validators that restrict extensions run this: an image field
        allowing any image type has no named format to hold the content to.
        """
        named_format = document_format(fileobj.name)
        if named_format is None or not is_document_type(detected_type):
            return
        content_format = content_format_of(fileobj, detected_type)
        if content_format == named_format:
            return
        if content_format is None:
            raise ValidationError(
                message=disguised_document_message(named_format),
                code=DISGUISED_DOCUMENT_CODE,
            )
        raise ValidationError(
            message=mismatched_document_message(named_format, content_format),
            code=MISMATCHED_DOCUMENT_CODE,
        )

    def _normalize(self, allowed_types):
        """
        Validate and transforms given allowed types
        e.g; wildcard character specification will be normalized as text/* -> text
        """
        allowed_mimes = []
        for allowed_type in allowed_types:
            allowed_type = (
                allowed_type.decode()
                if isinstance(allowed_type, bytes)
                else allowed_type
            )
            parts = allowed_type.split("/")
            if len(parts) == 2:
                if parts[1] == "*":
                    allowed_mimes.append(parts[0])
                else:
                    allowed_mimes.append(allowed_type)
            else:
                raise ValidationError(
                    message=self.invalid_message,
                    params={"allowed_type": allowed_type},
                    code="invalid_input",
                )

        return allowed_mimes


ImageValidator = FileTypeValidator(
    allowed_types=[
        "image/png",
        "image/gif",
        "image/jpeg",
        "image/svg",
        "image/svg+xml",
        "image/x-icon",
    ]
)


CertificateValidator = FileTypeValidator(
    allowed_types=[
        "application/x-pem-file",
        "application/x-x509-ca-cert",
        "text/plain",
    ],
    allowed_extensions=[".pem"],
)


# Document uploads, matching the file types homeport's upload dialogs offer:
# format -> (media types, extensions). Deliberately excludes SVG, an image
# format that can carry script.
DOCUMENT_FORMATS = {
    "pdf": (("application/pdf",), (".pdf",)),
    "png": (("image/png",), (".png",)),
    "jpeg": (("image/jpeg",), (".jpg", ".jpeg")),
    "doc": (
        # libmagic reports some .doc files by their OLE container type.
        ("application/msword", "application/x-ole-storage"),
        (".doc",),
    ),
    "docx": (
        ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",),
        (".docx",),
    ),
    "odt": (("application/vnd.oasis.opendocument.text",), (".odt",)),
}

DOCUMENT_FORMAT_CHOICES = (
    ("pdf", "PDF"),
    ("png", "PNG"),
    ("jpeg", "JPG/JPEG"),
    ("doc", "DOC"),
    ("docx", "DOCX"),
    ("odt", "ODT"),
)


def document_validator(formats=None) -> FileTypeValidator:
    """A validator accepting documents of ``formats``, or of every format in
    ``DOCUMENT_FORMATS`` when none are given."""
    formats = formats or list(DOCUMENT_FORMATS)
    types, extensions = [], []
    for name in formats:
        format_types, format_extensions = DOCUMENT_FORMATS[name]
        types.extend(format_types)
        extensions.extend(format_extensions)
    return FileTypeValidator(allowed_types=types, allowed_extensions=extensions)


def document_format(file_name) -> str | None:
    """The ``DOCUMENT_FORMATS`` key a file name's extension belongs to."""
    extension = os.path.splitext(str(file_name or "").lower())[1]
    for name, (_types, extensions) in DOCUMENT_FORMATS.items():
        if extension in extensions:
            return name
    return None


# The types libmagic reports an OLE compound file by. Excel, PowerPoint and
# installer packages are compound files too, so only the root entries tell
# a Word document from them.
OLE_TYPES = ("application/msword", "application/x-ole-storage")
OLE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
WORD_DOCUMENT_STREAM = "WordDocument"
_OLE_MAX_SECTOR = 0xFFFFFFFA
_OLE_NO_STREAM = 0xFFFFFFFF
_OLE_STREAM = 2
_OLE_ROOT = 5


def ole_root_entries(fileobj) -> dict[str, int] | None:
    """The entries directly under a compound file's root storage, as name ->
    object type (1 a storage, 2 a stream), or None when ``fileobj`` is not a
    compound file this can read.

    Reads only the header, the FAT and the directory (MS-CFB 2.2-2.6), and
    stops at a cycle or a sector past the end, so a crafted file cannot make
    it loop or read out of bounds.
    """

    def read_sector(number):
        if number > _OLE_MAX_SECTOR:
            raise ValueError("Not a regular sector.")
        fileobj.seek((number + 1) * sector_size)
        data = fileobj.read(sector_size)
        if len(data) != sector_size:
            raise ValueError("Sector past the end of the file.")
        return data

    try:
        fileobj.seek(0)
        header = fileobj.read(512)
        if len(header) < 512 or header[:8] != OLE_SIGNATURE:
            return None
        sector_shift = struct.unpack_from("<H", header, 30)[0]
        if sector_shift not in (9, 12):
            return None
        sector_size = 1 << sector_shift
        per_sector = sector_size // 4
        # FAT sectors, first directory sector, transaction signature, mini
        # stream cutoff, first mini FAT sector, mini FAT sectors, first DIFAT
        # sector, DIFAT sectors.
        (fat_count, first_directory, _, _, _, _, first_difat, difat_count) = (
            struct.unpack_from("<8I", header, 44)
        )

        # The FAT's own sectors: 109 listed in the header, the rest in a
        # chain of DIFAT sectors whose last entry points to the next one.
        fat_sectors = list(struct.unpack_from("<109I", header, 76))
        difat, seen = first_difat, set()
        while difat <= _OLE_MAX_SECTOR and len(seen) < difat_count:
            if difat in seen:
                return None
            seen.add(difat)
            listed = struct.unpack(f"<{per_sector}I", read_sector(difat))
            fat_sectors.extend(listed[:-1])
            difat = listed[-1]
        fat_sectors = fat_sectors[:fat_count]

        def next_sector(number):
            # Read from the one FAT sector that lists it, not the whole FAT.
            fat_sector = fat_sectors[number // per_sector]
            data = read_sector(fat_sector)
            return struct.unpack_from("<I", data, (number % per_sector) * 4)[0]

        directory, sector, seen = bytearray(), first_directory, set()
        while sector <= _OLE_MAX_SECTOR:
            if sector in seen:
                return None
            seen.add(sector)
            directory += read_sector(sector)
            sector = next_sector(sector)

        def entry(number):
            offset = number * 128
            if number == _OLE_NO_STREAM or offset + 128 > len(directory):
                return None
            name_size, kind, _, left, right, child = struct.unpack_from(
                "<HBBIII", directory, offset + 64
            )
            name = bytes(directory[offset : offset + min(name_size, 64)])
            return (
                name.decode("utf-16-le", "replace").rstrip("\0"),
                kind,
                (
                    left,
                    right,
                    child,
                ),
            )

        root = entry(0)
        if root is None or root[1] != _OLE_ROOT:
            return None
        # The root's children are a tree joined by their left and right links.
        entries, pending, seen = {}, [root[2][2]], set()
        while pending:
            number = pending.pop()
            if number in seen:
                continue
            seen.add(number)
            child = entry(number)
            if child is None:
                continue
            name, kind, (left, right, _) = child
            entries[name] = kind
            pending.extend((left, right))
        return entries
    except (IndexError, ValueError, struct.error):
        return None
    finally:
        fileobj.seek(0)


def is_word_document(fileobj) -> bool:
    """Whether a compound file holds a Word document: its root storage has
    the WordDocument stream, which an Excel workbook or an installer lacks."""
    entries = ole_root_entries(fileobj) or {}
    return entries.get(WORD_DOCUMENT_STREAM) == _OLE_STREAM


def document_content_format(fileobj) -> str | None:
    """The ``DOCUMENT_FORMATS`` key a file's content belongs to, judged from
    its bytes and not its name; None when it is none of them."""
    import magic

    fileobj.seek(0)
    detected_type = magic.from_buffer(fileobj.read(READ_SIZE), mime=True)
    fileobj.seek(0)
    return content_format_of(fileobj, detected_type)


def content_format_of(fileobj, detected_type) -> str | None:
    """``document_content_format`` for a file whose type libmagic already
    reported as ``detected_type``."""
    if detected_type in OLE_TYPES:
        return "doc" if is_word_document(fileobj) else None
    for name, (types, _extensions) in DOCUMENT_FORMATS.items():
        if detected_type in types:
            return name
    return None


def is_document_type(detected_type) -> bool:
    """Whether libmagic's ``detected_type`` is one a document format has."""
    return any(detected_type in types for types, _ in DOCUMENT_FORMATS.values())


DISGUISED_DOCUMENT_CODE = "disguised_document"
MISMATCHED_DOCUMENT_CODE = "mismatched_document"


def disguised_document_message(file_format):
    """Why a file named as a document format but holding none of them is
    refused. The upload it answers names the file already."""
    return _(
        "This file is not a valid %(format)s file: its content doesn't match "
        "its extension."
    ) % {"format": document_format_labels([file_format])}


def mismatched_document_message(file_format, content_format):
    """Why a file named as one document format but holding another is
    refused: a field accepting both would otherwise take it as the first."""
    return _(
        "This file is named as a %(format)s file, but its content is a "
        "%(content)s file. Save it in the format its extension names, or "
        "rename it."
    ) % {
        "format": document_format_labels([file_format]),
        "content": document_format_labels([content_format]),
    }


def document_format_labels(formats) -> str:
    """``formats`` as their ``DOCUMENT_FORMAT_CHOICES`` labels, for people."""
    labels = dict(DOCUMENT_FORMAT_CHOICES)
    return ", ".join(labels[name] for name in formats if name in labels)


def validate_document_formats(value):
    """A list of distinct ``DOCUMENT_FORMATS`` keys."""
    if not isinstance(value, (list, tuple)):
        raise ValidationError(_("A list of document formats is expected."))
    if not all(isinstance(name, str) for name in value):
        raise ValidationError(_("Each document format must be a string."))
    unknown = [name for name in value if name not in DOCUMENT_FORMATS]
    if unknown:
        raise ValidationError(
            _("Unknown document formats: %(formats)s.")
            % {"formats": ", ".join(str(name) for name in unknown)}
        )
    if len(set(value)) != len(value):
        raise ValidationError(_("Each document format may be listed once."))


DocumentValidator = document_validator()


def parse_email_list(value) -> list[str]:
    """Split a comma-separated email list, dropping blanks and repeats.

    Repeats are compared case-insensitively, since mail providers treat the
    address that way; the first spelling is kept.
    """
    emails = {}
    for entry in str(value or "").split(","):
        email = entry.strip()
        if email:
            emails.setdefault(email.lower(), email)
    return list(emails.values())


def validate_notification_emails(value):
    if not value:
        return value
    try:
        for email in parse_email_list(value):
            try:
                validate_email(email)
            except ValidationError:
                raise ValidationError(f"Invalid email address: {email}")

        return value

    except (TypeError, ValueError) as e:
        raise ValidationError(f"Invalid notification emails format: {e}")
