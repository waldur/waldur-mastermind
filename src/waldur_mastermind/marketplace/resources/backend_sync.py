"""Backend state sync, policy flag writes, and external resource creation/deletion.

Re-exported from ``resources.services`` so external apps always call
``resources.services`` (never importing this module directly).
"""

from __future__ import annotations

import datetime
from collections.abc import Mapping
from typing import Any

import reversion
from django.db import transaction

from waldur_core.core.models import User
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import flag_attribution
from waldur_mastermind.marketplace.resources import lifecycle as resources_lifecycle
from waldur_mastermind.marketplace.resources import models as resources_models

#: What ``apply_policy_flags`` may write onto a resource.
POLICY_FLAG_FIELDS = frozenset({"paused", "downscaled", "restrict_member_access"})

#: What ``sync_resource_from_backend`` may mirror onto a resource.
BACKEND_FIELDS = frozenset(
    {
        "state",
        "name",
        "backend_id",
        "effective_id",
        "end_date",
        "report",
        "attributes",
        "options",
        "limits",
        "backend_metadata",
        "current_usages",
        "last_sync",
        "error_message",
        "error_traceback",
    }
)

#: JSON dict fields that ``sync_resource_from_backend(..., merge=...)`` may patch.
BACKEND_DICT_FIELDS = frozenset(
    {"attributes", "options", "limits", "backend_metadata", "current_usages"}
)


def _lock_any(resource: resources_models.Resource) -> resources_models.Resource:
    return resources_models.Resource.objects.select_for_update().get(pk=resource.pk)


def apply_policy_flags(
    *,
    resource: resources_models.Resource,
    flags: Mapping[str, bool],
    attribution: Mapping[str, dict[str, Any]],
    actor: User,
    comment: str,
) -> set[str]:
    """Write policy-driven ``flags`` and ``_policy_attribution`` onto ``resource``.

    ``flags`` maps flag names from ``POLICY_FLAG_FIELDS`` to their new boolean
    values. Lifting ``paused`` also clears ``paused_by_grace_period``. The save
    runs with ``is_mocked = True`` so post-save policy handlers do not re-enter
    and abort the active policy run, and records a ``reversion`` revision by
    ``actor``. Returns the fields written and mirrors the updated values onto
    ``resource``.
    """
    unknown = set(flags) - POLICY_FLAG_FIELDS
    if unknown:
        raise TypeError(
            f"apply_policy_flags does not write {', '.join(sorted(unknown))}"
        )
    if not flags:
        return set()

    with transaction.atomic():
        locked = _lock_any(resource)
        attributes = flag_attribution.copy_attributes(locked.attributes)
        policy_attribution = flag_attribution.get_entries(attributes)
        policy_attribution.update(attribution)
        attributes[flag_attribution.ATTRIBUTION_KEY] = policy_attribution
        locked.attributes = attributes

        update_fields: list[str] = ["attributes"]
        for field, value in flags.items():
            setattr(locked, field, value)
            update_fields.append(field)
            if field == "paused" and not value and locked.paused_by_grace_period:
                locked.paused_by_grace_period = False
                update_fields.append("paused_by_grace_period")

        # Mark as mocked to prevent re-entrant policy evaluation: the save()
        # triggers post_save -> policy handler, which would evaluate other
        # policies on the same project and could raise PolicyException.
        setattr(locked, "is_mocked", True)
        try:
            with reversion.create_revision():
                locked.save(update_fields=update_fields)
                reversion.set_user(actor)
                reversion.set_comment(comment)
        finally:
            setattr(locked, "is_mocked", False)

    for field in update_fields:
        setattr(resource, field, getattr(locked, field))
    return set(update_fields)


def record_flag_attribution(
    *,
    resource: resources_models.Resource,
    attribution: Mapping[str, dict[str, Any]],
) -> None:
    """Record holders of flags ``resource`` already has, leaving the flags as they are.

    ``attribution`` maps flag names from ``POLICY_FLAG_FIELDS`` to their new
    ``_policy_attribution`` entries. For a holder that joins a flag someone else
    set: a policy firing on a pause the grace period holds, say. Saved with
    ``is_mocked``, like ``apply_policy_flags``, and mirrored onto ``resource``.
    """
    unknown = set(attribution) - POLICY_FLAG_FIELDS
    if unknown:
        raise TypeError(
            f"record_flag_attribution does not write {', '.join(sorted(unknown))}"
        )
    if not attribution:
        return
    with transaction.atomic():
        locked = _lock_any(resource)
        attributes = flag_attribution.copy_attributes(locked.attributes)
        policy_attribution = flag_attribution.get_entries(attributes)
        policy_attribution.update(attribution)
        attributes[flag_attribution.ATTRIBUTION_KEY] = policy_attribution
        locked.attributes = attributes
        setattr(locked, "is_mocked", True)
        try:
            locked.save(update_fields=["attributes"])
        finally:
            setattr(locked, "is_mocked", False)
    resource.attributes = locked.attributes


def hand_over_pause_to_grace_period(*, resource: resources_models.Resource) -> bool:
    """Mark ``resource``'s pause as owned by its project's grace period.

    The policy's attribution entry stays: the policy may fire again while the
    grace period holds the pause and keep it once the grace period lets go,
    and its entry is what lets its own reset -- on deletion, say -- lift the
    pause then. Returns whether ``paused_by_grace_period`` flipped from False to
    True.
    """
    with transaction.atomic():
        locked = _lock_any(resource)
        if locked.paused_by_grace_period:
            resource.paused_by_grace_period = True
            return False
        locked.paused_by_grace_period = True
        locked.save(update_fields=["paused_by_grace_period"])
    resource.paused_by_grace_period = True
    return True


def sync_resource_from_backend(
    *,
    resource: resources_models.Resource,
    merge: Mapping[str, Mapping[str, Any]] | None = None,
    **values: Any,
) -> set[str]:
    """Mirror ``values``, as a backend reports them, onto ``resource``.

    ``values`` are fields of ``BACKEND_FIELDS``; ``merge`` maps fields in
    ``BACKEND_DICT_FIELDS`` to key/value patches merged into the stored dict
    under the lock so concurrent writers do not clobber unrelated keys.
    Only fields that differ from the stored value are written. The resource is
    re-read under its lock and saved once, with only the fields that changed,
    which are returned. Every targeted field is also synced on ``resource``
    itself, so the caller's copy stays current even where it was stale and the
    stored value already matched.

    Who holds the resource's flags is not the backend's to say: the entries in
    reported ``attributes`` are ignored, and the stored ones kept.
    """
    merge_map = merge or {}
    unknown = set(values) - BACKEND_FIELDS
    if unknown:
        raise TypeError(
            f"sync_resource_from_backend does not mirror {', '.join(sorted(unknown))}"
        )
    unknown_merge = set(merge_map) - BACKEND_DICT_FIELDS
    if unknown_merge:
        raise TypeError(
            f"sync_resource_from_backend does not merge {', '.join(sorted(unknown_merge))}"
        )
    overlap = set(values) & set(merge_map)
    if overlap:
        raise TypeError(
            f"sync_resource_from_backend cannot both replace and merge {', '.join(sorted(overlap))}"
        )

    with transaction.atomic():
        locked = _lock_any(resource)
        changed: set[str] = set()
        for field, patch in merge_map.items():
            stored = getattr(locked, field)
            merged = {**dict(stored or {}), **patch}
            if field == "attributes":
                merged = flag_attribution.with_entries_of(merged, stored)
            if merged != stored:
                setattr(locked, field, merged)
                changed.add(field)
        if "attributes" in values:
            values["attributes"] = flag_attribution.with_entries_of(
                values["attributes"], locked.attributes
            )
        for field, value in values.items():
            if getattr(locked, field) != value:
                setattr(locked, field, value)
                changed.add(field)
        if changed:
            resources_lifecycle.save_and_publish(locked, update_fields=changed)

    for field in values:
        setattr(resource, field, values[field])
    for field in merge_map:
        setattr(resource, field, getattr(locked, field))
    return changed


def create_resource(
    *,
    project: structure_models.Project,
    offering: catalog_models.Offering,
    name: str = "",
    description: str = "",
    plan: catalog_models.Plan | None = None,
    scope: Any = None,
    state: int = ResourceStates.CREATING,
    backend_id: str = "",
    limits: dict[str, Any] | None = None,
    attributes: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    report: Any = None,
    current_usages: dict[str, Any] | None = None,
    created: datetime.datetime | None = None,
    init_cost: bool = True,
    is_mocked: bool = False,
) -> resources_models.Resource:
    """Create a ``Resource`` outside an order (plugin import, replication, sync,
    or dry-run).

    Initializes estimated cost from ``plan`` when ``init_cost`` is True.
    ``is_mocked`` skips post-save policy checks for throwaway dry-run rows.
    ``attributes`` may come from a request (a dry run), so they cannot say who
    holds the resource's flags.
    """
    kwargs: dict[str, Any] = {
        "project": project,
        "offering": offering,
        "name": name,
        "description": description,
        "plan": plan,
        "scope": scope,
        "state": state,
        "backend_id": backend_id,
    }
    if limits is not None:
        kwargs["limits"] = limits
    if attributes is not None:
        kwargs["attributes"] = flag_attribution.without_entries(attributes)
    if options is not None:
        kwargs["options"] = options
    if report is not None:
        kwargs["report"] = report
    if current_usages is not None:
        kwargs["current_usages"] = current_usages
    if created is not None:
        kwargs["created"] = created

    resource = resources_models.Resource(**kwargs)
    if is_mocked:
        setattr(resource, "is_mocked", True)
    if init_cost:
        resource.init_cost()
    resource.save()
    return resource


def delete_resource(*, resource: resources_models.Resource) -> None:
    """Delete ``resource`` from the database under its row lock."""
    with transaction.atomic():
        locked = _lock_any(resource)
        locked.delete()


def record_sync_requests(*, resource_ids, when: datetime.datetime) -> int:
    """Record that a site agent was asked at ``when`` to sync the resources.

    Bookkeeping for the periodic reconcile only, kept apart from ``last_sync``,
    which only the agent moves. A plain update: no lock and no signals, as the
    field means nothing to anything else.
    """
    return resources_models.Resource.objects.filter(id__in=resource_ids).update(
        last_sync_requested=when
    )
