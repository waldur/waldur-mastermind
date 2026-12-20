"""Whether a site agent carried out what Waldur asked of a resource.

Read from what agents already send, so it holds for every agent in the
field: the QoS the agent reports for the resource's account in
``backend_metadata``, and whether it confirms the syncs the reconcile asks
for. Nothing here changes a resource or asks the agent anything.
"""

import dataclasses
import datetime
from collections.abc import Mapping
from typing import Any

from django.utils import timezone

from waldur_core.logging import event_dispatch
from waldur_core.logging import models as logging_models
from waldur_mastermind.marketplace.enums import (
    SITE_AGENT_OFFERING,
    SiteAgentDeliveryProblems,
)
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.site_agent import agent_configuration

ResourceStates = resources_models.Resource.States

# How long an agent has to apply a pause or downscale before it counts as
# not applied: event-mode agents apply it within minutes, polling ones on
# their next cycle.
FLAG_DELIVERY_DELAY = datetime.timedelta(hours=1)

# How old a resource's last confirmed sync may be, once it has been asked
# for another, before it counts as never confirming.
CONFIRMATION_DELAY = datetime.timedelta(days=1)

FLAGS_NOT_APPLIED = SiteAgentDeliveryProblems.FLAGS_NOT_APPLIED
NEVER_CONFIRMED = SiteAgentDeliveryProblems.NEVER_CONFIRMED
# Counted, never shown as a problem: the offering does not say which QoS to expect.
NOT_VERIFIABLE = "not_verifiable"

PROBLEM_CHOICES = SiteAgentDeliveryProblems.CHOICES


@dataclasses.dataclass(frozen=True)
class QosSettings:
    """The account QoS the offering's agent sets for each state of a resource."""

    default: str
    paused: str | None
    downscaled: str | None


@dataclasses.dataclass(frozen=True)
class Finding:
    problem: str
    reason: str


def qos_settings(offering) -> QosSettings | None:
    """The QoS names the offering's agent configuration gives the agent.

    Read the way the configuration served to the agent is built: its
    backend_settings over the legacy plugin_options. None when the agent
    may not change an account's QoS: with the swap off
    (qos_management.skip_qos_swap), and with QoS enforcement, where it pauses
    and downscales through GrpSubmitJobs instead.
    """
    # Legacy imports left some offerings with a non-mapping value here; such
    # an offering simply has no QoS names to check against.
    configuration = _mapping(offering.agent_configuration)
    settings = {
        **_mapping(offering.plugin_options),
        **agent_configuration.without_secrets(
            _mapping(configuration.get("backend_settings"))
        ),
    }
    if agent_configuration.skips_qos_swap(settings) or may_enforce_qos(settings):
        return None
    return QosSettings(
        default=settings.get("qos_default")
        or agent_configuration.SLURM_SETTING_DEFAULTS["qos_default"],
        paused=settings.get("qos_paused") or None,
        downscaled=settings.get("qos_downscaled") or None,
    )


def _mapping(value) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def may_enforce_qos(settings) -> bool:
    """Whether the agent may enforce QoS per association for the offering.

    The agent opts in with qos_enforcement_enabled, usually in its own file,
    which Waldur does not see; then its enforce_offering_qos override, or else
    the offering's enforce_qos, decides. Only a configuration held here that
    turns the opt-in off rules it out.
    """
    if settings.get("qos_enforcement_enabled") is False:
        return False
    override = settings.get("enforce_offering_qos")
    if override is not None:
        return bool(override)
    return bool(settings.get("enforce_qos"))


def reported_qos(resource) -> str | None:
    metadata = resource.backend_metadata
    if not isinstance(metadata, Mapping):
        return None
    qos = metadata.get("qos")
    return qos if isinstance(qos, str) and qos else None


def _flag_name(resource) -> str | None:
    # The agent checks paused first: a paused resource is paused even when
    # it is downscaled as well.
    if resource.paused:
        return "paused"
    if resource.downscaled:
        return "downscaled"
    return None


def _date(value) -> str:
    return timezone.localtime(value).date().isoformat()


def _last_sync(resource) -> str:
    return f"last sync {_date(resource.last_sync)}"


def check_flags(resource, settings: QosSettings | None, now=None) -> Finding | None:
    """Whether the QoS the agent reports agrees with the resource's flags.

    A paused resource should report qos_paused, a downscaled one
    qos_downscaled. One with neither should not report either of them; any
    other QoS is left alone, as a provider may give an account its own.
    Flags that changed less than FLAG_DELIVERY_DELAY ago are not checked
    yet. A flag whose QoS the offering does not set is not verifiable: the
    agent then applies none, or one from a configuration Waldur does not
    know.
    """
    # A QoS swap that slurmdbd refuses leaves the resource erred: still a
    # flag that did not get through.
    if resource.state not in (ResourceStates.OK, ResourceStates.ERRED):
        return None
    qos = reported_qos(resource)
    if qos is None:
        return None
    now = now or timezone.now()
    changed_at = resource.flags_changed_at
    if changed_at and changed_at > now - FLAG_DELIVERY_DELAY:
        return None

    flag = _flag_name(resource)
    if flag is None:
        if settings is None:
            return None
        restricting = {settings.paused, settings.downscaled} - {None, settings.default}
        if qos not in restricting:
            return None
        since = f" since {_date(changed_at)}" if changed_at else ""
        return Finding(
            FLAGS_NOT_APPLIED,
            f"Neither paused nor downscaled{since}, but the site agent still "
            f"reports QoS {qos}, expected {settings.default} ({_last_sync(resource)}).",
        )

    expected = None if settings is None else getattr(settings, flag)
    if expected is None:
        return Finding(NOT_VERIFIABLE, "")
    if qos == expected:
        return None
    since = f" since {_date(changed_at)}" if changed_at else ""
    return Finding(
        FLAGS_NOT_APPLIED,
        f"{flag.capitalize()}{since}, but the site agent reports QoS {qos}, "
        f"expected {expected} ({_last_sync(resource)}).",
    )


def check_confirmation(resource, now=None) -> Finding | None:
    """Whether the agent left a sync the reconcile asked for unanswered.

    The reconcile asks again about a resource whose last sync is old
    (marketplace_site_agent.sync_resources). Asked after its last sync,
    and that sync over CONFIRMATION_DELAY old, the agent has not confirmed
    it: usually its account is gone from the backend, or a step of its sync
    keeps failing.
    """
    if resource.state not in (ResourceStates.OK, ResourceStates.ERRED):
        return None
    requested = resource.last_sync_requested
    if requested is None or requested <= resource.last_sync:
        return None
    now = now or timezone.now()
    if resource.last_sync > now - CONFIRMATION_DELAY:
        return None
    return Finding(
        NEVER_CONFIRMED,
        f"Last synced on {_date(resource.last_sync)}; asked again on "
        f"{_date(requested)}; the site agent has not confirmed a sync since.",
    )


def resource_findings(resource, settings: QosSettings | None, now=None):
    """The resource's findings, not-verifiable ones included."""
    findings = []
    for finding in (
        check_flags(resource, settings, now),
        check_confirmation(resource, now),
    ):
        if finding is not None:
            findings.append(finding)
    return findings


def resource_problems(resource) -> list[dict[str, Any]]:
    """What the resource's site agent did not carry out, as the API shows it."""
    return resources_problems([resource])[resource.pk]


def resources_problems(resources) -> dict[int, list[dict[str, Any]]]:
    """``resource_problems`` of many resources, reading each offering's agent
    configuration once."""
    settings_by_offering: dict[int, QosSettings | None] = {}
    problems = {}
    for resource in resources:
        offering = resource.offering
        if offering is None or offering.type != SITE_AGENT_OFFERING:
            problems[resource.pk] = []
            continue
        if offering.pk not in settings_by_offering:
            settings_by_offering[offering.pk] = qos_settings(offering)
        problems[resource.pk] = [
            {"problem": finding.problem, "reason": finding.reason}
            for finding in resource_findings(
                resource, settings_by_offering[offering.pk]
            )
            if finding.problem != NOT_VERIFIABLE
        ]
    return problems


def offerings_reached_by(offerings, object_type) -> set[int]:
    """The offerings among ``offerings`` with a site agent that gets ``object_type``.

    An agent gets it through its own queue, which carries every type to it,
    or through a legacy subscription queue registered for the offering and
    that type. Global consumers, such as an identity sync or a browser of a
    staff user, get the messages too, but act on none of them, so they do
    not count. An agent that only polls has no queue: what is sent reaches
    it only through its next scheduled run.
    """
    by_uuid = {offering.uuid.hex: offering.id for offering in offerings}
    if not by_uuid:
        return set()
    reached = set(
        logging_models.EventConsumer.objects.filter(
            event_dispatch.deliverable_q(),
            user__is_active=True,
            agent_identity__offering_id__in=by_uuid.values(),
        ).values_list("agent_identity__offering_id", flat=True)
    )
    for offering_uuid in logging_models.EventSubscriptionQueue.objects.filter(
        offering_uuid__in=list(by_uuid),
        object_type=object_type.value,
        event_subscription__user__is_active=True,
    ).values_list("offering_uuid", flat=True):
        reached.add(by_uuid[offering_uuid.hex])
    return reached


def reaches_agent(offering, object_type) -> bool:
    """Whether a site agent of ``offering`` gets ``object_type`` messages."""
    return offering.id in offerings_reached_by([offering], object_type)
