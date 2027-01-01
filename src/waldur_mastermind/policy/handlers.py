import decimal
import logging

from django.core.cache import cache
from django.db import transaction
from django.db.models import Q

from waldur_mastermind.invoices import events as invoices_events
from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.invoices import simulation as billing_simulation
from waldur_mastermind.invoices.models import CustomerCredit, ProjectCredit
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.exceptions import PolicyException
from waldur_mastermind.marketplace.orders import events as orders_events
from waldur_mastermind.marketplace.usage import models as usage_models

from . import models, tasks, utils
from .models import ProjectEstimatedCostPolicy
from .structures import EvaluationTriggers

logger = logging.getLogger(__name__)

# Debounce interval for cost policy evaluation (seconds).
# During month-boundary windows, hundreds of invoice items are created rapidly
# by the site agent. Each save triggers policy evaluation, but the compensation
# calculation depends on ALL items being present (shared credit is consumed
# sequentially). Debouncing ensures evaluation runs after the burst settles.
# Configurable via settings.WALDUR_COST_POLICY_DEBOUNCE_SECONDS.
COST_POLICY_DEBOUNCE_SECONDS = 120

# Fast debounce interval for policies that must act promptly after a single
# resource breaches its limit. Resource-scoped and credit-agnostic
# (``use_credit=False``) project policies do not depend on the month-boundary
# compensation burst settling — there is no shared credit to distribute — so
# they do not need the full window before pausing.
#
# This is deliberately a few seconds rather than ~0: the debounce also
# coalesces bursts, and many resources in one project reporting usage at the
# same time (e.g. a fleet on a 30-minute cadence) would otherwise schedule an
# evaluation roughly every second for the whole burst. A short floor collapses
# such a burst into a handful of evaluations per project while still pausing
# well within a "prompt" window.
# Configurable via settings.WALDUR_COST_POLICY_FAST_DEBOUNCE_SECONDS.
COST_POLICY_FAST_DEBOUNCE_SECONDS = 10


def _get_debounce_seconds():
    from django.conf import settings

    return getattr(
        settings, "WALDUR_COST_POLICY_DEBOUNCE_SECONDS", COST_POLICY_DEBOUNCE_SECONDS
    )


def _get_fast_debounce_seconds():
    from django.conf import settings

    return getattr(
        settings,
        "WALDUR_COST_POLICY_FAST_DEBOUNCE_SECONDS",
        COST_POLICY_FAST_DEBOUNCE_SECONDS,
    )


def _project_fast_debounce_seconds(project_id):
    """Return the fast countdown when the project has a policy that must fire
    promptly, otherwise ``None`` (caller falls back to the default window).

    A resource-scoped or ``use_credit=False`` policy targets a single resource
    and has no compensation to wait for, so it should pause the resource within
    seconds of a breach rather than after the full debounce window.
    """
    has_fast_policy = (
        ProjectEstimatedCostPolicy.objects.filter(scope_id=project_id)
        .filter(Q(resource__isnull=False) | Q(use_credit=False))
        .exists()
    )
    return _get_fast_debounce_seconds() if has_fast_policy else None


def _debounced_call(
    task,
    args,
    cache_key,
    debounce_seconds=None,
    trigger=None,
    trigger_object_uuid=None,
):
    """Schedule a debounced Celery task call.

    Uses cache.add() (atomic SETNX) to ensure only one task is scheduled
    per cache_key within the debounce window. Subsequent triggers for the
    same key are silently dropped — the scheduled task will pick up all
    changes when it runs.

    The actual broker publish is deferred to ``transaction.on_commit`` so
    it runs after the surrounding DB transaction commits. Two reasons:

    1. If the publish fails (broker stalled, connection half-open), the
       caller's state changes are already durable. The HTTP request can
       return success even if policy evaluation is briefly skipped — the
       next trigger will catch up.
    2. Outside any transaction (e.g. a one-off shell), ``on_commit``
       runs the callback immediately, so the helper is safe in both
       request and non-request contexts.

    Publish exceptions are swallowed and logged: policy evaluation is a
    side-effect, not a correctness requirement, so a transient broker
    blip must not propagate up to a 5xx on the parent operation. On such a
    failure the claim is released (``cache.delete``) so the *next* trigger
    reschedules immediately instead of being dropped against a stale key —
    otherwise a single failed publish opens a blind window for the whole
    debounce interval (longer, if no further trigger arrives, until the
    periodic safety-net sweep).

    ``debounce_seconds`` overrides the default window for a single call;
    callers pass the fast interval for policies that must act promptly.

    ``trigger`` / ``trigger_object_uuid`` are put into the event context while
    the task is published, so ``celeryconf.pass_event_context`` carries them,
    with the request user, to the worker. The task's arguments stay the same,
    so old and new workers both run it during a rolling deploy.
    """
    if billing_simulation.is_active():
        # A simulated invoice is rolled back: evaluating policies against it
        # would act on costs that never existed (with debounce off, the task
        # is sent at once rather than on commit).
        return
    if debounce_seconds is None:
        debounce_seconds = _get_debounce_seconds()
    if debounce_seconds <= 0:
        # Debounce disabled — dispatch immediately (used in tests).
        with utils.evaluation_event_context(trigger, trigger_object_uuid):
            task.delay(*args)
        return

    def _publish() -> None:
        if not cache.add(cache_key, True, timeout=debounce_seconds):
            return  # Already scheduled for this cache_key
        logger.info(
            "Debounce: scheduling %s (key %s), countdown=%ds",
            task.name,
            cache_key,
            debounce_seconds,
        )
        try:
            with utils.evaluation_event_context(trigger, trigger_object_uuid):
                task.apply_async(args=list(args), countdown=debounce_seconds)
        except Exception:  # noqa: BLE001
            # Release the claim so the next trigger retries rather than being
            # dropped against a key that guards a task which was never enqueued.
            cache.delete(cache_key)
            logger.exception(
                "Deferred policy publish failed for %s key=%s; "
                "released debounce key so the next trigger reschedules.",
                task.name,
                cache_key,
            )

    transaction.on_commit(_publish)


def _debounced_evaluate(
    policy_path,
    filters,
    cache_key,
    debounce_seconds=None,
    trigger=None,
    trigger_object=None,
):
    """Debounced dispatch of ``evaluate_policies_async`` — convenience wrapper.

    What started the evaluation travels to the task in the event context (see
    ``_debounced_call``). Debouncing keeps the first dispatch in the window:
    triggers coalesced into it are evaluated, but the events name the first.
    """
    _debounced_call(
        tasks.evaluate_policies_async,
        (policy_path, filters),
        cache_key,
        debounce_seconds=debounce_seconds,
        trigger=trigger,
        trigger_object_uuid=utils.uuid_hex(trigger_object),
    )


_CUSTOMER_POLICY_PATH = "waldur_mastermind.policy.models.CustomerEstimatedCostPolicy"
_PROJECT_POLICY_PATH = "waldur_mastermind.policy.models.ProjectEstimatedCostPolicy"
_OFFERING_USAGE_POLICY_PATH = "waldur_mastermind.policy.models.OfferingUsagePolicy"
_OFFERING_ESTIMATED_COST_POLICY_PATH = (
    "waldur_mastermind.policy.models.OfferingEstimatedCostPolicy"
)
_CUSTOMER_COMPONENT_USAGE_POLICY_PATH = (
    "waldur_mastermind.policy.models.CustomerComponentUsagePolicy"
)


def customer_estimated_cost_policy_trigger_handler(
    sender, instance, created=False, **kwargs
):
    """Evaluate customer cost policies when invoice items are updated."""
    invoice_item = instance
    customer_id = invoice_item.invoice.customer_id
    _debounced_evaluate(
        _CUSTOMER_POLICY_PATH,
        {"scope_id": customer_id},
        f"cost_policy_debounce:customer:{customer_id}",
        trigger=EvaluationTriggers.INVOICE_ITEM_SAVED,
        trigger_object=invoice_item,
    )


def project_estimated_cost_policy_trigger_handler(
    sender, instance, created=False, **kwargs
):
    """Evaluate project cost policies when invoice items are updated."""
    invoice_item = instance
    project_id = invoice_item.project_id
    _debounced_evaluate(
        _PROJECT_POLICY_PATH,
        {"scope_id": project_id},
        f"cost_policy_debounce:project:{project_id}",
        debounce_seconds=_project_fast_debounce_seconds(project_id),
        trigger=EvaluationTriggers.INVOICE_ITEM_SAVED,
        trigger_object=invoice_item,
    )


def get_offering_trigger_handler(klass_path, trigger):
    def handler(sender, instance, created=False, **kwargs):
        resource = instance.resource
        if not resource:
            return
        offering_id = resource.offering_id
        # `is_triggered()` on each offering policy re-filters customers by its
        # own `organization_groups`, so a single `scope_id` filter is enough.
        _debounced_evaluate(
            klass_path,
            {"scope_id": offering_id},
            f"cost_policy_debounce:{klass_path}:offering:{offering_id}",
            trigger=trigger,
            trigger_object=instance,
        )

    return handler


offering_usage_policy_trigger_handler = get_offering_trigger_handler(
    _OFFERING_USAGE_POLICY_PATH, EvaluationTriggers.USAGE_REPORTED
)


def slurm_periodic_usage_policy_trigger_handler(
    sender, instance, created=False, **kwargs
):
    """
    Lightweight signal handler that queues background policy evaluation.

    This avoids blocking the ComponentUsage creation request with heavy
    policy evaluation logic by delegating to Celery background tasks.
    """
    component_usage = instance
    resource = component_usage.resource

    if not (resource and resource.offering):
        logger.warning(
            "ComponentUsage signal received without valid resource/offering context"
        )
        return

    if not models.SlurmPeriodicUsagePolicy.objects.filter(
        scope=resource.offering
    ).exists():
        return

    _debounced_call(
        tasks.evaluate_slurm_resource_policy,
        (str(resource.uuid),),
        f"slurm_policy_debounce:resource:{resource.uuid.hex}",
        trigger=EvaluationTriggers.USAGE_REPORTED,
        trigger_object_uuid=utils.uuid_hex(component_usage),
    )


offering_estimated_cost_policy_trigger_handler = get_offering_trigger_handler(
    _OFFERING_ESTIMATED_COST_POLICY_PATH, EvaluationTriggers.INVOICE_ITEM_SAVED
)


def customer_component_usage_policy_trigger_handler(
    sender, instance, created=False, **kwargs
):
    """Evaluate customer component usage policies when component usage records change."""
    usage = instance

    if not usage:
        return

    customer_id = usage.resource.project.customer_id
    component_id = usage.component_id
    _debounced_evaluate(
        _CUSTOMER_COMPONENT_USAGE_POLICY_PATH,
        {
            "scope_id": customer_id,
            "component_limits_set__component_id": component_id,
        },
        f"cost_policy_debounce:{_CUSTOMER_COMPONENT_USAGE_POLICY_PATH}"
        f":customer:{customer_id}:component:{component_id}",
        trigger=EvaluationTriggers.USAGE_REPORTED,
        trigger_object=usage,
    )


def evaluate_usage_policies_when_usage_billed(
    event: invoices_events.ComponentUsageBilled,
):
    """Subscribed on commit to ``invoices.events.ComponentUsageBilled``: the
    handlers that used to be wired to ComponentUsage post_save (those with
    trigger_class=ComponentUsage), fired for every save as they were there."""
    for handler in (
        offering_usage_policy_trigger_handler,
        slurm_periodic_usage_policy_trigger_handler,
        customer_component_usage_policy_trigger_handler,
    ):
        handler(
            sender=usage_models.ComponentUsage,
            instance=event.usage,
            created=event.created,
        )


def schedule_slurm_policy_evaluation(offering_id: int, resource_uuid: str) -> None:
    for policy in models.SlurmPeriodicUsagePolicy.objects.filter(scope_id=offering_id):
        tasks.evaluate_resource_against_policy.delay(resource_uuid, str(policy.uuid))


def reevaluate_slurm_policies_when_limits_updated(
    event: orders_events.ResourceLimitsApplied,
):
    """Subscribed on commit to ``marketplace.orders.events.ResourceLimitsApplied``.

    New limits on a downscaled or paused resource may lift its QoS
    restriction, so its SLURM periodic policies are evaluated again instead of
    at the next periodic run. Evaluating twice changes nothing more.
    """
    resource = event.resource
    if not (resource.downscaled or resource.paused):
        return
    schedule_slurm_policy_evaluation(resource.offering_id, str(resource.uuid))


# Saves touching only these fields are sync bookkeeping (e.g. the site agent's
# refresh_last_sync ping) and cannot change cost, so policies are not evaluated.
# TimeStampedModel.save() adds "modified" to any explicit update_fields.
_POLICY_IRRELEVANT_UPDATE_FIELDS = frozenset({"last_sync", "modified"})


def get_estimated_cost_policy_handler_for_observable_class(klass, observable_class):
    def handler(sender, instance, created=False, update_fields=None, **kwargs):
        if not isinstance(instance, observable_class):
            return

        if update_fields and set(update_fields) <= _POLICY_IRRELEVANT_UPDATE_FIELDS:
            return

        observable_object = instance

        if getattr(observable_object, "is_mocked", False):
            logger.debug(
                "Skipping policy handler for mocked %s instance.",
                observable_object.__class__.__name__,
            )
            return

        policies = list(
            klass.objects.filter(
                scope=klass.get_scope_from_observable_object(observable_object)
            )
        )

        if not policies:
            return

        logger.info(
            "Estimated cost policy handler triggered for %s (created=%s). Found %d policies.",
            observable_object.__class__.__name__,
            created,
            len(policies),
        )

        for policy in policies:
            # Resource-scoped policies (project cost policies) only act on their
            # own resource; skip when the saved resource is a different one.
            policy_resource_id = getattr(policy, "resource_id", None)
            if policy_resource_id and policy_resource_id != observable_object.pk:
                continue

            if policy.get_threshold_actions() and policy.has_fired:
                threshold_actions = policy.get_threshold_actions()
                logger.info(
                    "Processing policy %s (UUID: %s). Found %d threshold actions.",
                    policy.scope.name,
                    policy.uuid.hex,
                    len(threshold_actions),
                )
                for action in threshold_actions:
                    if action.ignored_fields and hasattr(observable_object, "tracker"):
                        if not set(observable_object.tracker.changed()) - set(
                            action.ignored_fields
                        ):
                            continue

                    # Inside an evaluation (an action saving the resource), the
                    # evaluation's trigger is kept.
                    with utils.evaluation_event_context(
                        EvaluationTriggers.RESOURCE_SAVED,
                        utils.uuid_hex(observable_object),
                        keep_existing=True,
                    ):
                        action.method(policy, created)
                    logger.info(
                        "%s action has been triggered for %s. Policy UUID: %s",
                        action.method.__name__,
                        policy.scope.name,
                        policy.uuid.hex,
                    )

    return handler


def customer_credit_changed_handler(
    sender, instance: CustomerCredit, created=False, **kwargs
):
    """Handle customer credit value changes and evaluate related policies."""
    customer_credit = instance

    if not customer_credit.tracker.has_changed("value"):
        return

    logger.info(
        "%s has changed; customer and project policy evaluation will be "
        "scheduled once this transaction commits (never, if it's rolled back)",
        customer_credit,
    )
    customer_id = customer_credit.customer_id
    _debounced_evaluate(
        _CUSTOMER_POLICY_PATH,
        {"scope_id": customer_id},
        f"cost_policy_debounce:customer:{customer_id}",
        trigger=EvaluationTriggers.CREDIT_CHANGED,
        trigger_object=customer_credit,
    )
    _debounced_evaluate(
        _PROJECT_POLICY_PATH,
        {"scope__customer_id": customer_id},
        f"cost_policy_debounce:projects_of_customer:{customer_id}",
        trigger=EvaluationTriggers.CREDIT_CHANGED,
        trigger_object=customer_credit,
    )


def project_credit_changed_handler(
    sender, instance: ProjectCredit, created=False, **kwargs
):
    project_credit = instance

    if not project_credit.tracker.has_changed("value"):
        return

    logger.info(
        "%s has changed; project policy evaluation will be scheduled once "
        "this transaction commits (never, if it's rolled back)",
        project_credit,
    )
    project_id = project_credit.project_id
    _debounced_evaluate(
        _PROJECT_POLICY_PATH,
        {"scope_id": project_id},
        f"cost_policy_debounce:project:{project_id}",
        debounce_seconds=_project_fast_debounce_seconds(project_id),
        trigger=EvaluationTriggers.CREDIT_CHANGED,
        trigger_object=project_credit,
    )


def customer_credit_offerings_list_changed_handler(
    sender, instance, action, reverse, model, pk_set, **kwargs
):
    """Re-evaluate the cost policies of the organizations owning the credits
    whose offering list changed: what a credit pays for changed, so the cost
    after credit of the organization and of its projects did.

    Forward (`credit.offerings`), `instance` is the credit. Reverse
    (`offering.customercredit_set`), `instance` is the offering and `pk_set`
    holds credit pks. A reverse clear passes no pks and the links are gone by
    `post_clear`, so `pre_clear` notes the credits' organizations first.
    """
    if reverse and action == "pre_clear":
        instance._cleared_credit_customer_ids = list(
            instance.customercredit_set.values_list("customer_id", flat=True)
        )
        return
    if action not in ("post_add", "post_remove", "post_clear"):
        return
    if pk_set is not None and not pk_set:
        # Nothing was linked or unlinked, e.g. adding an offering already there.
        return
    if not reverse:
        customer_ids = [instance.customer_id]
    elif pk_set is None:
        customer_ids = instance.__dict__.pop("_cleared_credit_customer_ids", [])
    else:
        customer_ids = list(
            invoices_models.CustomerCredit.objects.filter(pk__in=pk_set).values_list(
                "customer_id", flat=True
            )
        )
    # The credit whose offerings changed; on a reverse change (from the
    # offering side) several credits can be affected.
    trigger_object = (
        instance if isinstance(instance, invoices_models.CustomerCredit) else None
    )
    # Per-customer dispatch with the cache keys `customer_credit_changed_handler`
    # uses, the customer one also shared by
    # ``customer_estimated_cost_policy_trigger_handler``, so credit edits and
    # invoice-item saves dedupe with each other inside the debounce window.
    for cid in customer_ids:
        _debounced_evaluate(
            _CUSTOMER_POLICY_PATH,
            {"scope_id": cid},
            f"cost_policy_debounce:customer:{cid}",
            trigger=EvaluationTriggers.CREDIT_CHANGED,
            trigger_object=trigger_object,
        )
        # Project policies draw on the same credit through the organization's
        # compensation, which counts only the offerings the credit covers.
        _debounced_evaluate(
            _PROJECT_POLICY_PATH,
            {"scope__customer_id": cid},
            f"cost_policy_debounce:projects_of_customer:{cid}",
            trigger=EvaluationTriggers.CREDIT_CHANGED,
            trigger_object=trigger_object,
        )


def run_reset_actions_upon_cost_policy_deletion(
    sender, instance: models.Policy, **kwargs
) -> None:
    """
    Execute reset actions when a project or organisation policy is deleted.

    Runs once the policy is gone. Only what the policy itself set is lifted:
    nothing for a policy that has not fired, and on each resource only a flag
    whose last write was this policy's request, or that of a policy that no
    longer exists or no longer fires. A pause or downscale staff set by hand
    stays.

    Args:
        sender: The model class that sent the signal
        instance: The policy instance that was deleted
        kwargs: Additional keyword arguments
    """
    policy = instance
    if not policy.has_fired:
        return

    # Everything here, the event context included, stays inside the guard: a
    # failure must only be logged, never abort the delete this runs for.
    try:
        policy_uuid = utils.uuid_hex(policy)
        # Like the reset a policy save runs (serializers.PolicySerializer.save):
        # the robot acts, and the person who deleted the policy is the initiator.
        with utils.system_actor_event_context(
            EvaluationTriggers.POLICY_DELETED, policy_uuid
        ):
            actions = policy.get_immediate_actions()
            for action in actions:
                reset_method = action.reset_method
                if reset_method:
                    logger.info(
                        "Running immediate action reset method %s for policy %s (UUID: %s)",
                        reset_method.__name__,
                        policy.scope.name if policy.scope else "unknown",
                        policy_uuid,
                    )
                    try:
                        reset_method(policy, own_flags_only=True)
                    except Exception as e:
                        logger.exception(
                            "Failed to execute reset method %s: %s",
                            reset_method.__name__,
                            str(e),
                        )
    except Exception as e:
        logger.exception(
            "Failed to run reset actions for policy %s: %s",
            getattr(policy, "uuid", "unknown"),
            str(e),
        )


def release_uncovered_slurm_resources(policy_uuids, trigger_object_uuid=None):
    """Have each SLURM policy lift the flags it set on resources it no longer covers.

    Published after commit, so the policy sees the coverage the change left.
    """
    for value in policy_uuids:
        policy_uuid = getattr(value, "hex", None) or str(value)
        _debounced_call(
            tasks.release_uncovered_slurm_resources,
            (policy_uuid,),
            f"slurm_policy_release_uncovered:{policy_uuid}",
            trigger=EvaluationTriggers.COVERAGE_CHANGED,
            trigger_object_uuid=trigger_object_uuid,
        )


def _release_slurm_flags_of_customers(customer_ids, trigger_object_uuid=None):
    """Release the SLURM policies on offerings where these organisations hold a
    paused or downscaled resource; only those can have flags to lift."""
    if not customer_ids:
        return
    from waldur_mastermind.marketplace.resources import models as resources_models

    offering_ids = (
        resources_models.Resource.objects.filter(project__customer_id__in=customer_ids)
        .filter(Q(paused=True) | Q(downscaled=True))
        .values("offering_id")
    )
    policy_uuids = models.SlurmPeriodicUsagePolicy.objects.filter(
        scope_id__in=offering_ids
    ).values_list("uuid", flat=True)
    release_uncovered_slurm_resources(list(policy_uuids), trigger_object_uuid)


def release_slurm_flags_upon_customer_groups_change(
    sender, instance, action, reverse, pk_set, **kwargs
):
    """An organisation leaving a group can leave SLURM policies that named the
    group holding flags on its resources. Joining one cannot."""
    if action not in ("post_remove", "pre_clear"):
        return
    if reverse:
        # `instance` is the organization group.
        if action == "post_remove":
            customer_ids = set(pk_set or ())
        else:
            customer_ids = set(instance.customers.values_list("pk", flat=True))
    else:
        customer_ids = {instance.pk}
    _release_slurm_flags_of_customers(customer_ids, utils.uuid_hex(instance))


def release_slurm_flags_upon_organization_group_deletion(sender, instance, **kwargs):
    """Deleting a group drops it from the policies naming it, which then cover
    its organisations no more. Runs before the delete, while the
    group's organisations are still linked."""
    customer_ids = set(instance.customers.values_list("pk", flat=True))
    _release_slurm_flags_of_customers(customer_ids, utils.uuid_hex(instance))


def lift_slurm_actions_upon_policy_deletion(
    sender, instance: models.SlurmPeriodicUsagePolicy, **kwargs
) -> None:
    """Lift the pause and downscale a deleted SLURM policy held.

    Its SLURM actions have no reset method -- they lift their flags on their
    own next run, which a deleted policy never has. Runs after commit, so the
    deleted policy no longer counts as a keeper; a failure is only logged.
    """
    policy = instance
    policy_uuid = utils.uuid_hex(policy)
    actions = [name for name in (policy.actions or "").split(",") if name]

    def lift():
        from . import policy_actions

        try:
            with utils.system_actor_event_context(
                EvaluationTriggers.POLICY_DELETED, policy_uuid
            ):
                policy_actions.lift_slurm_actions(policy, actions)
        except Exception:
            logger.exception(
                "Failed to lift SLURM actions of deleted policy %s", policy_uuid
            )

    transaction.on_commit(lift)


_BLOCKING_ACTION = "block_creation_of_new_resources"


def _block_if_policies_would_fire(policies, resource, cost, scope_label):
    """Refuse the resource if any of `policies` would fire with `cost` added.

    Asks the policy itself (`would_trigger`) rather than keeping a copy of its
    gates here: the copy compared the stored credit balance after the policy
    moved to the live one, and let resources through while it was fired. One
    MonthlyCompensation simulation is shared by every policy of the customer.

    The refusal does not give the limit: whoever may order is not always shown
    the project's costs. Those who are can read it from the policy.
    """
    offering = getattr(resource, "offering", None)
    compensation = None
    for policy in policies:
        if compensation is None and policy.uses_credit_compensation:
            compensation = policy._new_compensation()
        if policy.would_trigger(cost, offering, compensation):
            raise PolicyException(
                f"Creation of new resources in this {scope_label} is prohibited "
                f"by {policy} With the resource's cost ({cost or 0:.2f}) added, the "
                "policy's cost would be over its limit."
            )


def _check_project_policies(resource, cost):
    """Refuse the resource if a project policy would fire with `cost` added."""
    # Resource-scoped policies govern an existing resource and never block the
    # creation of other resources, so they are excluded from the creation gate.
    policies = models.ProjectEstimatedCostPolicy.objects.filter(
        scope=resource.project,
        actions__contains=_BLOCKING_ACTION,
        resource__isnull=True,
    )
    _block_if_policies_would_fire(policies, resource, cost, "project")


def _check_customer_policies(resource, cost):
    """Refuse the resource if an organization policy would fire with `cost`
    added."""
    policies = models.CustomerEstimatedCostPolicy.objects.filter(
        scope=resource.project.customer, actions__contains=_BLOCKING_ACTION
    )
    _block_if_policies_would_fire(policies, resource, cost, "organization")


def _check_offering_policies(resource, cost):
    """Refuse the resource if an offering policy would fire with `cost` added.

    Offering policies take no credit into account, so `cost` is added to the
    policy's own `current_cost` as is. A copy of its item query kept here
    counted credit compensation after the policy stopped (#906), and let
    resources through while it was fired.

    The refusal gives neither the limit nor the projected cost, which is what
    all the policy's customers have spent on the offering.
    """
    offering = resource.offering
    customer = resource.project.customer
    policies = models.OfferingEstimatedCostPolicy.objects.filter(
        scope=offering, actions__contains=_BLOCKING_ACTION
    )
    for policy in policies:
        # Skip policies that don't apply to this customer.
        if (
            not policy.apply_to_all
            and not customer.organization_groups.filter(
                pk__in=policy.organization_groups.values_list("pk", flat=True)
            ).exists()
        ):
            continue
        projected = policy.get_current_cost() + decimal.Decimal(cost or 0)
        if projected > policy.limit_cost:
            raise PolicyException(
                f"Creation of new resources is prohibited by {policy} "
                f"With the resource's cost ({cost or 0:.2f}) added, the "
                "policy's cost would be over its limit."
            )


def _check_usage_policies(resource):
    """Refuse a new resource while a usage policy blocks the creation of one.

    What the resource will use is not known yet, so nothing is projected, as is
    done for a cost: what counts is that the policy has fired, and still would:
    its flag may be left from the last period. The refusal names no figures: the
    usage is that of all the policy's customers.
    """
    customer = resource.project.customer
    offering_policies = utils.policies_of(models.OfferingUsagePolicy).filter(
        Q(apply_to_all=True)
        | Q(organization_groups__in=customer.organization_groups.all()),
        scope=resource.offering,
    )
    customer_policies = models.CustomerComponentUsagePolicy.objects.filter(
        scope=customer
    )
    for policies in (offering_policies, customer_policies):
        for policy in policies.filter(
            has_fired=True, actions__contains=_BLOCKING_ACTION
        ).distinct():
            if policy.is_triggered():
                raise PolicyException(
                    f"Creation of new resources is prohibited by {policy} "
                    "The policy's usage limit has been exceeded."
                )


def _check_slurm_policies(resource):
    """Refuse a new resource in a project that has used up the allocation of
    one it already has of the offering.

    A SLURM policy measures each resource against its own allocation, and is
    fired while any resource of the offering is over a threshold. So not
    ``has_fired`` but the project's own resources are looked at.
    """
    for policy in models.SlurmPeriodicUsagePolicy.objects.filter(
        scope=resource.offering, actions__contains=_BLOCKING_ACTION
    ):
        for existing in (
            policy.covered_resources()
            .filter(project=resource.project)
            .exclude(state__in=(ResourceStates.TERMINATED, ResourceStates.TERMINATING))
        ):
            if policy.get_resource_usage_percentage(existing) >= 100:
                raise PolicyException(
                    f"Creation of new resources in this project is prohibited by "
                    f"{policy} The project has a resource of this offering that "
                    "has used its allocation."
                )


def check_new_resource_against_usage_policies(resource) -> None:
    """Refuse the new resource of an order while a usage policy with the
    ``block_creation_of_new_resources`` action blocks it.

    Called by the marketplace module via ``marketplace.hooks.check_new_resource``
    when an order is placed or previewed. Importing a resource the backend
    already has is not an order.
    """
    _check_usage_policies(resource)
    _check_slurm_policies(resource)


def validate_resource_creation_against_cost_policies(
    resource, cost: decimal.Decimal
) -> None:
    """
    Proactively validate that creating a resource (or increasing its cost)
    won't violate any cost policy (project-, customer-, or offering-scoped)
    carrying the ``block_creation_of_new_resources`` action.

    Called by the marketplace module via ``marketplace.hooks.validate_resource_cost``.
    Raising ``PolicyException`` (a DRF ``ValidationError``) aborts the
    enclosing transaction and surfaces a 400 to the API client.
    """
    if not hasattr(resource, "project") or not resource.project:
        return
    _check_project_policies(resource, cost)
    _check_customer_policies(resource, cost)
    if getattr(resource, "offering", None):
        _check_offering_policies(resource, cost)
