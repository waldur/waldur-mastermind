"""Catalog writes for offerings that mirror another source, such as a remote Waldur.

A mirror copies what its source decided, so these commands do not run the
guards a provider's change passes. Each one writes exactly what the app that
keeps the mirror wrote itself before the catalog owned the write (#1563):
moving the write here changes no behaviour. Guards, cascades and signal
handlers are added to them one change at a time.
"""

from __future__ import annotations

from collections.abc import Collection

from django.db.models import QuerySet

from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import OfferingStates


def remove_mirrored_components(
    *, offering: catalog_models.Offering, types: Collection[str]
) -> None:
    """Delete the components of ``offering`` whose type its source no longer has.

    A queryset delete: what the database keeps for a component goes with it
    (usage, quotas, plan prices), and nothing carries the type out of what
    names it.
    """
    offering.components.filter(type__in=types).delete()


def archive_mirrored_plans(
    *, offering: catalog_models.Offering, backend_ids: Collection[str]
) -> list[catalog_models.Plan]:
    """Archive the plans of ``offering`` its source no longer has; return them.

    Each plan is saved whole, archived ones again too.
    """
    plans = list(offering.plans.filter(backend_id__in=backend_ids))
    for plan in plans:
        plan.archived = True
        plan.save()
    return plans


def archive_mirrored_offerings(
    offerings: QuerySet[catalog_models.Offering],
) -> None:
    """Archive ``offerings``, whose source no longer has them.

    A queryset update: no revision, and no signal handler of ``Offering``
    runs.
    """
    offerings.update(state=OfferingStates.ARCHIVED)
