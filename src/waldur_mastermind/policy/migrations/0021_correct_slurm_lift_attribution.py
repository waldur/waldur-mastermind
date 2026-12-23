"""Correct ``_policy_attribution`` entries that record a SLURM policy's lift.

A SLURM policy recorded lifting a flag under the action that sets it
(``request_slurm_resource_*``), so the entry reads as the policy still holding
the flag. Whoever set the flag next -- the grace period, the usage limit, staff
-- recorded nothing at the time, and ``marketplace.0355`` then kept the entry as
a live hold.

Only flags that are set now are corrected. The latest revision the policy wrote
for the flag tells a lift from a hold; an entry with no such revision is left.
For a lift the holder is, in order:

- the grace period (``paused_by_grace_period``);
- the usage limit (``usage_limit_restriction``);
- the SLURM policy after all, if the evaluation log's last change to the flag
  after the entry set it: per-resource evaluation used to record no entry. The
  entry is left, also when the log no longer reaches back to it (old rows are
  purged) and so cannot tell;
- otherwise unknown: the entry becomes the ``reset_*`` it should have been.

The API may be serving while this runs, so the corrections are worked out first
and then applied to locked rows, only where the entry and the fields naming the
holder are still the ones judged.
"""

from datetime import UTC

from django.db import migrations
from django.db.models import F, Min, Q
from django.utils.dateparse import parse_datetime

ATTRIBUTION_KEY = "_policy_attribution"
POLICY_CLASS = "SlurmPeriodicUsagePolicy"
BATCH_SIZE = 500
HOLDER_FIELDS = ("paused_by_grace_period", "usage_limit_restriction")
# Flag -> (action recorded until now for both, action a lift is recorded with).
ACTIONS = {
    "paused": ("request_slurm_resource_pausing", "reset_pausing"),
    "downscaled": ("request_slurm_resource_downscaling", "reset_downscaling"),
}


def _last_change_was_lift(versions, resource, field, action) -> bool:
    prefix = f"Policy action '{action}': {field} changed from "
    comment = (
        versions.filter(object_id=str(resource.pk), revision__comment__contains=prefix)
        .order_by("-revision__date_created", "-pk")
        .values_list("revision__comment", flat=True)
        .first()
    )
    return bool(comment) and f"{prefix}True to False." in comment


def _entries(attributes) -> dict:
    """The entries, less what an order may have written that is not one."""
    entries = (attributes or {}).get(ATTRIBUTION_KEY)
    if not isinstance(entries, dict):
        return {}
    return {field: entry for field, entry in entries.items() if isinstance(entry, dict)}


def _recorded_at(entry):
    try:
        recorded = parse_datetime(entry.get("timestamp") or "")
        # Waldur records the offset; without one it cannot be compared.
        if recorded is None or recorded.tzinfo is None:
            return None
        # PostgreSQL rejects some offsets that Python accepts.
        return recorded.astimezone(UTC)
    except (OverflowError, TypeError, ValueError):
        return None


def _holder(resource):
    return resource.paused_by_grace_period, resource.usage_limit_restriction


def _policy_may_hold(EvaluationLog, log_start, resource, field, entry) -> bool:
    """Whether a SLURM policy set the flag again after ``entry``, or may have."""
    recorded = _recorded_at(entry)
    if recorded is None or log_start is None or log_start > recorded:
        return True
    last_change = (
        EvaluationLog.objects.filter(resource_id=resource.pk, evaluated_at__gt=recorded)
        .exclude(**{f"previous_state__{field}": F(f"new_state__{field}")})
        .order_by("-evaluated_at", "-pk")
        .first()
    )
    return last_change is not None and bool(last_change.new_state.get(field))


def _apply(Resource, corrections):
    """Write ``{pk: (holder, {field: (judged, corrected entry)})}`` to locked rows."""
    pks = sorted(corrections)
    for start in range(0, len(pks), BATCH_SIZE):
        changed = []
        for resource in (
            Resource.objects.filter(pk__in=pks[start : start + BATCH_SIZE])
            .select_for_update()
            .order_by("pk")
            .only("pk", "attributes", *ACTIONS, *HOLDER_FIELDS)
        ):
            holder, entries = corrections[resource.pk]
            if _holder(resource) != holder:
                continue
            attributes = dict(resource.attributes or {})
            attribution = _entries(attributes)
            still_valid = {
                field: corrected
                for field, (judged, corrected) in entries.items()
                if getattr(resource, field) and attribution.get(field) == judged
            }
            if still_valid:
                attributes[ATTRIBUTION_KEY] = {**attribution, **still_valid}
                resource.attributes = attributes
                changed.append(resource)
        Resource.objects.bulk_update(changed, ["attributes"])


def correct_lift_entries(apps, schema_editor):
    ContentType = apps.get_model("contenttypes", "ContentType")
    Version = apps.get_model("reversion", "Version")
    Resource = apps.get_model("marketplace", "Resource")
    EvaluationLog = apps.get_model("policy", "SlurmPolicyEvaluationLog")

    content_type = ContentType.objects.filter(
        app_label="marketplace", model="resource"
    ).first()
    if content_type is None:
        return
    # ``db`` leads the index that also covers the object id.
    versions = Version.objects.filter(
        db=schema_editor.connection.alias, content_type_id=content_type.pk
    )
    log_start = EvaluationLog.objects.aggregate(start=Min("evaluated_at"))["start"]

    stale = Q()
    for field, (action, _) in ACTIONS.items():
        stale |= Q(
            **{
                field: True,
                f"attributes__{ATTRIBUTION_KEY}__{field}__action": action,
                f"attributes__{ATTRIBUTION_KEY}__{field}__policy_class": POLICY_CLASS,
            }
        )
    candidates = Resource.objects.filter(stale).only(
        "pk",
        "attributes",
        *ACTIONS,
        *HOLDER_FIELDS,
    )

    corrections = {}
    for resource in candidates.iterator(chunk_size=BATCH_SIZE):
        for field, (action, lift_action) in ACTIONS.items():
            entry = _entries(resource.attributes).get(field) or {}
            if (
                not getattr(resource, field)
                or entry.get("action") != action
                or entry.get("policy_class") != POLICY_CLASS
                or not _last_change_was_lift(versions, resource, field, action)
            ):
                continue
            if field == "paused" and resource.paused_by_grace_period:
                corrected = {"source": "grace_period"}
            elif resource.usage_limit_restriction == field:
                corrected = {"source": "usage_limit"}
            elif _policy_may_hold(EvaluationLog, log_start, resource, field, entry):
                continue
            else:
                corrected = {**entry, "action": lift_action}
            _, entries = corrections.setdefault(resource.pk, (_holder(resource), {}))
            entries[field] = (entry, corrected)
    _apply(Resource, corrections)


class Migration(migrations.Migration):
    dependencies = [
        ("policy", "0020_slurm_limit_type_none"),
        ("marketplace", "0355_attribute_grace_and_usage_limit_flags"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("reversion", "0001_squashed_0004_auto_20160611_1202"),
    ]

    operations = [
        migrations.RunPython(correct_lift_entries, migrations.RunPython.noop),
    ]
