"""Multi-table row-lock protocols for ``marketplace.usage``.

Encapsulates the indivisible ``ComponentUsage`` (PK order) -> ``Resource``
lock sequence so usage-writing commands cannot invert the lock order used by
``usage.handlers.sync_current_usages_from_component_usage``. Single-table
``select_for_update()`` calls stay inline next to their business logic.
"""

from __future__ import annotations

import datetime
from collections.abc import Iterable, Sequence

from django.db.models import Q

from waldur_core.core import utils as core_utils
from waldur_mastermind.marketplace.resources import models as resources_models

from . import models as usage_models


def lock_usage_and_resource(
    *,
    resource_pk: int,
    billing_periods: Iterable[datetime.date | datetime.datetime] = (),
    component_id: int | None = None,
    component_usage_pks: Iterable[int] = (),
    resource_select_related: Sequence[str] = (),
) -> resources_models.Resource:
    """Lock target ``ComponentUsage`` rows in PK order, then lock ``Resource``.

    Every other writer of a ``ComponentUsage`` row holds that row when its
    ``post_save`` handler ``sync_current_usages_from_component_usage`` locks the
    ``Resource``, so taking ``ComponentUsage`` first and ``Resource`` second in
    a single helper prevents AB-BA deadlocks by construction. Uses
    ``of=("self",)`` on ``Resource`` because ``Resource.plan`` is nullable.
    """
    rows = Q(
        billing_period__in={core_utils.month_start(p).date() for p in billing_periods}
    )
    if component_id is not None:
        rows &= Q(component_id=component_id)
    rows |= Q(pk__in=set(component_usage_pks))
    list(
        usage_models.ComponentUsage.objects.select_for_update()
        .filter(rows, resource_id=resource_pk)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    qs = resources_models.Resource.objects.select_for_update(of=("self",))
    if resource_select_related:
        qs = qs.select_related(*resource_select_related)
    return qs.get(pk=resource_pk)
