"""Runtime settings of orders. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class OrderSettings(
    SettingsGroup,
    slug="orders",
    fieldset="Offerings & orders",
    prefix="",
):
    enable_order_start_date: bool = setting(
        default=False,
        public=True,
        help_text="Allow setting start date to control when resource creation order is processed.",
    )
    notify_staff_about_approvals: bool = setting(
        default=False,
        fieldset="Marketplace notifications",
        help_text="If true, users with staff role are notified when request for order approval is generated",
    )
