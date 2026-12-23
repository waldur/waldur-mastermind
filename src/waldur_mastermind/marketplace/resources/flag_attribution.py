"""Who holds a resource's ``paused`` / ``downscaled`` / ``restrict_member_access``.

``Resource.attributes._policy_attribution[<field>]`` names the last writer of
the flag. A policy writes an entry with its ``policy_class`` and
``policy_uuid`` (``policy.resource_flags``). Every other writer that sets a flag
writes an entry with a ``source`` and no policy, so the flag is never taken
for a policy's:

- a cost policy lifts only a flag whose entry is its own request, or that of a
  policy that no longer exists or no longer fires;
- a SLURM policy lifts a flag outside its coverage only when the entry names it,
  or there is no entry at all;
- the UI explains the flag by the policy the entry names.

Without its own entry a writer would leave the previous one in place -- often
a policy's record of lifting the flag, from before it was set again -- and the
flag would be explained by, and liftable as, that policy's.

The helpers only change ``resource.attributes`` in memory: the caller saves
``attributes`` with the flag.

``attributes`` also holds the order form values, which come from whoever placed
the order, and what a backend reports, a remote Waldur's own entries included.
``without_entries`` and ``with_entries_of`` keep the key out of those, and
``get_entries`` reads a stored value that is not what the writers above record
as no entry: one resource's value must not stop a policy or the grace period for
the others.
"""

from django.utils import timezone

from waldur_core.core.utils import is_uuid_like

ATTRIBUTION_KEY = "_policy_attribution"

# Staff set the flag with ``set_paused`` / ``set_downscaled`` /
# ``set_restrict_member_access``.
STAFF_SOURCE = "staff"
# The end-date hold paused the resource: the project or resource grace period,
# or an end date that has passed (``paused_by_grace_period``).
GRACE_PERIOD_SOURCE = "grace_period"
# Reported usage reached the offering's limit (``usage_limit_restriction``).
USAGE_LIMIT_SOURCE = "usage_limit"


def _is_entry(value) -> bool:
    if not isinstance(value, dict):
        return False
    if not all(
        isinstance(value.get(key, ""), str)
        for key in ("source", "policy_class", "action", "timestamp")
    ):
        return False
    return "policy_uuid" not in value or is_uuid_like(value["policy_uuid"])


def copy_attributes(attributes) -> dict:
    """A copy of a resource's ``attributes`` to record an entry in.

    The column takes any JSON. Nothing is known to store anything but an object,
    but one such row must not stop a policy for the whole offering.
    """
    return dict(attributes) if isinstance(attributes, dict) else {}


def get_entries(attributes) -> dict:
    """The well-formed entries in a resource's ``attributes``, by flag."""
    entries = attributes.get(ATTRIBUTION_KEY) if isinstance(attributes, dict) else None
    if not isinstance(entries, dict):
        return {}
    return {field: entry for field, entry in entries.items() if _is_entry(entry)}


def without_entries(attributes):
    """``attributes`` less the entries, which are not order input."""
    if not isinstance(attributes, dict):
        return attributes
    return {key: value for key, value in attributes.items() if key != ATTRIBUTION_KEY}


def with_entries_of(attributes, stored) -> dict:
    """``attributes`` from outside, with the entries of the ``stored`` ones.

    For replacing a resource's attributes with order form values or with what a
    backend reports: neither says who holds the flags here.
    """
    result = without_entries(dict(attributes or {}))
    entries = get_entries(stored)
    if entries:
        result[ATTRIBUTION_KEY] = entries
    return result


def get_entry(resource, field: str) -> dict | None:
    """The entry recorded for ``field``, or None."""
    return get_entries(resource.attributes).get(field)


def set_by_staff(resource, field: str) -> bool:
    """Whether staff set ``field``, which then only staff lift.

    Consumers may change what the automatic writers go by -- a cost policy, a
    spending limit, an end date -- and so could undo what staff set.
    """
    return (get_entry(resource, field) or {}).get("source") == STAFF_SOURCE


def record_source(resource, field: str, source: str, **details) -> None:
    """Record ``source`` as having set ``field``, replacing any earlier entry."""
    attributes = copy_attributes(resource.attributes)
    attribution = get_entries(attributes)
    attribution[field] = {
        "source": source,
        "timestamp": timezone.now().isoformat(),
        **details,
    }
    attributes[ATTRIBUTION_KEY] = attribution
    resource.attributes = attributes


def drop_entry(resource, field: str, source: str | None = None) -> bool:
    """Drop the entry for ``field``; with ``source``, only an entry of that source.

    Returns whether ``resource.attributes`` changed.
    """
    entry = get_entry(resource, field)
    if entry is None or (source is not None and entry.get("source") != source):
        return False
    attributes = copy_attributes(resource.attributes)
    attribution = get_entries(attributes)
    attribution.pop(field, None)
    attributes[ATTRIBUTION_KEY] = attribution
    resource.attributes = attributes
    return True


def records_lift(entry: dict | None) -> bool:
    """Whether ``entry`` is a policy's record of lifting the flag.

    It outlives the lift, so on a flag that is set it names the wrong holder.
    """
    return str((entry or {}).get("action") or "").startswith("reset_")


def holds_flag(entry: dict | None) -> bool:
    """Whether ``entry`` names a holder a new writer must leave in place.

    Staff, and a policy's ``request_*``: the policy's own reset needs that entry
    to lift the flag later. A policy's ``reset_*`` entry, an entry of the grace
    period or the usage limit, and no entry may be replaced.
    """
    if not entry:
        return False
    if entry.get("source") == STAFF_SOURCE:
        return True
    return bool(entry.get("policy_class")) and str(entry.get("action", "")).startswith(
        "request_"
    )
