import os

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
