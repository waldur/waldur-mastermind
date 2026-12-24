from typing import NotRequired, TypedDict


class InvoiceResourceLimitPeriodDict(TypedDict):
    """
    Represents a specific time-bound period for a limit-based component.

    When a resource's limit is changed during a billing period, a new period is
    created to allow for accurate prorated billing. A list of these dictionaries
    is stored in the invoice item's `details` field.
    """

    start: str  # Start datetime of the period, serialized in ISO 8601 format.
    end: str  # End datetime of the period, serialized in ISO 8601 format.
    # The resource limit active during this period (e.g. 10 GB). May be
    # fractional; whole numbers are stored as int, so integer-only payloads
    # are unchanged.
    quantity: float
    billing_periods: int  # The number of full days in the period, used for proration.
    total: str  # Total prorated usage for the period (quantity * billing_periods), serialized as a string.


class InvoiceDetailsDict(TypedDict):
    """
    Details of an invoice item that bills a component of a marketplace resource.

    Built by `get_component_details` and stored in the `details` JSON field of an
    InvoiceItem. The field itself is a plain dictionary: other items, such as those
    of Arrow, hold keys of their own.
    """

    # --- Core Identification Fields (Always Present) ---
    offering_component_name: (
        str  # Display name of the marketplace offering component (e.g., 'CPU cores').
    )
    offering_component_type: (
        str  # Internal type/key of the offering component (e.g., 'cpu').
    )
    offering_name: str  # Name of the marketplace offering.
    offering_type: str  # Type of the offering, used to identify the plugin handler (e.g., 'Marketplace.Basic').
    offering_uuid: str  # UUID of the marketplace offering.
    # Database ID of the plan component, null if the plan has none.
    plan_component_id: int | None
    plan_name: str  # Name of the marketplace plan.
    plan_uuid: str  # UUID of the marketplace plan.
    resource_name: str  # Name of the provisioned marketplace resource.
    resource_uuid: str  # UUID of the provisioned marketplace resource.
    service_provider_name: str  # Name of the customer acting as the service provider.
    service_provider_uuid: str  # UUID of the service provider.

    # --- Optional Fields (Conditionally Present) ---
    campaign_uuid: NotRequired[
        str
    ]  # UUID of a promotional campaign if a discount was applied.
    resource_limit_periods: NotRequired[
        list[InvoiceResourceLimitPeriodDict]
    ]  # For limit-based items, a list of periods detailing limit changes.
    original_invoice_item_uuid: NotRequired[
        str
    ]  # On a refund, the UUID of the item it refunds.
    unit_price: NotRequired[
        float
    ]  # The original unit price before a campaign discount was applied.
    discount_usage: NotRequired[
        float
    ]  # The volume the item adds to the organization's volume discount.
    # The volume is a prepaid allocation, counted once per resource in a month.
    discount_usage_is_allocation: NotRequired[bool]
    # The item gives back capacity bought in the same month.
    discount_usage_is_reversal: NotRequired[bool]
    # On a credit, the percent the capacity it gives back was charged at.
    discount_percent_charged: NotRequired[str]
    limit_period: NotRequired[str]  # Set to "total" if the limit is charged once.
    is_supplementary: NotRequired[bool]  # A change of a prepaid limit within its term.
    plan_period_uuid: NotRequired[str]  # For usage-based items.
    is_overage: NotRequired[bool]  # Usage above the prepaid amount.

    # --- Renewal of a prepaid resource ---
    renewal_order_uuid: NotRequired[str]
    renewal_term: NotRequired[str | None]  # The part of the renewal: see RenewalTerms.
    extension_months: NotRequired[int]
    old_end_date: NotRequired[str | None]
    new_end_date: NotRequired[str | None]
    term_start: NotRequired[str | None]
    term_end: NotRequired[str | None]
