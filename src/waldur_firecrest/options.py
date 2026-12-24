from __future__ import annotations

from dataclasses import dataclass

from waldur_core.core.typed_options import option
from waldur_core.core.validators import BackendURLValidator
from waldur_mastermind.marketplace.plugin_options import PluginOptions


@dataclass(frozen=True)
class FirecrestPluginOptions(PluginOptions):
    # BackendURLValidator, not URLField: FirecREST commonly sits next to
    # Waldur under a single-label service name (http://firecrest:5000).
    firecrest_api_url: str | None = option(
        allow_blank=True,
        allow_null=True,
        validators=(BackendURLValidator(schemes=["http", "https"]),),
        help_text="FirecREST v2 API URL users of this SLURM offering work through "
        "(jobs, files, cluster status). Must also be listed in the "
        "FIRECREST_ALLOWED_API_URLS setting. Leave empty to run no jobs through "
        "Waldur; with a slurm-monitor URL the workspace is then read-only.",
    )
    firecrest_system_name: str | None = option(
        allow_blank=True,
        allow_null=True,
        help_text="Name of the cluster in FirecREST's systems list.",
    )
    slurm_monitor_api_url: str | None = option(
        allow_blank=True,
        allow_null=True,
        validators=(BackendURLValidator(schemes=["http", "https"]),),
        help_text="slurm-monitor API URL (ending in /api/v2) with the cluster's "
        "per-job samples (GPU, CPU, memory over time). Must also be listed in the "
        "SLURM_MONITOR_ALLOWED_API_URLS setting. Leave empty to hide job performance. "
        "Without FirecREST, the allocations get a read-only workspace from it: "
        "jobs, their performance, job statistics and software.",
    )
    slurm_monitor_cluster_name: str | None = option(
        allow_blank=True,
        allow_null=True,
        help_text="Name of the cluster in slurm-monitor (Sonar's cluster name).",
    )
