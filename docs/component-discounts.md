# Component Dynamic Discounts

## Overview

A plan component can carry a **volume discount** expressed as a formula. At
billing time the formula receives the billed quantity (bound to the variable
`usage`) and returns a **discount percentage**; that percentage is applied to
the component's line charge and materialized as a separate negative invoice
line item, so the discount stays visible on the invoice.

This lets operators express "the more you use, the cheaper the unit gets"
without hard-coding tiers: a single `discount_formula` covers flat thresholds,
graduated tiers, logarithmic curves, and caps.

```mermaid
flowchart LR
    PC["PlanComponent<br/>discount_formula"]
    Q["Billed quantity<br/>(usage)"]
    PCT["Discount %<br/>(clamped 0-100)"]
    LINE["Component line<br/>price x quantity"]
    ITEM["Negative discount<br/>invoice line item"]

    Q --> PCT
    PC --> PCT
    PCT --> ITEM
    LINE --> ITEM
```

> This is a separate feature from the [Affiliate program](affiliate-program.md),
> which uses the same safe formula evaluator but for a different purpose.

## The formula

`PlanComponent.discount_formula` is evaluated by the safe, side-effect-free
evaluator in `waldur_mastermind.common.formula`, which walks a whitelisted AST —
it never calls `eval()`. The single bound variable is `usage` (the billed
quantity for the period). The result is interpreted as a percentage and
**clamped to `[0, 100]`**; an empty formula means no discount.

Supported grammar:

- Numbers and the variable `usage`
- Operators `+ - * / // % **`, unary minus, comparisons, `and` / `or`
- Conditional expressions: `10 if usage >= 100 else 0`
- Functions (case-insensitive): `MIN, MAX, LN, LOG10, FLOOR, CEIL, POW, ABS`
  (`LN` = natural log, `LOG10` = decimal log; there is deliberately no plain `LOG`)

Formulas are **validated at save time** — the evaluator probe-runs them over a
range of sample quantities, so a formula that would throw (e.g. `LN(usage)` at
`usage = 0`) is rejected by the API before it can reach the billing pipeline.

### Example formulas

| Formula | Behaviour |
|---------|-----------|
| `10 if usage >= 100 else 0` | flat 10 % once usage reaches 100 |
| `20 if usage >= 1000 else (10 if usage >= 100 else 0)` | graduated 0 → 10 → 20 % |
| `MIN(50, usage * 0.5)` | 0.5 % per unit, capped at 50 % |
| `MIN(70, LN(MAX(1, usage)) * 10)` | logarithmic curve, capped at 70 % |

## How the discount is applied

The discount scales on the **volume** (`usage`) but applies to the **actual
line charge** (`unit_price × billed_quantity`). What `usage` maps to depends on
the component's billing type — the discount is supported on all of them:

| Billing type | `usage` is bound to | Line charge the discount reduces |
|--------------|---------------------|----------------------------------|
| FIXED / ON_PLAN_SWITCH | the component `amount` | `price × amount × period_fraction` |
| ONE_TIME | the billed quantity | that one-time charge |
| ONE_TIME, prepaid | the allocation (the limit, not limit × months) | that one-time charge |
| LIMIT | the limit quantity | `price × duration-multiplied quantity` |
| USAGE | the reported usage for the period | `price × reported usage` |

Each main line records the volume that feeds the formula in
`details["discount_usage"]` when it is billed. A separate pass
(`billing_discount.apply_aggregated_volume_discounts`) then builds the discount
lines for the whole invoice:

```mermaid
flowchart TB
    ITEMS["Main lines carrying<br/>details.discount_usage"]
    GROUP["Group by plan component<br/>(per customer or per resource)"]
    EVAL{"Formula on the group volume<br/>(an allocation counted once): percent > 0?"}
    LINES["One negative line per main line<br/>(percent x its charge)"]
    NONE["No discount lines"]
    ERR["Formula error: log and skip<br/>(billing never blocked)"]

    ITEMS --> GROUP --> EVAL
    EVAL -->|yes| LINES
    EVAL -->|no| NONE
    EVAL -.->|on FormulaError| ERR
```

### Estimated on the open invoice, final at month close

The pass runs at month close, before credit compensation and affiliate fees.
It also runs on the open invoice, so that the invoice total, the project credit
forecast (`creditable_cost_this_month`) and the estimated-cost policies show
what the month will be charged, not the gross figure:

- **When.** Daily, in `update-invoices-total-cost`, and shortly after a resource
  is created or terminated, or switches plan or limit. Changes are debounced per
  customer, so a burst of changes is rebuilt once. Usage reports wait for the
  daily pass: usage only grows a line, so its discount lags behind and never
  runs ahead.
- **Marked as estimates.** A line on an open invoice carries
  `details["is_estimate"] = true` and says "estimated" in its name. It is
  computed on the volume so far. For a limit component that volume is the limit,
  so the estimate already equals the final discount. For a usage component the
  volume grows during the month, so the estimate understates the final discount.
- **Final at close.** Month close builds the lines once more and drops the
  marker. The invoice serializer reports the lines' sum as `volume_discounts`, a
  negative amount like `compensations`, and it is already included in `price`.

Key properties:

- **Updated in place.** Each line is matched to its main line by
  `details["discount_of_item"]`. A pass changes only the lines whose amount or
  label moved, creates the missing ones and removes those that no longer apply,
  for example when usage drops below a tier. A pass over an unchanged invoice
  writes nothing and logs nothing.
- **Serialised per invoice.** A pass locks the invoice row, so the daily pass, a
  queued refresh and month close never create the same line twice.
- **Never blocks billing.** A broken formula is logged and skipped. The main
  component line is always billed.
- **Overage is not discounted.** Prepaid overage top-ups are premium-priced and
  bypass the discount.

### Prepaid allocations and renewals

A prepaid allocation is charged upfront: once when it is bought, and again each
time it is renewed. Every one of those charges is one main line carrying
`discount_usage`:

| Line | `discount_usage` |
|------|------------------|
| First charge | the limit |
| Renewal, extension | the new limit |
| Renewal, rest of the current term (a raised limit) | 0, so it takes the percent of the extension billed with it |
| Limit change outside a renewal, raise | the new limit |
| Limit change outside a renewal, credit | none: it is discounted at `discount_percent_charged` |

These lines are also marked `details["discount_usage_is_allocation"]`. When a
group's volume is summed (`billing_discount.group_volume`), a resource's
allocation lines count **once, at the largest**, not once per charge. Without
that, buying and renewing in the same month, or renewing in short pieces, would
add the same storage up into a higher tier. Two 1-month renewals of 60 TB in a
month are still a 60 TB allocation.

**The renewal is quoted with its discount.** `Resource.get_renewal_quote` gives
each line `discount_percent`, `discount_total` and `discount_deferred`, and
`estimate_renewal` returns them per line and in total:

- **Per resource**: the discount is priced, with the formula on the new limit
  and rounded as the invoice's discount line is. The estimate's `total` and the
  renewal order's cost are net of it, so the quote, the order, the support ticket
  ("Volume discount: …") and the invoice agree.
- **Per customer**: the percent depends on what else the month's invoice holds,
  so nothing is priced. The line is flagged `discount_deferred`, the cost stays
  gross, and the dialog says the discount is applied on the invoice.
- **Broken formula**: no discount is quoted or billed.

**A limit change outside a renewal** is priced the same way by
`Resource.get_limit_change_quote` and served by `estimate_limit_change`, in
calendar months: the difference x the monthly price x the months left of the
term. Whole months are counted back from the end date, and the days left over
at the start are the fraction of the month they fall in
(`core_utils.calendar_months`: 26 Nov to 3 Jul is 7 + 7/30 months). The
quantity is stored to the invoice item's precision and the total rounded up to
the cent. Every prepaid period is counted this way: the purchase, a raise or a
credit, and the rest of the current term in a renewal, which billing prices
again on the day the renewal completes; a renewal's extension is a whole number
of months. Counted from the end date, buying small and raising the same day
costs what buying big does, and a renewal's extension, charged as whole months,
adds that many calendar months to the term, or up to about 0.1 month fewer when
its end date is clamped to a month end (a term ending on the 29th-31st): against
the consumer, never in their favour, so renewing then lowering gives back no
more than was paid. Each line carries its `days` and `months_exact`. A month
end the start day does not exist in is counted as it falls: a purchase from 31
May to 30 Jun is 30/31 = 0.9677 months, and from 31 Jan to 28 Feb 28/31 = 0.903,
up to about 10% under the whole number when a term starts on the 29th-31st into
a shorter month; counting it as whole would let renewing and then lowering give
back more than was paid. A raise takes the discount of the new allocation. A
lowered limit is a negative (credit) line that records, in
`details["discount_percent_charged"]`, the percent the latest prepaid charge of
the component actually got (its discount line on a closed invoice, or what the
open invoice gives it now; 0 when it got none). The invoice discounts the credit
at that percent with a positive line, whatever the formula or the month's tier
is now, and the credit adds no volume, so released capacity never lifts another
resource into a tier. Raising into a tier and lowering again nets to nothing,
and a tier added after a purchase does not shrink the credit for it.

If staff set the offering's `limit_decrease_policy` to `stretch_paid_term`, a
lowered limit is not credited: the paid-up term is stretched by the day instead
(ceil(days left x old monthly value / new monthly cost)), at most by the
components' shortest `max_renewal_duration`, or 50 years.

**A lowered total-period limit** is refunded at the discount the capacity was
charged at, newest capacity first, each part under the plan it was charged
under. Capacity bought in the same month is a reversal
(`discount_usage_is_reversal`): it keeps its negative `discount_usage`, so the
month's tier is evaluated on the net bought, and it is discounted at the
month's percent (buying 300 and lowering to 150 bills 150 at the 150 tier).
Capacity bought in an earlier month is a credit line carrying
`discount_percent_charged`, the percent the charge it gives back got, and adds
no volume, so it never sinks the tier of the month's other charges. Each part
is refunded at the unit price its charge was billed at. A charge on an earlier
invoice that is still open gives its current estimated percent. A charge and the
reversal of part of it get discount lines rounded separately, so the net can
differ from a single line on the net quantity by a cent.

**Orders quoted before renewals were discounted** are billed as quoted. A
`cost_lines` entry without `discount_total`, or an order with no `cost_lines`,
gets no `discount_usage`, so the invoice matches the purchase order that was
approved.

## Worked example

Component price 10.00, usage 150 for the period, formula `10 if usage >= 100
else 0`:

| Line item | Amount |
|-----------|-------:|
| Component (10.00 × 150) | 1,500.00 |
| Volume discount (10 % of 1,500.00) | −150.00 |
| **Net** | **1,350.00** |

Logarithmic curve `MIN(70, LN(MAX(1, usage)) * 10)` applied to the same 10.00
unit price:

| Usage | Discount % | Line charge | Discount | Net |
|------:|-----------:|------------:|---------:|----:|
| 10 | 23.03 % | 100.00 | −23.03 | 76.97 |
| 100 | 46.05 % | 1,000.00 | −460.50 | 539.50 |
| 1,000 | 69.08 % | 10,000.00 | −6,908.00 | 3,092.00 |
| 10,000 | 70.00 % (capped) | 100,000.00 | −70,000.00 | 30,000.00 |

## API

Discounts are managed per plan through the existing `update_discounts` action;
the caller needs the `UPDATE_OFFERING_PLAN` permission (service provider or
staff).

```http
POST /api/marketplace-plans/<plan-uuid>/update_discounts/
{
  "discounts": {
    "cpu": {"discount_formula": "10 if usage >= 100 else 0"},
    "ram": {"discount_formula": ""}
  }
}
```

- An empty `discount_formula` clears the discount for that component.
- Component types not present in the plan's offering are rejected.
- Invalid formulas are rejected with a 400 and the evaluator's error message.

Plan and plan-component serializers expose `discount_formula` and a derived
`discount_description` for display.

## Migration from the old threshold/rate discount

This replaces the earlier flat `discount_threshold` + `discount_rate` fields on
`PlanComponent` (which only applied to LIMIT components). Existing configurations
are converted automatically by migration
`0243_plancomponent_discount_formula` into the equivalent formula:

```text
discount_rate=15, discount_threshold=100   ->   "15 if usage >= 100 else 0"
```

Two behavioural changes come with the unification:

- The discount now applies to **all** billing types (FIXED, ONE_TIME, LIMIT,
  USAGE), not just LIMIT.
- On the LIMIT path the discount now scales on the **full line charge**
  (duration-multiplied), making it proportional to what is actually billed.
