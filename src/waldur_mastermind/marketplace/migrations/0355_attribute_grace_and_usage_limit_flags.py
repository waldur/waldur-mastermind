"""Record the grace period and the usage limit as the holders of their flags.

Until now neither wrote ``attributes._policy_attribution``, so a flag they set
kept the entry of its previous writer: often a policy's record of lifting the
flag, from before it was set again. The UI and the policy code read that entry
as the policy holding the flag. From here on both write an entry of their own
(``marketplace.resources.flag_attribution``); this gives one to the flags they
hold now.

- ``paused`` with ``paused_by_grace_period``: the grace period's, unless staff
  set it since, or a policy's request is recorded -- a policy that handed its
  pause to the grace period, whose entry lets its own reset lift the pause
  later.
- a flag ``usage_limit_restriction`` names: the usage limit's, unless a policy's
  request or staff came first. The usage limit only marks a flag someone else
  already holds, and that holder's entry stays.
"""

from django.db import migrations
from django.db.models import Q

ATTRIBUTION_KEY = "_policy_attribution"
STAFF_SOURCE = "staff"
GRACE_PERIOD_SOURCE = "grace_period"
USAGE_LIMIT_SOURCE = "usage_limit"


def _holds_it(entry) -> bool:
    """Whether ``entry`` names a holder the new writer must leave in place."""
    if not entry:
        return False
    if entry.get("source") == STAFF_SOURCE:
        return True
    return bool(entry.get("policy_class")) and str(entry.get("action", "")).startswith(
        "request_"
    )


def attribute_flags(apps, schema_editor):
    Resource = apps.get_model("marketplace", "Resource")
    candidates = Resource.objects.filter(
        Q(paused=True, paused_by_grace_period=True) | ~Q(usage_limit_restriction="")
    ).only(
        "pk",
        "attributes",
        "paused",
        "downscaled",
        "paused_by_grace_period",
        "usage_limit_restriction",
    )

    changed = []
    for resource in candidates.iterator(chunk_size=500):
        attributes = dict(resource.attributes or {})
        attribution = dict(attributes.get(ATTRIBUTION_KEY) or {})
        updated = False

        if resource.paused and resource.paused_by_grace_period:
            if not _holds_it(attribution.get("paused")):
                attribution["paused"] = {"source": GRACE_PERIOD_SOURCE}
                updated = True

        flag = resource.usage_limit_restriction
        if flag in ("paused", "downscaled") and getattr(resource, flag):
            entry = attribution.get(flag)
            if not _holds_it(entry) and not (
                entry and entry.get("source") == GRACE_PERIOD_SOURCE
            ):
                attribution[flag] = {"source": USAGE_LIMIT_SOURCE}
                updated = True

        if updated:
            attributes[ATTRIBUTION_KEY] = attribution
            resource.attributes = attributes
            changed.append(resource)
        if len(changed) >= 500:
            Resource.objects.bulk_update(changed, ["attributes"])
            changed = []
    if changed:
        Resource.objects.bulk_update(changed, ["attributes"])


class Migration(migrations.Migration):
    dependencies = [
        ("marketplace", "0354_resource_flags_changed_at"),
    ]

    operations = [
        migrations.RunPython(attribute_flags, migrations.RunPython.noop),
    ]
