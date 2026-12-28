"""Runtime settings of policies. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class SlurmPolicySettings(
    SettingsGroup,
    slug="slurm-policy",
    fieldset="SLURM Policy",
    prefix="SLURM_POLICY_",
):
    evaluation_log_retention_days: int = setting(
        default=90,
        help_text="Number of days to retain SLURM policy evaluation log entries before automatic cleanup.",
    )
    command_history_retention_days: int = setting(
        default=90,
        help_text="Number of days to retain the SLURM commands sent for a resource by a periodic usage policy before automatic cleanup.",
    )
    command_history_max_per_resource: int = setting(
        default=500,
        help_text="Most SLURM command history entries kept for each resource of a periodic usage policy, "
        "however recent; the cleanup deletes the older ones.",
    )
