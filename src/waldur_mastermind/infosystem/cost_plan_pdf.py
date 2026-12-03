"""The cost plan of an infosystem template on paper: what it costs through
test and staging until go-live, and to run in production, priced on the
offerings chosen for each function.

Every figure is priced again here from the request, never taken from the
client, so the document shows what the marketplace charges.
"""

import datetime
from decimal import Decimal
from pathlib import Path

from django.utils.translation import gettext as _

from waldur_core.configuration import config
from waldur_core.core import pdf

from . import enums, template_quotes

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


def get_cost_plan_pdf_data(plan: dict, customer) -> dict:
    currency = config.CURRENCY_NAME
    template = plan["template"]
    phases = template_quotes.PLAN_PHASES
    label = {kind: str(name) for kind, name in enums.EnvironmentKinds.CHOICES}
    months = plan["months"]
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
            {"label": str(_("Organization")), "value": customer.name},
            {
                "label": str(_("Template")),
                "value": f"{template.name} (v{template.version})",
            },
            {"label": str(_("Size")), "value": str(plan["tier"]).capitalize()},
            {
                "label": str(_("Prices as of")),
                "value": datetime.date.today().isoformat(),
            },
        ],
        "summary": [
            {
                "label": str(_("Total to go-live")),
                "value": _money(plan["to_go_live"], currency),
            },
            {
                "label": str(_("Production per month")),
                "value": _money(plan["production_monthly"], currency),
            },
            {
                "label": str(_("Production per year")),
                "value": _money(plan["production_yearly"], currency),
            },
        ],
        "phases": [label[phase] for phase in phases],
        "rows": rows,
        "totals": [_money(plan["totals"][phase], currency) for phase in phases],
        "durations": [
            f"{months[phase]} {_('months')}" if phase in months else str(_("Ongoing"))
            for phase in phases
        ],
        # What each phase before production costs for the months it is
        # budgeted for; these add up to the total to go-live.
        "phase_costs": [
            _money(plan["totals"][phase] * months[phase], currency)
            if phase in months
            else "—"
            for phase in phases
        ],
        "labels": {
            "function": str(_("Function")),
            "offering": str(_("Offering")),
            "per_month": str(_("per month")),
            "total": str(_("Per month")),
            "duration": str(_("Budgeted for")),
            "phase_cost": str(_("Phase cost")),
            "note": str(
                _(
                    "Prices are net, excluding VAT, from the marketplace on the "
                    "date above. Test and staging run the functions at the "
                    "size of their environment, each for the months budgeted "
                    "for it; their phase costs add up to the total to "
                    "go-live. Production runs on after go-live."
                )
            ),
        },
    }


def create_cost_plan_pdf(plan: dict, customer) -> bytes:
    return pdf.render_pdf(
        PDF_DIR / "cost_plan.typ", get_cost_plan_pdf_data(plan, customer)
    )
