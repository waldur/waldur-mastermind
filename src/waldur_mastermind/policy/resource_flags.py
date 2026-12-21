"""Policy writes of a resource's ``paused`` / ``downscaled`` flags.

Every path that lets a policy set or lift a flag goes through here: the
policy-wide actions (``policy_actions``) and the per-resource SLURM evaluation
(``tasks``). Each change records

- ``attributes._policy_attribution[<field>]``: which policy, by which action,
  when -- what the UI tooltips, the chat tools and ``may_lift_uncovered`` read;
- a reversion revision by the system robot, with a comment saying why.

Staff write the same key by hand (``marketplace.resources.services``
``set_paused`` / ``set_downscaled``): ``{"source": "staff", "user_uuid": ...,
"timestamp": ...}``, with no ``policy_uuid``, so a policy that does not cover
the resource leaves the flag (``may_lift_uncovered``). Staff lifting the flag
drop the entry.
"""

from django.utils import timezone

from waldur_core.core.utils import get_system_robot
from waldur_mastermind.marketplace.resources import services as resources_services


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


def _entry(policy, action_name, scope_name, details, timestamp) -> dict:
    return {
        "policy_class": type(policy).__name__,
        "policy_uuid": policy.uuid.hex,
        "action": action_name,
        "scope_name": scope_name,
        "timestamp": timestamp,
        **details,
    }


def record_holder(resource, policy, action_name, field_name):
    """Record ``policy`` as holding ``field_name``, which ``resource`` already has set.

    The flag is not changed, so no revision is written: only the entry that
    lets the policy's own reset lift the flag once nothing else holds it.
    """
    resources_services.record_flag_attribution(
        resource=resource,
        attribution={
            field_name: _entry(
                policy,
                action_name,
                str(policy.scope) if policy.scope else "",
                _policy_details(policy),
                timezone.now().isoformat(),
            )
        },
    )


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

    flags = {}
    attribution = {}
    descriptions = []
    for action_name, field_name, new_value in changes:
        old_value = getattr(resource, field_name)
        flags[field_name] = new_value
        descriptions.append(
            f"Policy action '{action_name}': {field_name} changed from "
            f"{old_value} to {new_value}."
        )
        attribution[field_name] = _entry(
            policy, action_name, scope_name, details, timestamp
        )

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

    resources_services.apply_policy_flags(
        resource=resource,
        flags=flags,
        attribution=attribution,
        actor=system_robot,
        comment=comment,
    )
