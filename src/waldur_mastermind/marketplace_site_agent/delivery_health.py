"""Per offering: what its site agents did not carry out, and how they run.

Resource checks come from marketplace.site_agent.queries; this adds the agents
themselves (version and last run) and gathers both per offering, in a fixed
number of queries whatever the number of offerings and resources.
"""

import dataclasses
import datetime
from collections import defaultdict

from django.db.models import Max, Q
from django.utils import timezone
from packaging.version import InvalidVersion, Version

from waldur_core.logging.enums import ObservableObjectType
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import SITE_AGENT_OFFERING
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.site_agent import models as site_agent_models
from waldur_mastermind.marketplace.site_agent import queries
from waldur_mastermind.marketplace_site_agent import models
from waldur_mastermind.marketplace_site_agent.enums import AgentHealthProblems

# The first agent release that applies every resource's pause and downscale
# periodically in event mode, and so recovers a flag message it missed.
MIN_RECOVERING_AGENT_VERSION = Version("1.0.8rc7")

# How long an agent's processors may go without a run before it counts as
# silent. Matches the hour after which its integration is marked
# disconnected.
SILENT_AFTER = datetime.timedelta(hours=1)

AGENT_OUTDATED = AgentHealthProblems.OUTDATED
AGENT_SILENT = AgentHealthProblems.SILENT
AGENT_UNKNOWN_VERSION = AgentHealthProblems.UNKNOWN_VERSION
AGENT_PROBLEM_CHOICES = AgentHealthProblems.CHOICES

ResourceStates = resources_models.Resource.States

# The fields the checks read, so a resource is loaded without the rest.
CHECKED_FIELDS = (
    "id",
    "uuid",
    "name",
    "offering_id",
    "project_id",
    "state",
    "paused",
    "downscaled",
    "backend_id",
    "backend_metadata",
    "last_sync",
    "last_sync_requested",
    "flags_changed_at",
)


@dataclasses.dataclass
class OfferingHealth:
    offering: catalog_models.Offering
    flags_not_applied: int = 0
    never_confirmed: int = 0
    not_verifiable: int = 0
    agents: list = dataclasses.field(default_factory=list)
    # Whether a resync of one resource, or of the offering, reaches an agent.
    takes_resource_messages: bool = False
    takes_sync_requests: bool = False

    @property
    def has_problems(self) -> bool:
        return bool(
            self.flags_not_applied
            or self.never_confirmed
            or any(agent["problems"] for agent in self.agents)
        )


def site_agent_offerings(offering_uuid=None):
    offerings = catalog_models.Offering.objects.filter(
        type=SITE_AGENT_OFFERING
    ).exclude(state=catalog_models.Offering.States.ARCHIVED)
    if offering_uuid:
        offerings = offerings.filter(uuid=offering_uuid)
    return offerings.select_related("customer").order_by("name", "id")


def _candidates(offerings):
    """Resources that can have a finding: the rest are skipped in SQL."""
    return (
        resources_models.Resource.objects.filter(
            offering__in=offerings,
            state__in=(ResourceStates.OK, ResourceStates.ERRED),
        )
        .filter(
            Q(backend_metadata__has_key="qos") | Q(last_sync_requested__isnull=False)
        )
        .only(*CHECKED_FIELDS)
    )


def agent_problems(version, last_heard, now, may_be_silent=True) -> list[str]:
    """What is wrong with an agent, from its version and when it was last heard from."""
    problems = []
    try:
        if Version(version or "") < MIN_RECOVERING_AGENT_VERSION:
            problems.append(AGENT_OUTDATED)
    except InvalidVersion:
        problems.append(AGENT_UNKNOWN_VERSION)
    if may_be_silent and (last_heard is None or last_heard < now - SILENT_AFTER):
        problems.append(AGENT_SILENT)
    return problems


AgentTypes = site_agent_models.IntegrationStatus.AgentTypes

# The integration rows a service's requests move, by the agent mode it runs in.
MODE_AGENT_TYPES = {
    "order_process": AgentTypes.ORDER_PROCESSING,
    "membership_sync": AgentTypes.RESOURCE_SYNC,
    "event_process": AgentTypes.EVENT_PROCESSING,
}
# A usage reporter reports on the provider's schedule, days apart if need be:
# its silence is no fault, as the disconnect task holds too.
REPORT_MODE = "report"


def _last_requests(offerings):
    """When each offering's agents last called Waldur, by offering and agent type.

    An agent in event mode registers its processors only when a message comes,
    so a quiet offering's processors look idle while the agent is fine: its
    periodic calls, health checks included, move the integration status.
    """
    rows = (
        site_agent_models.IntegrationStatus.objects.filter(offering__in=offerings)
        .exclude(agent_type=AgentTypes.USAGE_REPORTING)
        .values_list("offering_id", "agent_type", "last_request_timestamp")
    )
    return {
        (offering_id, int(agent_type)): last for offering_id, agent_type, last in rows
    }


def _service_modes(identities):
    modes = defaultdict(set)
    for identity_id, mode in models.AgentService.objects.filter(
        identity__in=identities
    ).values_list("identity_id", "mode"):
        if mode:
            modes[identity_id].add(mode)
    return modes


def _latest(*moments):
    moments = [moment for moment in moments if moment]
    return max(moments) if moments else None


def _last_heard(identity, modes, last_requests):
    """The latest of the identity's processor runs and its modes' requests.

    Requests are recorded per offering and agent type, not per identity: two
    identities in one mode on one offering share them. An identity that
    registered no mode this knows is credited with every request to its
    offering.
    """
    agent_types = [MODE_AGENT_TYPES[m] for m in modes if m in MODE_AGENT_TYPES]
    if not agent_types:
        agent_types = list(MODE_AGENT_TYPES.values())
    return _latest(
        identity.last_run,
        *(last_requests.get((identity.offering_id, t)) for t in agent_types),
    )


def _agents(offerings, now):
    last_requests = _last_requests(offerings)
    identities = list(
        models.AgentIdentity.objects.filter(offering__in=offerings)
        .annotate(last_run=Max("agentservice__agentprocessor__last_run"))
        .order_by("name", "id")
    )
    service_modes = _service_modes(identities)
    by_offering = defaultdict(list)
    for identity in identities:
        modes = service_modes[identity.id]
        by_offering[identity.offering_id].append(
            {
                "uuid": identity.uuid.hex,
                "name": identity.name,
                "version": identity.version or "",
                "last_run": identity.last_run,
                "problems": agent_problems(
                    identity.version,
                    _last_heard(identity, modes, last_requests),
                    now,
                    may_be_silent=modes != {REPORT_MODE},
                ),
            }
        )
    return by_offering


def offering_health(offering_uuid=None, now=None) -> list[OfferingHealth]:
    now = now or timezone.now()
    offerings = list(site_agent_offerings(offering_uuid))
    health = {offering.id: OfferingHealth(offering) for offering in offerings}
    settings = {offering.id: queries.qos_settings(offering) for offering in offerings}
    for resource in _candidates(offerings).iterator(chunk_size=2000):
        row = health[resource.offering_id]
        for finding in queries.resource_findings(
            resource, settings[resource.offering_id], now
        ):
            if finding.problem == queries.FLAGS_NOT_APPLIED:
                row.flags_not_applied += 1
            elif finding.problem == queries.NEVER_CONFIRMED:
                row.never_confirmed += 1
            elif finding.problem == queries.NOT_VERIFIABLE:
                row.not_verifiable += 1
    for offering_id, agents in _agents(offerings, now).items():
        health[offering_id].agents = agents
    for offering_id in queries.offerings_reached_by(
        offerings, ObservableObjectType.RESOURCE
    ):
        health[offering_id].takes_resource_messages = True
    for offering_id in queries.offerings_reached_by(
        offerings, ObservableObjectType.OFFERING_RESOURCES_SYNC
    ):
        health[offering_id].takes_sync_requests = True
    return list(health.values())


def affected_resources(offering_uuid=None, problem=None, now=None) -> list[dict]:
    """The resources with a finding, with their reason, oldest sync first."""
    now = now or timezone.now()
    offerings = list(site_agent_offerings(offering_uuid))
    settings = {offering.id: queries.qos_settings(offering) for offering in offerings}
    offering_by_id = {offering.id: offering for offering in offerings}
    resources = (
        _candidates(offerings)
        .select_related("project", "project__customer")
        .only(
            *CHECKED_FIELDS,
            "project__uuid",
            "project__name",
            "project__customer__uuid",
            "project__customer__name",
        )
        .order_by("last_sync", "id")
    )
    rows = []
    for resource in resources.iterator(chunk_size=2000):
        offering = offering_by_id[resource.offering_id]
        for finding in queries.resource_findings(
            resource, settings[resource.offering_id], now
        ):
            if finding.problem == queries.NOT_VERIFIABLE:
                continue
            if problem and finding.problem != problem:
                continue
            rows.append(
                {
                    "resource_uuid": resource.uuid.hex,
                    "resource_name": resource.name,
                    "backend_id": resource.backend_id,
                    "project_uuid": resource.project.uuid.hex,
                    "project_name": resource.project.name,
                    "customer_uuid": resource.project.customer.uuid.hex,
                    "customer_name": resource.project.customer.name,
                    "offering_uuid": offering.uuid.hex,
                    "offering_name": offering.name,
                    "problem": finding.problem,
                    "reason": finding.reason,
                    "last_sync": resource.last_sync,
                }
            )
    return rows
