import logging
import re
from collections import defaultdict

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils import timezone
from reversion import revisions as reversion

from waldur_core.core import utils as core_utils
from waldur_core.core.utils import get_system_robot
from waldur_core.logging import event_logger
from waldur_core.logging import models as logging_models
from waldur_core.logging.enums import EventType
from waldur_core.structure.models import Customer, Project
from waldur_mastermind.marketplace.catalog.models import Offering
from waldur_mastermind.marketplace.enums import (
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.exceptions import PolicyException
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.policy import models, tasks

from . import enums, structures

logger = logging.getLogger(__name__)


def _get_cost_policy_context(policy):
    """Build extra event context with cost policy state for debugging.

    Returns a dict with limit_cost and credit balance fields when available.
    Only adds fields that are cheap to compute (no extra queries beyond
    the credit lookup).
    """
    from waldur_mastermind.invoices.models import CustomerCredit, ProjectCredit

    ctx = {}

    if not hasattr(policy, "limit_cost"):
        return ctx

    ctx["limit_cost"] = policy.limit_cost

    scope = policy.scope
    if isinstance(scope, Project):
        project_credit = ProjectCredit.objects.filter(project=scope).first()
        if project_credit:
            ctx["project_credit_balance"] = int(project_credit.value)
        customer_credit = CustomerCredit.objects.filter(customer=scope.customer).first()
        if customer_credit:
            ctx["credit_balance"] = int(customer_credit.value)
    elif isinstance(scope, Customer):
        customer_credit = CustomerCredit.objects.filter(customer=scope).first()
        if customer_credit:
            ctx["credit_balance"] = int(customer_credit.value)

    # The balances above are re-read now and can contradict what fired the
    # action; the decision carries the figures the evaluation actually used.
    # Absent when the action runs without a preceding evaluation of this
    # instance, so the keys above stay as they were.
    decision = getattr(policy, "decision", None)
    if decision is not None:
        ctx.update(decision.as_event_context())

    return ctx


def _get_base_policy_scopes(policy):
    """Return policy-level scope objects (without resource). Compute once per action."""
    scope = policy.scope
    if isinstance(scope, Project):
        return [scope, scope.customer]
    elif isinstance(scope, Customer):
        return [scope]
    elif isinstance(scope, Offering):
        return [scope, scope.customer]
    return []


def _save_resource_with_reversion(
    resource,
    policy,
    action_name,
    field_name,
    new_value,
    extra_comment="",
    system_robot=None,
):
    """Save a resource field change with reversion tracking and policy attribution.

    Caller should pass system_robot to avoid repeated get_system_robot() lookups.
    """
    old_value = getattr(resource, field_name)
    setattr(resource, field_name, new_value)
    update_fields = [field_name, "attributes"]
    if field_name == "paused" and not new_value and resource.paused_by_grace_period:
        # A lifted pause no longer belongs to the grace period.
        resource.paused_by_grace_period = False
        update_fields.append("paused_by_grace_period")

    scope_name = str(policy.scope) if policy.scope else ""

    # Collect policy details for audit trail (varies by policy type)
    policy_details = {}
    if hasattr(policy, "limit_cost"):
        policy_details["limit_cost"] = str(policy.limit_cost)
    if hasattr(policy, "limit_type"):
        policy_details["limit_type"] = policy.limit_type
    if hasattr(policy, "grace_ratio"):
        policy_details["grace_ratio"] = str(policy.grace_ratio)
    if hasattr(policy, "actions") and isinstance(policy.actions, str):
        policy_details["actions"] = policy.actions

    comment = (
        f"Policy action '{action_name}': {field_name} changed from {old_value} to {new_value}. "
        f"Policy: {type(policy).__name__} {policy.uuid.hex}. "
        f"Scope: {scope_name}."
    )
    if policy_details.get("limit_cost"):
        comment += f" Threshold: {policy_details['limit_cost']}."
    if extra_comment:
        comment += f" {extra_comment}"

    # Store attribution metadata on the resource for frontend tooltips
    if not resource.attributes:
        resource.attributes = {}
    attribution = resource.attributes.get("_policy_attribution", {})
    attribution[field_name] = {
        "policy_class": type(policy).__name__,
        "policy_uuid": policy.uuid.hex,
        "action": action_name,
        "scope_name": scope_name,
        "timestamp": timezone.now().isoformat(),
        **policy_details,
    }
    resource.attributes["_policy_attribution"] = attribution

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


def _emit_events_bulk(pending_events):
    """Bulk-create Event and Feed records collected during a policy action loop.

    pending_events: list of dicts with keys: message, event_type, event_context, scopes

    Reduces N individual Event INSERTs + 3N individual Feed INSERTs to
    2 bulk INSERTs regardless of how many resources were affected.
    """
    if not pending_events:
        return

    events = logging_models.Event.objects.bulk_create(
        [
            logging_models.Event(
                event_type=pe["event_type"],
                message=pe["message"],
                context=event_logger.compile_context(**pe["event_context"]),
            )
            for pe in pending_events
        ]
    )

    # ContentType.objects.get_for_model() has an internal cache, so repeated
    # calls for the same model class are cheap (dict lookup, no DB query).
    feeds = []
    for event, pe in zip(events, pending_events):
        for scope in pe.get("scopes") or []:
            if scope and scope.id:
                ct = ContentType.objects.get_for_model(scope)
                feeds.append(
                    logging_models.Feed(
                        event=event,
                        content_type=ct,
                        object_id=scope.id,
                    )
                )
    if feeds:
        logging_models.Feed.objects.bulk_create(feeds)


def request_slurm_resource_downscaling(policy: models.Policy):
    """SLURM-specific downscaling for individual resource management."""

    if not hasattr(policy, "get_resource_usage_percentage"):
        request_downscaling(policy)
        return

    resources = resources_models.Resource.objects.filter(
        offering=policy.scope, offering__plugin_options__supports_downscaling=True
    ).exclude(state__in=(ResourceStates.TERMINATED, ResourceStates.TERMINATING))

    base_scopes = _get_base_policy_scopes(policy)
    system_robot = get_system_robot()
    pending_events = []
    # Only covered resources are downscaled; on the others the policy lifts
    # only a downscale it may have set.
    covered_ids = policy.covered_resource_ids()

    with transaction.atomic():
        for resource in resources:
            usage_percentage = policy.acted_on_usage_percentage(
                resource, covered_ids=covered_ids
            )

            if usage_percentage >= 100 and not resource.downscaled:
                _save_resource_with_reversion(
                    resource,
                    policy,
                    "request_slurm_resource_downscaling",
                    "downscaled",
                    True,
                    extra_comment=f"Usage: {usage_percentage:.1f}%.",
                    system_robot=system_robot,
                )
                logger.info(
                    f"SLURM resource {resource.uuid} downscaled: {usage_percentage:.1f}% usage"
                )
                pending_events.append(
                    {
                        "message": f"SLURM usage policy has triggered downscaling of resource {resource.name}. Usage: {usage_percentage:.1f}%.",
                        "event_type": EventType.REQUEST_SLURM_RESOURCE_DOWNSCALING,
                        "event_context": {
                            "policy_uuid": policy.uuid.hex,
                            "resource_name": resource.name,
                            "resource_uuid": resource.uuid.hex,
                        },
                        "scopes": [resource] + base_scopes,
                    }
                )
            elif resource.downscaled and usage_percentage < 100:
                if resource.pk not in covered_ids and not policy.may_lift_uncovered(
                    resource, "downscaled"
                ):
                    continue
                if resources_utils.another_reason_keeps_downscaled(
                    resource, exclude_policy=policy
                ):
                    continue
                _save_resource_with_reversion(
                    resource,
                    policy,
                    "request_slurm_resource_downscaling",
                    "downscaled",
                    False,
                    extra_comment=f"Usage: {usage_percentage:.1f}%.",
                    system_robot=system_robot,
                )
                logger.info(
                    f"SLURM resource {resource.uuid} downscaling removed: {usage_percentage:.1f}% usage"
                )
                pending_events.append(
                    {
                        "message": f"SLURM usage policy has removed downscaling of resource {resource.name}. Usage: {usage_percentage:.1f}%.",
                        "event_type": EventType.RESET_DOWNSCALING,
                        "event_context": {
                            "policy_uuid": policy.uuid.hex,
                            "resource_name": resource.name,
                            "resource_uuid": resource.uuid.hex,
                        },
                        "scopes": [resource] + base_scopes,
                    }
                )

    _emit_events_bulk(pending_events)


def _keep_paused_for_project_grace(resource, hand_over=False) -> bool:
    """Whether a policy must leave ``resource`` paused for its project's grace period.

    ``paused`` is shared: a project in its grace period wants its resources
    paused whatever their usage, so a policy lifting its own pause leaves the
    flag set. With ``hand_over`` the pause becomes the grace period's own
    (lifted when the end date is extended); otherwise it stays with whoever set
    it, which is right for a policy that re-evaluates and lifts it later.
    """
    if not resources_utils.is_held_by_project_grace(resource):
        return False
    if hand_over and not resource.paused_by_grace_period:
        resource.paused_by_grace_period = True
        resource.save(update_fields=["paused_by_grace_period"])
    logger.info(
        "Resource %s stays paused: project %s is in grace period",
        resource.uuid,
        resource.project.uuid,
    )
    return True


def policies_keep_paused(resource) -> bool:
    """Whether a policy still wants ``resource`` paused, whoever set the flag.

    Registered as a marketplace pause keeper: an automatic lift (the
    grace-period release, a SLURM policy under its limit) leaves the resource
    paused while a firing cost policy with ``request_pausing`` covers it, or its
    usage is over the grace limit of a SLURM periodic policy that pauses.
    """
    return _cost_policies_want(resource, "request_pausing") or _slurm_policies_want(
        resource, "paused"
    )


def policies_keep_downscaled(resource, exclude_policy=None) -> bool:
    """Whether a policy still wants ``resource`` downscaled, whoever set the flag.

    Registered as a marketplace downscale keeper: a SLURM policy under its
    limit leaves the resource downscaled while a firing cost policy with
    ``request_downscaling`` covers it, or its usage is at or over 100 % of
    another SLURM periodic policy that downscales. ``exclude_policy`` is the
    SLURM policy asking, whose own usage it has already weighed.
    """
    return _cost_policies_want(resource, "request_downscaling") or _slurm_policies_want(
        resource, "downscaled", exclude_policy=exclude_policy
    )


def _cost_policies_want(resource, request_action) -> bool:
    """Whether a firing cost policy with ``request_action`` covers ``resource``."""
    single = resources_models.Resource.objects.filter(pk=resource.pk)
    # Only policies scoped to this resource's project, customer or offering can
    # cover it; the scope filter below still applies their narrower selection.
    scopes = {
        models.ProjectEstimatedCostPolicy: resource.project,
        models.CustomerEstimatedCostPolicy: resource.project.customer,
        models.OfferingEstimatedCostPolicy: resource.offering,
    }
    for klass in _cost_policy_classes():
        for policy in klass.objects.filter(
            has_fired=True, actions__contains=request_action, scope=scopes[klass]
        ):
            scoped = _filter_resources_by_scope(single, policy)
            if scoped is not None and scoped.exists():
                return True
    return False


# The resource flag each SLURM action sets -> the action that sets it.
SLURM_FLAG_ACTIONS = models.SlurmPeriodicUsagePolicy.FLAG_ACTIONS


def _slurm_threshold(policy, field_name) -> float:
    """Usage percentage at or above which a SLURM policy wants ``field_name`` set."""
    if field_name == "paused":
        return (1 + policy.grace_ratio) * 100
    return 100


def _slurm_policies_by_offering(field_name) -> dict:
    """The SLURM periodic policies with the action that sets ``field_name``, by offering id.

    Loaded once by a caller that checks many resources; there is at most one
    SLURM policy per offering.
    """
    by_offering = defaultdict(list)
    for policy in models.SlurmPeriodicUsagePolicy.objects.filter(
        actions__contains=SLURM_FLAG_ACTIONS[field_name]
    ):
        by_offering[policy.scope_id].append(policy)
    return by_offering


def _slurm_policies_want(
    resource, field_name, by_offering=None, exclude_policy=None
) -> bool:
    """Whether a SLURM periodic policy on the resource's offering wants ``field_name`` set.

    A SLURM policy holds a flag for as long as the resource's usage is over its
    threshold: the grace limit for pausing, 100 % for downscaling. A policy
    that does not cover the resource holds none.
    ``by_offering`` is a preloaded ``_slurm_policies_by_offering``, whose
    policies also keep the ids of the resources they cover across calls;
    ``exclude_policy`` is not considered.
    """
    if by_offering is None:
        policies = models.SlurmPeriodicUsagePolicy.objects.filter(
            scope_id=resource.offering_id,
            actions__contains=SLURM_FLAG_ACTIONS[field_name],
        )
    else:
        policies = by_offering.get(resource.offering_id, ())
    for policy in policies:
        if exclude_policy is not None and policy.pk == exclude_policy.pk:
            continue
        if policy.acted_on_usage_percentage(
            resource, covered_ids=_covered_ids(policy)
        ) >= _slurm_threshold(policy, field_name):
            return True
    return False


def _covered_ids(policy) -> set:
    """``policy.covered_resource_ids()``, loaded once per policy instance."""
    ids = getattr(policy, "_covered_ids_cache", None)
    if ids is None:
        ids = policy._covered_ids_cache = policy.covered_resource_ids()
    return ids


def _paused_by_policy(resource, policy) -> bool:
    attribution = (resource.attributes or {}).get("_policy_attribution", {})
    return attribution.get("paused", {}).get("policy_uuid") == policy.uuid.hex


def request_slurm_resource_pausing(policy: models.Policy):
    """SLURM-specific pausing for individual resource management."""

    if not (
        hasattr(policy, "get_resource_usage_percentage")
        and hasattr(policy, "grace_ratio")
    ):
        request_pausing(policy)
        return

    resources = resources_models.Resource.objects.filter(
        offering=policy.scope, offering__plugin_options__supports_pausing=True
    ).exclude(state__in=(ResourceStates.TERMINATED,))

    grace_limit = (1 + policy.grace_ratio) * 100
    base_scopes = _get_base_policy_scopes(policy)
    system_robot = get_system_robot()
    pending_events = []
    # Only covered resources are paused; on the others the policy lifts only
    # a pause it may have set.
    covered_ids = policy.covered_resource_ids()

    with transaction.atomic():
        for resource in resources:
            usage_percentage = policy.acted_on_usage_percentage(
                resource, covered_ids=covered_ids
            )

            if usage_percentage >= grace_limit and not resource.paused:
                _save_resource_with_reversion(
                    resource,
                    policy,
                    "request_slurm_resource_pausing",
                    "paused",
                    True,
                    extra_comment=f"Usage: {usage_percentage:.1f}%, grace limit: {grace_limit:.1f}%.",
                    system_robot=system_robot,
                )
                logger.info(
                    f"SLURM resource {resource.uuid} paused: {usage_percentage:.1f}% usage (grace limit: {grace_limit:.1f}%)"
                )
                pending_events.append(
                    {
                        "message": f"SLURM usage policy has triggered pausing of resource {resource.name}. Usage: {usage_percentage:.1f}%, grace limit: {grace_limit:.1f}%.",
                        "event_type": EventType.REQUEST_SLURM_RESOURCE_PAUSING,
                        "event_context": {
                            "policy_uuid": policy.uuid.hex,
                            "resource_name": resource.name,
                            "resource_uuid": resource.uuid.hex,
                        },
                        "scopes": [resource] + base_scopes,
                    }
                )
            elif resource.paused and usage_percentage < grace_limit:
                if resource.pk not in covered_ids and not policy.may_lift_uncovered(
                    resource, "paused"
                ):
                    continue
                if _keep_paused_for_project_grace(resource):
                    continue
                if resources_utils.another_reason_keeps_paused(resource):
                    continue
                _save_resource_with_reversion(
                    resource,
                    policy,
                    "request_slurm_resource_pausing",
                    "paused",
                    False,
                    extra_comment=f"Usage: {usage_percentage:.1f}%, grace limit: {grace_limit:.1f}%.",
                    system_robot=system_robot,
                )
                logger.info(
                    f"SLURM resource {resource.uuid} pausing removed: {usage_percentage:.1f}% usage"
                )
                pending_events.append(
                    {
                        "message": f"SLURM usage policy has removed pausing of resource {resource.name}. Usage: {usage_percentage:.1f}%.",
                        "event_type": EventType.RESET_PAUSING,
                        "event_context": {
                            "policy_uuid": policy.uuid.hex,
                            "resource_name": resource.name,
                            "resource_uuid": resource.uuid.hex,
                        },
                        "scopes": [resource] + base_scopes,
                    }
                )

    _emit_events_bulk(pending_events)


_SLURM_ACTION_FLAGS = {action: field for field, action in SLURM_FLAG_ACTIONS.items()}


def lift_slurm_actions(policy, action_names):
    """Lift the flags SLURM actions held once they no longer belong to ``policy``.

    ``request_slurm_resource_pausing`` and ``request_slurm_resource_downscaling``
    have no reset method: the action lifts its flag itself on the next
    evaluation under the limit. Removed from the policy, or with the policy
    deleted, nothing runs it again, and the flag it holds would stay set with no
    policy owning it.

    Every flag of the action's kind on the policy's offering is lifted, whatever
    the resource's usage now is. Over the threshold the action held it; under
    it, the policy's next evaluation would have lifted it -- but usage can drop
    (a new period, a raised allocation) before that evaluation runs, and a
    deleted policy has none. Telling the action's own flags apart is not an
    option: the per-resource evaluation does not record who set them. A flag
    staff set by hand (``set_paused`` / ``set_downscaled``) is lifted too, as
    the policy's own evaluation already lifts one under the threshold.

    The flag stays where another reason still wants it: a usage-limit
    restriction, a firing cost policy or another SLURM policy
    (``PAUSE_KEEPERS`` / ``DOWNSCALE_KEEPERS``). A pause none of them holds but
    the project grace period wants is handed to the grace period, which lifts it
    when the project leaves it. Run after the edit or delete is committed, so
    the policy itself no longer counts as a keeper.
    """
    fields = sorted(
        _SLURM_ACTION_FLAGS[name]
        for name in action_names
        if name in _SLURM_ACTION_FLAGS
    )
    if not fields:
        return

    base_scopes = _get_base_policy_scopes(policy)
    system_robot = get_system_robot()
    pending_events = []

    with transaction.atomic():
        for field_name in fields:
            resources = (
                resources_models.Resource.objects.filter(
                    offering_id=policy.scope_id, **{field_name: True}
                )
                .exclude(
                    state__in=(ResourceStates.TERMINATED, ResourceStates.TERMINATING)
                )
                .select_related("offering", "project__customer")
                .select_for_update(of=("self",))
                .order_by("pk")
            )
            for resource in resources:
                if field_name == "paused":
                    # Keepers first: a pause another mechanism holds is theirs
                    # to lift, and must not be handed to the grace period.
                    if resources_utils.another_reason_keeps_paused(resource):
                        continue
                    if _keep_paused_for_project_grace(resource, hand_over=True):
                        continue
                elif resources_utils.another_reason_keeps_downscaled(resource):
                    continue
                usage_percentage = policy.get_resource_usage_percentage(resource)

                action_name = SLURM_FLAG_ACTIONS[field_name]
                _save_resource_with_reversion(
                    resource,
                    policy,
                    action_name,
                    field_name,
                    False,
                    extra_comment=(
                        f"Action removed from the policy. Usage: {usage_percentage:.1f}%."
                    ),
                    system_robot=system_robot,
                )
                logger.info(
                    "SLURM resource %s: %s lifted, %s is no longer on policy %s",
                    resource.uuid,
                    field_name,
                    action_name,
                    policy.uuid.hex,
                )
                what = "pausing" if field_name == "paused" else "downscaling"
                pending_events.append(
                    {
                        "message": (
                            f"SLURM usage policy no longer requests {what}, so "
                            f"{what} of resource {resource.name} has been removed."
                        ),
                        "event_type": EventType.RESET_PAUSING
                        if field_name == "paused"
                        else EventType.RESET_DOWNSCALING,
                        "event_context": {
                            "policy_uuid": policy.uuid.hex,
                            "resource_name": resource.name,
                            "resource_uuid": resource.uuid.hex,
                        },
                        "scopes": [resource] + base_scopes,
                    }
                )

    _emit_events_bulk(pending_events)


def notify_project_team(policy: models.Policy):
    serialized_policy = core_utils.serialize_instance(policy)
    tasks.notify_project_team.delay(serialized_policy)

    logger.info(
        "Policy action notify_project_team has been triggered. Policy UUID: %s.",
        policy.uuid.hex,
    )

    event_logger.emit(
        "Cost policy has been triggered and notification to project members has been scheduled.",
        event_type=EventType.NOTIFY_PROJECT_TEAM,
        event_context={
            "policy_uuid": policy.uuid.hex,
            **_get_cost_policy_context(policy),
        },
        scopes=_get_base_policy_scopes(policy),
    )


def notify_organization_owners(policy: models.Policy):
    serialized_policy = core_utils.serialize_instance(policy)
    tasks.notify_customer_owners.delay(serialized_policy)

    logger.info(
        "Policy action notify_organization_owners has been triggered. Policy UUID: %s.",
        policy.uuid.hex,
    )

    event_logger.emit(
        "Cost policy has been triggered and notification to organization owners has been scheduled.",
        event_type=EventType.NOTIFY_ORGANIZATION_OWNERS,
        event_context={
            "policy_uuid": policy.uuid.hex,
            **_get_cost_policy_context(policy),
        },
        scopes=_get_base_policy_scopes(policy),
    )


def terminate_resources(policy: models.Policy):
    from waldur_mastermind.marketplace.orders import tasks as orders_tasks

    system_robot = get_system_robot()

    resources = resources_models.Resource.objects.exclude(
        state__in=(ResourceStates.TERMINATED, ResourceStates.TERMINATING)
    )

    resources = _filter_resources_by_scope(resources, policy)
    if resources is None:
        return

    for resource in resources:
        # The policy, not a person, decided to terminate: the order is
        # attributed to whoever the resource's creation order was placed for
        # on their behalf, so the helpdesk ticket it raises reaches the desk
        # that was told about the resource in the first place instead of the
        # first project role holder. A deactivated one cannot be reached, and
        # a resource somebody ordered themselves names nobody -- both leave
        # the robot, as before.
        author = resources_utils.get_creation_order_author(resource)
        if author is None or not author.is_active:
            author = system_robot

        with transaction.atomic():
            order = orders_services.place_order(
                project=resource.project,
                offering=resource.offering,
                resource=resource,
                actor=orders_services.OrderActor.system(system_robot),
                type=OrderTypes.TERMINATE,
                state=OrderStates.EXECUTING,
                created_by=author,
                consumer_reviewed_by=system_robot,
                # created_by names who the order is for, not who placed it: the
                # author holds no role on the project in the general case, so
                # the work is carried out with system authority.
                placed_automatically=author != system_robot,
                # The policy decided; a blocked organization or an expired
                # project must not keep a resource running past its budget.
                skip=orders_services.OrderCheckSkip.DECIDED_ELSEWHERE,
            )

            logger.info(
                "Policy created termination order. Policy UUID: %s. Resource: %s",
                policy.uuid.hex,
                str(resource),
            )

            event_logger.emit(
                "Cost policy has been triggered and termination order has been created. Resource: %s."
                % event_logger.literal(resource),
                event_type=EventType.TERMINATE_RESOURCES,
                event_context={
                    "policy_uuid": policy.uuid.hex,
                    **_get_cost_policy_context(policy),
                },
                scopes=[resource] + _get_base_policy_scopes(policy),
            )

            orders_tasks.process_order_on_commit(
                order,
                orders_utils.get_order_processing_user(order, system_robot),
            )


def block_creation_of_new_resources(policy, created):
    if created:
        logger.info(
            "Policy action block_creation_of_new_resources has been triggered. Policy UUID: %s.",
            policy.uuid.hex,
        )
        event_logger.emit(
            "Cost policy has been triggered and creation of new resource has been blocked.",
            event_type=EventType.BLOCK_CREATION_OF_NEW_RESOURCES,
            event_context={
                "policy_uuid": policy.uuid.hex,
                **_get_cost_policy_context(policy),
            },
            scopes=_get_base_policy_scopes(policy),
        )
        raise PolicyException(
            f"Creation of new resources in this project is prohibited by {policy}."
        )


def block_modification_of_existing_resources(policy, created):
    if not created:
        logger.info(
            "Policy action block_modification_of_existing_resources has been triggered. Policy UUID: %s.",
            policy.uuid.hex,
        )
        event_logger.emit(
            "Cost policy has been triggered and updating existing resource has been blocked.",
            event_type=EventType.BLOCK_MODIFICATION_OF_EXISTING_RESOURCES,
            event_context={
                "policy_uuid": policy.uuid.hex,
                **_get_cost_policy_context(policy),
            },
            scopes=_get_base_policy_scopes(policy),
        )
        raise PolicyException(
            f"Modification of new resources in this project is not available due to a {policy}."
        )


def _filter_resources_by_scope(resources, policy):
    """Filter a resource queryset by the policy's scope type.

    When the policy is narrowed to a single resource (project cost policies
    only), the queryset is further restricted to that resource so actions
    target it alone.
    """
    if isinstance(policy.scope, Project):
        resources = resources.filter(project=policy.scope)
    elif isinstance(policy.scope, Customer):
        resources = resources.filter(project__customer=policy.scope)
    elif isinstance(policy.scope, Offering):
        resources = resources.filter(offering=policy.scope)
    else:
        logger.error(f"Unsupported policy scope type: {type(policy.scope)}")
        return None

    if getattr(policy, "resource_id", None):
        resources = resources.filter(pk=policy.resource_id)

    return resources


# The resource flag each generic action sets True -> the action that sets it.
# Used at reset time so clearing a flag does not clobber a value another
# still-firing policy wants set.
_FIELD_TO_REQUEST_ACTION = {
    "paused": "request_pausing",
    "downscaled": "request_downscaling",
    "restrict_member_access": "restrict_members",
}


def _cost_policy_classes():
    # The estimated-cost policy classes that set these flags via
    # _apply_generic_action. SLURM periodic policies drive pausing through a
    # separate per-resource path and are intentionally not considered here.
    return (
        models.ProjectEstimatedCostPolicy,
        models.CustomerEstimatedCostPolicy,
        models.OfferingEstimatedCostPolicy,
    )


def _targeting(policy):
    """What a policy acts on and with which actions."""
    return policy.scope_id, getattr(policy, "resource_id", None), policy.actions


def _resources_locked_by_other_policies(policy, field_name):
    """Resource ids that another still-firing policy wants kept at
    ``field_name=True``.

    Reset is otherwise unconditional and scope-blind, so a resource-scoped
    policy that stops firing would unpause a resource a project-wide policy
    still wants paused (last-writer-wins). A policy is treated as still wanting
    the flag when it ``has_fired`` and carries the matching ``request_*``
    action; ``has_fired`` is authoritative because a still-triggered policy
    keeps it set, and any stale value self-heals on that policy's next
    evaluation.

    The policy itself counts when ``policy`` is an earlier version of it: an
    edit resets what that version did (#940), and the saved version still
    wants the flag on whatever its own scope covers.
    """
    request_action = _FIELD_TO_REQUEST_ACTION.get(field_name)
    if not request_action:
        return set()

    base = resources_models.Resource.objects.filter(**{field_name: True})
    locked: set[int] = set()
    for klass in _cost_policy_classes():
        others = klass.objects.filter(has_fired=True, actions__contains=request_action)
        if isinstance(policy, klass):
            saved = others.filter(pk=policy.pk).first()
            others = list(others.exclude(pk=policy.pk))
            if saved is not None and _targeting(saved) != _targeting(policy):
                others.append(saved)
        for other in others:
            scoped = _filter_resources_by_scope(base, other)
            if scoped is not None:
                locked.update(scoped.values_list("pk", flat=True))
    return locked


def _held_outside_cost_policies(resource, field_name, slurm_policies) -> bool:
    """Whether a mechanism other than cost policies holds ``resource``'s pause or downscale.

    A usage-limit restriction of that flag (its value is the flag's name), or a
    SLURM policy whose usage for the resource is still over its threshold; each
    lifts the flag itself when its own reason ends.
    """
    return resource.usage_limit_restriction == field_name or _slurm_policies_want(
        resource, field_name, by_offering=slurm_policies
    )


def _apply_generic_action(
    policy, action_name, field_name, new_value, event_type, queryset
):
    """Shared implementation for the 6 generic resource-modifying policy actions.

    Optimised for high resource counts:
    - Pre-computes policy scopes and system_robot once
    - Wraps all resource saves in a single transaction
    - Bulk-creates Event and Feed records after the loop

    Row-locked via ``select_for_update()`` below: the CAS on ``has_fired``
    only ever guarantees one *fire* runs per policy, and the periodic
    ``check-polices`` sweep re-applies these same actions to already-fired
    policies with no equivalent guard (see
    ``policy/utils.py::_reconcile_idempotent_actions``). Without the lock,
    two overlapping evaluations (a slow sweep colliding with the next tick,
    two beat instances in a multi-replica deployment) can both read a
    resource's field as unchanged before either commits, and both save +
    emit an event for it -- the read-then-write is not itself atomic the way
    the single ``UPDATE ... WHERE has_fired=False`` above is. The lock makes
    the second transaction block until the first commits, then re-read the
    now-current value and take the ``current_value == new_value`` skip below.
    """
    resources = _filter_resources_by_scope(queryset, policy)
    if resources is None:
        return

    # When clearing a flag, keep it set on resources another still-firing
    # policy wants set, so one policy's reset does not clobber another's action.
    locked = (
        _resources_locked_by_other_policies(policy, field_name)
        if new_value is False
        else set()
    )
    # Pauses and downscales are also held outside cost policies; loaded once,
    # not per resource under the row locks below.
    slurm_policies = (
        _slurm_policies_by_offering(field_name)
        if new_value is False and field_name in SLURM_FLAG_ACTIONS
        else None
    )

    base_scopes = _get_base_policy_scopes(policy)
    system_robot = get_system_robot()
    cost_policy_ctx = _get_cost_policy_context(policy)
    resource_names = []
    pending_events = []

    with transaction.atomic():
        for resource in resources.select_related(
            "offering", "project__customer"
        ).select_for_update(of=("self",)):
            current_value = getattr(resource, field_name)
            if current_value == new_value:
                continue
            if new_value is False and resource.pk in locked:
                continue
            if slurm_policies is not None and _held_outside_cost_policies(
                resource, field_name, slurm_policies
            ):
                continue
            # A reset fires once per policy cycle, so a pause this policy set is
            # handed to the grace period rather than left without an owner.
            if (
                field_name == "paused"
                and new_value is False
                and _keep_paused_for_project_grace(
                    resource, hand_over=_paused_by_policy(resource, policy)
                )
            ):
                continue

            _save_resource_with_reversion(
                resource,
                policy,
                action_name,
                field_name,
                new_value,
                system_robot=system_robot,
            )
            resource_names.append(resource.name)
            pending_events.append(
                {
                    "message": f"Cost policy has triggered {action_name} on resource {resource.name}.",
                    "event_type": event_type,
                    "event_context": {
                        "policy_uuid": policy.uuid.hex,
                        # The frontend renders its own message from the event
                        # context ("{resource_link} has been paused ..."), so
                        # the resource identity must travel with the event or
                        # the name/link renders blank.
                        "resource_name": resource.name,
                        "resource_uuid": resource.uuid.hex,
                        **cost_policy_ctx,
                    },
                    "scopes": [resource] + base_scopes,
                }
            )

    _emit_events_bulk(pending_events)

    logger.info(
        "Policy action %s has been triggered. Policy UUID: %s. Resources: %s",
        action_name,
        policy.uuid.hex,
        ", ".join(resource_names),
    )


def request_downscaling(policy: models.Policy):
    _apply_generic_action(
        policy,
        action_name="request_downscaling",
        field_name="downscaled",
        new_value=True,
        event_type=EventType.REQUEST_DOWNSCALING,
        queryset=resources_models.Resource.objects.filter(
            offering__plugin_options__supports_downscaling=True
        ).exclude(state__in=(ResourceStates.TERMINATED, ResourceStates.TERMINATING)),
    )


def reset_downscaling(policy: models.Policy):
    _apply_generic_action(
        policy,
        action_name="reset_downscaling",
        field_name="downscaled",
        new_value=False,
        event_type=EventType.RESET_DOWNSCALING,
        queryset=resources_models.Resource.objects.filter(
            offering__plugin_options__supports_downscaling=True
        ).exclude(state__in=(ResourceStates.TERMINATED, ResourceStates.TERMINATING)),
    )


def restrict_members(policy: models.Policy):
    _apply_generic_action(
        policy,
        action_name="restrict_members",
        field_name="restrict_member_access",
        new_value=True,
        event_type=EventType.RESTRICT_MEMBERS,
        queryset=resources_models.Resource.objects.filter(
            offering__plugin_options__service_provider_can_create_offering_user=True
        ).exclude(state__in=(ResourceStates.TERMINATED,)),
    )


def reset_member_restriction(policy: models.Policy):
    _apply_generic_action(
        policy,
        action_name="reset_member_restriction",
        field_name="restrict_member_access",
        new_value=False,
        event_type=EventType.RESET_MEMBER_RESTRICTION,
        queryset=resources_models.Resource.objects.filter(
            offering__plugin_options__service_provider_can_create_offering_user=True
        ).exclude(state__in=(ResourceStates.TERMINATED,)),
    )


def request_pausing(policy: models.Policy):
    _apply_generic_action(
        policy,
        action_name="request_pausing",
        field_name="paused",
        new_value=True,
        event_type=EventType.REQUEST_PAUSING,
        queryset=resources_models.Resource.objects.filter(
            offering__plugin_options__supports_pausing=True
        ).exclude(state__in=(ResourceStates.TERMINATED,)),
    )


def reset_pausing(policy: models.Policy):
    _apply_generic_action(
        policy,
        action_name="reset_pausing",
        field_name="paused",
        new_value=False,
        event_type=EventType.RESET_PAUSING,
        queryset=resources_models.Resource.objects.filter(
            offering__plugin_options__supports_pausing=True
        ).exclude(state__in=(ResourceStates.TERMINATED,)),
    )


def notify_external_user(policy: models.Policy):
    serialized_policy = core_utils.serialize_instance(policy)
    tasks.notify_external_user.delay(serialized_policy)

    logger.info(
        "Policy action notify_external_user has been triggered. Policy UUID: %s.",
        policy.uuid.hex,
    )

    event_logger.emit(
        "Cost policy has been triggered and notification to external user has been scheduled.",
        event_type=EventType.NOTIFY_EXTERNAL_USER,
        event_context={
            "policy_uuid": policy.uuid.hex,
            **_get_cost_policy_context(policy),
        },
        scopes=_get_base_policy_scopes(policy),
    )


def notify_external_user_validator(input_value):
    if not isinstance(input_value, str):
        return False

    email_regex = re.compile(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$")
    emails = input_value.split(",")

    for email in emails:
        email = email.strip()
        if email and not email_regex.match(email):
            return False

    return True


POLICY_ACTIONS = {
    "notify_project_team": structures.PolicyAction(
        action_type=enums.PolicyActionTypes.IMMEDIATE,
        method=notify_project_team,
        reset_method=None,
    ),
    "notify_organization_owners": structures.PolicyAction(
        action_type=enums.PolicyActionTypes.IMMEDIATE,
        method=notify_organization_owners,
        reset_method=None,
    ),
    "terminate_resources": structures.PolicyAction(
        action_type=enums.PolicyActionTypes.IMMEDIATE,
        method=terminate_resources,
        reset_method=None,
    ),
    "block_creation_of_new_resources": structures.PolicyAction(
        action_type=enums.PolicyActionTypes.THRESHOLD,
        method=block_creation_of_new_resources,
        reset_method=None,
    ),
    "block_modification_of_existing_resources": structures.PolicyAction(
        action_type=enums.PolicyActionTypes.THRESHOLD,
        method=block_modification_of_existing_resources,
        reset_method=None,
        ignored_fields=["modified", "current_usages", "report", "last_sync"],
    ),
    "request_downscaling": structures.PolicyAction(
        action_type=enums.PolicyActionTypes.IMMEDIATE,
        method=request_downscaling,
        reset_method=reset_downscaling,
    ),
    "restrict_members": structures.PolicyAction(
        action_type=enums.PolicyActionTypes.IMMEDIATE,
        method=restrict_members,
        reset_method=reset_member_restriction,
    ),
    "request_pausing": structures.PolicyAction(
        action_type=enums.PolicyActionTypes.IMMEDIATE,
        method=request_pausing,
        reset_method=reset_pausing,
    ),
    "notify_external_user": structures.PolicyAction(
        action_type=enums.PolicyActionTypes.IMMEDIATE,
        method=notify_external_user,
        reset_method=None,
        options_validator=notify_external_user_validator,
    ),
    "request_slurm_resource_downscaling": structures.PolicyAction(
        action_type=enums.PolicyActionTypes.IMMEDIATE,
        method=request_slurm_resource_downscaling,
        reset_method=None,  # Recovery is built into the method
    ),
    "request_slurm_resource_pausing": structures.PolicyAction(
        action_type=enums.PolicyActionTypes.IMMEDIATE,
        method=request_slurm_resource_pausing,
        reset_method=None,  # Recovery is built into the method
    ),
}
