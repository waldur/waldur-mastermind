"""What a setting of a typed group accepts, for whoever writes it."""

import dataclasses
import json
import re
from collections.abc import Callable, Mapping
from enum import StrEnum
from typing import Any, NamedTuple, get_origin

from django.core.exceptions import ValidationError
from django.core.validators import EmailValidator, URLValidator

from waldur_core.core.typed_options import coerce_value


class SettingKind(StrEnum):
    """What a text, or a collection of texts, holds. An image is held as the path it
    is stored under, and ``MULTILINGUAL_IMAGE`` as a path for each language. Each value is the name of a field
    type in ``CONSTANCE_ADDITIONAL_FIELDS``, which decides how the setting is
    edited and which type clients are told."""

    COLOR = "color_field"
    COUNTRY_LIST = "country_list_field"
    EMAIL = "email_field"
    HTML = "html_field"
    IMAGE = "image_field"
    ISSUE_KEY_PREFIX = "issue_key_prefix_field"
    MARKDOWN = "markdown_field"
    MULTILINGUAL_IMAGE = "multilingual_image_field"
    NON_EMPTY = "non_empty_field"
    TEXT = "text_field"
    URL = "url_field"


def _passes(validator: Callable[[Any], None]) -> Callable[[str], bool]:
    def check(value: str) -> bool:
        try:
            validator(value)
        except ValidationError:
            return False
        return True

    return check


_is_email = _passes(EmailValidator())
_is_url = _passes(URLValidator())

# The check of a kind, and the message if it fails. Only what both the settings API
# and the Django admin refuse: a color is not here, because the admin takes any text.
_KIND_CHECKS: dict[SettingKind, tuple[Callable[[str], bool], str]] = {
    SettingKind.EMAIL: (
        lambda value: not value or _is_email(value),
        "Must be an email address.",
    ),
    SettingKind.ISSUE_KEY_PREFIX: (
        lambda value: re.fullmatch("[A-Z]{3,5}", value) is not None,
        "Must be three to five capital latin letters.",
    ),
    SettingKind.NON_EMPTY: (
        lambda value: bool(value.strip()),
        "Must not be empty.",
    ),
    SettingKind.URL: (
        lambda value: not value or _is_url(value),
        "Must be a URL.",
    ),
}


def _plain_container(value):
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, set | frozenset):
        return list(value)
    raise TypeError(f"{type(value).__name__} cannot be stored as JSON.")


def _as_json(value):
    """A copy of ``value`` as JSON reads it back. Raises if it cannot be stored."""
    return json.loads(json.dumps(value, default=_plain_container, allow_nan=False))


def _whole_number(value):
    """The number that a form or the settings API passed on as text."""
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass
    return value


class Coerced(NamedTuple):
    """A value in its declared type. ``ok`` is whether it has that type at all, and
    ``left_out`` how many items of a list or a dictionary do not."""

    value: Any
    ok: bool
    left_out: int = 0


@dataclasses.dataclass(frozen=True)
class SettingRule:
    """The declared type, choices, kind, limits and validator of one setting."""

    hint: Any
    choices: tuple[Any, ...] | None = None
    min_value: int | None = None
    max_value: int | None = None
    kind: SettingKind | None = None
    validator: Callable[[Any], Any] | None = None

    @property
    def is_container(self) -> bool:
        return get_origin(self.hint) is not None

    def _normalize(self, value):
        if not self.is_container:
            return value
        value = _as_json(value)
        if self.hint == tuple[int, ...] and isinstance(value, list):
            return [_whole_number(item) for item in value]
        if self.kind is SettingKind.MULTILINGUAL_IMAGE and isinstance(value, dict):
            # A language whose image was cleared.
            return {
                language: path
                for language, path in value.items()
                if path not in (None, "")
            }
        return value

    def normalize(self, value):
        """``value`` as it is stored: a list or a dictionary becomes a plain copy.

        A value that cannot be stored is returned as it is, for ``errors``."""
        try:
            return self._normalize(value)
        except (TypeError, ValueError):
            return value

    def coerce(self, value) -> Coerced:
        """``value`` as a snapshot of the group holds it. A list or a dictionary
        shares nothing with ``value``."""
        try:
            value = self._normalize(value)
        except (TypeError, ValueError):
            return Coerced(None, ok=False)
        coerced, ok = coerce_value(self.hint, value, choices=self.choices)
        left_out = len(value) - len(coerced) if ok and self.is_container else 0
        return Coerced(coerced, ok, left_out)

    def errors(self, value) -> list[str]:
        """Why ``value`` breaks the rule. The messages leave the value out: it
        may be a secret. They are not translated: defaults are checked while Django
        settings load."""
        coerced = self.coerce(value)
        if not coerced.ok:
            if self.choices is not None and not self.is_container:
                return ["Must be one of the choices."]
            return ["Has the wrong type."]
        if coerced.left_out:
            if self.choices is not None:
                return ["Every item must be one of the choices."]
            return ["An item has the wrong type."]
        if self.min_value is not None and value < self.min_value:
            return [f"Must be at least {self.min_value}."]
        if self.max_value is not None and value > self.max_value:
            return [f"Must be at most {self.max_value}."]
        if self.kind in _KIND_CHECKS:
            check, message = _KIND_CHECKS[self.kind]
            if not check(value):
                return [message]
        if self.validator is not None:
            try:
                self.validator(self.normalize(value))
            except ValidationError as error:
                return error.messages
        return []
