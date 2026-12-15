import ipaddress
import logging
import re
import uuid

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat import backends as hazmat_backends
from cryptography.hazmat.primitives import serialization as hazmat_serialization
from django import template
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.utils.deconstruct import deconstructible
from django.utils.translation import gettext_lazy as _

from waldur_core.configuration import config
from waldur_core.core import exceptions
from waldur_core.core.countries import ISO_3166_1
from waldur_core.core.enums import GENDER_CHOICES, CoreStates

logger = logging.getLogger(__name__)


PHONE_REGEX = re.compile(r"^\+?[\d \-\(\)]+$")


def validate_phone_number(value):
    if not PHONE_REGEX.search(value):
        raise ValidationError("Invalid phone number format.")


def validate_name(value):
    if len(value.strip()) == 0:
        raise ValidationError(
            _("Ensure that name has at least one non-whitespace character.")
        )


def validate_uuid(value):
    try:
        return str(uuid.UUID(value))
    except (TypeError, ValueError, AttributeError):
        raise ValidationError("Invalid UUID format")


def get_project_name_regex_error(value):
    """Check a user-supplied project name against the configurable pattern.

    Returns an error message if ``PROJECT_NAME_REGEX`` is set and the whole name
    does not match it, otherwise ``None``. The check is intentionally applied
    only to user-facing project create/rename paths; system-generated project
    names (auto-provisioning, imports, proposal/Rancher composed names) are not
    subject to it. A malformed pattern is treated as an admin misconfiguration
    and skipped rather than blocking project creation.
    """
    pattern = config.PROJECT_NAME_REGEX
    if not pattern or not value:
        return None
    try:
        matches = re.fullmatch(pattern, value)
    except re.error:
        logger.warning(
            "PROJECT_NAME_REGEX is not a valid regular expression: %r", pattern
        )
        return None
    if matches:
        return None
    return config.PROJECT_NAME_REGEX_ERROR_MESSAGE or _(
        "Project name does not match the required pattern."
    )


class StateValidator:
    # Use state_enum to validate states of a model that has custom state field (e.g. RobotAccounts use RobotAccountStates)
    def __init__(self, *valid_states, state_enum=None):
        self.state_enum = state_enum
        self.valid_states = valid_states

    def __call__(self, resource):
        if resource.state not in self.valid_states:
            if self.state_enum:
                states_names = dict(self.state_enum.CHOICES)
            elif hasattr(resource, "States"):
                states_names = dict(resource.States.CHOICES)
            else:
                states_names = dict(CoreStates.choices)
            valid_states_names = [
                str(states_names[state]) for state in self.valid_states
            ]
            raise exceptions.IncorrectStateException(
                _("Valid states for operation: %s.") % ", ".join(valid_states_names)
            )


class RuntimeStateValidator(StateValidator):
    def __call__(self, resource):
        if resource.runtime_state not in self.valid_states:
            raise exceptions.IncorrectStateException(
                _("Valid runtime states for operation: %s.")
                % ", ".join(self.valid_states)
            )


class BackendURLValidator(URLValidator):
    """URL check for service endpoints and backend API addresses.

    The scheme list is Waldur's. The host grammar is Django's, except the
    public suffix is optional: internal DNS is often one label, as in
    ``http://controller:5000/v3`` or ``http://litellm:4000/v1``. Underscores
    stay rejected. A label is still letters, digits, and hyphens.

    A host made only of digits and dots is accepted only when it is a real
    IPv4 address. ``999.999.999.999``, ``256.0.0.1``, ``1.2.3``, and ``1234``
    are rejected. A hex name such as ``0x7f000001`` stays a hostname.
    """

    schemes = ["ldap", "ldaps", "http", "https", "ssh", "rdp"]

    host_re = (
        "("
        + URLValidator.hostname_re
        + URLValidator.domain_re
        + "(?:"
        + URLValidator.tld_re
        + ")?"
        + ")"
    )

    # URLValidator compiles regex from its own host_re when the class is
    # defined. Overriding host_re on a subclass does not change that compiled
    # expression, so the expression is rebuilt here. __init__ compiles it
    # case-insensitively, which is what Django does.
    # A backslash is refused anywhere: browsers read it as "/", so in
    # https://evil.com\@example.com they open evil.com while urlparse, and the
    # allowed-domains check built on it, see example.com.
    regex = (
        r"^(?:[a-z0-9.+-]*)://"
        r"(?:[^\s:@/\\]+(?::[^\s:@/\\]*)?@)?"
        # ipv4_re matches a real address such as 10.0.0.1. The lookahead then
        # rejects any other host of only digits and dots. Hex names are not
        # part of that pattern, so 0x7f000001 stays a hostname.
        r"(?:"
        + URLValidator.ipv4_re
        + "|"
        + URLValidator.ipv6_re
        + "|"
        + r"(?![0-9.]+(?::|[/?#]|\Z))"
        + host_re
        + ")"
        r"(?::[0-9]{1,5})?"
        r"(?:[/?#][^\s\\]*)?"
        r"\Z"
    )

    def __init__(self, schemes=None, **kwargs):
        kwargs.setdefault("flags", re.IGNORECASE)
        super().__init__(schemes, **kwargs)


def is_valid_ipv4_cidr(value: str) -> bool:
    # Mirrors iptools.ipv4.validate_cidr: bare addresses without /prefix are rejected.
    if not isinstance(value, str) or "/" not in value:
        return False
    try:
        ipaddress.IPv4Network(value, strict=False)
    except ValueError:
        return False
    return True


def is_valid_ipv6_cidr(value: str) -> bool:
    if not isinstance(value, str) or "/" not in value:
        return False
    try:
        ipaddress.IPv6Network(value, strict=False)
    except ValueError:
        return False
    return True


def is_valid_ipv46_cidr(value):
    return is_valid_ipv6_cidr(value) or is_valid_ipv4_cidr(value)


def validate_cidr_list(value):
    if not value.strip():
        return
    invalid_items = []
    for item in value.split(","):
        item = item.strip()
        if not is_valid_ipv46_cidr(item):
            invalid_items.append(item)
    if invalid_items:
        raise ValidationError(
            message=_("The following items are invalid: %s"),
            code="invalid",
            params=", ".join(invalid_items),
        )


def normalize_network_acl(entries: list[str]) -> list[str]:
    """Validate and canonicalise a list of CIDR strings for a network ACL.

    Bare addresses are widened to /32 or /128. Entries with host bits set are
    rejected rather than silently masked — in an access-control list, silently
    turning 203.0.113.5/24 into a whole /24 would grant far more than intended.
    """
    if not isinstance(entries, list):
        raise ValidationError(
            _("Network ACL must be a list of CIDR strings."),
            code="invalid_network_acl",
        )

    normalized = []
    for entry in entries:
        if not isinstance(entry, str) or not entry.strip():
            raise ValidationError(
                _("Network ACL entries must be non-empty strings."),
                code="invalid_network_acl",
            )
        item = entry.strip()
        try:
            network = ipaddress.ip_network(item, strict=True)
        except ValueError:
            try:
                suggestion = ipaddress.ip_network(item, strict=False)
            except ValueError:
                raise ValidationError(
                    _("%(entry)s is not a valid IP address or CIDR network."),
                    code="invalid_network_acl",
                    params={"entry": item},
                ) from None
            raise ValidationError(
                _("%(entry)s has host bits set; use %(suggestion)s instead."),
                code="invalid_network_acl",
                params={"entry": item, "suggestion": str(suggestion)},
            ) from None

        if network.prefixlen == 0:
            raise ValidationError(
                _("%(entry)s allows every address; leave the list empty instead."),
                code="invalid_network_acl",
                params={"entry": item},
            )

        text = str(network)
        if text not in normalized:
            normalized.append(text)

    return normalized


@deconstructible
class BlacklistValidator:
    message = _("This value is blacklisted.")
    code = "blacklist"
    blacklist = ()

    def __init__(self, blacklist=None, message=None, code=None):
        if blacklist is not None:
            self.blacklist = blacklist
        if message is not None:
            self.message = message
        if code is not None:
            self.code = code

    def __call__(self, value):
        if value in self.blacklist:
            raise ValidationError(self.message, code=self.code)


def validate_template_syntax(value):
    try:
        template.Template(value)
    except template.exceptions.TemplateSyntaxError as e:
        raise ValidationError(e)


def validate_ssh_public_key(ssh_key):
    if isinstance(ssh_key, str):
        ssh_key = ssh_key.encode("utf-8")

    try:
        hazmat_serialization.load_ssh_public_key(
            ssh_key, hazmat_backends.default_backend()
        )
    except (ValueError, UnsupportedAlgorithm) as e:
        logger.debug("Invalid SSH public key %s. Error: %s", ssh_key, e)
        raise ValidationError(_("Invalid SSH public key."))


def validate_x509_certificate(data):
    if isinstance(data, str):
        data = data.encode("utf-8")

    try:
        x509.load_pem_x509_certificate(data)
    except ValueError:
        raise ValidationError(_("Invalid X509 certificate."))


# ISO 3166-1 alpha-2 country codes plus "EU", matching the choices exposed on the API
ISO_3166_1_ALPHA_2_CODES = frozenset(code for code, _name in ISO_3166_1) | {"EU"}


@deconstructible
class ISO3166Alpha2Validator:
    """Validate ISO 3166-1 alpha-2 country codes."""

    message = _(
        "Enter a valid ISO 3166-1 alpha-2 country code (e.g., 'US', 'DE', 'EE')."
    )
    code = "invalid_country_code"

    def __init__(self, message=None, code=None):
        if message is not None:
            self.message = message
        if code is not None:
            self.code = code

    def __call__(self, value):
        if value and value.upper() not in ISO_3166_1_ALPHA_2_CODES:
            raise ValidationError(self.message, code=self.code)


validate_iso_3166_alpha2 = ISO3166Alpha2Validator()


VALID_PERSONAL_TITLES = {"Mr", "Ms", "Mrs", "Miss", "Dr", "Prof", "Sir", "Dame"}


def validate_personal_title(value):
    """Validate personal title against a set of allowed values."""
    if not value:
        return
    if value not in VALID_PERSONAL_TITLES:
        raise ValidationError(
            _("Invalid personal title '%(value)s'. Allowed values are: %(allowed)s."),
            params={
                "value": value,
                "allowed": ", ".join(sorted(VALID_PERSONAL_TITLES)),
            },
        )


def validate_gender(value):
    if not value:
        return
    valid_values = {key for key, _ in GENDER_CHOICES}
    if value not in valid_values:
        raise ValidationError(
            _("Invalid gender '%(value)s'. Allowed values are: %(allowed)s."),
            params={
                "value": value,
                "allowed": ", ".join(sorted(valid_values)),
            },
        )


def validate_nationalities(value):
    """Validate that nationalities is a list of valid ISO 3166-1 alpha-2 codes."""
    if not value:
        return
    if not isinstance(value, list):
        raise ValidationError(_("Nationalities must be a list."))
    for item in value:
        if not isinstance(item, str):
            raise ValidationError(_("Each nationality must be a string."))
        if item.upper() not in ISO_3166_1_ALPHA_2_CODES:
            raise ValidationError(
                _("'%(value)s' is not a valid ISO 3166-1 alpha-2 country code."),
                params={"value": item},
            )


def validate_schac_organization_type(value):
    """
    Validate SCHAC homeOrganizationType URN format.

    SCHAC URN format: urn:schac:homeOrganizationType:<country>:<type>
    Examples:
    - urn:schac:homeOrganizationType:int:university
    - urn:schac:homeOrganizationType:de:research-institution
    """
    if not value:
        return

    if not isinstance(value, str):
        raise ValidationError(_("Organization type must be a string."))

    # SCHAC URN pattern
    schac_pattern = re.compile(
        r"^urn:schac:homeOrganizationType:[a-z]{2,3}:[a-zA-Z0-9\-]+$"
    )

    # Also accept simple organization types without URN prefix
    simple_pattern = re.compile(r"^[a-zA-Z0-9\-_]+$")

    if not schac_pattern.match(value) and not simple_pattern.match(value):
        raise ValidationError(
            _(
                "Invalid organization type format. Use SCHAC URN format "
                "(e.g., 'urn:schac:homeOrganizationType:int:university') "
                "or a simple identifier (e.g., 'university')."
            )
        )


def validate_refeds_assurance_list(value):
    """
    Validate REFEDS Assurance Framework URIs.

    REFEDS assurance URIs are typically in the format:
    - https://refeds.org/assurance/IAP/...
    - https://refeds.org/assurance/ID/...
    - https://refeds.org/assurance/ATP/...
    - urn:oasis:names:tc:SAML:2.0:ac:classes:...
    """
    if not value:
        return

    if not isinstance(value, list):
        raise ValidationError(_("Assurance levels must be a list."))

    # URI patterns for assurance levels
    valid_patterns = [
        re.compile(r"^https://refeds\.org/assurance/"),
        re.compile(r"^urn:oasis:names:tc:SAML:"),
        re.compile(r"^https://"),  # Allow other HTTPS URIs
        re.compile(r"^urn:"),  # Allow other URNs
    ]

    invalid_items = []
    for item in value:
        if not isinstance(item, str):
            invalid_items.append(str(item))
            continue

        if not any(pattern.match(item) for pattern in valid_patterns):
            invalid_items.append(item)

    if invalid_items:
        raise ValidationError(
            _(
                "Invalid assurance URIs: %(items)s. "
                "Expected REFEDS assurance URIs or valid URNs."
            ),
            params={"items": ", ".join(invalid_items)},
        )


def validate_unix_path(path):
    """Validate that the given path is a valid Unix/Linux file path."""
    if not isinstance(path, str):
        raise ValidationError(_("Path must be a string."))

    if not path.strip():
        raise ValidationError(_("Path cannot be empty."))

    # Check for invalid characters in Unix paths
    NULL_CHAR = "\0"  # Null character is not allowed in Unix paths
    invalid_chars = [NULL_CHAR]
    if any(char in path for char in invalid_chars):
        raise ValidationError(_("Path contains invalid characters."))

    # Path should start with / for absolute paths (recommended for config files)
    if not path.startswith("/"):
        raise ValidationError(_("Path should be absolute (start with /)."))

    # Check path length (most Unix systems have limits)
    UNIX_PATH_MAX = 4096  # PATH_MAX on most Unix systems
    if len(path) > UNIX_PATH_MAX:
        raise ValidationError(_("Path is too long (maximum 4096 characters)."))

    # Check for path traversal attempts
    if "/../" in path or path.endswith("/..") or ".." in path.split():
        raise ValidationError(_("Path contains invalid directory traversal."))

    # Check each path component length (NAME_MAX is typically 255)
    UNIX_NAME_MAX = 255
    path_components = path.split("/")
    for component in path_components:
        if len(component) > UNIX_NAME_MAX:
            raise ValidationError(
                _("Path component is too long (maximum 255 characters).")
            )


# Quantifier, either a bare one or a bounded repetition: +, *, {2}, {2,}, {2,5}
_QUANTIFIER = r"(?:[+*]|\{\d+,?\d*\})"

# Patterns that indicate potential ReDoS vulnerability
_REDOS_PATTERNS = [
    # Nested quantifiers: (a+)+, (?P<x>a+)+, (?:a{2,})*. The group prefix is
    # optional - an earlier revision required "(?", which let the plain (a+)+
    # form, the textbook catastrophic-backtracking case, pass unnoticed.
    rf"\((?:\?P?<[^>]*>|\?:)?[^)]*{_QUANTIFIER}[^)]*\){_QUANTIFIER}",
    r"\([^)]*\|[^)]*\)[+*]{2,}",  # Overlapping alternations with quantifiers
    r"[+*]\?[+*]",  # Adjacent quantifiers
]
_REDOS_REGEX = re.compile("|".join(_REDOS_PATTERNS))
_MAX_REGEX_PATTERN_LENGTH = 200


def is_potentially_dangerous_regex(pattern: str) -> bool:
    """Check if a regex pattern might cause ReDoS.

    Returns True if the pattern exceeds the maximum length or contains
    constructs known to cause catastrophic backtracking.
    """
    if len(pattern) > _MAX_REGEX_PATTERN_LENGTH:
        return True
    return bool(_REDOS_REGEX.search(pattern))


def collect_access_email_pattern_errors(patterns) -> list[str]:
    """Collect human-readable problems with a list of access-control email patterns.

    Returns an empty list when every pattern is a usable regular expression.
    """
    if not isinstance(patterns, list | tuple):
        return ["Value must be a list of regular expressions."]

    invalid_patterns = []
    dangerous_patterns = []

    for pattern in patterns:
        if not pattern or not isinstance(pattern, str):
            invalid_patterns.append(pattern)
            continue
        try:
            re.compile(pattern)
        except re.error:
            invalid_patterns.append(pattern)
            continue
        if is_potentially_dangerous_regex(pattern):
            dangerous_patterns.append(pattern)

    errors = []
    if invalid_patterns:
        errors.append(f"Invalid regex patterns: {invalid_patterns}")
    if dangerous_patterns:
        errors.append(
            "Potentially dangerous patterns (nested quantifiers or too long): "
            f"{dangerous_patterns}"
        )
    return errors


def validate_access_email_patterns(patterns) -> None:
    """Reject email patterns that cannot be used as an access-control allowlist."""
    errors = collect_access_email_pattern_errors(patterns)
    if errors:
        raise ValidationError(errors)


def matches_access_email_pattern(patterns, email) -> bool:
    """Check whether an email is allowed by any of the access-control patterns.

    Unlike :meth:`UserDetailsMatchMixin._is_pattern_match`, which is a convenience
    filter, this is an authorization decision, so matching is deliberately strict:

    * the whole email must match the pattern (``fullmatch``), otherwise a pattern
      such as ``.*@example\\.com`` would also admit ``user@example.com.attacker.net``;
    * matching is case-insensitive, mirroring how emails are compared elsewhere
      (``email__iexact``);
    * an unusable pattern (not a string, invalid regex, potential ReDoS) never
      matches, so a broken configuration denies access rather than granting it.
    """
    if not email or not isinstance(email, str):
        return False
    if not isinstance(patterns, list | tuple):
        return False

    for pattern in patterns:
        if not pattern or not isinstance(pattern, str):
            continue
        if is_potentially_dangerous_regex(pattern):
            logger.warning(
                "Potentially dangerous regex pattern rejected: '%s'", pattern[:50]
            )
            continue
        try:
            if re.fullmatch(pattern, email, re.IGNORECASE):
                return True
        except re.error as e:
            logger.warning("Invalid regex pattern '%s': %s", pattern, e)
    return False


# Ten years. Dates far enough ahead overflow the calendar.
MAX_EXPIRATION_REMINDER_DAYS = 3650

# Each day on a reminder schedule sends every project member a mail per resource.
MAX_EXPIRATION_REMINDERS = 10


def parse_expiration_reminders(reminders) -> list[int]:
    """Days before a resource's end date in a stored reminder schedule, longest
    first. Days over MAX_EXPIRATION_REMINDER_DAYS are left out. Empty when the
    schedule is unset, not a list, holds a non-integer or is longer than
    MAX_EXPIRATION_REMINDERS: the caller falls back to its own default.

    Lenient on purpose: it reads values stored without validation (a deployment
    settings file, a remote offering) and must never break the reader."""
    if not reminders or not isinstance(reminders, list):
        return []
    if len(reminders) > MAX_EXPIRATION_REMINDERS:
        return []
    try:
        days = [int(r) for r in reminders]
    except (TypeError, ValueError):
        return []
    return sorted((d for d in days if d <= MAX_EXPIRATION_REMINDER_DAYS), reverse=True)


def validate_expiration_reminders(value) -> list[int]:
    """Validates a new reminder schedule as the offering's
    resource_expiration_reminders option does: whole days from 1 to
    MAX_EXPIRATION_REMINDER_DAYS, at most MAX_EXPIRATION_REMINDERS of them.
    Returns the days as integers; an empty schedule is allowed."""
    if not value:
        return []
    if not isinstance(value, list):
        raise ValidationError(_("Reminder days must be a list."))
    if len(value) > MAX_EXPIRATION_REMINDERS:
        raise ValidationError(
            _("At most %(limit)s reminder days are allowed."),
            params={"limit": MAX_EXPIRATION_REMINDERS},
        )
    days = []
    for item in value:
        try:
            day = int(str(item).strip())
        except (TypeError, ValueError):
            raise ValidationError(
                _("'%(value)s' is not a whole number of days."),
                params={"value": item},
            )
        if not 1 <= day <= MAX_EXPIRATION_REMINDER_DAYS:
            raise ValidationError(
                _("Reminder days must be between 1 and %(limit)s."),
                params={"limit": MAX_EXPIRATION_REMINDER_DAYS},
            )
        days.append(day)
    return days
