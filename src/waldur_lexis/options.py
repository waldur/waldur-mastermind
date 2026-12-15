from __future__ import annotations

from dataclasses import dataclass

from waldur_mastermind.marketplace.plugin_options import PluginOptions, option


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
