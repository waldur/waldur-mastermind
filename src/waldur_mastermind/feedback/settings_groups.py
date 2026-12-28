"""Runtime settings of feedback. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class FeedbackSettings(
    SettingsGroup,
    slug="feedback",
    fieldset="Feedback",
    prefix="FEEDBACK_",
):
    screenshot_retention_days: int = setting(
        default=180,
        help_text="Days to keep the screenshot of a closed feedback report. Set to 0 to keep them.",
    )
