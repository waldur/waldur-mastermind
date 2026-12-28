"""Runtime settings of invoices. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class InvoiceSettings(
    SettingsGroup,
    slug="invoices",
    fieldset="Marketplace notifications",
    prefix="",
):
    send_invoices_on_finalization: bool = setting(
        default=False,
        public=True,
        help_text="Email each invoice to the organization's invoice recipients once it is "
        "finalized at month end. Invoices with a zero total are not sent; a "
        "failed send is retried hourly for a week after finalization.",
    )
    affiliates_enabled: bool = setting(
        default=False,
        public=True,
        fieldset="Affiliates",
        help_text="Enable the affiliate program: staff-configured affiliate links, "
        "fee accrual from finalized invoices, and the customer-affiliates API.",
    )
    vat_oss_enabled: bool = setting(
        default=False,
        fieldset="VAT",
        help_text="Charge EU private persons the VAT rate of their own country "
        "(One-Stop Shop). When disabled, the operator's country rate is used, "
        "which is only allowed while the operator's cross-border sales to EU "
        "private persons stay under EUR 10,000 a year.",
    )
