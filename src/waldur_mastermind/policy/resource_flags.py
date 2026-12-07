"""Policy writes of a resource's ``paused`` / ``downscaled`` flags.

Every path that lets a policy set or lift a flag goes through here: the
policy-wide actions (``policy_actions``) and the per-resource SLURM evaluation
(``tasks``). Each change records

- ``attributes._policy_attribution[<field>]``: which policy, by which action,
  when -- what the UI tooltips, the chat tools and ``may_lift_uncovered`` read;
- a reversion revision by the system robot, with a comment saying why.
"""

from django.utils import timezone
from reversion import revisions as reversion

from waldur_core.core.utils import get_system_robot


def _policy_details(policy) -> dict:
    """The policy settings worth keeping with the change (they vary by type)."""
    details = {}
    if hasattr(policy, "limit_cost"):
        details["limit_cost"] = str(policy.limit_cost)
    if hasattr(policy, "limit_type"):
        details["limit_type"] = policy.limit_type
    if hasattr(policy, "grace_ratio"):
        details["grace_ratio"] = str(policy.grace_ratio)
    if hasattr(policy, "actions") and isinstance(policy.actions, str):
        details["actions"] = policy.actions
    return details


def save_flag_changes(resource, policy, changes, extra_comment="", system_robot=None):
    """Apply ``changes`` to ``resource`` and save them once, attributed to ``policy``.

    ``changes`` is a list of ``(action_name, field_name, new_value)``. Lifting a
    pause also releases it from the project grace period. Pass
    ``system_robot`` when calling in a loop, to look it up once.
    """
    if not changes:
        return

    scope_name = str(policy.scope) if policy.scope else ""
    details = _policy_details(policy)
    timestamp = timezone.now().isoformat()

    if not resource.attributes:
        resource.attributes = {}
    attribution = resource.attributes.get("_policy_attribution", {})

    update_fields = ["attributes"]
    descriptions = []
    for action_name, field_name, new_value in changes:
        old_value = getattr(resource, field_name)
        setattr(resource, field_name, new_value)
        update_fields.append(field_name)
        if field_name == "paused" and not new_value and resource.paused_by_grace_period:
            # A lifted pause no longer belongs to the grace period.
            resource.paused_by_grace_period = False
            update_fields.append("paused_by_grace_period")
        descriptions.append(
            f"Policy action '{action_name}': {field_name} changed from "
            f"{old_value} to {new_value}."
        )
        attribution[field_name] = {
            "policy_class": type(policy).__name__,
            "policy_uuid": policy.uuid.hex,
            "action": action_name,
            "scope_name": scope_name,
            "timestamp": timestamp,
            **details,
        }
    resource.attributes["_policy_attribution"] = attribution

    comment = (
        f"{' '.join(descriptions)} "
        f"Policy: {type(policy).__name__} {policy.uuid.hex}. "
        f"Scope: {scope_name}."
    )
    if details.get("limit_cost"):
        comment += f" Threshold: {details['limit_cost']}."
    if extra_comment:
        comment += f" {extra_comment}"

    if system_robot is None:
        system_robot = get_system_robot()

    # Mark as mocked to prevent re-entrant policy evaluation: the resource.save()
    # triggers post_save → policy handler, which would evaluate other policies on the
    # same project and potentially raise PolicyException, crashing the current action.
    resource.is_mocked = True
    try:
        with reversion.create_revision():
            resource.save(update_fields=update_fields)
            reversion.set_user(system_robot)
            reversion.set_comment(comment)
    finally:
        resource.is_mocked = False
