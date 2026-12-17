from __future__ import annotations

from dataclasses import dataclass

from waldur_core.core.validators import validate_uuid
from waldur_mastermind.marketplace.plugin_options import option
from waldur_mastermind.marketplace.secret_options import SecretOptions


@dataclass(frozen=True, repr=False)
class RemoteServiceSecretOptions(SecretOptions):
    api_url: str | None = option(help_text="API URL")
    token: str | None = option(help_text="Waldur access token")
    customer_uuid: str | None = option(
        validators=(validate_uuid,),
        help_text="Organization UUID",
    )
