# Pricing

Pricing is a stateless calculation context of pure functions over values. It turns plan prices, usage amounts, limits, and time intervals into billable quantities so that pre-order quotes (`orders`, `resources`) and monthly ledger lines (`waldur_mastermind.invoices`) share one calculation and cannot drift apart.

## Owns

- Package: `pricing` (`pricing.conversion`, `pricing.periods`)
- Owns **no database tables or ORM models**. Price definitions live on `catalog.models.Plan` and `catalog.models.PlanComponent`; effective billing mode resolution lives in the kernel's `billing_mode` (`billing_mode.resolve_plan`, `billing_mode.resolve_for_resource`, `billing_mode.resolve_for_order`, `billing_mode.resolve_for_plan_period`).

## Ubiquitous language

- **Unit** (`waldur_mastermind.common.enums.Units`): the billing cadence of a `Plan` (`per_month`, `per_half_month`, `per_day`, `per_hour`, `per_quarter`, `quantity`) passed into `pricing.periods.get_quantity`.
- **Quantity**: the billable multiplier returned after converting either a time span into billing-unit intervals (`pricing.periods.get_quantity`) or a raw usage/limit measurement into priced component units (`pricing.conversion.convert_quantity`).
- **Prepaid term** (`pricing.periods.prepaid_term_months`, `pricing.periods.term_quantity`): the integer month count between a resource's start date and `end_date` used to price one-time prepaid components upfront or on renewal.
- **Billing type** (`enums.BillingTypes`): how an `OfferingComponent` charges — `fixed` (plan-fixed), `usage` (post-paid metered), `limit` (quota-based or prepaid over `LimitPeriods`), `one` (one-time activation), or `few` (plan switch).
- **Converted usage** (`pricing.conversion.convert_quantity`): raw provider telemetry normalized into the unit a plan prices (for example SLURM CPU/RAM minute-allocations converted to hours and GB-hours via `pricing.conversion.convert_slurm_usage`, or OpenStack MB amounts converted to GB).

## Public interface

- **Quantity & unit conversion** (`pricing.conversion`):
  - `pricing.conversion.convert_quantity`: converts raw component usage or limit values into billable units for `SLURM_OFFERING`, `OPENSTACK_TENANT_OFFERING`, and generic offerings, preserving `Decimal` precision when `billing_type == BillingTypes.USAGE`.
  - `pricing.conversion.convert_slurm_usage`: converts SLURM minute-based measurements (and MB-minutes for `ram` / `mem`) into rounded-up integer hours or GB-hours.
- **Period & term arithmetic** (`pricing.periods`):
  - `pricing.periods.get_quantity`: computes the `Decimal` number of billing periods (`PER_HOUR`, `PER_DAY`, `PER_HALF_MONTH`, `PER_MONTH`, `PER_QUARTER`) a resource spans between `start` and `end`.
  - `pricing.periods.get_full_days` and `pricing.periods.get_full_hours`: ceiling day and hour counts between two timestamps.
  - `pricing.periods.prepaid_term_months` and `pricing.periods.term_quantity`: computes calendar-month duration and total component multiplier for prepaid (`is_prepaid`) components.
- **Related kernel helpers** (shared across contexts alongside `pricing`):
  - `billing_mode`: resolves effective component billing modes and built-in vs custom plan rules (`billing_mode.EffectiveComponent`, `billing_mode.ResolvedPlan`).
  - `billing_utils`: formats component metadata and invoice item names (`billing_utils.get_component_details`, `billing_utils.get_invoice_item_name`).

## Subscribed events

- **None.** `pricing` registers no signal receivers, ports, or Celery tasks. Callers invoke its functions synchronously with plain Python values (`Decimal`, `int`, `datetime`, `date`, enum strings).

## Core invariants

- **Zero ORM and zero cross-context imports**: `pricing` never queries or mutates the database and imports no marketplace domain context (`catalog`, `orders`, `resources`, `usage`, `api_keys`). It depends only on `enums` and `waldur_core` / `waldur_mastermind.common` primitives.
- **Quote-to-invoice parity**: any formula that converts a usage figure, limit, or date window into a billed quantity belongs in `pricing` so `orders`, `resources` (`resources.models.CostEstimateMixin`), and `waldur_mastermind.invoices` produce identical numbers for the same inputs.
- **Ceiling rounding on discrete sub-monthly intervals**: partial hours (`pricing.periods.get_full_hours`), partial days (`pricing.periods.get_full_days`), and SLURM minute allocations (`pricing.conversion.convert_slurm_usage`) round up so sub-unit usage is never silently zeroed out.
- **Fractional precision for metered usage**: `pricing.conversion.convert_quantity` preserves `Decimal` quantities when `billing_type == BillingTypes.USAGE` on OpenStack storage/RAM conversions rather than truncating to `int`.
- **Prepaid minimum term**: `pricing.periods.prepaid_term_months` enforces a minimum multiplier of `1` month even when `end_date` falls within the same calendar month as `start_date`.
