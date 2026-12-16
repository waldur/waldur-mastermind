"""Whether an infosystem's packages keep up with its recovery point
objective, and the events that say when they stop and start doing so."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType

from .. import enums, models
from . import durations

OK = enums.DRProtectionStatuses.OK
STALE = enums.DRProtectionStatuses.STALE
NONE = enums.DRProtectionStatuses.NONE
STATUSES = enums.DRProtectionStatuses.ALL


@dataclass(frozen=True)
class Protection:
    # ok: the newest package is younger than the RPO; stale: it is older, or
    # there is none; none: no RPO is declared, so there is nothing to keep.
    status: str
    last_backup_at: datetime | None
    rpo_breached_since: datetime | None


def last_backup_at(environment) -> datetime | None:
    """When the newest package of a completed backup was stored."""
    return (
        models.DRPackage.objects.filter(
            environment=environment,
            operation__operation=enums.DROperations.BACKUP,
            operation__state=enums.DRStates.COMPLETED,
        )
        .order_by("-created")
        .values_list("created", flat=True)
        .first()
    )


def protection(policy: models.DRPolicy, now=None) -> Protection:
    last = last_backup_at(policy.environment)
    if not policy.pk or not policy.rpo_seconds:
        return Protection(NONE, last, None)
    # Without a package the RPO is counted from when the policy was saved.
    deadline = (last or policy.created) + timedelta(seconds=policy.rpo_seconds)
    if (now or timezone.now()) < deadline:
        return Protection(OK, last, None)
    return Protection(STALE, last, deadline)


def _emit(policy, event_type, message, since):
    environment = policy.environment
    event_logger.emit(
        message,
        event_type=event_type,
        event_context={
            "infosystem": environment.infosystem,
            "environment": environment,
            "customer": environment.customer,
            "rpo": durations.normalize(policy.rpo_seconds),
            "rpo_breached_since": since.isoformat(),
        },
        scopes=[environment, environment.customer],
    )


def check(policy: models.DRPolicy, now=None) -> str | None:
    """Report a breach of the policy's RPO once, when it starts, and once
    more when a new package ends it. The event type sent, if any."""
    with transaction.atomic():
        policy = (
            models.DRPolicy.objects.select_for_update(of=("self",))
            .select_related("environment", "environment__customer")
            .get(pk=policy.pk)
        )
        state = protection(policy, now)
        reported = policy.rpo_breach_reported_since
        # Once reported, a breach stays one breach until a package ends it,
        # even when a changed RPO moves the moment it began.
        if state.status == STALE and reported is None:
            policy.rpo_breach_reported_since = state.rpo_breached_since
            policy.save(update_fields=["rpo_breach_reported_since"])
            _emit(
                policy,
                EventType.DR_RPO_BREACHED,
                "The newest DR package of infosystem {infosystem_name} is older "
                "than its recovery point objective of {rpo}.",
                state.rpo_breached_since,
            )
            return EventType.DR_RPO_BREACHED
        if state.status == NONE and reported is not None:
            # The objective was removed, not met: the breach is forgotten
            # without saying the infosystem meets it again.
            policy.rpo_breach_reported_since = None
            policy.save(update_fields=["rpo_breach_reported_since"])
            return None
        if state.status != STALE and reported is not None:
            policy.rpo_breach_reported_since = None
            policy.save(update_fields=["rpo_breach_reported_since"])
            _emit(
                policy,
                EventType.DR_RPO_RESTORED,
                "Infosystem {infosystem_name} meets its recovery point "
                "objective again.",
                reported,
            )
            return EventType.DR_RPO_RESTORED
    return None
