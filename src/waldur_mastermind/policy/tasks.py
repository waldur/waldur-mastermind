import hashlib
import json
import logging
from datetime import timedelta
from typing import cast

from celery import shared_task
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q, QuerySet
from django.utils import timezone
from django.utils.module_loading import import_string

from waldur_core.core import tasks as core_tasks
from waldur_core.core import utils as core_utils
from waldur_core.core.models import User
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType, ObservableObjectType
from waldur_core.permissions.enums import RoleEnum
from waldur_core.structure import managers as structure_managers
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import enums as marketplace_enums
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.policy import models
from waldur_mastermind.policy.settings_groups import SlurmPolicySettings

from . import resource_flags, structures, utils

logger = logging.getLogger(__name__)


@shared_task(name="waldur_mastermind.policy.evaluate_policies_async")
def evaluate_policies_async(policy_class_path, filters):
    """Evaluate policies matching the given filters in a background task.

    What started the evaluation and who arrive in the event context
    `celeryconf` carries over from the dispatching request (see
    `handlers._debounced_evaluate`), not as arguments, so the signature stays
    the one every worker version accepts.

    Args:
        policy_class_path: Dotted path to the policy model class,
            e.g. "waldur_mastermind.policy.models.ProjectEstimatedCostPolicy".
        filters: A dict of keyword arguments passed to queryset.filter().
    """
    klass = import_string(policy_class_path)
    policies = utils.policies_of(klass).filter(**filters).distinct()
    if policies.exists():
        logger.info(
            "Evaluating %d %s policies asynchronously (filters=%s)",
            policies.count(),
            klass.__name__,
            filters,
        )
        utils.evaluate_policies(policies)


@shared_task
def evaluate_slurm_resource_policy(
    resource_uuid: str, component_usage_uuid: str | None = None
):
    """
    Background task to evaluate SlurmPeriodicUsagePolicy for a specific resource.

    This task is queued when ComponentUsage is created/updated to avoid blocking
    the web request with heavy policy evaluation logic.

    Args:
        resource_uuid: UUID of the resource to evaluate
        component_usage_uuid: UUID of the ComponentUsage that triggered evaluation (optional)
    """
    try:
        # Get the resource that triggered the evaluation
        resource = resources_models.Resource.objects.get(uuid=resource_uuid)

        logger.info(
            f"Evaluating SLURM policies for resource {resource.uuid} ({resource.name})"
        )

        # The SLURM policies of the resource's offering that apply to it, by
        # the same rule the periodic settings sync uses, and those that may
        # lift a flag they set on it before it left their coverage.
        policies = [
            policy
            for policy in models.SlurmPeriodicUsagePolicy.objects.filter(
                scope=resource.offering,
            )
            if policy.covers(resource) or policy.liftable_uncovered_flags(resource)
        ]

        # Evaluate each policy for this specific resource
        for policy in policies:
            evaluate_resource_against_policy.delay(str(resource.uuid), str(policy.uuid))

        logger.info(
            f"Queued {len(policies)} policy evaluations for resource {resource.uuid}"
        )

    except resources_models.Resource.DoesNotExist:
        logger.error(f"Resource {resource_uuid} not found for policy evaluation")
    except Exception as e:
        logger.error(
            f"Error evaluating SLURM policies for resource {resource_uuid}: {e}"
        )


def _release_uncovered_resource(policy, resource, current_period):
    """Lift the flags ``policy`` may lift on a resource it does not cover.

    Called under the resource's row lock. Only flags the policy could have set
    (``may_lift_uncovered``), and only where nothing else holds them: the
    project grace period or another reason for a pause, a keeper for a
    downscale. The policy sends no limits to the resource (the flag change
    reaches the site agent through the resource update message), and its
    fired state is left alone. A run that changes nothing is not logged.
    """
    previous_state = {
        "paused": bool(resource.paused),
        "downscaled": bool(resource.downscaled),
    }
    liftable = policy.liftable_uncovered_flags(resource)
    changes = []
    if "paused" in liftable:
        if resources_utils.is_held_by_project_grace(
            resource
        ) or resources_utils.another_reason_keeps_paused(resource):
            logger.info(
                f"Resource {resource.uuid} remains paused - held by another reason"
            )
        else:
            changes.append((policy.LIFT_ACTIONS["paused"], "paused", False))
    if "downscaled" in liftable:
        if resources_utils.another_reason_keeps_downscaled(
            resource, exclude_policy=policy
        ):
            logger.info(
                f"Resource {resource.uuid} remains downscaled - held by another reason"
            )
        else:
            changes.append((policy.LIFT_ACTIONS["downscaled"], "downscaled", False))

    if not changes:
        return
    resource_flags.save_flag_changes(
        resource,
        policy,
        changes,
        extra_comment="The policy does not cover the resource.",
    )
    new_state = {
        "paused": bool(resource.paused),
        "downscaled": bool(resource.downscaled),
    }
    logger.info(
        f"Resource {resource.uuid} is not covered by policy {policy.uuid}; "
        f"lifted its flags: {previous_state} -> {new_state}"
    )
    models.SlurmPolicyEvaluationLog.objects.create(
        policy=policy,
        resource=resource,
        billing_period=current_period,
        usage_percentage=0,
        grace_limit_percentage=(1 + policy.grace_ratio) * 100,
        actions_taken=[],
        previous_state=previous_state,
        new_state=new_state,
        stomp_message_sent=False,
    )
    event_logger.emit(
        "SLURM policy %s lifted flags of resource %s it does not cover: %s"
        % (
            event_logger.literal(policy.uuid),
            event_logger.literal(resource.uuid),
            event_logger.literal(new_state),
        ),
        event_type=EventType.SLURM_POLICY_EVALUATION,
    )


# App and event of the mail about a resource over the notification threshold.
SLURM_USAGE_MAIL = ("policy_notifications", "slurm_resource_usage_threshold_exceeded")

# What the evaluation log records for each notification action of a SLURM policy.
SLURM_NOTIFICATIONS = {
    "notify": "notify_organization_owners",
    "notify_external": "notify_external_user",
}


def _external_addresses(policy) -> list[str]:
    """The addresses configured for ``notify_external_user``."""
    addresses = policy.options.get("notify_external_user") or ""
    return [address.strip() for address in addresses.split(",") if address.strip()]


def _due_slurm_notifications(
    policy, resource, usage_percentage, billing_period
) -> list[str]:
    """The notifications about ``resource`` the policy has yet to send. Each is
    sent once per billing period. While the mail is switched off none is due, so
    that it is sent once an administrator switches it on."""
    if usage_percentage < models.SlurmPeriodicUsagePolicy.NOTIFICATION_THRESHOLD:
        return []
    if not core_utils.notification_enabled(*SLURM_USAGE_MAIL):
        return []
    logs = models.SlurmPolicyEvaluationLog.objects.filter(
        policy=policy, resource=resource, billing_period=billing_period
    )
    return [
        name
        for name, action in SLURM_NOTIFICATIONS.items()
        if action in policy.actions
        and not logs.filter(actions_taken__contains=name).exists()
    ]


def _queue_slurm_notifications(log) -> None:
    """Queue the mail for the notifications ``log`` records. One that cannot be
    queued is taken out of the record, so that the next evaluation tries again."""
    queued = {
        "notify": notify_about_resource_usage,
        "notify_external": notify_external_user_about_resource_usage,
    }
    for name, task in queued.items():
        if name not in log.actions_taken:
            continue
        try:
            task.delay(
                str(log.resource.uuid), str(log.policy.uuid), log.usage_percentage
            )
        except Exception:
            logger.exception(
                "Could not queue the usage notification for resource %s",
                log.resource.uuid,
            )
            log.actions_taken = [item for item in log.actions_taken if item != name]
            log.save(update_fields=["actions_taken"])


@shared_task
def evaluate_resource_against_policy(
    resource_uuid: str, policy_uuid: str, trigger: str | None = None
):
    """
    Evaluate a specific resource against a specific SlurmPeriodicUsagePolicy.

    This performs the actual policy logic evaluation and applies actions
    as needed for individual resource management.

    What the evaluation does is done on the system's behalf: its events name
    the system robot, with the person whose request led to it as
    ``initiated_by_*``, and its flag changes are attributed to the policy and
    recorded by the robot, as the policy-wide actions do.
    """
    with utils.system_actor_event_context(trigger):
        _evaluate_resource_against_policy(resource_uuid, policy_uuid)


def _evaluate_resource_against_policy(resource_uuid: str, policy_uuid: str):
    try:
        policy = models.SlurmPeriodicUsagePolicy.objects.get(uuid=policy_uuid)

        current_period = policy._get_current_period()

        # Lock the resource row for the whole read-modify-write so concurrent
        # evaluations of the same resource serialize. Without the lock a slow
        # high-usage evaluation could commit paused/downscaled flags after a
        # newer low-usage evaluation already cleared them (lost update), leaving
        # the resource stuck restricted while current usage is 0.
        with transaction.atomic():
            resource = resources_models.Resource.objects.select_for_update().get(
                uuid=resource_uuid
            )

            # A policy that does not cover the resource never restricts it;
            # it only lifts the flags it may have set there.
            if not policy.covers(resource):
                with utils.system_actor_event_context(
                    structures.EvaluationTriggers.COVERAGE_CHANGED
                ):
                    _release_uncovered_resource(policy, resource, current_period)
                return

            logger.info(
                f"Evaluating resource {resource.uuid} against policy {policy.uuid}"
            )

            # Recompute usage under the lock from freshly-read state so the
            # decision below reflects the latest ComponentUsage and flags.
            usage_percentage = policy.get_resource_usage_percentage(
                resource, current_period
            )

            logger.info(f"Resource {resource.uuid} usage: {usage_percentage:.1f}%")

            # Capture state before evaluation for logging
            previous_state = {
                "paused": bool(resource.paused),
                "downscaled": bool(resource.downscaled),
            }

            # Determine required actions based on usage percentage
            actions_needed = []

            grace_limit_percentage = (1 + policy.grace_ratio) * 100

            # Check for pausing (highest threshold)
            pause_for_usage = (
                usage_percentage >= grace_limit_percentage
                and "request_slurm_resource_pausing" in policy.actions
            )
            if pause_for_usage:
                actions_needed.append("pause")

            # Also pause if the project grace period holds the resource paused
            if (
                resources_utils.is_held_by_project_grace(resource)
                and "pause" not in actions_needed
            ):
                actions_needed.append("pause")

            # Check for downscaling (independent of pausing)
            if (
                usage_percentage >= 100
                and "request_slurm_resource_downscaling" in policy.actions
            ):
                actions_needed.append("downscale")

            # Check for notification (independent of other actions, once per billing period)
            actions_needed += _due_slurm_notifications(
                policy, resource, usage_percentage, current_period
            )

            # Apply or remove actions based on current usage, saved together
            # below with the policy's attribution.
            changes = []
            pause_action = policy.FLAG_ACTIONS["paused"]
            downscale_action = policy.FLAG_ACTIONS["downscaled"]

            # Handle pausing
            if "pause" in actions_needed:
                if not resource.paused:
                    if pause_for_usage:
                        changes.append((pause_action, "paused", True))
                        logger.info(
                            f"Resource {resource.uuid} paused due to {usage_percentage:.1f}% usage"
                        )
                    else:
                        resources_utils.pause_for_end_date_hold(resource)
                elif not pause_for_usage:
                    # Usage alone would lift this pause, but the project grace
                    # period holds it; this policy lifts it once that ends.
                    logger.info(
                        f"Resource {resource.uuid} remains paused - project in grace period"
                    )
            elif resource.paused and usage_percentage < grace_limit_percentage:
                if resources_utils.another_reason_keeps_paused(resource):
                    logger.info(
                        f"Resource {resource.uuid} remains paused - a usage limit or cost policy holds it"
                    )
                else:
                    changes.append((policy.LIFT_ACTIONS["paused"], "paused", False))
                    logger.info(
                        f"Resource {resource.uuid} pause removed - usage {usage_percentage:.1f}% below grace limit"
                    )

            # Handle downscaling
            if "downscale" in actions_needed:
                if not resource.downscaled:
                    changes.append((downscale_action, "downscaled", True))
                    logger.info(
                        f"Resource {resource.uuid} downscaled due to {usage_percentage:.1f}% usage"
                    )
            elif resource.downscaled and usage_percentage < 100:
                if resources_utils.another_reason_keeps_downscaled(
                    resource, exclude_policy=policy
                ):
                    logger.info(
                        f"Resource {resource.uuid} remains downscaled - a usage limit or another policy holds it"
                    )
                else:
                    changes.append(
                        (policy.LIFT_ACTIONS["downscaled"], "downscaled", False)
                    )
                    logger.info(
                        f"Resource {resource.uuid} downscaling removed - usage {usage_percentage:.1f}% below threshold"
                    )

            resource_flags.save_flag_changes(
                resource,
                policy,
                changes,
                extra_comment=(
                    f"Usage: {usage_percentage:.1f}%, "
                    f"grace limit: {grace_limit_percentage:.1f}%."
                ),
            )

            # Recorded under the lock, so that an evaluation running at the same
            # time finds the notification and does not repeat it.
            log = models.SlurmPolicyEvaluationLog.objects.create(
                policy=policy,
                resource=resource,
                billing_period=current_period,
                usage_percentage=usage_percentage,
                grace_limit_percentage=grace_limit_percentage,
                actions_taken=actions_needed,
                previous_state=previous_state,
                new_state={
                    "paused": bool(resource.paused),
                    "downscaled": bool(resource.downscaled),
                },
                stomp_message_sent=False,
            )

        # After the commit, so that the mail is about what is stored.
        _queue_slurm_notifications(log)

        # Capture state after evaluation
        resource.refresh_from_db()
        new_state = {
            "paused": bool(resource.paused),
            "downscaled": bool(resource.downscaled),
        }

        # Send STOMP message to site agent when resource state changed
        # so that SLURM QoS is updated (e.g. normal -> slowdown -> blocked)
        stomp_sent = False
        state_changed = previous_state != new_state
        if state_changed:
            stomp_sent = policy.apply_policy_actions(resource)

        log.new_state = new_state
        log.stomp_message_sent = stomp_sent
        log.save(update_fields=["new_state", "stomp_message_sent"])

        if actions_needed or state_changed:
            event_logger.emit(
                "SLURM policy evaluation completed for resource %s: "
                "usage=%s%%, actions=%s"
                % (
                    event_logger.literal(resource.uuid),
                    event_logger.literal(f"{usage_percentage:.1f}"),
                    event_logger.literal(actions_needed),
                ),
                event_type=EventType.SLURM_POLICY_EVALUATION,
            )
        else:
            logger.debug(
                "SLURM policy evaluation no-op for resource %s: usage=%.1f%%",
                resource.uuid,
                usage_percentage,
            )

        # Update policy state if any resource actions were applied
        if actions_needed and not policy.has_fired:
            policy.has_fired = True
            policy.fired_datetime = timezone.now()
            policy.save()
            logger.info(
                f"Policy {policy.uuid} marked as fired due to resource {resource.uuid}"
            )

        # Check if policy should be reset (no resources exceed thresholds). One
        # that has notified of this resource already stays fired while its usage
        # is over the threshold.
        elif (
            not actions_needed
            and policy.has_fired
            and not (
                usage_percentage
                >= models.SlurmPeriodicUsagePolicy.NOTIFICATION_THRESHOLD
                and any(
                    action in policy.actions for action in SLURM_NOTIFICATIONS.values()
                )
            )
        ):
            # Check if any other resources in offering still exceed thresholds.
            # Call the function directly instead of via Celery .apply().get()
            # to avoid RuntimeError('Never call result.get() within a task!').
            other_resources_triggered = _check_other_resources_triggered(
                str(policy.uuid), str(resource.uuid)
            )

            if not other_resources_triggered:
                policy.has_fired = False
                policy.fired_datetime = timezone.now()
                policy.save()
                logger.info(
                    f"Policy {policy.uuid} reset - no resources exceed thresholds"
                )

    except (
        resources_models.Resource.DoesNotExist,
        models.SlurmPeriodicUsagePolicy.DoesNotExist,
    ) as e:
        logger.error(f"Policy evaluation failed - missing object: {e}")
    except Exception as e:
        logger.error(f"Error in resource policy evaluation: {e}")


def _check_other_resources_triggered(
    policy_uuid: str, exclude_resource_uuid: str
) -> bool:
    """
    Check if any other resources in the offering still trigger the policy.

    This is used to determine if a policy can be reset when one resource
    drops below thresholds.  Called as a plain function (not a Celery task)
    to avoid the "Never call result.get() within a task!" error.
    """
    try:
        policy = models.SlurmPeriodicUsagePolicy.objects.get(uuid=policy_uuid)

        # Get the other resources the policy covers
        other_resources = (
            policy.covered_resources()
            .exclude(uuid=exclude_resource_uuid)
            .exclude(
                state__in=(
                    marketplace_enums.ResourceStates.TERMINATED,
                    marketplace_enums.ResourceStates.TERMINATING,
                )
            )
        )

        # Check if any other resource exceeds thresholds
        for resource in other_resources:
            usage_percentage = policy.get_resource_usage_percentage(resource)
            # Minimum threshold for any action
            if (
                usage_percentage
                >= models.SlurmPeriodicUsagePolicy.NOTIFICATION_THRESHOLD
            ):
                logger.debug(
                    f"Other resource {resource.uuid} still triggers policy: {usage_percentage:.1f}%"
                )
                return True

        logger.debug(f"No other resources trigger policy {policy.uuid}")
        return False

    except Exception as e:
        logger.error(f"Error checking other resources for policy {policy_uuid}: {e}")
        return True  # Conservative - assume triggered to avoid premature reset


@shared_task
def notify_about_resource_usage(
    resource_uuid: str, policy_uuid: str, usage_percentage: float
):
    """Send notifications about resource usage threshold breaches."""
    try:
        resource = resources_models.Resource.objects.get(uuid=resource_uuid)
        policy = models.SlurmPeriodicUsagePolicy.objects.get(uuid=policy_uuid)

        # Send notification to organization owners
        customer = resource.project.customer
        owners = list(customer.get_mailable_users(RoleEnum.CUSTOMER_OWNER))
        _mail_resource_usage(resource, policy, usage_percentage, owners)

    except Exception as e:
        logger.error(f"Error sending usage notification: {e}")


def _mail_resource_usage(resource, policy, usage_percentage: float, recipients):
    if not recipients:
        return
    context = {
        "resource_name": resource.name,
        "resource_uuid": resource.uuid,
        "usage_percentage": usage_percentage,
        "allocation_limit": cast(
            models.OfferingComponentLimit, policy.component_limits_set.first()
        ).limit
        if policy.component_limits_set.exists()
        else "unknown",
        "customer_name": resource.project.customer.name,
        "project_name": resource.project.name,
    }
    core_utils.broadcast_mail(
        *SLURM_USAGE_MAIL,
        context,
        recipients,
        scope=resource,
    )
    logger.info(
        f"Usage notification sent for resource {resource.uuid} ({usage_percentage:.1f}% usage)"
    )


@shared_task(name="waldur_mastermind.policy.notify_external_user_about_resource_usage")
def notify_external_user_about_resource_usage(
    resource_uuid: str, policy_uuid: str, usage_percentage: float
):
    """Mail the external addresses of a SLURM policy about one resource."""
    resource = resources_models.Resource.objects.get(uuid=resource_uuid)
    policy = models.SlurmPeriodicUsagePolicy.objects.get(uuid=policy_uuid)
    _mail_resource_usage(
        resource, policy, usage_percentage, _external_addresses(policy)
    )


def _split_by_cost_visibility(project, users):
    """``users`` who are shown the project's costs, and the others."""
    shown, concealed = [], []
    for user in users:
        hidden = structure_managers.get_billing_concealed_project_ids(
            user, [project.pk]
        )
        (concealed if hidden else shown).append(user)
    return shown, concealed


def send_emails(
    recipients,
    policy: "models.Policy",
    recipients_without_limit=(),
    scope_url: str | None = None,
):
    """Mail the alert to ``recipients``: users, or the configured external
    addresses. ``recipients_without_limit`` get it without the limit. Only a
    cost policy has one; the others limit the usage of components."""
    limit_cost = getattr(policy, "limit_cost", None)
    scope_class = policy.scope.__class__.__name__
    emails = [
        getattr(recipient, "email", recipient)
        for recipient in (*recipients, *recipients_without_limit)
    ]

    for group, limit in (
        (recipients, limit_cost),
        (recipients_without_limit, None),
    ):
        if not group:
            continue
        context = {
            "scope_class": scope_class,
            "scope_name": policy.scope.name,
            "scope_url": scope_url or policy.get_scope_homeport_url(),
            "limit": limit,
            "metric": "usage" if limit_cost is None else "cost",
            "is_total": isinstance(policy, models.OfferingPolicy),
        }
        core_utils.broadcast_mail(
            "marketplace_policy",
            "notification_about_project_cost_exceeded_limit",
            context,
            group,
            scope=policy.scope,
        )

    event_logger.emit(
        "Cost policy has been triggered and emails have been sent.",
        event_type=EventType.POLICY_NOTIFICATION,
        event_context={
            "policy_uuid": policy.uuid.hex,
            "scope": f"{scope_class} UUID: {policy.scope.uuid.hex}",
            "emails": str(emails),
        },
        scopes=[],
    )


def _project_team_to_mail(policy):
    """The project's users, less the owners that another action of the same
    policy mails."""
    users = policy.scope.get_mailable_users()
    if "notify_organization_owners" in policy.actions:
        users = users.exclude(pk__in=organization_owners(policy).values("pk"))
    return users


@shared_task(name="waldur_mastermind.policy.notify_project_team")
def notify_project_team(serialized_policy):
    policy = core_utils.deserialize_instance(serialized_policy)
    if not isinstance(policy.scope, structure_models.Project):
        return
    shown, concealed = _split_by_cost_visibility(
        policy.scope, _project_team_to_mail(policy)
    )
    send_emails(shown, policy, recipients_without_limit=concealed)


@shared_task(name="waldur_mastermind.policy.notify_customer_team")
def notify_customer_owners(serialized_policy):
    policy = core_utils.deserialize_instance(serialized_policy)
    owners = list(organization_owners(policy))
    if not owners:
        return
    if isinstance(policy, models.OfferingPolicy):
        # The limit is the provider's, on what all the organizations use, and
        # its page of the offering is not open to them.
        send_emails(
            [],
            policy,
            recipients_without_limit=owners,
            scope_url=core_utils.format_homeport_link(
                "/marketplace-public-offering/{uuid}/", uuid=policy.scope.uuid.hex
            ),
        )
    else:
        send_emails(owners, policy)


def organization_owners(policy) -> QuerySet[User]:
    """Whom ``notify_organization_owners`` of ``policy`` mails.

    For an offering policy: the owners of the organizations it covers that have
    a resource of the offering. Nobody for a SLURM policy, which mails them
    about each resource when it evaluates it.
    """
    if isinstance(policy, models.SlurmPeriodicUsagePolicy):
        return User.objects.none()
    scope = policy.scope
    if isinstance(scope, structure_models.Project):
        customers = [scope.customer_id]
    elif isinstance(scope, structure_models.Customer):
        customers = [scope.pk]
    else:
        customers = structure_models.Customer.objects.filter(
            pk__in=resources_models.Resource.objects.filter(offering=scope)
            .exclude(
                state__in=(
                    marketplace_enums.ResourceStates.TERMINATED,
                    marketplace_enums.ResourceStates.TERMINATING,
                )
            )
            .values("project__customer"),
            blocked=False,
            archived=False,
        )
        if not policy.apply_to_all:
            customers = customers.filter(
                organization_groups__in=policy.organization_groups.all()
            )
        customers = customers.values_list("pk", flat=True)
    return (
        User.objects.filter(
            pk__in=structure_managers.get_customer_users(
                customers, RoleEnum.CUSTOMER_OWNER
            )
        )
        .exclude(email="")
        .exclude(notifications_enabled=False)
    )


@shared_task(name="waldur_mastermind.policy.check_polices")
def check_polices():
    """Evaluate all policies across all policy types in the system.

    Passes ``reconcile_already_fired=True`` so this periodic sweep also
    re-applies idempotent immediate actions (request_pausing,
    request_downscaling, restrict_members) for policies that are still
    triggered but were already fired by an earlier evaluation -- catching
    resources that became newly eligible since then (an offering's
    supports_pausing flag turned on, a resource added to scope) instead of
    leaving them stuck unpaused/undownscaled forever. See
    ``utils._reconcile_idempotent_actions`` for why this is safe to repeat.
    The frequent per-event evaluation path (``evaluate_policies_async``)
    deliberately does not pass this -- only this periodic safety net does.
    """
    for klass in core_utils.get_all_subclasses(models.Policy):
        if klass._meta.abstract:
            continue

        utils.evaluate_policies(
            utils.policies_of(klass),
            reconcile_already_fired=True,
            trigger=structures.EvaluationTriggers.PERIODIC_SWEEP,
        )


@shared_task(name="waldur_mastermind.policy.notify_external_user")
def notify_external_user(serialized_policy):
    policy = core_utils.deserialize_instance(serialized_policy)
    if isinstance(policy, models.SlurmPeriodicUsagePolicy):
        _notify_external_user_about_resources(policy)
        return
    # Configured addresses, not accounts: they stay addresses.
    emails = _external_addresses(policy)
    if emails:
        send_emails(emails, policy)


def _notify_external_user_about_resources(policy):
    """Mail the external addresses of a SLURM policy about each resource over the
    threshold, unless its own evaluation has done so."""
    billing_period = policy._get_current_period()
    for resource in policy.covered_resources().exclude(
        state__in=(
            marketplace_enums.ResourceStates.TERMINATED,
            marketplace_enums.ResourceStates.TERMINATING,
        )
    ):
        usage_percentage = policy.get_resource_usage_percentage(
            resource, billing_period
        )
        if usage_percentage < policy.NOTIFICATION_THRESHOLD:
            continue
        with transaction.atomic():
            # The evaluation of the resource records its mail under the same lock.
            resource = resources_models.Resource.objects.select_for_update().get(
                pk=resource.pk
            )
            if "notify_external" not in _due_slurm_notifications(
                policy, resource, usage_percentage, billing_period
            ):
                continue
            state = {
                "paused": bool(resource.paused),
                "downscaled": bool(resource.downscaled),
            }
            log = models.SlurmPolicyEvaluationLog.objects.create(
                policy=policy,
                resource=resource,
                billing_period=billing_period,
                usage_percentage=usage_percentage,
                grace_limit_percentage=(1 + policy.grace_ratio) * 100,
                actions_taken=["notify_external"],
                previous_state=state,
                new_state=state,
                stomp_message_sent=False,
            )
        _queue_slurm_notifications(log)


@shared_task(name="waldur_mastermind.policy.cleanup_slurm_evaluation_logs")
def cleanup_slurm_evaluation_logs():
    """Delete SLURM policy evaluation log entries older than the configured retention period.

    Those with a notification sent in a period that still runs are kept, as they
    tell that it was sent.
    """
    retention_days = SlurmPolicySettings.load().evaluation_log_retention_days
    cutoff_date = timezone.now() - timedelta(days=retention_days)

    notified = Q()
    for name in SLURM_NOTIFICATIONS:
        notified |= Q(actions_taken__contains=name)
    deleted_count, _ = (
        models.SlurmPolicyEvaluationLog.objects.filter(evaluated_at__lt=cutoff_date)
        .exclude(
            notified,
            billing_period__in=models.SlurmPeriodicUsagePolicy.running_periods(),
        )
        .delete()
    )

    logger.info(
        "Cleaned up %d SLURM evaluation log entries older than %d days",
        deleted_count,
        retention_days,
    )

    return {"deleted_count": deleted_count, "retention_days": retention_days}


# Rows deleted per statement, so a first run on a large table holds no long
# transaction and no lock on the rows the sync is writing.
COMMAND_HISTORY_DELETE_BATCH = 5000

# Bounds of the cleanup settings: a cap or a retention below one would delete
# the commands just sent, and a retention beyond a century overflows the date.
COMMAND_HISTORY_MAX_RETENTION_DAYS = 36500


def _delete_command_history_in_batches(queryset):
    """Delete the queryset's rows in batches, walking the primary key forward.

    Each batch starts after the last id deleted, so it does not walk again
    over the rows earlier batches removed and the table has not reclaimed.
    """
    deleted = 0
    last_pk = 0
    while True:
        ids = list(
            queryset.filter(pk__gt=last_pk)
            .order_by("pk")
            .values_list("pk", flat=True)[:COMMAND_HISTORY_DELETE_BATCH]
        )
        if not ids:
            return deleted
        last_pk = ids[-1]
        count, _ = models.SlurmCommandHistory.objects.filter(pk__in=ids).delete()
        deleted += count


@shared_task(name="waldur_mastermind.policy.cleanup_slurm_command_history")
def cleanup_slurm_command_history():
    """Delete SLURM command history past its retention or its cap per resource.

    Each periodic settings send records its commands, and nothing else deletes
    them. Rows older than the retention period go first; then each resource
    of a policy keeps only its newest rows up to the cap, however recent the
    rest, so a resource whose settings change often cannot grow the table.
    """
    slurm_policy_settings = SlurmPolicySettings.load()
    retention_days = min(
        max(slurm_policy_settings.command_history_retention_days, 1),
        COMMAND_HISTORY_MAX_RETENTION_DAYS,
    )
    max_per_resource = max(slurm_policy_settings.command_history_max_per_resource, 1)
    history = models.SlurmCommandHistory.objects

    expired_count = _delete_command_history_in_batches(
        history.filter(executed_at__lt=timezone.now() - timedelta(days=retention_days))
    )

    over_cap_count = 0
    crowded = (
        history.values("policy_id", "resource_id")
        .annotate(row_count=Count("id"))
        .filter(row_count__gt=max_per_resource)
        .order_by("policy_id", "resource_id")
    )
    for pair in crowded:
        rows = history.filter(
            policy_id=pair["policy_id"], resource_id=pair["resource_id"]
        )
        # The newest row past the cap; it and everything older go. The pair
        # may have shrunk since it was counted, e.g. its resource was deleted.
        first_dropped = next(
            iter(
                rows.order_by("-executed_at", "-id").values("executed_at", "id")[
                    max_per_resource : max_per_resource + 1
                ]
            ),
            None,
        )
        if first_dropped is None:
            continue
        over_cap_count += _delete_command_history_in_batches(
            rows.filter(
                Q(executed_at__lt=first_dropped["executed_at"])
                | Q(
                    executed_at=first_dropped["executed_at"],
                    id__lte=first_dropped["id"],
                )
            )
        )

    logger.info(
        "Cleaned up %d SLURM command history entries older than %d days and %d "
        "beyond %d per resource",
        expired_count,
        retention_days,
        over_cap_count,
        max_per_resource,
    )

    return {
        "expired_count": expired_count,
        "over_cap_count": over_cap_count,
        "retention_days": retention_days,
        "max_per_resource": max_per_resource,
    }


def _restricted_resources(policy):
    """Active resources of the policy's offering that are paused or downscaled."""
    return (
        resources_models.Resource.objects.filter(offering=policy.scope)
        .exclude(
            state__in=(
                marketplace_enums.ResourceStates.TERMINATED,
                marketplace_enums.ResourceStates.TERMINATING,
            ),
        )
        .filter(Q(paused=True) | Q(downscaled=True))
    )


def _uncovered_releasable(policy):
    """Restricted resources the policy does not cover and may lift a flag on."""
    return [
        resource
        for resource in _restricted_resources(policy).exclude(
            pk__in=policy.covered_resources().values("pk")
        )
        if policy.liftable_uncovered_flags(resource)
    ]


@shared_task(name="waldur_mastermind.policy.release_uncovered_slurm_resources")
def release_uncovered_slurm_resources(policy_uuid: str):
    """Lift what a SLURM policy set on restricted resources it no longer covers.

    Queued when the policy's coverage may have shrunk: its groups or
    ``apply_to_all`` edited, an organisation leaving a group, a group deleted.
    Each resource with a flag the policy may lift is evaluated against it,
    which lifts that flag unless another reason keeps it.
    """
    try:
        policy = models.SlurmPeriodicUsagePolicy.objects.get(uuid=policy_uuid)
    except models.SlurmPeriodicUsagePolicy.DoesNotExist:
        return 0
    uuids = [resource.uuid for resource in _uncovered_releasable(policy)]
    for resource_uuid in uuids:
        evaluate_resource_against_policy.delay(str(resource_uuid), str(policy.uuid))
    if uuids:
        logger.info(
            "Queued %d evaluations to lift flags of policy %s on resources it "
            "no longer covers",
            len(uuids),
            policy.uuid,
        )
    return len(uuids)


@shared_task(name="waldur_mastermind.policy.reset_slurm_policies_on_period_boundary")
def reset_slurm_policies_on_period_boundary():
    """Re-evaluate paused/downscaled SLURM resources whose current period has no usage.

    Runs daily (idempotent). For each SlurmPeriodicUsagePolicy, checks whether any
    active resources are still paused or downscaled while having 0% usage in the
    current period — which means the pause carried over from a previous period and
    should be cleared.

    This is safe to re-run: if the resource is already unpaused, re-evaluation
    with 0% usage is a no-op. If Celery beat was down or the queue was flushed,
    the next successful run catches up automatically.

    A restricted resource the policy no longer covers is re-evaluated whatever
    its usage or the policy's period, when the policy may lift one of its
    flags, so it lifts what it set there even if the change of coverage was
    missed when it happened.
    """
    policies = models.SlurmPeriodicUsagePolicy.objects.all()
    total_evaluated = 0

    for policy in policies:
        current_period = policy._get_current_period()

        resources = _restricted_resources(policy)
        if not resources.exists():
            continue
        covered_ids = set(
            resources.filter(
                pk__in=policy.covered_resources().values("pk")
            ).values_list("pk", flat=True)
        )

        # Check if any of these resources have 0% usage in the current period.
        # If so, the pause is stale (from a previous period) and needs re-evaluation.
        policy_evaluated = 0
        for resource in resources:
            if resource.pk in covered_ids:
                if current_period == "total":
                    continue
                usage_pct = policy.get_resource_usage_percentage(
                    resource, current_period
                )
                if usage_pct >= 100:
                    continue
            elif not policy.liftable_uncovered_flags(resource):
                continue
            evaluate_resource_against_policy.delay(str(resource.uuid), str(policy.uuid))
            policy_evaluated += 1

        total_evaluated += policy_evaluated
        logger.info(
            "Period reset check: queued %d evaluations for policy %s (period=%s)",
            policy_evaluated,
            policy.uuid,
            current_period,
        )

    logger.info(
        "Period reset check complete: queued %d total evaluations", total_evaluated
    )
    return {"evaluated": total_evaluated}


@shared_task(
    name="waldur_mastermind.policy.sync_slurm_periodic_settings",
    base=core_tasks.BackgroundTask,
)
def sync_slurm_periodic_settings():
    """Send apply_periodic_settings to all active SLURM resources.

    Runs every 10 minutes to keep SLURM GrpTRESMins and QoS thresholds in
    sync with current policy settings. This is needed
    because:

    - The site agent sets initial limits without the grace buffer
    - Carryover and period boundaries change the effective allocation
    - Drift can occur after site-agent or SLURM restarts

    Uses a cache to skip resources whose settings haven't changed since
    the last sync, avoiding unnecessary STOMP messages.
    """
    total_sent = 0
    total_skipped = 0
    total_failed = 0

    for policy in models.SlurmPeriodicUsagePolicy.objects.all():
        # Skip offerings without a connected site-agent (legacy or unified queue)
        if not utils.offering_has_site_agent_queue(
            policy.scope, ObservableObjectType.RESOURCE_PERIODIC_LIMITS
        ):
            continue

        # Only the resources the policy applies to, as evaluation selects them:
        # a policy naming no organisation group covers none.
        resources = (
            policy.covered_resources()
            .filter(state=marketplace_enums.ResourceStates.OK)
            .select_related("offering__customer", "project__customer")
        )

        paginator = Paginator(resources.order_by("pk"), 200)
        for page_num in paginator.page_range:
            for resource in paginator.page(page_num).object_list:
                settings = policy.calculate_slurm_settings(resource)

                # Hash the settings to detect changes since last sync
                settings_hash = hashlib.md5(
                    json.dumps(settings, sort_keys=True, default=str).encode()
                ).hexdigest()
                cache_key = f"slurm_periodic_settings:{resource.uuid}"

                if cache.get(cache_key) == settings_hash:
                    total_skipped += 1
                    continue

                success = policy.apply_policy_actions(resource)
                if success:
                    # Cache for 24h — beat runs every 10min, so this just
                    # prevents re-sending identical settings until they change.
                    cache.set(cache_key, settings_hash, timeout=86400)
                    total_sent += 1
                else:
                    total_failed += 1

    logger.info(
        "SLURM periodic settings sync: %d sent, %d skipped (unchanged), %d failed",
        total_sent,
        total_skipped,
        total_failed,
    )
    return {"sent": total_sent, "skipped": total_skipped, "failed": total_failed}
