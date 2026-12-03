"""A resource API key's value, for a module that acts with the key itself.

Such a module, the S3 bucket browser say, signs its calls to the backend with
the key's value, so it may only use a key the backend accepts and must not
read the stored ciphertext on its own.
"""

from cryptography.fernet import InvalidToken
from django.utils.translation import gettext_lazy as _

from waldur_core.core import encryption
from waldur_core.core.exceptions import IncorrectStateException

from . import models


def is_usable(api_key: models.ResourceApiKey) -> bool:
    """Whether the backend accepts the key's stored value.

    Only an OK key is guaranteed live at the backend; a transitional key's
    stored value may not match it, and a paused one is refused.
    """
    return api_key.state == models.ResourceApiKey.States.OK


def secret_of(api_key: models.ResourceApiKey) -> str:
    """The key's value in plain text."""
    try:
        return encryption.decrypt_value(api_key.key_ciphertext)
    except InvalidToken:
        raise IncorrectStateException(
            _(
                "The stored API key cannot be decrypted with the configured "
                "encryption keys; check FIELD_ENCRYPTION_KEY and "
                "FIELD_ENCRYPTION_KEY_FALLBACKS."
            )
        )
