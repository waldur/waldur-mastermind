"""What an infosystem runs on today, in the terms a capacity forecast is
sized in: for each environment, the limits of the resources bound to its
components, summed by the component of a marketplace category they stand
for (vCPU, RAM, disk...)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from django.db.models import Prefetch

from . import enums, filters, models


def _category_types(offering, category) -> dict[str, str]:
    """The offering's component types, each mapped to the category component
    type it stands for: through its link to the category's component, else
    by having the same type."""
    own = {component.type for component in category.components.all()}
    mapping = {}
    for component in offering.components.all():
        parent = component.parent
        if parent is not None and parent.category_id == category.id:
            mapping[component.type] = parent.type
        elif component.type in own:
            mapping[component.type] = component.type
    return mapping


def _number(value) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(0)


def current_capacity(infosystem, category, user) -> list[dict]:
    """The environments of ``infosystem`` that ``user`` may see, each with
    the limits of the live resources bound to its components in
    ``category``, summed by category component type. A resource bound to
    several components, or bound for several objects inside it, counts
    once per environment."""
    environments = (
        filters.visible_to(
            models.InfosystemEnvironment.objects.filter(infosystem=infosystem),
            user,
        )
        .prefetch_related(
            Prefetch(
                "components__bindings",
                queryset=models.Binding.objects.filter(
                    unbound_at__isnull=True,
                    resource__isnull=False,
                    resource__offering__category=category,
                ).select_related("resource__offering"),
            ),
            "components__bindings__resource__offering__components__parent",
        )
        .order_by("name", "pk")
    )
    order = {
        kind: index
        for index, (kind, _label) in enumerate(enums.EnvironmentKinds.choices)
    }
    mappings = {}
    rows: list[dict[str, Any]] = []
    for environment in environments:
        resources = {}
        for component in environment.components.all():
            for binding in component.bindings.all():
                resources[binding.resource.pk] = binding.resource
        amounts: dict[str, Decimal] = {}
        for resource in resources.values():
            offering = resource.offering
            if offering.pk not in mappings:
                mappings[offering.pk] = _category_types(offering, category)
            for key, value in (resource.limits or {}).items():
                target = mappings[offering.pk].get(key)
                if target:
                    amounts[target] = amounts.get(target, Decimal(0)) + _number(value)
        rows.append(
            {
                "environment": environment,
                "amounts": {key: float(value) for key, value in amounts.items()},
                "resources_count": len(resources),
            }
        )
    rows.sort(
        key=lambda row: (
            order.get(row["environment"].kind, 99),
            row["environment"].name,
        )
    )
    return rows
