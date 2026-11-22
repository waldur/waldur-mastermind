"""Price changes to an infosystem as the next invoice will bill them.

The changes are validated against the infosystem (only its bound resources
can be resized, switched or removed; additions go to its project or
organisation) and priced by ``marketplace.billing_simulation`` for the whole
organisation, since volume discounts are shared across it. The part of the
current cost that belongs to the infosystem is reported beside the totals.

Who sees which figures follows the portal's billing visibility: nobody but
staff and support while prices are concealed, and a user with no role in the
organization only the lines of resources in their own projects, and only
while the organization shows billing in its projects.
"""

from __future__ import annotations

from decimal import Decimal

from waldur_core.core import features
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    get_connected_customers,
    get_connected_projects,
)
from waldur_mastermind.common.utils import quantize_price
from waldur_mastermind.marketplace import billing_simulation, orderability
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.billing_simulation import Change

from . import enums, models

# Deployment-wide: the portal shows no prices to anyone but staff and support.
CONCEAL_PRICES = "marketplace.conceal_prices"


class EstimateError(Exception):
    pass


def _sees_organization_billing(user, customer) -> bool:
    """Staff, support and holders of a role in the organization itself see its
    billing; a project role shows a project only."""
    return (
        user.is_staff
        or user.is_support
        or structure_models.Customer.objects.filter(
            pk=customer.pk, id__in=get_connected_customers(user)
        ).exists()
    )


def refusal(user, infosystem: models.Infosystem) -> str:
    """Why ``user`` may not see prices of the infosystem, or ``""``."""
    if user.is_staff or user.is_support:
        return ""
    if features.is_enabled(CONCEAL_PRICES):
        return "Prices are not shown in this portal."
    if (
        not infosystem.customer.display_billing_info_in_projects
        and not _sees_organization_billing(user, infosystem.customer)
    ):
        return "The organization does not show billing in its projects."
    return ""


def visible_projects(user, infosystem: models.Infosystem) -> set[int] | None:
    """The projects whose costs ``user`` may see, or ``None`` for the whole
    organization."""
    if _sees_organization_billing(user, infosystem.customer):
        return None
    return set(
        structure_models.Project.available_objects.filter(
            customer_id=infosystem.customer_id,
            id__in=get_connected_projects(user),
        ).values_list("id", flat=True)
    )


def bound_resources(infosystem: models.Infosystem) -> dict:
    # A binding to a resource that has since moved to another organization is
    # stale: that resource is neither billed to nor changeable by this one.
    return {
        binding.resource.pk: binding.resource
        for binding in models.Binding.objects.filter(
            component__infosystem=infosystem,
            unbound_at__isnull=True,
            resource__isnull=False,
            resource__project__customer_id=infosystem.customer_id,
        ).select_related("resource", "resource__project", "resource__offering")
    }


def _plan_visible(plan, customer, project=None, offering_checked=True) -> bool:
    """Whether the organization may see ``plan``, as the marketplace shows
    plans and offerings to it; an estimate would otherwise disclose prices of
    plans it cannot order."""
    plans = marketplace_models.Plan.objects.filter(pk=plan.pk)
    if not plans.filter_for_customer(customer.uuid.hex).exists():
        return False
    if offering_checked:
        return True
    offerings = marketplace_models.Offering.objects.filter(pk=plan.offering_id)
    return offerings.filter_for_customer(customer.uuid.hex).exists() or (
        project is not None and offerings.filter(project=project).exists()
    )


def _order_problem(action, resource, plan, limits) -> str:
    """What the order for this change would be refused for, as the
    marketplace checks it (``marketplace.orderability``)."""
    if action == billing_simulation.REMOVE:
        return ""
    if action == billing_simulation.RESIZE:
        # Only the limits the resize sets, as the marketplace's update order
        # checks them: a stored limit of a component since removed, or above
        # a since lowered maximum, does not stop changing another one.
        return orderability.order_problem(resource.offering, resource.plan, limits)
    if plan is None:
        return ""
    return orderability.order_problem(
        plan.offering,
        plan,
        limits if action == billing_simulation.ADD else None,
    )


def to_changes(
    infosystem: models.Infosystem, requested: list[dict], projects=None
) -> list[Change]:
    """``projects``, when given, are the only projects the changes may touch:
    a user who sees some projects of the organization cannot price the
    others'."""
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
            # Checked first, so that the answer does not tell whether a
            # resource of another project is bound to the infosystem.
            if (
                resource is not None
                and projects is not None
                and resource.project_id not in projects
            ):
                raise EstimateError("Only resources of your projects can be changed.")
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
            if projects is not None and project.id not in projects:
                raise EstimateError("Additions can go to your projects only.")
        if plan is not None and not _plan_visible(
            plan,
            infosystem.customer,
            project,
            # A switch stays within the resource's own offering.
            offering_checked=action == billing_simulation.SWITCH,
        ):
            raise EstimateError("The plan is not available to the organization.")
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


def estimate(
    infosystem: models.Infosystem, requested: list[dict], month=None, projects=None
) -> dict:
    """The estimate as the whole organization's billing shows it, or, with
    ``projects``, narrowed to the resources of those projects: no totals of
    the organization, and the infosystem's own figure only when all of its
    resources are in them."""
    changes = to_changes(infosystem, requested, projects)
    try:
        result = billing_simulation.estimate(infosystem.customer, changes, month)
    except billing_simulation.SimulationError as e:
        raise EstimateError(str(e))
    bound = bound_resources(infosystem).values()
    own = {resource.uuid.hex for resource in bound}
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
    lines = result.differences()
    one_off_lines = result.changed.one_off
    not_estimated = [
        row
        for row in result.changed.not_estimated
        if row["resource_uuid"] in own | changed
    ]
    monthly = {
        "current": result.current.monthly_total,
        "changed": result.changed.monthly_total,
        "difference": result.monthly_difference,
    }
    yearly = {
        "current": result.current.yearly_total,
        "changed": result.changed.yearly_total,
        "difference": result.yearly_difference,
    }
    infosystem_current = quantize_price(
        sum(
            (
                line.monthly_price
                for line in result.current.recurring
                if line.resource_uuid in own
            ),
            Decimal(0),
        )
    )
    if projects is not None:
        # Additions go to the caller's projects only (to_changes), and exist
        # only in the simulated month.
        added = {line.resource_uuid for line in result.changed.lines if line.is_added}
        added |= {
            row["resource_uuid"]
            for row in result.changed.not_estimated
            if row["resource_uuid"] not in existing
        }
        listed = (
            (
                {row["resource_uuid"] for row in lines}
                | {line.resource_uuid for line in one_off_lines}
                | {row["resource_uuid"] for row in not_estimated}
            )
            - added
            - {""}
        )
        visible = added | {
            uuid.hex
            for uuid in marketplace_models.Resource.objects.filter(
                uuid__in=listed, project_id__in=projects
            ).values_list("uuid", flat=True)
        }
        lines = [row for row in lines if row["resource_uuid"] in visible]
        one_off_lines = [
            line for line in one_off_lines if line.resource_uuid in visible
        ]
        not_estimated = [
            row for row in not_estimated if row["resource_uuid"] in visible
        ]
        # The organization's totals include every other project's costs.
        monthly = yearly = None
        if any(resource.project_id not in projects for resource in bound):
            infosystem_current = None
    return {
        "year": result.current.year,
        "month": result.current.month,
        "monthly": monthly,
        "yearly": yearly,
        "one_off": quantize_price(
            sum((line.price for line in one_off_lines), Decimal(0))
        ),
        "infosystem_current_monthly": infosystem_current,
        "lines": lines,
        "one_off_lines": [
            {
                "resource_name": line.resource_name,
                "component_type": line.component_type,
                "billing_type": line.billing_type,
                "price": line.price,
            }
            for line in one_off_lines
        ],
        # Only what concerns this infosystem: its resources and the changed ones.
        "not_estimated": not_estimated,
    }
