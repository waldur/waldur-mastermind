"""Classification of sensitive ``Offering.secret_options`` keys and the model field.

``secret_options`` is a per-plugin JSON blob: some keys hold credentials that must
be encrypted at rest, while others (e.g. ``customer_uuid``) are queried by value and
must stay plaintext. Sensitivity is decided by **key name alone**, not the offering
type: encryption (``pre_save``) and decryption (``from_db_value``) must use the same
key set, and the read path cannot see the offering type — a type-specific rule could
not be applied symmetrically, which would reopen a decryption oracle.

Kept free of any ``models`` import so ``models.py`` can import the field without a
circular import.
"""

from __future__ import annotations

import dataclasses
import json
import weakref
from collections.abc import Mapping
from typing import Any, Self

from cryptography.fernet import InvalidToken
from django.db import models

from waldur_core.core import encryption
from waldur_core.core.encryption import is_credential_key
from waldur_core.core.fields import EncryptedJSONField
from waldur_core.core.typed_options import is_field_redacted_in_repr
from waldur_mastermind.marketplace.plugin_options import PluginOptions

# Credential keys that the shared ``is_credential_key`` rule does not match.
# ``argocd_k8s_kubeconfig`` is a Rancher option, but it is classified by name (not
# offering type) so encrypt and decrypt agree; encrypting it on a non-Rancher offering,
# where it does not occur, is harmless. Non-secret metadata — endpoint URLs, usernames,
# public certificates — stays plaintext: it grants no access and keeps the column
# observable for support and for the ``customer_uuid`` value lookup.
#
# Coverage of this classification against every key the secret-options serializers
# declare is asserted by SecretOptionsClassificationDriftTest, so a newly added
# credential option cannot reach the column in cleartext unnoticed.
_EXTRA_SENSITIVE_KEYS = {"argocd_k8s_kubeconfig"}

# Sensitive keys whose value is structured rather than a string, so it is encrypted
# as one token over its JSON form. ``environ`` is a script offering's list of
# ``{"name", "value"}`` pairs, where providers put the tokens their scripts use.
# Encrypting the whole list, names included, keeps one token per key, which
# ``reencrypt_fields`` rotates like any other.
_JSON_ENCODED_KEYS = {"environ"}


def is_sensitive_key(key: str) -> bool:
    """Whether a ``secret_options`` value under this key must be encrypted at rest."""
    return (
        is_credential_key(key)
        or key in _EXTRA_SENSITIVE_KEYS
        or key in _JSON_ENCODED_KEYS
    )


def encrypt_secret_options(data, skip_encrypted=False):
    """Return a copy of ``data`` with its sensitive values encrypted.

    String values go through ``encrypt_dict_values``; a structured value under
    ``_JSON_ENCODED_KEYS`` is encrypted over its JSON form, unconditionally like the
    rest, so a planted token comes back as the string it was. ``skip_encrypted``
    is for re-encrypting raw at-rest values, as ``encrypt_dict_values`` describes.
    """
    result = encryption.encrypt_dict_values(data, is_sensitive_key, skip_encrypted)
    if not isinstance(data, dict):
        return result
    for key in _JSON_ENCODED_KEYS:
        value = data.get(key)
        if not value or (skip_encrypted and encryption.is_encrypted(value)):
            continue
        result[key] = encryption.encrypt_value(json.dumps(value))
    return result


def decrypt_secret_options(data):
    """Return a copy of at-rest ``data`` with its sensitive values decrypted.

    A value no configured key can decrypt stays the token, as in
    ``decrypt_dict_values``. A structured value stored before it was encrypted
    reads as it is.
    """
    result = encryption.decrypt_dict_values(data, is_sensitive_key)
    if not isinstance(data, dict):
        return result
    for key in _JSON_ENCODED_KEYS:
        value = data.get(key)
        if not (isinstance(value, str) and encryption.is_encrypted(value)):
            continue
        try:
            result[key] = json.loads(encryption.decrypt_value(value))
        except (InvalidToken, ValueError):
            result[key] = value
    return result


class SecretOptionsField(EncryptedJSONField):
    """``Offering.secret_options``: encrypts the sensitive-named keys."""

    def _is_sensitive_key(self, key) -> bool:
        return is_sensitive_key(key)

    # The mixin's string-only handling is replaced, not extended: it would decrypt
    # a JSON-encoded value to its JSON text and leave a structured one in clear.
    def from_db_value(self, value, expression, connection):
        value = models.JSONField.from_db_value(self, value, expression, connection)
        return decrypt_secret_options(value)

    def pre_save(self, model_instance, add):
        value = models.JSONField.pre_save(self, model_instance, add)
        return encrypt_secret_options(value)

    def encrypt_for_update(self, value):
        return encrypt_secret_options(value)


_VALIDATED_SECRET_CLASSES: weakref.WeakSet[type[SecretOptions]] = weakref.WeakSet()


@dataclasses.dataclass(frozen=True, repr=False)
class SecretOptions(PluginOptions):
    """Base class for typed, immutable offering ``secret_options`` Value Objects.

    Subclasses must use ``@dataclass(frozen=True, repr=False)`` so they inherit
    this class's redacted :meth:`__repr__` rather than generating one that would
    expose credentials in logs, tracebacks, or error trackers.
    """

    @classmethod
    def _validate_options_class(cls) -> None:
        if cls in _VALIDATED_SECRET_CLASSES:
            return
        if cls.__repr__ is not SecretOptions.__repr__:
            raise TypeError(
                f"{cls.__name__} must use @dataclass(frozen=True, repr=False) so "
                "sensitive fields stay redacted in repr()."
            )
        _VALIDATED_SECRET_CLASSES.add(cls)

    @classmethod
    def _should_redact_field(cls, field: dataclasses.Field[Any]) -> bool:
        return is_sensitive_key(field.name) or is_field_redacted_in_repr(field)

    def __post_init__(self) -> None:
        type(self)._validate_options_class()

    @classmethod
    def of(cls, offering: Any) -> Self:
        """Read this plugin's secret options from ``offering.secret_options``."""
        raw = getattr(offering, "secret_options", None)
        return cls.from_dict(raw if isinstance(raw, Mapping) else None)

    def __repr__(self) -> str:
        parts = []
        cls = type(self)
        for f in dataclasses.fields(self):
            val = getattr(self, f.name)
            sensitive = cls._should_redact_field(f)
            if sensitive and val not in (None, "", (), {}):
                rendered = "'***'"
            else:
                rendered = repr(val)
            parts.append(f"{f.name}={rendered}")
        return f"{cls.__name__}({', '.join(parts)})"
