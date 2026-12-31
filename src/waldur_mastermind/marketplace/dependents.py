"""What other apps have built on an offering, a plan or a component.

A call for proposals, for one, takes an offering in, has applicants request
its components on one of its plans, and orders the award on them later.
Archiving the offering, its plan or a component from under it breaks that
quietly. Marketplace does not import those apps, so they register here a
provider that says what depends on the object, and the marketplace actions
that would pull it away ask first: they refuse, or name what they affect.

The resources created from an offering are such an app too: an offering
that promised its live resources to stay is not deleted, a component of an
offering with resources is not removed, the billing mode is not switched
while resources are past creation, a plan's unit is not changed while
resources use the plan, and an option is not unpaired while resources hold a
value changed since ordering.

A provider is ``provider(change, obj, user)`` returning a ``Dependent`` or
None. ``change`` names what is about to happen (one of ``Changes``), ``obj`` is
the offering, plan or component, or an ``OfferingOption``, and ``user`` is who
asks (None when no one does), so that a provider names only what that user
may see.
"""

import dataclasses
from collections.abc import Callable

from django.utils.translation import gettext as _
from rest_framework import exceptions


class Changes:
    # The offering stops taking orders: archived, paused, sent back to
    # draft, made unavailable.
    OFFERING_WITHDRAWN = "offering_withdrawn"
    OFFERING_DELETED = "offering_deleted"
    # Moved to another organisation without its team.
    OFFERING_TEAM_DROPPED = "offering_team_dropped"
    # Moved to another organisation, itself or with its project.
    OFFERING_MOVED = "offering_moved"
    PLAN_ARCHIVED = "plan_archived"
    PLAN_DELETED = "plan_deleted"
    COMPONENT_REMOVED = "component_removed"
    # Its billing type or limit period changes, or its maximum is lowered.
    COMPONENT_CHANGED = "component_changed"
    # The offering switches between billing modes.
    BILLING_MODE_SWITCHED = "billing_mode_switched"
    PLAN_UNIT_CHANGED = "plan_unit_changed"
    # A resource option stops counting as the value of the limit it is
    # paired with: removed, or paired with another limit.
    OPTION_UNPAIRED = "option_unpaired"


# The changes shown before they are made (the offering's dependents route).
# The others are refused or not where they are requested.
PREVIEWED = (
    Changes.OFFERING_WITHDRAWN,
    Changes.OFFERING_DELETED,
    Changes.OFFERING_TEAM_DROPPED,
    Changes.PLAN_ARCHIVED,
    Changes.PLAN_DELETED,
    Changes.COMPONENT_REMOVED,
    Changes.COMPONENT_CHANGED,
)


@dataclasses.dataclass(frozen=True)
class OfferingOption:
    """A resource option of an offering, by name."""

    offering: object
    name: str


@dataclasses.dataclass
class Dependent:
    """What depends on the object, said for the person about to change it."""

    summary: str
    # Refused for everyone but staff.
    blocks: bool = False
    # Refused for staff too: the change would destroy what depends on it.
    blocks_staff: bool = False


_providers: list = []


def register_provider(provider) -> None:
    if provider not in _providers:
        _providers.append(provider)


def dependents(change: str, obj, user=None) -> list[Dependent]:
    return [
        dependent
        for provider in _providers
        if (dependent := provider(change, obj, user)) is not None
    ]


def _refusing(found: list[Dependent], user) -> list[Dependent]:
    is_staff = bool(user and user.is_staff)
    return [
        dependent
        for dependent in found
        if dependent.blocks_staff or (dependent.blocks and not is_staff)
    ]


def refusals(change: str, obj, user=None) -> list[Dependent]:
    """The dependents that forbid ``change`` of ``obj`` for ``user`` (None:
    as for anyone but staff), for a caller that refuses with its own status."""
    return _refusing(dependents(change, obj, user), user)


def summary(found: list[Dependent]) -> str:
    return " ".join(dependent.summary for dependent in found)


class DependentsConflict(exceptions.APIException):
    status_code = 409
    default_code = "dependents"


def guard(change: str, obj, user) -> list[Dependent]:
    """Refuse ``change`` of ``obj`` if what depends on it forbids it for
    ``user``; otherwise return the dependents, for the caller to report."""
    found = dependents(change, obj, user)
    refusing = _refusing(found, user)
    if refusing:
        raise DependentsConflict(
            summary(refusing)
            + (
                " "
                + _(
                    "Staff can make the change, but should first agree with "
                    "whoever runs these."
                )
                if not (user and user.is_staff)
                and not any(d.blocks_staff for d in refusing)
                else ""
            )
        )
    return found


_renamers: list = []


def register_component_renamer(renamer) -> None:
    """Register ``renamer(offering, old_type, new_type)``, called inside the
    transaction that renames a component type, to carry the rename into what
    names the type."""
    if renamer not in _renamers:
        _renamers.append(renamer)


def component_renamed(offering, old_type: str, new_type: str) -> None:
    for renamer in _renamers:
        renamer(offering, old_type, new_type)


def rename_component_key(rows, field: str, old_type: str, new_type: str) -> None:
    """Rename a component type that keys the JSON object ``field`` of ``rows``,
    for a renamer. Call it inside a transaction: the rows are locked.

    Written with ``update()``, so no save signal fires: a rename changes no
    amount, and must neither bill anything nor reach a backend.
    """
    manager = rows.model._base_manager
    locked = (
        manager.select_for_update()
        .filter(pk__in=rows.values("pk"), **{f"{field}__has_key": old_type})
        .order_by("pk")
    )
    for pk, value in list(locked.values_list("pk", field)):
        if isinstance(value, dict):
            value[new_type] = value.pop(old_type)
            manager.filter(pk=pk).update(**{field: value})


_removers: list = []


def register_component_remover(remover) -> None:
    """Register ``remover(offering, types)``, called inside the transaction
    that removes components of ``offering``, before they go, to drop what
    names their types."""
    if remover not in _removers:
        _removers.append(remover)


def components_removed(offering, types) -> None:
    types = list(types)
    for remover in _removers:
        remover(offering, types)


# --- Offering merges ---------------------------------------------------------

_merge_row_describers: dict[str, Callable] = {}


def register_merge_row_describer(model_label: str, describer) -> None:
    """Register ``describer(model, pks)``, returning ``{pk: (uuid, text)}`` for
    a page of rows of ``model_label`` that an offering merge changes, in a
    number of queries that does not grow with the page."""
    _merge_row_describers[model_label] = describer


def merge_row_describer(model_label: str) -> Callable | None:
    return _merge_row_describers.get(model_label)


@dataclasses.dataclass(frozen=True)
class MergeUndo:
    """An offering merge about to be undone."""

    target_id: int
    # Primary keys of the resources the merge moved to the target.
    moved_resources: list[int]
    # Model label -> primary keys of its rows the merge moved to the target.
    moved_rows: Callable[[str], list[int]]


@dataclasses.dataclass(frozen=True)
class Stranded:
    """Rows made since the merge that its undo cannot move back."""

    model: str
    rows: list[int]
    reason: str


_merge_undo_checks: list = []


def register_merge_undo_check(check) -> None:
    """Register ``check(undo)``, returning the ``Stranded`` rows that forbid
    undoing a merge."""
    if check not in _merge_undo_checks:
        _merge_undo_checks.append(check)


def stranded_by_merge_undo(undo: MergeUndo) -> list[Stranded]:
    return [stranded for check in _merge_undo_checks for stranded in check(undo)]
