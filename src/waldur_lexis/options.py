from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Self

from waldur_core.core.typed_options import option
from waldur_mastermind.marketplace.plugin_options import PluginOptions
from waldur_mastermind.marketplace.secret_options import SecretOptions


@dataclass(frozen=True)
class HeappePluginOptions(PluginOptions):
    heappe_cluster_id: str | None = option(
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE cluster id",
    )
    heappe_local_base_path: str | None = option(
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE local base path",
    )
    heappe_url: str | None = option(
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE url",
    )
    heappe_username: str | None = option(
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE username",
    )
    heappe_identifier: str | None = option(
        # Homeport submits an empty string when the field is cleared.
        allow_blank=True,
        allow_null=True,
        help_text="Identifier of the HEAppE instance this offering targets, "
        "e.g. 'it4i-heappe-prod'. Lets providers with multiple HEAppE "
        "deployments disambiguate which one a given offering uses.",
    )
    scratch_project_directory: str | None = option(
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE scratch project directory",
    )
    project_permanent_directory: str | None = option(
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE project permanent directory",
    )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> Self:
        # Legacy DB records and fixtures store heappe_cluster_id as an int even
        # though the API serializer exposes it as a nullable blankable string.
        if (
            isinstance(raw, Mapping)
            and isinstance(raw.get("heappe_cluster_id"), int)
            and not isinstance(raw.get("heappe_cluster_id"), bool)
        ):
            raw = {**raw, "heappe_cluster_id": str(raw["heappe_cluster_id"])}
        return super().from_dict(raw)


@dataclass(frozen=True, repr=False)
class HeappeSecretOptions(SecretOptions):
    heappe_cluster_password: str | None = option(
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE cluster password",
    )
    heappe_password: str | None = option(
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE password",
    )
