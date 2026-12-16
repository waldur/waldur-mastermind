"""POSIX ID pool and provider project group commands.

Transactional functions that own concurrent writes to ``PosixIdPool`` and
``ServiceProviderProjectGroup``. Views and serializers validate request shapes
and permissions, then delegate here; each command takes its locks in a fixed
order, re-checks overlap and allocation invariants under the lock, persists
the change, and schedules any audit events on commit.

Locks
    Pool creates and updates lock the provider's ``Customer`` before
    re-checking range overlaps, and pool updates additionally lock the
    ``PosixIdPool`` row before checking allocated values against the new
    bounds. Project group mutations lock the provider's ``PosixIdPool`` before
    locking the ``ServiceProviderProjectGroup`` row.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions

from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.posix import ids as posix_ids
from waldur_mastermind.marketplace.posix import models as posix_models
from waldur_mastermind.marketplace.posix import project_groups


def build_pool_candidate(
    *,
    attrs: Mapping[str, Any],
    instance: posix_models.PosixIdPool | None = None,
) -> posix_models.PosixIdPool:
    """Build an unsaved ``PosixIdPool`` carrying the proposed bounds and pointers."""

    def _field(name: str, default: Any = None) -> Any:
        if name in attrs:
            return attrs[name]
        return getattr(instance, name) if instance is not None else default

    candidate = posix_models.PosixIdPool(
        service_provider=_field("service_provider"),
        offering=_field("offering"),
        min_uid=_field("min_uid"),
        max_uid=_field("max_uid"),
        min_gid=_field("min_gid"),
        max_gid=_field("max_gid"),
        min_group_gid=_field("min_group_gid"),
        max_group_gid=_field("max_group_gid"),
    )
    # Mirror update()'s high-water-mark handling so validate_pool sees the
    # same next the save will persist. A namespace with no min is unmanaged
    # (next null); a newly-added namespace starts its pointer at min; an
    # existing one rides its pointer down into any shrunk bounds (allowed as
    # long as no *active* value is excluded — the per-namespace guard below).
    for ns in posix_ids.RANGES:
        new_min = getattr(candidate, f"min_{ns}")
        new_max = getattr(candidate, f"max_{ns}")
        # Unmanaged, or a partial (min/max mismatch) namespace validate_pool
        # will reject below — either way leave next null and don't compute
        # on a None bound.
        if new_min is None or new_max is None:
            setattr(candidate, f"next_{ns}", None)
            continue
        current = getattr(instance, f"next_{ns}") if instance is not None else None
        base = current if current is not None else new_min
        setattr(candidate, f"next_{ns}", min(max(base, new_min), new_max + 1))
    if instance is not None:
        candidate.pk = instance.pk
    return candidate


def _check_namespace_allocated_values(
    existing_pool: posix_models.PosixIdPool,
    candidate: posix_models.PosixIdPool,
    ns: str,
) -> None:
    ranges = [r for r in posix_ids.RANGES if posix_ids.column(r) == ns]
    inside = Q()
    was_inside = Q()
    for r in ranges:
        if getattr(candidate, f"min_{r}") is not None:
            inside |= Q(
                **{
                    f"{ns}__gte": getattr(candidate, f"min_{r}"),
                    f"{ns}__lte": getattr(candidate, f"max_{r}"),
                }
            )
        if getattr(existing_pool, f"min_{r}") is not None:
            was_inside |= Q(
                **{
                    f"{ns}__gte": getattr(existing_pool, f"min_{r}"),
                    f"{ns}__lte": getattr(existing_pool, f"max_{r}"),
                }
            )
    # Only values the change pushes out matter: one pinned outside every range
    # on purpose must not block unrelated updates.
    if not was_inside:
        return
    active = posix_models.PosixIdentity.objects.filter(
        pool=existing_pool,
        released_at__isnull=True,
        **{f"{ns}__isnull": False},
    ).filter(was_inside)
    out_of_bounds = active.exclude(inside) if inside else active
    if not out_of_bounds.exists():
        return
    for r in ranges:
        old_min = getattr(existing_pool, f"min_{r}")
        if old_min is None:
            continue
        pushed_out = out_of_bounds.filter(
            **{
                f"{ns}__gte": old_min,
                f"{ns}__lte": getattr(existing_pool, f"max_{r}"),
            }
        ).order_by(ns)
        if not pushed_out.exists():
            continue
        values = posix_ids.describe_values(pushed_out, ns)
        if getattr(candidate, f"min_{r}") is None:
            message = _(
                "Cannot remove the %(range)s range: it holds "
                "allocated values %(values)s."
            )
        else:
            message = _(
                "The new %(range)s range would leave out allocated values %(values)s."
            )
        raise rf_exceptions.ValidationError(
            message % {"range": posix_ids.range_label(r), "values": values}
        )


def check_pool_allocated_values(
    *,
    existing_pool: posix_models.PosixIdPool,
    candidate: posix_models.PosixIdPool,
) -> None:
    """Refuse bounds that would leave allocated values outside every range."""
    # Every active value must stay inside a range recorded in its column:
    # a UID in the UID range, a GID in the GID range or in the group GID range.
    for ns in posix_ids.NAMESPACES:
        _check_namespace_allocated_values(existing_pool, candidate, ns)


def create_pool(
    *,
    service_provider: catalog_models.ServiceProvider | None = None,
    offering: catalog_models.Offering | None = None,
    description: str = "",
    min_uid: int | None = None,
    max_uid: int | None = None,
    min_gid: int | None = None,
    max_gid: int | None = None,
    min_group_gid: int | None = None,
    max_group_gid: int | None = None,
) -> posix_models.PosixIdPool:
    """Create a ``PosixIdPool`` under the provider lock with overlap validation."""
    if sum(scope is not None for scope in (service_provider, offering)) != 1:
        raise rf_exceptions.ValidationError(
            _("Exactly one of service_provider or offering must be set.")
        )
    attrs: dict[str, Any] = {
        "service_provider": service_provider,
        "offering": offering,
        "description": description,
        "min_uid": min_uid,
        "max_uid": max_uid,
        "min_gid": min_gid,
        "max_gid": max_gid,
        "min_group_gid": min_group_gid,
        "max_group_gid": max_group_gid,
    }
    candidate = build_pool_candidate(attrs=attrs)
    # High-water marks start at the bottom of each managed namespace; an
    # unmanaged namespace (no min) keeps its pointer null.
    for ns in posix_ids.RANGES:
        attrs[f"next_{ns}"] = attrs.get(f"min_{ns}")

    # Overlap, service-provider and scope-uniqueness checks must share the
    # provider customer lock with the INSERT so two concurrent creates cannot
    # race into an IntegrityError or overlapping ranges.
    with transaction.atomic():
        structure_models.Customer.objects.select_for_update().get(
            pk=candidate.customer.pk
        )
        if not catalog_models.ServiceProvider.objects.filter(
            customer=candidate.customer
        ).exists():
            raise rf_exceptions.ValidationError(
                _("The scope's customer must be a service provider.")
            )
        scope_exists = (
            posix_models.PosixIdPool.objects.filter(
                service_provider=service_provider
            ).exists()
            if service_provider is not None
            else posix_models.PosixIdPool.objects.filter(offering=offering).exists()
        )
        if scope_exists:
            raise rf_exceptions.ValidationError(
                _("A POSIX ID pool already exists for this scope.")
            )
        try:
            posix_ids.validate_pool(candidate)
        except DjangoValidationError as exc:
            raise rf_exceptions.ValidationError(exc.messages)
        return posix_models.PosixIdPool.objects.create(**attrs)


_IMMUTABLE_POOL_SCOPE_FIELDS = frozenset({"service_provider", "offering"})


def update_pool(
    *,
    pool: posix_models.PosixIdPool,
    updates: Mapping[str, Any],
) -> posix_models.PosixIdPool:
    """Update a ``PosixIdPool`` under the provider and pool locks.

    High-water marks are recomputed from the locked database row so concurrent
    allocations made before the lock was acquired are never overwritten.
    """
    forbidden = _IMMUTABLE_POOL_SCOPE_FIELDS & set(updates)
    if forbidden:
        raise rf_exceptions.ValidationError(
            _("Cannot change pool scope fields: %s.") % ", ".join(sorted(forbidden))
        )
    with transaction.atomic():
        structure_models.Customer.objects.select_for_update().get(pk=pool.customer.pk)
        # The allocator takes the pool lock; holding it here keeps a value from
        # being handed out between the bounds check and the save, and guarantees
        # we read the latest next_* pointers.
        locked_pool = posix_models.PosixIdPool.objects.select_for_update().get(
            pk=pool.pk
        )
        candidate = build_pool_candidate(attrs=updates, instance=locked_pool)
        try:
            posix_ids.validate_pool(candidate)
        except DjangoValidationError as exc:
            raise rf_exceptions.ValidationError(exc.messages)
        check_pool_allocated_values(existing_pool=locked_pool, candidate=candidate)

        for attr, value in updates.items():
            setattr(locked_pool, attr, value)
        for ns in posix_ids.RANGES:
            setattr(locked_pool, f"next_{ns}", getattr(candidate, f"next_{ns}"))
        locked_pool.save()
        return locked_pool


def _lock_provider_pool(provider: catalog_models.ServiceProvider) -> None:
    pool = posix_ids.provider_pool(provider)
    if pool is not None:
        posix_models.PosixIdPool.objects.select_for_update().get(pk=pool.pk)


def _log_gid_change(
    group: posix_models.ServiceProviderProjectGroup,
    previous: int | None,
    gid: int,
) -> None:
    if previous is None:
        template = (
            "POSIX project group {group_name} of service provider "
            "{provider_name} has been pinned to GID {new_gid}."
        )
    else:
        template = (
            "GID of POSIX project group {group_name} of service provider "
            "{provider_name} has been changed from {old_gid} to {new_gid}. "
            "The previous GID is not reused."
        )
    event_logger.emit(
        template,
        event_type=EventType.MARKETPLACE_PROVIDER_PROJECT_GROUP_GID_UPDATED,
        event_context={
            "project": group.project,
            "group_name": group.name,
            "provider_name": group.service_provider.customer.name,
            "old_gid": previous,
            "new_gid": gid,
        },
        scopes=[group.service_provider.customer, group.project],
    )


def _pin_group_gid(
    group: posix_models.ServiceProviderProjectGroup,
    gid: int,
    allow_outside_range: bool,
) -> int | None:
    try:
        previous = posix_ids.set_project_group_gid(
            group, gid, allow_outside_range=allow_outside_range
        )
    except posix_ids.PosixIdValueConflict as exc:
        raise rf_exceptions.ValidationError({"gid": str(exc)})
    except DjangoValidationError as exc:
        raise rf_exceptions.ValidationError({"gid": exc.messages[0]})
    if previous != gid:
        # Emitted after commit so that a refused pin leaves no event.
        transaction.on_commit(lambda: _log_gid_change(group, previous, gid))
    return previous


def _adopt_group_unlocked(
    provider: catalog_models.ServiceProvider,
    project: structure_models.Project,
    gid: int,
    name: str | None,
    allow_outside_range: bool,
) -> posix_models.ServiceProviderProjectGroup:
    groups = posix_models.ServiceProviderProjectGroup.objects.filter(
        service_provider=provider
    )
    if groups.filter(project=project).exists():
        raise rf_exceptions.ValidationError(
            {
                "project": _(
                    "The project already has a group at this service "
                    "provider; use Change GID to give it another GID."
                )
            }
        )
    name_taken = rf_exceptions.ValidationError(
        {"name": _("The service provider already has a group of this name.")}
    )
    if name and groups.filter(name__iexact=name).exists():
        raise name_taken
    try:
        group, created = project_groups.get_or_create_group(
            provider, project, name=name
        )
    except project_groups.GroupNameTaken:
        raise name_taken
    if not created:
        # Created concurrently by the project's first resource.
        raise rf_exceptions.ValidationError(
            {
                "project": _(
                    "The project already has a group at this service "
                    "provider; use Change GID to give it another GID."
                )
            }
        )
    _pin_group_gid(group, gid, allow_outside_range)
    return group


def adopt_project_group(
    *,
    provider: catalog_models.ServiceProvider,
    project: structure_models.Project,
    gid: int,
    name: str | None = None,
    allow_outside_range: bool = False,
) -> posix_models.ServiceProviderProjectGroup:
    """Create a provider project group pinned to ``gid`` under the pool lock."""
    with transaction.atomic():
        _lock_provider_pool(provider)
        return _adopt_group_unlocked(provider, project, gid, name, allow_outside_range)


def set_project_group_gid(
    *,
    group: posix_models.ServiceProviderProjectGroup,
    gid: int,
    allow_outside_range: bool = False,
) -> posix_models.ServiceProviderProjectGroup:
    """Move an existing provider project group to ``gid`` under pool-then-group locks."""
    with transaction.atomic():
        # Pool before group, the order every pinning path takes.
        _lock_provider_pool(group.service_provider)
        locked = (
            posix_models.ServiceProviderProjectGroup.objects.select_for_update().get(
                pk=group.pk
            )
        )
        _pin_group_gid(locked, gid, allow_outside_range)
        return locked


def import_project_groups(
    *,
    provider: catalog_models.ServiceProvider,
    groups: Sequence[Mapping[str, Any]],
    allow_outside_range: bool = False,
) -> list[int]:
    """Adopt or repin several provider project groups in one all-or-nothing transaction."""
    ids: list[int] = []
    with transaction.atomic():
        _lock_provider_pool(provider)
        for index, entry in enumerate(groups):
            try:
                group = posix_models.ServiceProviderProjectGroup.objects.filter(
                    service_provider=provider, project=entry["project"]
                ).first()
                if group is None:
                    group = _adopt_group_unlocked(
                        provider,
                        entry["project"],
                        entry["gid"],
                        entry.get("name"),
                        allow_outside_range,
                    )
                else:
                    _pin_group_gid(group, entry["gid"], allow_outside_range)
            except rf_exceptions.ValidationError as exc:
                raise rf_exceptions.ValidationError({"groups": {index: exc.detail}})
            ids.append(group.pk)
    return ids
