"""Runtime settings of custom metrics. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class MetricsSettings(
    SettingsGroup,
    slug="custom-metrics",
    fieldset="Custom Metrics",
    prefix="METRICS_",
):
    late_data_days: int = setting(
        default=7,
        help_text="Default late-data window, in days, for metric definitions that set "
        "none of their own: how far back a reported point may be timestamped.",
    )
    max_series_per_resource_metric: int = setting(
        default=500,
        help_text="Most attribute combinations one resource may report for one metric.",
    )
    max_points_per_request: int = setting(
        default=10000,
        help_text="Most metric points accepted in a single report request.",
    )
    max_otlp_body_bytes: int = setting(
        default=20 * 1024 * 1024,
        help_text="Largest OTLP metrics body accepted, after decompression, in bytes.",
    )
    default_retention_policy: str = setting(
        default="standard",
        help_text="Name of the retention policy used by metric definitions that set none.",
    )
    archive_grace_days: int = setting(
        default=30,
        help_text="Days an archived offering metric keeps its data before it is purged.",
    )
