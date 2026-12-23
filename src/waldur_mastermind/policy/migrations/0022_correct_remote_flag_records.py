"""Stop another Waldur's record of who holds a flag from passing for ours.

The pull of a remote offering's resources used to replace ``attributes`` with
the remote's, ``_policy_attribution`` included. That record names the remote's
policies and staff, but was read as naming the holder of the flag here, and a
request of a policy that does not exist lets the reset of any cost policy
lift the flag, whoever set it. The pull now keeps the local record, so what it
copied before would stay.

An entry is another Waldur's when it names a policy or a user that does not
exist here. One of a policy deleted here looks the same; the next pull that
succeeded replaced those too. Where the flag is

- not set: the entry is dropped, nobody holds it;
- set, with ``paused_by_grace_period`` or ``usage_limit_restriction`` naming
  the holder: that holder is recorded;
- set by a holder nobody recorded: a policy's entry becomes its ``reset_*``, as
  in ``0021``. It is not dropped, because a SLURM policy may lift a flag without
  an entry on a resource it does not cover. A staff entry is left: like the
  former, it reads as set by hand and no policy lifts it.

No flag is changed. A flag a cost policy of ours set, whose entry a pull
replaced, is no longer lifted when that policy is deleted: the replaced entry
only allowed that by accident, and for a flag anybody had set. The policy's
regular reset still lifts it, and so can staff.
"""

import uuid

from django.conf import settings
from django.db import migrations

ATTRIBUTION_KEY = "_policy_attribution"
REMOTE_OFFERING = "Waldur.RemoteOffering"
BATCH_SIZE = 500
# Flag -> action a lift is recorded with.
LIFT_ACTIONS = {
    "paused": "reset_pausing",
    "downscaled": "reset_downscaling",
    "restrict_member_access": "reset_member_restriction",
}


def _hex(value):
    try:
        return uuid.UUID(str(value)).hex
    except ValueError:
        return None


def _is_foreign(entry, policy_models, User) -> bool:
    """Asked with the resource locked, so a policy that wrote ``entry`` is seen."""
    policy_class = entry.get("policy_class")
    if policy_class:
        model = policy_models.get(str(policy_class))
        policy_uuid = _hex(entry.get("policy_uuid"))
        return not (
            model and policy_uuid and model.objects.filter(uuid=policy_uuid).exists()
        )
    if entry.get("source") == "staff" and entry.get("user_uuid"):
        user_uuid = _hex(entry["user_uuid"])
        # Not ``objects``, which leaves out deactivated users.
        return not (user_uuid and User._base_manager.filter(uuid=user_uuid).exists())
    return False


def _is_readable(entry) -> bool:
    """Whether ``flag_attribution`` takes ``entry`` for one."""
    return bool(_hex(entry.get("policy_uuid"))) and all(
        isinstance(entry.get(key, ""), str)
        for key in ("source", "policy_class", "action", "timestamp")
    )


def _corrected(resource, field, entry):
    """What to record instead of another Waldur's ``entry``; None for nothing."""
    if not getattr(resource, field):
        return None
    if field == "paused" and resource.paused_by_grace_period:
        return {"source": "grace_period"}
    if resource.usage_limit_restriction == field:
        return {"source": "usage_limit"}
    if entry.get("policy_class"):
        lift = {"action": LIFT_ACTIONS[field]}
        return {**entry, **lift} if _is_readable({**entry, **lift}) else lift
    return entry


def correct_remote_records(apps, schema_editor):
    Resource = apps.get_model("marketplace", "Resource")
    User = apps.get_model(settings.AUTH_USER_MODEL)

    pks = list(
        Resource.objects.filter(
            offering__type=REMOTE_OFFERING, attributes__has_key=ATTRIBUTION_KEY
        )
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    if not pks:
        return
    policy_models = {
        model.__name__: model
        for model in apps.get_app_config("policy").get_models()
        if model.__name__.endswith("Policy")
    }

    for start in range(0, len(pks), BATCH_SIZE):
        changed = []
        for resource in (
            Resource.objects.filter(pk__in=pks[start : start + BATCH_SIZE])
            .select_for_update()
            .order_by("pk")
            .only(
                "pk",
                "attributes",
                *LIFT_ACTIONS,
                "paused_by_grace_period",
                "usage_limit_restriction",
            )
        ):
            attributes = resource.attributes
            stored = (
                attributes.get(ATTRIBUTION_KEY)
                if isinstance(attributes, dict)
                else None
            )
            if not isinstance(stored, dict):
                # Not a record at all; the next pull drops it.
                continue
            entries = dict(stored)
            for field in LIFT_ACTIONS:
                entry = entries.get(field)
                if not isinstance(entry, dict) or not _is_foreign(
                    entry, policy_models, User
                ):
                    continue
                corrected = _corrected(resource, field, entry)
                if corrected is None:
                    del entries[field]
                else:
                    entries[field] = corrected
            if entries != stored:
                resource.attributes = {**attributes, ATTRIBUTION_KEY: entries}
                changed.append(resource)
        Resource.objects.bulk_update(changed, ["attributes"])


class Migration(migrations.Migration):
    dependencies = [
        ("policy", "0021_correct_slurm_lift_attribution"),
        ("marketplace", "0355_attribute_grace_and_usage_limit_flags"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunPython(correct_remote_records, migrations.RunPython.noop),
    ]
