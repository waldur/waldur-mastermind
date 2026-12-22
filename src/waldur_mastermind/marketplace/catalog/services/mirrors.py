"""Catalog writes for offerings that mirror another source.

The sources are a remote Waldur's offerings, an OpenStack tenant with its
volume types, and ArrowSphere, whose subscriptions an Arrow offering bills.

A mirror copies what its source decided, so these commands do not run the
guards a provider's change passes. Each one writes exactly what the app that
keeps the mirror wrote itself before the catalog owned the write (#1563):
moving the write here changes no behaviour. Guards, cascades and signal
handlers are added to them one change at a time.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from typing import IO, Any, cast

from django.contrib.contenttypes.models import ContentType
from django.core.files.base import File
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


#: The catalog rows a mirror writes field by field.
MirroredRow = (
    catalog_models.Offering
    | catalog_models.OfferingComponent
    | catalog_models.Plan
    | catalog_models.PlanComponent
)


def write_mirrored_fields(*, row: MirroredRow, values: Mapping[str, Any]) -> set[str]:
    """Set ``values`` on ``row`` and save those fields; return their names.

    Nothing is saved when ``values`` is empty. The caller compares with the
    source and passes only what differs.
    """
    if not isinstance(
        row,
        (
            catalog_models.Offering,
            catalog_models.OfferingComponent,
            catalog_models.Plan,
            catalog_models.PlanComponent,
        ),
    ):
        raise TypeError(f"Not a mirrored catalog row: {row!r}")
    for field, value in values.items():
        setattr(row, field, value)
    if values:
        row.save(update_fields=set(values))
    return set(values)


def upsert_mirrored_offering(
    *,
    type: str,
    backend_id: str,
    customer,
    defaults: Mapping[str, Any],
) -> tuple[catalog_models.Offering, bool]:
    """Create or update the offering of ``customer`` that mirrors ``backend_id``."""
    return catalog_models.Offering.objects.update_or_create(
        type=type, backend_id=backend_id, customer=customer, defaults=dict(defaults)
    )


def update_mirrored_offering(
    *, offering: catalog_models.Offering, values: Mapping[str, Any]
) -> None:
    """Write ``values`` to ``offering`` with a queryset update and re-read it.

    No revision, and no signal handler of ``Offering`` runs.
    """
    catalog_models.Offering.objects.filter(pk=offering.pk).update(**values)
    offering.refresh_from_db()


def create_mirrored_offering(*, fields: Mapping[str, Any]) -> catalog_models.Offering:
    """Create an offering with ``fields``."""
    return catalog_models.Offering.objects.create(**fields)


def set_mirrored_organization_groups(
    *, offering: catalog_models.Offering, group_ids: Collection[int]
) -> None:
    """Make ``offering`` available to the organization groups ``group_ids``."""
    offering.organization_groups.set(group_ids)  # ty: ignore[invalid-argument-type]


def create_mirrored_component(
    *, offering: catalog_models.Offering, fields: Mapping[str, Any]
) -> catalog_models.OfferingComponent:
    """Create a component of ``offering`` with ``fields``."""
    return catalog_models.OfferingComponent.objects.create(offering=offering, **fields)


def upsert_mirrored_scope_component(
    *, scope, fields: Mapping[str, Any], create_fields: Mapping[str, Any]
) -> tuple[catalog_models.OfferingComponent, bool]:
    """Create or update the component that mirrors ``scope`` (a volume type,
    say): ``fields`` on every write, ``create_fields`` when it is created."""
    return catalog_models.OfferingComponent.objects.update_or_create(
        object_id=scope.id,
        content_type=ContentType.objects.get_for_model(scope),
        defaults=dict(fields),
        create_defaults=dict(create_fields),
    )


def remove_mirrored_scope_components(*, scope) -> None:
    """Delete the components that mirror ``scope``, with a queryset delete."""
    catalog_models.OfferingComponent.objects.filter(scope=scope).delete()


def upsert_mirrored_component(
    *, offering: catalog_models.Offering, type: str, fields: Mapping[str, Any]
) -> tuple[catalog_models.OfferingComponent, bool]:
    """Create or update the component of ``offering`` with ``type``."""
    return catalog_models.OfferingComponent.objects.update_or_create(
        offering=offering, type=type, defaults=dict(fields)
    )


def upsert_mirrored_plan(
    *, offering: catalog_models.Offering, backend_id: str, fields: Mapping[str, Any]
) -> tuple[catalog_models.Plan, bool]:
    """Create or update the plan of ``offering`` that mirrors ``backend_id``."""
    return catalog_models.Plan.objects.update_or_create(
        offering=offering, backend_id=backend_id, defaults=dict(fields)
    )


def create_mirrored_plan(
    *, offering: catalog_models.Offering, fields: Mapping[str, Any]
) -> catalog_models.Plan:
    """Create a plan of ``offering`` with ``fields``."""
    return catalog_models.Plan.objects.create(offering=offering, **fields)


def get_or_create_mirrored_plan_component(
    *,
    plan: catalog_models.Plan,
    component: catalog_models.OfferingComponent,
    price,
    amount,
) -> tuple[catalog_models.PlanComponent, bool]:
    """The price row of ``component`` in ``plan``, created with ``price`` and
    ``amount`` when it is missing; an existing row is left as it is."""
    return catalog_models.PlanComponent.objects.get_or_create(
        plan=plan, component=component, defaults={"price": price, "amount": amount}
    )


def create_mirrored_plan_component(
    *,
    plan: catalog_models.Plan,
    component: catalog_models.OfferingComponent,
    price,
    amount,
) -> catalog_models.PlanComponent:
    """Create the price row of ``component`` in ``plan``."""
    return catalog_models.PlanComponent.objects.create(
        plan=plan, component=component, price=price, amount=amount
    )


def store_mirrored_thumbnail(
    *, offering: catalog_models.Offering, file_name: str, content: File
) -> None:
    """Replace the thumbnail of ``offering`` with ``content``.

    The file it had is deleted first. Storing the file saves the offering
    whole, and the thumbnail column is saved again after it.
    """
    if offering.thumbnail:
        offering.thumbnail.delete()
    offering.thumbnail.save(file_name, content)
    offering.save(update_fields=["thumbnail"])


def store_mirrored_image(
    *,
    offering: catalog_models.Offering,
    file_name: str,
    content: File | IO[bytes],
    remote_image_uuid: str | uuid.UUID,
) -> None:
    """Store ``content`` as the image of ``offering``, with the UUID of the
    source's image it copies.

    Storing the file saves the offering whole, the UUID with it; both
    columns are saved again after it. The file it had stays in storage.
    """
    offering.remote_image_uuid = remote_image_uuid
    # Storage.save wraps a stream that is not a File itself.
    offering.image.save(file_name, cast(File, content))
    offering.save(update_fields=["image", "remote_image_uuid"])


def clear_mirrored_file(*, offering: catalog_models.Offering, field: str) -> None:
    """Delete the file in ``field`` (``image`` or ``thumbnail``) of
    ``offering`` and save the column."""
    if field not in ("image", "thumbnail"):
        raise ValueError(f"Not a file field of a mirrored offering: {field}")
    getattr(offering, field).delete()
    offering.save(update_fields=[field])
