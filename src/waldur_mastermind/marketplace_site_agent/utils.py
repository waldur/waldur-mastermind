import logging

from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from waldur_core.core import access
from waldur_core.core import events as domain_events
from waldur_core.core.permissions import has_staff_access
from waldur_core.logging import enums as logging_enums
from waldur_core.logging import tasks as logging_tasks
from waldur_core.logging import utils as logging_utils
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import (
    has_permission,
    has_permission_on_any_source,
    holds_global_permission,
)
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import enums as marketplace_enums
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.enums import SITE_AGENT_OFFERING
from waldur_mastermind.marketplace.managers import (
    get_connected_offerings_by_permission,
    get_connected_provider_customers_by_permission,
)
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.site_agent import utils as site_agent_utils

logger = logging.getLogger(__name__)

#: Agent backend types that store a limit as a whole number, so a fractional one
#: is truncated at the backend boundary. Taken from the enumeration in
#: waldur/waldur-site-agent#20, which owns this knowledge and where the
#: truncation itself is being fixed.
#:
#: Advisory only: it decides what a provider is *told*, never what they are
#: allowed to configure, so being incomplete costs a missing warning and nothing
#: more. A backend absent from this set is not asserted to hold fractions.
WHOLE_NUMBER_BACKEND_TYPES = frozenset(
    {
        "slurm",
        "moab",
        "mup",
        "harbor",
        "nextcloud",
        "digitalocean",
    }
)


#: Prefix of every site-agent plugin package (``waldur_site_agent_slurm``, …).
_PLUGIN_PACKAGE_PREFIX = "waldur_site_agent_"


def reported_backend_name(reported: str | None) -> str | None:
    """The backend name behind what an agent reported as its ``backend_type``.

    Deployed agents report the backend's class path
    (``waldur_site_agent_slurm.backend.SlurmBackend``), not the entry-point
    name; an older or hand-registered agent may report a bare name. Both map to
    the name used in ``WHOLE_NUMBER_BACKEND_TYPES``: the plugin package without
    its prefix, lower-cased, with underscores read as dashes so the package
    ``waldur_site_agent_k8s_ut_namespace`` matches ``k8s-ut-namespace``.
    """
    if not reported:
        return None
    name = reported.strip().split(".", 1)[0].lower()
    name = name.removeprefix(_PLUGIN_PACKAGE_PREFIX)
    return name.replace("_", "-") or None


_WHOLE_NUMBER_BACKEND_NAMES = frozenset(
    name.replace("_", "-") for name in WHOLE_NUMBER_BACKEND_TYPES
)


def get_limit_precision_advisory(offering) -> str | None:
    """Warn a provider whose agent cannot hold the precision they are setting.

    One offering type fronts every site agent, and its backends disagree about
    whether a limit can carry a fraction -- litellm and the Kubernetes backends
    need one, SLURM and friends cannot express one at all. So the plugin
    declares no ``max_limit_decimal_places``: a cap covering the type would
    refuse configurations that are perfectly valid for the backend actually
    behind the offering.

    What is known per offering is the backend its agent reports. Where that
    backend stores whole numbers, a fractional limit is ordered, priced and
    invoiced at full value and then truncated on the far side with nothing
    logged -- so the provider is told, and left to decide.

    Silent unless an agent has actually reported a backend known to truncate:
    an offering with no agent yet, or one fronting a backend that holds
    fractions, gets nothing.
    """
    from waldur_mastermind.marketplace_site_agent import models

    reported = models.AgentProcessor.objects.filter(
        service__identity__offering=offering
    ).values_list("backend_type", flat=True)
    names = {reported_backend_name(backend_type) for backend_type in reported}
    truncating = sorted(name for name in names if name in _WHOLE_NUMBER_BACKEND_NAMES)
    if not truncating:
        return None
    return _(
        "This offering is served by a site agent reporting backend "
        "%(backends)s, which stores limits as whole numbers. A fractional "
        "limit would be ordered and invoiced at its full value and then "
        "truncated by the backend."
    ) % {"backends": ", ".join(truncating)}


def push_resource_update_message(
    resource: resources_models.Resource, force: bool = False
) -> None:
    """
    Push resource update message to queue topic for notification purposes.

    This function prepares and sends a message containing resource state updates
    to event subscribers. The message includes:
    - Resource UUID
    - Resource backend ID
    - State flags (downscaled, restrict_member_access, paused)
    - Whether the resource is in its offering-resolved grace period, and the
      last day of that window when it has one
    - Sequence number for ordering

    Uses MessageStateTracker to skip sending if content hasn't changed since
    the last send, preventing redundant messages from periodic sync tasks.
    User-triggered callers should pass force=True to always send.

    The message is built and sent once the current transaction commits, from
    the resource as committed. The agent answers it by reading the resource
    back from the API: sent from inside the transaction that changed a flag,
    it could read the old value, apply that, and never hear of the change
    again. Outside a transaction it is sent at once. A failure to send is
    logged, as for other on-commit effects: it must not fail a change that
    has already committed, nor drop the callbacks queued after it.

    Args:
        resource: Resource instance containing the updated information
        force: If True, always send the message regardless of whether
            content has changed. The cache is still updated so that
            subsequent periodic checks remain accurate.

    Example payload:
        {
            "resource_uuid": "abc123...",
            "resource_backend_id": "slurm-123",
            "downscaled": false,
            "restrict_member_access": true,
            "paused": false,
            "is_in_grace_period": false,
            "grace_period_end_date": null,
            "sequence_number": 42
        }
    """
    resource_id = resource.pk
    transaction.on_commit(
        lambda: _send_resource_update_message(resource_id, force),
        robust=domain_events.robust_on_commit,
    )


def _send_resource_update_message(resource_id: int, force: bool) -> None:
    resource = (
        resources_models.Resource.objects.select_related("offering", "project")
        .filter(pk=resource_id)
        .first()
    )
    if resource is None:
        # Deleted in the transaction that asked for the message.
        return

    payload = {
        "resource_uuid": resource.uuid.hex,
        "resource_backend_id": resource.backend_id,
    }
    payload.update(
        {
            field_name: getattr(resource, field_name)
            for field_name in [
                "downscaled",
                "restrict_member_access",
                "paused",
            ]
        }
    )
    grace_end = resource.grace_period_end_date
    payload["is_in_grace_period"] = resource.is_in_grace_period
    payload["grace_period_end_date"] = grace_end.isoformat() if grace_end else None

    # Always call should_send_message to keep cache updated.
    # When force=True (user-triggered), ignore the result and send anyway.
    should_send = logging_utils.MessageStateTracker.should_send_message(
        resource.uuid.hex,
        logging_enums.ObservableObjectType.RESOURCE,
        payload,
    )
    if not force and not should_send:
        logger.debug(
            "Skipping resource update message for %s (content unchanged)", resource
        )
        return

    # Add sequence number for consumer-side ordering
    payload["sequence_number"] = logging_utils.get_next_sequence_number(
        resource.uuid.hex, logging_enums.ObservableObjectType.RESOURCE
    )

    logger.info("Sending resource update message to topic for %s", resource)

    messages = site_agent_utils.prepare_messages(
        resource.offering, payload, logging_enums.ObservableObjectType.RESOURCE
    )
    if messages:
        logging_tasks.publish_messages.delay(messages)


def push_resource_user_role_sync_message(
    resource: resources_models.Resource,
) -> None:
    """Send a user role sync message scoped to a single resource.

    Same channel as the project-level trigger (USER_ROLE observable),
    with resource_uuid added to the payload so agents that understand
    it re-sync just this resource; older agents fall back to their
    project-wide handling of the same message.
    """
    # Consistent with push_user_role_sync_message: pubsub messages are
    # only published for site-agent offerings.
    if resource.offering.type != SITE_AGENT_OFFERING:
        logger.debug(
            "Resource %s offering is not a site-agent offering; skipping sync message",
            resource,
        )
        return
    logger.info("Sending user role sync message for resource %s", resource)
    payload = {
        "project_uuid": resource.project.uuid.hex,
        "project_name": resource.project.name,
        "resource_uuid": resource.uuid.hex,
    }
    messages = site_agent_utils.prepare_messages(
        resource.offering, payload, logging_enums.ObservableObjectType.USER_ROLE
    )
    if messages:
        logging_tasks.publish_messages.delay(messages)
        logger.info(
            "Sent %d user role sync messages for resource %s", len(messages), resource
        )
    else:
        logger.debug("No messages to send for resource %s", resource)


def push_user_role_sync_message(project: structure_models.Project) -> None:
    """
    Send user role sync message for a project.

    Args:
        project: Project instance to sync
    """
    logger.info("Sending user role sync message for project %s", project)
    offering_ids = set(
        # The relation belongs to marketplace, which structure may not import.
        project.resource_set.filter(  # ty: ignore[missing-attribute]
            offering__type=SITE_AGENT_OFFERING,
        )
        .exclude(state=marketplace_enums.ResourceStates.TERMINATED)
        .values_list("offering", flat=True)
    )
    if not offering_ids:
        logger.debug("No relevant offerings found for project %s", project)
        return
    offerings = catalog_models.Offering.objects.filter(id__in=offering_ids)
    all_messages = []
    for offering in offerings:
        payload = {
            "project_uuid": project.uuid.hex,
            "project_name": project.name,
        }
        messages = site_agent_utils.prepare_messages(
            offering, payload, logging_enums.ObservableObjectType.USER_ROLE
        )
        all_messages.extend(messages)
    if all_messages:
        logging_tasks.publish_messages.delay(all_messages)
        logger.info(
            "Sent %d user role sync messages for project %s", len(all_messages), project
        )
    else:
        logger.debug("No messages to send for project %s", project)


# What resolve_offering_agent_authorization lets through, for the API schema.
# Change them together.
_OFFERING_AGENT_MANAGERS = (
    "Staff, who holds OFFERING.CREATE or OFFERING.MANAGE_AGENT on the "
    "offering's organization or OFFERING.UPDATE or OFFERING.MANAGE_AGENT on the "
    "offering, or an identity manager with managed ISDs for an offering in an "
    "ISD-allowed state"
)
#: Creating an agent identity for the offering the request names.
MANAGES_OFFERING_AGENT = access.custom(
    f"{_OFFERING_AGENT_MANAGERS}, for the offering the request names."
)
#: Acting on an existing agent identity, or on its services and processors.
MANAGES_AGENT_IDENTITY = access.custom(
    f"{_OFFERING_AGENT_MANAGERS}; an identity manager only for an agent "
    "identity they created."
)


def resolve_offering_agent_authorization(request, offering, agent_identity=None):
    """Which permission branch lets this user manage the offering's agent, if any.

    Returns the :class:`ConsumerAuthorization` member for the branch that
    passed, or None when none does. The branch is recorded on the EventConsumer
    at registration, so an operator can tell a queue authorised by a staff
    account from one authorised by an offering-scoped role.

    Allowed for:
    1. Staff
    2. Customer-level permission (owner, service provider manager)
    3. Offering managers (offering-scoped role)
    4. Identity managers with managed_isds — can create for non-archived/draft
       offerings and manage only their own agent identities
    """
    user = request.user
    if user.is_staff:
        return logging_enums.ConsumerAuthorization.STAFF
    if has_permission(request, PermissionEnum.CREATE_OFFERING, offering.customer):
        return logging_enums.ConsumerAuthorization.CUSTOMER_OWNER
    if has_permission(request, PermissionEnum.UPDATE_OFFERING, offering):
        return logging_enums.ConsumerAuthorization.OFFERING_MANAGER
    # OFFERING.MANAGE_AGENT is what a site agent's own token carries, bound to
    # the offering. The role may be the offering's or its organization's: the
    # binding names the offering, on the way to either (binding_on_path).
    if has_permission(request, PermissionEnum.MANAGE_OFFERING_AGENT, offering):
        return logging_enums.ConsumerAuthorization.OFFERING_MANAGER
    if has_permission_on_any_source(
        request,
        PermissionEnum.MANAGE_OFFERING_AGENT,
        offering,
        ["customer"],
        binding_on_path=True,
    ):
        return logging_enums.ConsumerAuthorization.CUSTOMER_OWNER
    if user.is_identity_manager and user.managed_isds:
        if offering.state not in marketplace_enums.OfferingStates.ISD_ALLOWED_STATES:
            return None
        if agent_identity is not None and agent_identity.created_by != user:
            return None
        return logging_enums.ConsumerAuthorization.IDENTITY_MANAGER
    return None


def can_manage_offering_agent(request, offering, agent_identity=None):
    """Check if user can manage agent identities/services for the given offering."""
    return (
        resolve_offering_agent_authorization(request, offering, agent_identity)
        is not None
    )


# Who sees an agent's configuration and logs: who may change its offering, as
# the offering update route decides (can_update_offering_in_any_scope), the
# rule that also gates an offering's secret_options. Global support does not.
# Change the descriptions together with offerings_updatable_by and
# can_see_agent_config.
AGENT_LOGS_VISIBILITY = (
    "Logs of agent identities of offerings, of a type site agents serve, where "
    "the caller holds OFFERING.UPDATE on the offering, its organization or its "
    "service provider, or site-wide. Staff see all."
)
AGENT_CONFIG_VISIBILITY = (
    "Returned only to staff, to who holds OFFERING.UPDATE on the identity's "
    "offering, its organization or its service provider, and to the identity "
    "manager who created the identity, while the offering is in an ISD-allowed "
    "state."
)


def offerings_updatable_by(request):
    """Offerings the caller may change, as a queryset.

    The rows for which ``can_update_offering_in_any_scope`` holds: OFFERING.UPDATE
    on the offering, on its organization or on its service provider, or held
    site-wide. Staff get every offering.
    """
    user = request.user
    offerings = catalog_models.Offering.objects.all()
    if not user.is_authenticated:
        return offerings.none()
    if has_staff_access(request) or holds_global_permission(
        user, PermissionEnum.UPDATE_OFFERING
    ):
        return offerings
    return offerings.filter(
        Q(
            id__in=get_connected_offerings_by_permission(
                user, PermissionEnum.UPDATE_OFFERING
            )
        )
        | Q(
            customer_id__in=get_connected_provider_customers_by_permission(
                user, PermissionEnum.UPDATE_OFFERING
            )
        )
    )


def can_see_agent_config(request, agent_identity) -> bool:
    """Whether the caller may read an agent identity's configuration.

    Who may change the offering, like an offering's secret_options; and the
    identity manager who created the identity, who may rewrite it.
    """
    offering = agent_identity.offering
    if catalog_utils.can_update_offering_in_any_scope(request, offering):
        return True
    # The identity manager branch of resolve_offering_agent_authorization,
    # checked on its own: an earlier branch passing there says nothing about
    # this one.
    user = request.user
    return bool(
        user.is_identity_manager
        and user.managed_isds
        and agent_identity.created_by_id == user.id
        and offering.state in marketplace_enums.OfferingStates.ISD_ALLOWED_STATES
    )
