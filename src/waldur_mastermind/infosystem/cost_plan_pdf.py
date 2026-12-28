"""The cost plan of an infosystem template on paper: what each function costs
a month in test, staging and production, priced on the offerings chosen for
it.

Every figure is priced again here from the request, never taken from the
client, so the document shows what the marketplace charges.
"""

import datetime
from decimal import Decimal
from pathlib import Path

from django.utils.translation import gettext as _

from waldur_core.core import pdf
from waldur_mastermind.marketplace.settings_groups import MarketplaceBrandingSettings

from . import enums

PDF_DIR = Path(__file__).parent / "pdf"


def _money(value: Decimal | None, currency) -> str:
    if value is None:
        return "—"
    return f"{currency} {value:,.2f}"


def _sizing(row) -> str:
    """ "vCPU 4 cores · RAM 8 GB", in the order the category lists them."""
    sizing = row["sizing"]
    category = row["component"].category
    components = list(category.components.all()) if category is not None else []
    known = {c.type for c in components}
    parts = [
        f"{c.name} {sizing[c.type]} {c.measured_unit}".strip()
        for c in components
        if c.type in sizing
    ] + [f"{key} {amount}" for key, amount in sizing.items() if key not in known]
    text = " · ".join(parts)
    count = row["count"]
    return f"{count} × {text}" if count > 1 and text else text


def _cell(cell, currency) -> str:
    if not cell["included"]:
        return str(_("Not included"))
    if cell["monthly"] is None:
        return str(_("Not available"))
    return _money(cell["monthly"], currency)


def _services(services, currency) -> list[dict]:
    return [
        {
            "name": item["offering"].name,
            "plan": item["plan"].name,
            "details": " · ".join(
                f"{line['name']} {line['quantity_ordered'].normalize():f} "
                f"{line['measured_unit']}".strip()
                for line in item["lines"]
                if line["quantity"]
            ),
            "monthly": _money(item["monthly"], currency),
            "one_time": _money(item["one_time"], currency),
        }
        for item in (services or {}).get("services", [])
    ]


def get_cost_plan_pdf_data(plan: dict, customer, services=None) -> dict:
    currency = MarketplaceBrandingSettings.load().currency_name
    template = plan["template"]
    kinds = {kind: str(name) for kind, name in enums.EnvironmentKinds.choices}
    environments = plan["environments"]
    phases = [e.key for e in environments]
    label = {e.key: e.name or kinds.get(e.kind, e.kind) for e in environments}
    rows = []
    for item in plan["rows"]:
        row = item["row"]
        chosen = item["chosen"]
        rows.append(
            {
                "name": row["component"].name,
                "sizing": _sizing(row),
                "offering": chosen.offering.name if chosen else str(_("Not available")),
                "provider": chosen.offering.customer.name if chosen else "",
                "plan": chosen.plan.name if chosen and chosen.plan else "",
                "phases": [_cell(item["phases"][phase], currency) for phase in phases],
            }
        )
    return {
        "title": f"{_('Cost plan')}: {template.name}",
        "facts": [
            {
                "label": str(_("Organization")),
                "value": customer.name if customer else str(_("List prices")),
            },
            {
                "label": str(_("Template")),
                # A template put together in the calculator has no version.
                "value": f"{template.name} (v{template.version})"
                if template.version is not None
                else template.name or str(_("Custom")),
            },
            {"label": str(_("Size")), "value": str(plan["tier"]).capitalize()},
            *(
                [
                    {
                        "label": str(_("Platform")),
                        "value": plan["platform"].title,
                    }
                ]
                if plan.get("platform") is not None
                else []
            ),
            {
                "label": str(_("Prices as of")),
                "value": datetime.date.today().isoformat(),
            },
        ],
        "summary": [
            {
                "label": str(_("Production per month")),
                "value": _money(plan["production_monthly"], currency),
            },
            {
                "label": str(_("Production per year")),
                "value": _money(plan["production_yearly"], currency),
            },
            *(
                [
                    {
                        "label": str(_("Services per month")),
                        "value": _money(services["monthly"], currency),
                    },
                    {
                        "label": str(_("Services once")),
                        "value": _money(services["one_time"], currency),
                    },
                ]
                if services and services.get("services")
                else []
            ),
        ],
        "phases": [label[phase] for phase in phases],
        "rows": rows,
        "totals": [_money(plan["totals"][phase], currency) for phase in phases],
        "services": _services(services, currency),
        "service_totals": {
            "monthly": _money((services or {}).get("monthly"), currency),
            "one_time": _money((services or {}).get("one_time"), currency),
        },
        "labels": {
            "services": str(_("Services")),
            "service": str(_("Service")),
            "once": str(_("once")),
            "function": str(_("Function")),
            "offering": str(_("Offering")),
            "per_month": str(_("per month")),
            "total": str(_("Per month")),
            "note": str(
                _(
                    "Prices are the plans' own, net, excluding VAT, from the "
                    "marketplace on the date above, before any discount or "
                    "credit. Each phase runs the functions at the size of its "
                    "environment."
                )
            ),
        },
    }


def create_cost_plan_pdf(plan: dict, customer, services=None) -> bytes:
    return pdf.render_pdf(
        PDF_DIR / "cost_plan.typ", get_cost_plan_pdf_data(plan, customer, services)
    )
