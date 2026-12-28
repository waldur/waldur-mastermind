"""Runtime settings of POSIX ID pools. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class PosixIdPoolSettings(
    SettingsGroup,
    slug="posix-id-pools",
    fieldset="POSIX ID pools",
    prefix="POSIX_ID_POOL_",
):
    utilization_threshold: int = setting(
        default=90,
        help_text="Utilization percentage of a POSIX ID pool namespace that triggers a warning event.",
    )
