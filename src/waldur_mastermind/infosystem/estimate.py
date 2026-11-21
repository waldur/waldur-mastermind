"""Price changes to an infosystem as the next invoice will bill them.

The changes are validated against the infosystem (only its bound resources
can be resized, switched or removed; additions go to its project or
organisation) and priced by ``marketplace.billing_simulation`` for the whole
organisation, since volume discounts are shared across it. The part of the
current cost that belongs to the infosystem is reported beside the totals.
"""

from __future__ import annotations

from decimal import Decimal

from waldur_mastermind.common.utils import quantize_price
from waldur_mastermind.marketplace import billing_simulation, orderability
from waldur_mastermind.marketplace.billing_simulation import Change

from . import enums, models


class EstimateError(Exception):
    pass


def bound_resources(infosystem: models.Infosystem) -> dict:
    return {
        binding.resource.pk: binding.resource
        for binding in models.Binding.objects.filter(
            component__infosystem=infosystem,
            unbound_at__isnull=True,
            resource__isnull=False,
        ).select_related("resource", "resource__project", "resource__offering")
    }


def _order_problem(action, resource, plan, limits) -> str:
    """What the order for this change would be refused for, as the
    marketplace checks it (``marketplace.orderability``)."""
    if action == billing_simulation.REMOVE:
        return ""
    if action == billing_simulation.RESIZE:
        merged = {**(resource.limits or {}), **(limits or {})}
        return orderability.order_problem(resource.offering, resource.plan, merged)
    if plan is None:
        return ""
    return orderability.order_problem(
        plan.offering,
        plan,
        limits if action == billing_simulation.ADD else None,
    )


def to_changes(infosystem: models.Infosystem, requested: list[dict]) -> list[Change]:
    bound = bound_resources(infosystem)
    changes = []
    for item in requested:
        action = item["action"]
        resource = item.get("resource")
        if action in (
            billing_simulation.RESIZE,
            billing_simulation.SWITCH,
            billing_simulation.REMOVE,
        ):
            if resource is None or resource.pk not in bound:
                raise EstimateError(
                    f"A {action} needs a resource bound to this infosystem."
                )
            resource = bound[resource.pk]
        plan = item.get("plan")
        component = item.get("component")
        project = item.get("project")
        if action == billing_simulation.ADD:
            if component is not None:
                if component.infosystem_id != infosystem.id or (
                    component.kind != enums.ComponentKinds.PLANNED
                ):
                    raise EstimateError(
                        "Only a planned component of this infosystem can be added."
                    )
                plan = plan or component.intended_plan
            project = project or infosystem.project
            if project is None:
                raise EstimateError("An addition needs a project.")
            if project.customer_id != infosystem.customer_id or (
                infosystem.project_id and project.id != infosystem.project_id
            ):
                raise EstimateError("The project is outside this infosystem.")
        problem = _order_problem(action, resource, plan, item.get("limits"))
        if problem:
            raise EstimateError(problem)
        try:
            changes.append(
                Change(
                    action=action,
                    resource=resource,
                    plan=plan,
                    limits=item.get("limits") or None,
                    project=project,
                    name=item.get("name")
                    or (component.name if component is not None else ""),
                )
            )
        except billing_simulation.SimulationError as e:
            raise EstimateError(str(e))
    return changes


def estimate(infosystem: models.Infosystem, requested: list[dict], month=None) -> dict:
    changes = to_changes(infosystem, requested)
    try:
        result = billing_simulation.estimate(infosystem.customer, changes, month)
    except billing_simulation.SimulationError as e:
        raise EstimateError(str(e))
    own = {resource.uuid.hex for resource in bound_resources(infosystem).values()}
    changed = {
        line.resource_uuid
        for line in result.changed.lines
        if line.is_added or line.resource_uuid in own
    } | {c.resource.uuid.hex for c in changes if c.resource is not None}
    # Resources that exist only in the changed month were added by the
    # changes, whether or not they produce a recurring line.
    existing = {line.resource_uuid for line in result.current.lines} | {
        row["resource_uuid"] for row in result.current.not_estimated
    }
    changed |= {
        row["resource_uuid"]
        for row in result.changed.not_estimated
        if row["resource_uuid"] not in existing
    }
    infosystem_current = quantize_price(
        sum(
            (
                line.price
                for line in result.current.recurring
                if line.resource_uuid in own
            ),
            Decimal(0),
        )
    )
    return {
        "year": result.current.year,
        "month": result.current.month,
        "monthly": {
            "current": result.current.monthly_total,
            "changed": result.changed.monthly_total,
            "difference": result.monthly_difference,
        },
        "yearly": {
            "current": result.current.yearly_total,
            "changed": result.changed.yearly_total,
            "difference": result.yearly_difference,
        },
        "one_off": result.one_off_total,
        "infosystem_current_monthly": infosystem_current,
        "lines": result.differences(),
        "one_off_lines": [
            {
                "resource_name": line.resource_name,
                "component_type": line.component_type,
                "billing_type": line.billing_type,
                "price": line.price,
            }
            for line in result.changed.one_off
        ],
        # Only what concerns this infosystem: its resources and the changed ones.
        "not_estimated": [
            row
            for row in result.changed.not_estimated
            if row["resource_uuid"] in own | changed
        ],
    }
