"""Price changes to an infosystem as the next invoice will bill them.

The changes are validated against the infosystem (only its bound resources
can be resized, switched or removed; additions go to its project or
organisation) and priced by ``invoices.billing_simulation`` for the whole
organisation, since volume discounts are shared across it. The part of the
current cost that belongs to the infosystem is reported beside the totals.

Who sees which figures follows the portal's billing visibility: nobody while
prices are concealed (the cost estimation is off, staff and support included),
and a user with no role in the organization only the lines of resources in
their own projects, and only while the organization shows billing in its
projects.

A shared component is priced once, by the infosystem that owns it: a
reference to it costs nothing in the referencing infosystem, whose estimate
lists it under ``included`` with the owner, and the owner's estimate says
under ``shared`` how many other infosystems use each of its components.
"""

from __future__ import annotations

import datetime
from collections import defaultdict
from decimal import Decimal
from typing import cast

from django.utils import timezone
from django.utils.translation import gettext as _

from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    get_connected_customers,
    get_projects_with_visible_billing,
)
from waldur_mastermind.common.utils import quantize_price
from waldur_mastermind.invoices import billing_simulation
from waldur_mastermind.invoices.billing_simulation import Change
from waldur_mastermind.marketplace import billing_mode
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import BillingTypes
from waldur_mastermind.marketplace.orders import queries as orderability
from waldur_mastermind.marketplace.resources import models as resources_models

from . import enums, filters, models


class EstimateError(Exception):
    """``index`` is the position of the refused change in the request, when
    one change is to blame."""

    def __init__(self, message, index=None):
        super().__init__(message)
        self.index = index


# What a resource's status in the estimate can be.
UNCHANGED = "unchanged"
RESIZED = "resized"
SWITCHED = "switched"
REMOVED = "removed"
ADDED = "added"

# Billed every month: a plan priced in none of these costs nothing a month.
RECURRING_TYPES = (BillingTypes.FIXED, BillingTypes.LIMIT, BillingTypes.USAGE)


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


def refusal(user, environment: models.InfosystemEnvironment) -> str:
    """Why ``user`` may not see prices of the infosystem, or ``""``."""
    if user.is_staff or user.is_support:
        return ""
    customer = environment.customer
    if (
        customer.project_billing_visibility
        != structure_models.ProjectBillingVisibility.ALL
        and not _sees_organization_billing(user, customer)
        and not _projects_with_visible_billing(user, customer).exists()
    ):
        return _("The organization does not show billing in its projects.")
    return ""


def _projects_with_visible_billing(user, customer):
    """The organization's projects whose costs ``user`` sees through a role on
    the project, as its ``project_billing_visibility`` allows."""
    return structure_models.Project.available_objects.filter(
        customer=customer, id__in=get_projects_with_visible_billing(user)
    )


def visible_projects(
    user, environment: models.InfosystemEnvironment
) -> set[int] | None:
    """The projects whose costs ``user`` may see, or ``None`` for the whole
    organization."""
    if _sees_organization_billing(user, environment.customer):
        return None
    return set(
        _projects_with_visible_billing(user, environment.customer).values_list(
            "id", flat=True
        )
    )


def bound_resources(environment: models.InfosystemEnvironment) -> dict:
    # A binding to a resource that has since moved to another organization is
    # stale: that resource is neither billed to nor changeable by this one.
    return {
        binding.resource_id: binding.resource
        for binding in models.Binding.objects.filter(
            component__environment=environment,
            unbound_at__isnull=True,
            resource__isnull=False,
            resource__project__customer_id=environment.customer_id,
        ).select_related(
            "resource", "resource__project", "resource__offering", "resource__plan"
        )
    }


def plan_visible(plan, customer, project=None, offering_checked=True) -> bool:
    """Whether the organization may see ``plan``, as the marketplace shows
    plans and offerings to it; an estimate would otherwise disclose prices of
    plans it cannot order."""
    plans = catalog_models.Plan.objects.filter(pk=plan.pk)
    if not plans.filter_for_customer(customer.uuid.hex).exists():
        return False
    if offering_checked:
        return True
    offerings = catalog_models.Offering.objects.filter(pk=plan.offering_id)
    return offerings.filter_for_customer(customer.uuid.hex).exists() or (
        project is not None and offerings.filter(project=project).exists()
    )


def _order_problem(action, resource, plan, limits) -> str:
    """Why the order for this change could not be placed, by the rules of
    ``marketplace.orders.queries``: an addition as a new resource, a resize
    and a switch as an update order on the resource."""
    if action == billing_simulation.REMOVE:
        return ""
    if action == billing_simulation.RESIZE:
        # Only the limits the resize sets, as the marketplace's update order
        # checks them: a stored limit of a component since removed, or above
        # a since lowered maximum, does not stop changing another one. Nor
        # does an archived plan the resource is on, or a blocked provider.
        return orderability.change_problem(resource, limits=limits)
    if plan is None:
        return ""
    if action == billing_simulation.SWITCH:
        return orderability.change_problem(resource, plan)
    return orderability.order_problem(plan.offering, plan, limits)


def to_changes(
    environment: models.InfosystemEnvironment, requested: list[dict], projects=None
) -> list[Change]:
    """``projects``, when given, are the only projects the changes may touch:
    a user who sees some projects of the organization cannot price the
    others'."""
    bound = bound_resources(environment)
    changes = []
    for index, item in enumerate(requested):
        try:
            change = _to_change(environment, item, bound, projects)
        except EstimateError as e:
            if e.index is None:
                e.index = index
            raise
        # A planned component is ordered as many times as it plans.
        component = item.get("component")
        count = 1
        if change.action == billing_simulation.ADD and component is not None:
            count = component.planned_count or 1
        changes.extend([change] * count)
    return changes


def _to_change(environment, item, bound, projects) -> Change:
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
            raise EstimateError(_("Only resources of your projects can be changed."))
        if resource is None or resource.pk not in bound:
            raise EstimateError(
                _("A %(action)s needs a resource bound to this infosystem.")
                % {"action": action}
            )
        resource = bound[resource.pk]
    plan = item.get("plan")
    component = item.get("component")
    project = item.get("project")
    if action == billing_simulation.ADD:
        if component is not None:
            if component.environment_id != environment.id or (
                component.kind != enums.ComponentKinds.PLANNED
            ):
                raise EstimateError(
                    _("Only a planned component of this infosystem can be added.")
                )
            plan = plan or component.intended_plan
        project = project or environment.project
        if project is None:
            raise EstimateError(_("An addition needs a project."))
        if project.customer_id != environment.customer_id or (
            environment.project_id and project.id != environment.project_id
        ):
            raise EstimateError(_("The project is outside this infosystem."))
        if projects is not None and project.id not in projects:
            raise EstimateError(_("Additions can go to your projects only."))
    if plan is not None and not plan_visible(
        plan,
        environment.customer,
        project,
        # A switch stays within the resource's own offering.
        offering_checked=action == billing_simulation.SWITCH,
    ):
        raise EstimateError(_("The plan is not available to the organization."))
    problem = _order_problem(action, resource, plan, item.get("limits"))
    if problem:
        raise EstimateError(problem)
    try:
        return Change(
            action=action,
            resource=resource,
            plan=plan,
            limits=item.get("limits")
            or (component.planned_limits if component is not None else None)
            or None,
            project=project,
            name=item.get("name") or (component.name if component is not None else ""),
        )
    except billing_simulation.SimulationError as e:
        raise EstimateError(str(e))


def estimate(
    environment: models.InfosystemEnvironment,
    requested: list[dict],
    month=None,
    projects=None,
    hidden_components=frozenset(),
    user=None,
) -> dict:
    """The estimate as the whole organization's billing shows it, or, with
    ``projects``, narrowed to the resources of those projects: no totals of
    the organization, and the infosystem's own figure only when all of its
    resources are in them. ``hidden_components`` are the ids of components
    whose connections the caller may not see: their resources are not
    listed."""
    changes = to_changes(environment, requested, projects)
    try:
        result = billing_simulation.estimate(environment.customer, changes, month)
    except billing_simulation.SimulationError as e:
        raise EstimateError(str(e))
    bound = bound_resources(environment).values()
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
    environment_current = quantize_price(
        sum(
            (
                line.monthly_price
                for line in result.current.recurring
                if line.resource_uuid in own
            ),
            Decimal(0),
        )
    )
    own_after = own | set(result.changed.added)
    environment_changed = quantize_price(
        sum(
            (
                line.monthly_price
                for line in result.changed.recurring
                if line.resource_uuid in own_after
            ),
            Decimal(0),
        )
    )
    resources = _resources(
        environment,
        requested,
        changes,
        result,
        month=datetime.date(result.current.year, result.current.month, 1),
        projects=projects,
        hidden_components=hidden_components,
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
            for uuid in resources_models.Resource.objects.filter(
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
            environment_current = None
    environment_monthly = environment_yearly = None
    if environment_current is not None:
        environment_monthly = {
            "current": environment_current,
            "changed": environment_changed,
            "difference": environment_changed - environment_current,
        }
        yearly_current = result.current.yearly_of(
            [line for line in result.current.recurring if line.resource_uuid in own]
        )
        yearly_changed = result.changed.yearly_of(
            [
                line
                for line in result.changed.recurring
                if line.resource_uuid in own_after
            ]
        )
        environment_yearly = {
            "current": yearly_current,
            "changed": yearly_changed,
            "difference": yearly_changed - yearly_current,
        }
    other_difference = None
    if monthly is not None:
        # Mostly volume discounts that the organization's resources share.
        # Only a caller without the organization's totals may lack these.
        other_difference = monthly["difference"] - (
            environment_changed - cast("Decimal", environment_current)
        )
    return {
        "year": result.current.year,
        "month": result.current.month,
        "monthly": monthly,
        "yearly": yearly,
        "one_off": quantize_price(
            sum((line.price for line in one_off_lines), Decimal(0))
        ),
        "environment_current_monthly": environment_current,
        "environment_monthly": environment_monthly,
        "environment_yearly": environment_yearly,
        "other_resources_monthly_difference": other_difference,
        "resources": resources,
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
        **_sharing(environment, hidden_components, user),
    }


def _sharing(environment, hidden_components, user) -> dict:
    """The references of the infosystem, which it does not pay for, and its
    components that other infosystems refer to. Infosystems are named only
    when ``user`` may see them; without a user, all are."""
    visibility = filters.InfosystemEnvironmentVisibility(user)
    components = (
        environment.components.exclude(pk__in=hidden_components)
        .select_related("referenced", "referenced__environment")
        .prefetch_related("references__environment")
        .order_by("name", "pk")
    )
    included, shared = [], []
    for component in components:
        if component.kind == enums.ComponentKinds.REFERENCE:
            owner = component.referenced
            if owner is not None and not visibility.shown(owner.environment):
                owner = None
            included.append(
                {
                    "component_uuid": component.uuid.hex,
                    "component_name": component.name,
                    "owner_component_uuid": owner.uuid.hex if owner else None,
                    "owner_component_name": owner.name if owner else None,
                    "owner_environment_uuid": owner.environment.uuid.hex
                    if owner
                    else None,
                    "owner_environment_name": owner.environment.name if owner else None,
                    "broken": component.referenced_id is None,
                }
            )
            continue
        users = {
            reference.environment_id: reference.environment
            for reference in component.references.all()
            if reference.environment_id != environment.pk
        }
        if not users:
            continue
        named = sorted(
            (other for other in users.values() if visibility.shown(other)),
            key=lambda other: (other.name, other.pk),
        )
        shared.append(
            {
                "component_uuid": component.uuid.hex,
                "component_name": component.name,
                "used_by_count": len(users),
                "used_by": [{"uuid": i.uuid.hex, "name": i.name} for i in named],
            }
        )
    return {"included": included, "shared": shared}


def _unit_price(plan_component, month) -> Decimal:
    """The price the month is billed at: a scheduled price applies from the
    first month after the current one, as the simulation applies it."""
    if plan_component.future_price is not None and month > timezone.localdate().replace(
        day=1
    ):
        return plan_component.future_price
    return plan_component.price


def _plan_components(plan, month) -> list[dict]:
    if plan is None:
        return []
    result = []
    for plan_component in plan.components.select_related("component").order_by(
        "component__pk"
    ):
        component = plan_component.component
        if component is None:
            continue
        result.append(
            {
                "type": component.type,
                "name": component.name,
                "measured_unit": component.measured_unit,
                "billing_type": billing_mode.resolve_component(
                    component, plan
                ).billing_type,
                "unit_price": _unit_price(plan_component, month),
            }
        )
    return result


def _monthly_by_type(lines, resource_uuid) -> dict:
    """A resource's recurring cost per component type, its discounts
    included."""
    result = defaultdict(Decimal)
    if not resource_uuid:
        return result
    for line in lines:
        if line.resource_uuid == resource_uuid:
            result[line.component_type] += line.monthly_price
    return result


def _component_refs(environment, hidden_components) -> dict:
    """The components each bound resource is bound to, by resource id."""
    refs = defaultdict(list)
    for binding in (
        models.Binding.objects.filter(
            component__environment=environment,
            unbound_at__isnull=True,
            resource__isnull=False,
        )
        .select_related("component")
        .order_by("component__name", "component__pk")
    ):
        if binding.component_id in hidden_components:
            continue
        ref = {"uuid": binding.component.uuid.hex, "name": binding.component.name}
        if ref not in refs[binding.resource_id]:
            refs[binding.resource_id].append(ref)
    return refs


def _entry(
    *,
    uuid,
    name,
    project,
    components,
    offering,
    plan,
    changed_plan,
    limits,
    changed_limits,
    current_by_type,
    changed_by_type,
    status,
    month,
    change_index=None,
) -> dict:
    # A removed resource is priced on the plan it leaves.
    priced_plan = changed_plan if changed_plan is not None else plan
    current_components = {row["type"]: row for row in _plan_components(plan, month)}
    priced_components = _plan_components(priced_plan, month)
    by_type = {row["type"]: row for row in priced_components}
    for type_, row in current_components.items():
        by_type.setdefault(type_, row)
    for type_ in list(current_by_type) + list(changed_by_type):
        by_type.setdefault(
            type_,
            {
                "type": type_,
                "name": type_,
                "measured_unit": "",
                "billing_type": "",
                "unit_price": Decimal(0),
            },
        )
    prices = []
    for type_, row in by_type.items():
        current = quantize_price(current_by_type.get(type_, Decimal(0)))
        changed = quantize_price(changed_by_type.get(type_, Decimal(0)))
        prices.append(
            {
                **row,
                "current": current,
                "changed": changed,
                "difference": changed - current,
            }
        )
    current = quantize_price(sum(current_by_type.values(), Decimal(0)))
    changed = quantize_price(sum(changed_by_type.values(), Decimal(0)))
    return {
        "uuid": uuid,
        "change_index": change_index,
        "name": name,
        "project_uuid": project.uuid.hex if project else None,
        "project_name": project.name if project else "",
        "component_uuid": components[0]["uuid"] if components else None,
        "component_name": components[0]["name"] if components else "",
        "components": components,
        "offering_uuid": offering.uuid.hex if offering else None,
        "offering_name": offering.name if offering else "",
        "offering_type": offering.type if offering else "",
        "plan_uuid": plan.uuid.hex if plan else None,
        "plan_name": plan.name if plan else "",
        "plan_unit": plan.unit if plan else "",
        "changed_plan_uuid": priced_plan.uuid.hex if priced_plan else None,
        "changed_plan_name": priced_plan.name if priced_plan else "",
        "changed_plan_unit": priced_plan.unit if priced_plan else "",
        "limits": limits or {},
        "changed_limits": changed_limits or {},
        "current": current,
        "changed": changed,
        "difference": changed - current,
        "status": status,
        "unpriced": not any(
            row["billing_type"] in RECURRING_TYPES and row["unit_price"]
            for row in priced_components
        ),
        "usage_components": [
            {
                "type": row["type"],
                "name": row["name"],
                "measured_unit": row["measured_unit"],
                "unit_price": row["unit_price"],
            }
            for row in priced_components
            if row["billing_type"] == BillingTypes.USAGE and row["unit_price"]
        ],
        "prices": prices,
    }


def _resources(
    environment, requested, changes, result, month, projects, hidden_components
) -> list[dict]:
    """One entry per bound resource the caller sees and per addition, with
    its plan, limits and monthly cost before and after the changes."""
    refs = _component_refs(environment, hidden_components)
    by_resource = defaultdict(list)
    for change in changes:
        if change.resource is not None:
            by_resource[change.resource.pk].append(change)
    entries = []
    for resource in sorted(
        bound_resources(environment).values(), key=lambda r: (r.name, r.pk)
    ):
        if projects is not None and resource.project_id not in projects:
            continue
        components = refs.get(resource.pk, [])
        if not components:
            # Bound only to components whose connections are hidden.
            continue
        own_changes = by_resource.get(resource.pk, [])
        actions = {change.action for change in own_changes}
        plan = resource.plan
        changed_plan = plan
        changed_limits = dict(resource.limits or {})
        for change in own_changes:
            if change.action == billing_simulation.SWITCH:
                changed_plan = change.plan
            elif change.action == billing_simulation.RESIZE:
                changed_limits.update(change.limits or {})
        if billing_simulation.REMOVE in actions:
            status = REMOVED
            changed_plan = None
            changed_limits = {}
        elif billing_simulation.SWITCH in actions:
            status = SWITCHED
        elif billing_simulation.RESIZE in actions:
            status = RESIZED
        else:
            status = UNCHANGED
        uuid = resource.uuid.hex
        entries.append(
            _entry(
                uuid=uuid,
                name=resource.name,
                project=resource.project,
                components=components,
                offering=resource.offering,
                plan=plan,
                changed_plan=changed_plan,
                limits=resource.limits,
                changed_limits=changed_limits,
                current_by_type=_monthly_by_type(result.current.recurring, uuid),
                changed_by_type=_monthly_by_type(result.changed.recurring, uuid),
                status=status,
                month=month,
            )
        )
    added = iter(result.changed.added)
    for index, (item, change) in enumerate(zip(requested, changes)):
        if change.action != billing_simulation.ADD:
            continue
        uuid = next(added, "")
        component = item.get("component")
        entries.append(
            _entry(
                # The resource exists only in the simulated month.
                uuid=None,
                name=change.name or _("new resource"),
                project=change.project,
                components=(
                    [{"uuid": component.uuid.hex, "name": component.name}]
                    if component is not None
                    else []
                ),
                offering=change.plan.offering,
                plan=None,
                changed_plan=change.plan,
                limits={},
                changed_limits=change.limits,
                current_by_type={},
                changed_by_type=_monthly_by_type(result.changed.recurring, uuid),
                status=ADDED,
                month=month,
                change_index=index,
            )
        )
    return entries
