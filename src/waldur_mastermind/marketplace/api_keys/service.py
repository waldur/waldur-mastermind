"""Commands on a resource's API keys and the site agent's acknowledgements.

Waldur never generates key material. Every change to a key is a command: Waldur
moves the key into a transitional state, records the command as its
``pending_action`` and publishes it; the site agent carries it out at the backend
and acknowledges through a provider endpoint, which settles the key. While a
command is pending, the key refuses another one. A command that failed leaves
the key Erred with the command still recorded; the key then accepts only that
command again (a retry) or a delete, so a retry can never silently stand in for
a different command.

Per-key limits are per calendar period (see ``api_key_spending_limits``) and
enforced here, not at the gateway: a usage report that reaches a limit issues a
``pause`` for that key alone, and Waldur resumes the key once its usage is under
its limits again — when the period resets, or when a limit is raised.

A key's description is the exception: a note, not a setting of the key.
Editing it is saved at once, issues no command and leaves the key's state
alone, on every offering, governed or not (``set_description``).

Commands are issued by whoever manages the resource's API keys. A key's assignee,
the one person trusted with its value, may also replace that value: rotate the
key, or retry a rotation of it that failed.

A key's models are narrowed by its resource's selection and by what the offering
still lists (``model_lists``), so a change to either is an ``update`` for every
key whose effective list it changes. See docs/resource-api-keys.md.
"""

import datetime
import logging
from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django_fsm import TransitionNotAllowed
from rest_framework.exceptions import PermissionDenied, ValidationError

from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import UserRole
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    get_connected_customers,
    get_connected_projects,
)
from waldur_mastermind.marketplace import model_lists
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    ResourceApiKeyActions,
    ResourceApiKeyStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.site_agent import utils as site_agent_utils
from waldur_mastermind.marketplace.usage import spending_limits

from . import cost as api_key_cost
from . import key_spending_limits as api_key_spending_limits
from . import log, models

logger = logging.getLogger(__name__)

Actions = ResourceApiKeyActions
States = ResourceApiKeyStates

# The transition that starts each command on an existing key; it also records
# the command as pending_action.
_START = {
    Actions.CREATE: lambda key: key.set_creating(),
    Actions.ROTATE: lambda key: key.set_updating(Actions.ROTATE),
    Actions.UPDATE: lambda key: key.set_updating(Actions.UPDATE),
    Actions.PAUSE: lambda key: key.set_pausing(),
    Actions.RESUME: lambda key: key.set_resuming(),
    Actions.DELETE: lambda key: key.set_deleting(),
}

# Commands every key-carrying backend accepts, governed or not. Rotation
# predates governance; a resume must stay possible for a key that was paused
# before the provider switched governance off, or the key is stranded.
UNGOVERNED = frozenset({Actions.ROTATE, Actions.RESUME})

_DEPARTED_ASSIGNEE = "Its assignee's account was deleted."


def is_resource_live(resource: marketplace_models.Resource) -> bool:
    return resource.state not in (
        ResourceStates.TERMINATING,
        ResourceStates.TERMINATED,
    )


def is_resource_restricted(resource: marketplace_models.Resource) -> bool:
    """Whether the resource is paused or downscaled for its own spending limits."""
    return bool(resource.usage_limit_restriction)


def require_resource_live(resource: marketplace_models.Resource) -> None:
    """Reject key commands on a resource that is not live.

    A command emitted for a terminating resource races the termination cleanup
    (which deletes the key rows) at the agent.
    """
    if not is_resource_live(resource):
        raise IncorrectStateException(
            f"The resource is {resource.get_state_display()}; its API keys "
            f"can no longer be managed."
        )


def require_resource_provisioned(resource: marketplace_models.Resource) -> None:
    """Reject a key creation before the agent has created the resource.

    The agent mints a key under the resource's backend id, so it has to leave a
    creation without one to its sweep, which replays it only long after the
    resource is ready. Deleting a key is not held to this: one requested before
    the check existed must still be removable.
    """
    if not resource.backend_id:
        raise IncorrectStateException(
            "The resource has not been created at the backend yet; its API keys "
            "can be requested once it is."
        )


def require_managed(resource: marketplace_models.Resource) -> None:
    """Reject per-key governance on an offering whose backend cannot do it."""
    if not models.ResourceApiKey.is_managed_for(resource):
        raise ValidationError(
            "The offering of this resource does not support managing API keys."
        )


def is_acting_assignee(api_key: models.ResourceApiKey, user) -> bool:
    """Whether ``user`` is the key's assignee and may still act as one.

    Held to what reveal holds the assignee to: still connected to the
    resource's project or organization, and not a minimal-visibility viewer.
    """
    if not api_key.user_id or api_key.user_id != user.id:
        return False
    resource = api_key.resource
    return (
        resource.project_id in get_connected_projects(user)
        or resource.project.customer_id in get_connected_customers(user)
    ) and not resources_utils.is_resource_project_only_viewer(user, resource)


def holds_reveal_permission(user, resource: marketplace_models.Resource) -> bool:
    """Whether ``user`` may reveal ``resource``'s unassigned keys.

    They must hold RESOURCE.REVEAL_API_KEY through an active role on the
    resource's project or its organization. Read from the roles themselves
    rather than through has_permission, which lets staff through without a
    role and applies a site-wide grant to every object: a revealed key is a
    live credential, so staff and support reach one only as a member, or by
    impersonating one.
    """
    if not user.is_active:
        return False
    project = resource.project
    return (
        UserRole.objects.filter(
            user=user,
            is_active=True,
            role__permissions__permission=PermissionEnum.REVEAL_RESOURCE_API_KEY,
        )
        .filter(
            Q(
                content_type=ContentType.objects.get_for_model(
                    structure_models.Project
                ),
                object_id=project.id,
            )
            | Q(
                content_type=ContentType.objects.get_for_model(
                    structure_models.Customer
                ),
                object_id=project.customer_id,
            )
        )
        .exists()
    )


def _lock(api_key: models.ResourceApiKey) -> models.ResourceApiKey:
    return models.ResourceApiKey.objects.select_for_update().get(pk=api_key.pk)


def _lock_resource(
    resource: marketplace_models.Resource,
) -> marketplace_models.Resource:
    """Lock the resource; taken before any of its keys.

    It serializes assignments on one resource, and holds the resource's model
    selection until the key is saved: a change to the selection writes the
    resource row and then looks for its keys, so a key created under this lock
    is either seen by it or created after it, with the new selection.
    """
    return marketplace_models.Resource.objects.select_for_update().get(pk=resource.pk)


def require_free_assignee(resource: marketplace_models.Resource, user) -> None:
    """Refuse to assign someone a second key on one resource.

    A person holds at most one key per resource: the backend ties their own
    use of the resource, such as chat, to the key assigned to them, and two
    keys would leave it two answers. A key holds its assignee until it is
    Deleted; one still being deleted may yet fail and stay. Keys on other
    resources do not count. Called with the resource locked.
    """
    if user is None:
        return
    other = resource.api_keys.filter(user=user).exclude(state=States.DELETED).first()
    if other is not None:
        name = other.client_id or "a requested key"
        raise ValidationError(
            {
                "user": f"{user.full_name or user.username} already holds an API "
                f"key on this resource ({name}). A person holds at most one key "
                f"per resource: delete that key first."
            }
        )


def _recheck_limits(requested, resource, current: dict | None):
    """The requested limits validated again on the locked resource and key.

    The request was validated unlocked: a concurrent edit may since have
    changed the key's limits, which the request may send back as held, or
    lowered the resource's, which cap them.
    """
    field, _value = requested
    try:
        return api_key_spending_limits.clean_requested_limits(
            requested, resource, current
        )
    except ValidationError as error:
        raise ValidationError({field: error.detail})


def request_key(
    resource: marketplace_models.Resource, actor, **settings
) -> models.ResourceApiKey:
    """Record a key request and ask the agent to create it."""
    requested = settings.pop(api_key_spending_limits.REQUESTED, None)
    require_resource_live(resource)
    require_resource_provisioned(resource)
    with transaction.atomic():
        resource = _lock_resource(resource)
        require_resource_live(resource)
        require_resource_provisioned(resource)
        require_free_assignee(resource, settings.get("user"))
        if requested is not None:
            settings["spending_limits"] = _recheck_limits(requested, resource, None)
        api_key = models.ResourceApiKey.objects.create(
            resource=resource,
            state=States.CREATING,
            pending_action=Actions.CREATE,
            **settings,
        )
        site_agent_utils.publish_api_key_event(api_key, Actions.CREATE)
    log.log_resource_api_key_command(
        api_key,
        Actions.CREATE,
        actor,
        **_limits_change(None, api_key.spending_limits),
    )
    return api_key


def _limits_change(old: dict | None, new: dict | None) -> dict:
    """The audit's view of a change of a key's limits; empty when they stay."""
    if (old or None) == (new or None):
        return {}
    return {"spending_limits_change": (old, new)}


def failed_command(api_key: models.ResourceApiKey) -> str:
    """The command that left an Erred key Erred.

    A key that erred before commands were recorded could only have been
    rotating then.
    """
    return api_key.pending_action or Actions.ROTATE


def issue_command(
    api_key: models.ResourceApiKey,
    action: str | None,
    actor=None,
    reason="",
    assignee_only=False,
    supersede=False,
    **updates,
) -> models.ResourceApiKey:
    """Start a command on a key and publish it to the agent.

    ``action`` None retries the command that left the key Erred, carrying the
    settings the key has now. Locked, so two concurrent commands cannot both
    read the same settled state, and a retry reads the command it repeats under
    the same lock. ``updates`` are saved with the transition — the settings an
    update command carries. Without an actor the command is Waldur's own (a limit
    was reached, or the key is back under it).

    ``assignee_only`` says the actor was admitted for being the key's assignee
    and nothing more. Such an actor may only rotate the key, never in place of
    another command that failed, and not a settled key that is over a limit
    the offering enforces. All of it is settled under the lock, where a retry
    names its command.

    Deleting a requested key that has no client_id yet publishes nothing: the
    backend holds nothing to revoke, so the key is Deleted at once, even while
    its creation is still pending.

    ``supersede`` lets a deletion take the place of a command in flight, which
    a late acknowledgement can then no longer settle. Only Waldur issues it,
    for a key whose assignee's account is deleted.
    """
    require_resource_live(api_key.resource)
    with transaction.atomic():
        api_key = _lock(api_key)
        old_limits = api_key.spending_limits
        cancel = action == Actions.DELETE and not api_key.client_id
        # A pause a person asks for is theirs, even in place of a limit pause
        # that failed: it is not resumed when the limit resets. A retry of that
        # failed pause names no action and stays Waldur's.
        person_pause = action == Actions.PAUSE and actor is not None
        if action is None:
            if api_key.state != States.ERRED:
                raise IncorrectStateException(
                    f"Only a failed command can be retried; the API key is "
                    f"{api_key.state}."
                )
            action = failed_command(api_key)
        elif api_key.state == States.ERRED:
            # Another command would replace the failed one without it ever
            # having been carried out, and the key would look settled. Once
            # governance is off, a governed command can no longer be retried,
            # so an ungoverned one may take its place rather than strand the key.
            failed = failed_command(api_key)
            retriable = failed in UNGOVERNED or api_key.is_managed
            if retriable and action not in (failed, Actions.DELETE):
                raise IncorrectStateException(
                    f"The API key's {failed} failed; retry it or delete the key."
                )
        elif api_key.pending_action and not (cancel or supersede):
            raise IncorrectStateException(
                f"The API key is busy: its {api_key.pending_action} has not "
                f"been acknowledged yet."
            )
        if assignee_only:
            if api_key.user_id != actor.id:
                raise PermissionDenied()
            # Once governance is off, a rotation may stand in for a governed
            # command that failed. That is a manager's call: it would bring
            # back a key whose pause or deletion failed.
            stands_in = (
                api_key.state == States.ERRED
                and failed_command(api_key) != Actions.ROTATE
            )
            if action != Actions.ROTATE or stands_in:
                raise PermissionDenied(
                    "The assignee of an API key can only rotate it, or retry a "
                    "rotation of it that failed."
                )
            # A usage report pauses only a settled key, so a rotation in flight
            # holds the limit pause off. Whoever the limit is set for must not
            # be able to keep one in flight. Nothing is held off where limits
            # are not enforced, or for an Erred key, which is never paused for
            # its limit: retrying its rotation is what settles it.
            if (
                api_key.state == States.OK
                and api_key.is_managed
                and api_key_spending_limits.reached_limits(api_key)
            ):
                raise IncorrectStateException(
                    "The API key has reached its limit; its assignee cannot "
                    "rotate it until it is under the limit again."
                )
        if action not in UNGOVERNED:
            require_managed(api_key.resource)
        # A requested key whose creation failed never reached the backend under
        # a client_id; there is nothing to rotate, pause or update, only to
        # request again or drop.
        if not api_key.client_id and action not in (Actions.CREATE, Actions.DELETE):
            raise IncorrectStateException(
                "The API key was never created; it can only be requested again "
                "or deleted."
            )
        if action == Actions.CREATE:
            require_resource_provisioned(api_key.resource)
        if _takes_over_limit_pause(api_key, action, actor):
            _take_over_limit_pause(api_key)
            hold = True
        else:
            hold = False
            try:
                if cancel:
                    api_key.cancel_request()
                else:
                    _START[action](api_key)
            except TransitionNotAllowed:
                raise IncorrectStateException(
                    f"Cannot {action} an API key that is {api_key.state}."
                )
            if person_pause:
                api_key.paused_by_limit = False
                api_key.limit_resumes_at = None
            for field, value in updates.items():
                setattr(api_key, field, value)
            if action in Actions.CARRY_SETTINGS and action != Actions.ROTATE:
                # The command carries the effective list as it is now. A rotation
                # carries it too, but an agent older than that ignores it, so a
                # key marked is still sent an update once the rotation settles.
                api_key.models_outdated = False
            api_key.save()
    if hold:
        log.log_resource_api_key_command(
            api_key,
            action,
            actor,
            "It stays paused until someone resumes it.",
            applied=True,
        )
        return api_key
    if cancel:
        log.log_resource_api_key_command(api_key, action, actor, applied=True)
        return api_key
    site_agent_utils.publish_api_key_event(api_key, action)
    log.log_resource_api_key_command(
        api_key,
        action,
        actor,
        reason,
        **_limits_change(old_limits, api_key.spending_limits),
    )
    return api_key


def _takes_over_limit_pause(api_key: models.ResourceApiKey, action: str, actor) -> bool:
    """Whether a person's pause takes over a pause Waldur made for the key's limit.

    The key is already paused at the backend, so there is nothing to publish:
    the pause only stops being Waldur's, and the key is no longer resumed when
    its period resets or its limit is raised.
    """
    return (
        action == Actions.PAUSE
        and actor is not None
        and api_key.state == States.PAUSED
        and api_key.paused_by_limit
    )


def _take_over_limit_pause(api_key: models.ResourceApiKey) -> None:
    # Saved without touching modified, which the agent's sweep reads as the
    # time the key entered its current state: it has not left Paused.
    api_key.paused_by_limit = False
    api_key.limit_resumes_at = None
    models.ResourceApiKey.objects.filter(pk=api_key.pk).update(
        paused_by_limit=False, limit_resumes_at=None
    )


def retry(api_key: models.ResourceApiKey, actor) -> models.ResourceApiKey:
    """Re-issue the command that left the key Erred."""
    return issue_command(api_key, None, actor)


# Fields of a key that no command carries: the agent may read them when it lists
# keys, but never applies or sets them.
PORTAL_FIELDS = frozenset({"description"})


def is_portal_only(changes: dict) -> bool:
    """Whether an edit changes nothing a command would carry.

    Such an edit needs no governance: it reaches no backend.
    """
    return bool(changes) and set(changes) <= PORTAL_FIELDS


def _write_description(api_key: models.ResourceApiKey, description: str) -> None:
    """Save a locked key's description, leaving ``modified`` alone.

    The agent's sweep reads ``modified`` as the time the key entered its state,
    and a note changes no state.
    """
    if api_key.description == description:
        return
    models.ResourceApiKey.objects.filter(pk=api_key.pk).update(description=description)
    api_key.description = description


def set_description(
    api_key: models.ResourceApiKey, description: str
) -> models.ResourceApiKey:
    """Change a key's description, and nothing else.

    No command carries it, so it cannot conflict with one in flight, and a
    Creating, Updating, Paused or Erred key takes it as well. Only a Deleted
    key, kept for the usage it carries, no longer does.
    """
    with transaction.atomic():
        api_key = _lock(api_key)
        if api_key.state == States.DELETED:
            raise IncorrectStateException("A Deleted API key cannot be edited.")
        _write_description(api_key, description)
    return api_key


def update_settings(
    api_key: models.ResourceApiKey, actor, changes: dict
) -> models.ResourceApiKey:
    """Change a key's limits, model allowlist or description.

    Its assignee is not among them: it is chosen when the key is requested and
    held until the key is deleted, so a key changes hands by requesting one for
    the new holder and deleting the old one.

    The agent hears of a change of limits or models, but not while the key is
    paused: the resume command carries it. An Erred key takes new limits and
    models only when its failed command was an update: the edit is then the
    retry. A limit raised above the usage of a key Waldur paused for it resumes
    the key. A description alone is ``set_description``; sent with limits or
    models, it is saved with them or not at all.
    """
    changes = dict(changes)
    if is_portal_only(changes):
        return set_description(api_key, changes["description"])
    description = changes.pop("description", None)
    requested = changes.pop(api_key_spending_limits.REQUESTED, None)
    require_resource_live(api_key.resource)
    with transaction.atomic():
        # The resource before the key, as everywhere: it holds the limits
        # that cap the key's.
        resource = None
        if requested is not None:
            resource = _lock_resource(api_key.resource)
        api_key = _lock(api_key)
        if api_key.state in (States.DELETING, States.DELETED):
            raise IncorrectStateException(
                f"An API key that is {api_key.state} cannot be edited."
            )
        if description is not None:
            # In this transaction, so a refused command takes it back too.
            _write_description(api_key, description)
        if requested is not None:
            changes["spending_limits"] = _recheck_limits(
                requested, resource, api_key.spending_limits
            )
        changes = {
            field: value
            for field, value in changes.items()
            if getattr(api_key, field) != value
        }
        if not changes:
            return api_key
        if api_key.state != States.PAUSED:
            return issue_command(api_key, Actions.UPDATE, actor, **changes)
        old_limits = api_key.spending_limits
        # No command, so no new state: ``modified`` is left alone, as the
        # agent's sweep reads it as the time the key entered its state.
        models.ResourceApiKey.objects.filter(pk=api_key.pk).update(**changes)
        for field, value in changes.items():
            setattr(api_key, field, value)
        # Audited like the update it stands in for.
        log.log_resource_api_key_command(
            api_key,
            Actions.UPDATE,
            actor,
            applied=True,
            **_limits_change(old_limits, api_key.spending_limits),
        )
        return resume_if_under_limit(api_key)


def acknowledge(
    api_key: models.ResourceApiKey,
    transition: str,
    awaited: tuple | None,
    **updates,
) -> models.ResourceApiKey:
    """Settle a key on the agent's report.

    ``awaited`` lists the pending actions this report may settle, so a report
    for one command cannot settle another: a late rotation report must not
    un-pause a key. A blank pending action stands for a key with no recorded
    command; None accepts any (a failure report). Locked, so a duplicate report
    sees the settled state and is refused.
    """
    with transaction.atomic():
        api_key = _lock(api_key)
        if awaited is not None and api_key.pending_action not in awaited:
            raise IncorrectStateException(
                f"The API key is not awaiting this report: "
                f"{api_key.pending_action or 'no command'} is pending and it is "
                f"{api_key.state}."
            )
        try:
            getattr(api_key, transition)()
        except TransitionNotAllowed:
            raise IncorrectStateException(
                f"The report does not apply to an API key that is {api_key.state}."
            )
        for field, value in updates.items():
            setattr(api_key, field, value)
        api_key.save()
        api_key = _pause_if_over_limit(api_key)
        api_key = _rotate_if_due(api_key)
    return send_outdated_models(api_key)


def _rotate_if_due(api_key: models.ResourceApiKey) -> models.ResourceApiKey:
    """Rotate a key that has just settled, if its departed assignee still holds its value.

    Called with the key locked. A key over its limit has just been paused
    instead, and is rotated once a resume settles it. The rotation is Waldur's
    own and must not undo the acknowledgement that settled the key: if it
    cannot be issued, the key stays marked for the next time it settles.
    """
    if not (
        api_key.rotation_due
        and api_key.state == States.OK
        and not api_key.pending_action
        and api_key.client_id
        and is_resource_live(api_key.resource)
    ):
        return api_key
    try:
        with transaction.atomic():
            return issue_command(api_key, Actions.ROTATE, reason=_DEPARTED_ASSIGNEE)
    except (IncorrectStateException, ValidationError):
        logger.exception(
            "Could not rotate API key %s of a deleted user as it settled",
            api_key.uuid,
        )
        return api_key


def record_created_key(
    resource: marketplace_models.Resource, client_id: str, key_ciphertext: str
) -> models.ResourceApiKey:
    """Store a key the agent created and applied on its own (at provisioning).

    Idempotent on (resource, client_id): a retried report re-stores the value.
    It may only land on a key that is being created or rotated, or has
    settled OK or Erred — a stale report must not resurrect a key since paused
    or deleted, nor settle another command.

    Nobody requested the key, so nothing restricts it at the backend: it is
    stored as calling every model, and when its resource allows fewer, it is
    sent an ``update`` with those at once.
    """
    require_resource_live(resource)
    with transaction.atomic():
        resource = _lock_resource(resource)
        api_key, created = (
            models.ResourceApiKey.objects.select_for_update().get_or_create(
                resource=resource,
                client_id=client_id,
                defaults={
                    "key_ciphertext": key_ciphertext,
                    "issued_at": timezone.now(),
                    "state": States.OK,
                    "allowed_models": [models.ResourceApiKey.ALL_MODELS],
                },
            )
        )
        if created:
            if model_lists.effective_models(api_key) != model_lists.EVERY_MODEL:
                api_key.models_outdated = True
                api_key.save(update_fields=["models_outdated"])
            return send_outdated_models(api_key)
        if api_key.state not in (
            States.CREATING,
            States.OK,
            States.UPDATING,
            States.ERRED,
        ) or api_key.pending_action not in ("", Actions.CREATE, Actions.ROTATE):
            raise IncorrectStateException(
                f"API key {client_id} is {api_key.state} and cannot be re-reported."
            )
        if api_key.pending_action == Actions.ROTATE:
            # The rotation is settled with a value nobody held before.
            api_key.rotation_due = False
        api_key.key_ciphertext = key_ciphertext
        api_key.issued_at = timezone.now()
        api_key.state = States.OK
        api_key.pending_action = ""
        api_key.error_message = ""
        api_key.save()
        api_key = _pause_if_over_limit(api_key)
        # A value re-reported with no rotation pending may be the departed
        # assignee's, back in storage: rotate it now rather than at the sweep.
        api_key = _rotate_if_due(api_key)
    return send_outdated_models(api_key)


def _record_month(api_key, usages: dict, period: datetime.date, daily_usages):
    """Merge a month's usage so far into the key, refusing what days already cover.

    A month figure never drops: a report for the month the key holds raises
    each component's figure and never lowers it, as daily amounts do, so a
    reached limit cannot reopen within the month. A report for a month before
    the one the key holds raises that month's figure in the history instead,
    so the usage an agent sends just after the month turned still counts for
    a total. A month older than daily usage may be dated in
    (``earliest_reportable_day``) is refused: an agent sends the last figure
    of a month soon after it ends.
    """
    closed = bool(api_key.usage_period) and period < api_key.usage_period
    if closed:
        earliest = api_key_spending_limits.earliest_reportable_day(
            spending_limits.utc_today()
        )
        if period < earliest:
            raise IncorrectStateException(
                f"The API key already holds its usage for "
                f"{api_key.usage_period:%Y-%m}, and a closed month can be "
                f"reported from {earliest:%Y-%m} only; {period:%Y-%m} can no "
                f"longer be reported."
            )
    # The month figure of a component with daily amounts is their sum, and the
    # next daily report would overwrite a month total sent beside them.
    with_days = api_key_spending_limits.types_with_days(api_key, period) | {
        item["type"] for item in daily_usages if item["date"].replace(day=1) == period
    }
    covered = sorted(with_days & set(usages))
    if covered:
        raise ValidationError(
            {
                "usages": f"{', '.join(covered)} has daily amounts in "
                f"{period:%Y-%m}; report its usage per day."
            }
        )
    if closed:
        api_key_spending_limits.raise_closed_month(api_key, period, usages)
        return
    if period == api_key.usage_period:
        usages = api_key_spending_limits.raised(api_key.current_usages, usages)
    else:
        api_key_spending_limits.close_month(api_key)
    api_key.current_usages = usages
    api_key.usage_period = period


def _record_days(api_key, daily_usages):
    """Store a key's usage per day, and derive its month figure from the days.

    An agent that switches to daily reporting mid-month must report every day
    of the month so far, as for a resource's daily usage: the days replace the
    month total from then on. The month figure never drops within the month
    all the same, so a month total reported before the first daily amounts
    stays as a floor and a limit it reached does not reopen before the days
    catch up. The figure is not billed, so a day corrected downwards counting
    until the month turns errs on the side of the limit.
    """
    api_key_spending_limits.record_days(api_key, daily_usages)
    months = {item["date"].replace(day=1) for item in daily_usages}
    latest = max(months)
    if not api_key.usage_period or latest > api_key.usage_period:
        api_key_spending_limits.close_month(api_key)
        api_key.current_usages = {}
        api_key.usage_period = latest
    # Days of a month before the one the key holds still count for the limits
    # of the periods they fall in; only the latest month's figure is kept.
    if api_key.usage_period in months:
        current = api_key.current_usages or {}
        api_key.current_usages = {
            **current,
            **{
                component_type: max(current.get(component_type, 0), total)
                for component_type, total in api_key_spending_limits.month_from_days(
                    api_key, api_key.usage_period
                ).items()
            },
        }
    # Days of a closed month raise its figure in the history, for the total.
    api_key_spending_limits.count_late_days(
        api_key, {month for month in months if month < api_key.usage_period}
    )


def _move_resume_time(api_key: models.ResourceApiKey, reached: list[dict]) -> None:
    """Keep ``limit_resumes_at`` at the reset of the limits that still hold the key.

    Saved without touching ``modified``, which the agent's sweep reads as the
    time the key entered its current state.
    """
    resumes_at = spending_limits.resumes_at(reached)
    if api_key.limit_resumes_at != resumes_at:
        api_key.limit_resumes_at = resumes_at
        models.ResourceApiKey.objects.filter(pk=api_key.pk).update(
            limit_resumes_at=resumes_at
        )


def record_usage(
    api_key: models.ResourceApiKey,
    usages: dict | None,
    period: datetime.date,
    daily_usages=(),
) -> models.ResourceApiKey:
    """Store a key's usage, and pause or resume it against its limits.

    ``usages``, unless None, is the usage so far in the month ``period``: a
    report for the month the key already holds raises its figure per component,
    and one for a later month replaces it. A report for an earlier month raises
    that month's figure in the usage history, which only a total reads, and one
    older than daily usage may be dated in is refused (``_record_month``).
    ``daily_usages`` are amounts per UTC date; a date reported again
    replaces its amount, and the month figure of a component with daily amounts
    is their sum. The key's estimated cost is recomputed from the month figure
    at the plan's current prices (``api_key_cost``).

    Accepted in any state, a deleted key's included: its usage up to the
    deletion still counts. The report leaves ``modified`` alone, which the
    agent's sweep reads as the time the key entered its current state.
    """
    with transaction.atomic():
        api_key = _lock(api_key)
        estimated_period = api_key.usage_period
        if usages is not None:
            _record_month(api_key, usages, period, daily_usages)
        if daily_usages:
            _record_days(api_key, daily_usages)
        models.ResourceApiKey.objects.filter(pk=api_key.pk).update(
            current_usages=api_key.current_usages,
            usage_period=api_key.usage_period,
            usage_history=api_key.usage_history,
        )
        reached = api_key_spending_limits.reached_limits(api_key)
        if reached:
            api_key = _pause_if_over_limit(api_key, reached)
        else:
            api_key = resume_if_under_limit(api_key)
        _store_estimated_cost(api_key, estimated_period)
    return api_key


def _store_estimated_cost(
    api_key: models.ResourceApiKey, estimated_period: datetime.date | None
) -> None:
    """Recompute the key's estimated cost, without putting its usage at stake.

    The estimate is only shown; the usage and the limit pause are what is
    enforced. It runs last and in a savepoint, so a cost the field cannot hold,
    which the database refuses, or a price that cannot be read rolls back the
    estimate alone. The key keeps the last one stored while it is for the same
    month (``estimated_period``, the month the key held before the report); a
    report that moved it to a new month zeroes it instead, so the last month's
    cost is not shown as this one's.
    """
    try:
        with transaction.atomic():
            estimated_cost = api_key_cost.estimate(api_key)
            models.ResourceApiKey.objects.filter(pk=api_key.pk).update(
                estimated_cost=estimated_cost
            )
    except Exception:
        logger.exception(
            "Could not store the estimated cost of API key %s", api_key.uuid
        )
        if api_key.usage_period == estimated_period:
            return
        estimated_cost = Decimal(0)
        models.ResourceApiKey.objects.filter(pk=api_key.pk).update(
            estimated_cost=estimated_cost
        )
    api_key.estimated_cost = estimated_cost


def _pause_if_over_limit(
    api_key: models.ResourceApiKey, reached: list[dict] | None = None
) -> models.ResourceApiKey:
    """Pause a settled key whose usage has reached one of its limits.

    Called with the key locked, and with the limits it has reached when the
    caller already has them. Only a settled key of a live resource: a command
    in flight is left to finish, and whatever settles it checks again — the
    next usage report, or the agent's acknowledgement, so a key that reached
    its limit while a rotation was in flight cannot settle unpaused.
    """
    if reached is None:
        reached = api_key_spending_limits.reached_limits(api_key)
    if (
        reached
        and api_key.is_managed
        and api_key.state == States.OK
        and not api_key.pending_action
        and is_resource_live(api_key.resource)
    ):
        api_key = issue_command(
            api_key,
            Actions.PAUSE,
            reason=f"Its usage reached the {spending_limits.describe(reached)}.",
            paused_by_limit=True,
            limit_resumes_at=spending_limits.resumes_at(reached),
            limit_pause_retries=0,
        )
    elif reached and api_key.paused_by_limit:
        # A longer limit reached since the pause holds the key past the
        # reset of the one that paused it.
        _move_resume_time(api_key, reached)
    return api_key


def resume_if_under_limit(api_key: models.ResourceApiKey) -> models.ResourceApiKey:
    """Resume a key Waldur paused for its limit once its usage is under it again.

    That happens when the period of every reached limit resets, or when a limit
    is raised or removed. A key paused by a person is left alone, and so is one
    with a command in flight: the pause has to have settled first. A key still
    over a limit gets the time that limit resets as its ``limit_resumes_at``.
    So is a key whose resource is restricted for its own spending limits: the
    resource's usage is over its limit, so none of its keys may spend, and the
    key resumes once the resource's restriction lifts.
    """
    with transaction.atomic():
        api_key = _lock(api_key)
        if (
            api_key.state == States.PAUSED
            and api_key.paused_by_limit
            and not api_key.pending_action
            and is_resource_live(api_key.resource)
            and not is_resource_restricted(api_key.resource)
        ):
            reached = api_key_spending_limits.reached_limits(api_key)
            if reached:
                _move_resume_time(api_key, reached)
            else:
                api_key = issue_command(
                    api_key,
                    Actions.RESUME,
                    reason="Its usage is under its limit again.",
                )
    return api_key


def resume_keys_under_limit(reset_only=False) -> None:
    """Resume every key paused for its limit whose usage is under it again.

    A usage report resumes such a key on its own, but when a period resets no
    report may come for a while: this catches the reset. ``reset_only`` checks
    only the keys whose ``limit_resumes_at`` has passed. Keys of a resource
    restricted for its own spending limits wait for that to lift.
    """
    keys = models.ResourceApiKey.objects.filter(
        state=States.PAUSED,
        paused_by_limit=True,
        pending_action="",
        resource__usage_limit_restriction="",
    )
    if reset_only:
        keys = keys.filter(limit_resumes_at__lte=timezone.now())
    for api_key in keys:
        # One key failing to resume must not keep the others paused.
        try:
            resume_if_under_limit(api_key)
        except Exception:
            logger.exception(
                "Could not resume API key %s under its limit", api_key.uuid
            )


# A failed limit pause is issued again after this long, then after twice as
# long each time it fails again, up to the cap: a backend that stays down is
# tried a few times an hour at first and four times a day after a day or so.
LIMIT_PAUSE_RETRY_DELAY = datetime.timedelta(minutes=5)
LIMIT_PAUSE_RETRY_MAX_DELAY = datetime.timedelta(hours=6)


def limit_pause_retry_delay(retries: int) -> datetime.timedelta:
    """How long after its last failure a limit pause retried ``retries`` times is retried."""
    # Capped before multiplying: 2 ** retries grows without bound.
    if retries >= 7:
        return LIMIT_PAUSE_RETRY_MAX_DELAY
    return min(LIMIT_PAUSE_RETRY_DELAY * 2**retries, LIMIT_PAUSE_RETRY_MAX_DELAY)


def retry_failed_limit_pauses() -> None:
    """Issue again every limit pause the agent failed to carry out.

    Such a key is Erred with the pause as its failed command, and still live at
    the backend: neither a usage report nor the resume tasks touch an Erred
    key, so without this it keeps being served until someone presses Retry.
    A key that is no longer over its limit is left for a person to settle.

    Each retry waits ``limit_pause_retry_delay`` after the last failure, which
    the key's ``modified`` records: 5 minutes, then 10, 20 and so on up to 6
    hours. A new automatic pause starts the count again.
    """
    keys = models.ResourceApiKey.objects.filter(
        state=States.ERRED,
        pending_action=Actions.PAUSE,
        paused_by_limit=True,
        resource__offering__plugin_options__enable_api_key_provisioning=True,
        modified__lte=timezone.now() - LIMIT_PAUSE_RETRY_DELAY,
    ).exclude(
        resource__state__in=(ResourceStates.TERMINATING, ResourceStates.TERMINATED)
    )
    for api_key in keys:
        # One key failing must not keep the others live.
        try:
            _retry_limit_pause(api_key)
        except Exception:
            logger.exception(
                "Could not retry the limit pause of API key %s", api_key.uuid
            )


def _retry_limit_pause(api_key: models.ResourceApiKey) -> None:
    with transaction.atomic():
        api_key = _lock(api_key)
        if not (
            api_key.state == States.ERRED
            and api_key.pending_action == Actions.PAUSE
            and api_key.paused_by_limit
            and api_key.is_managed
            and is_resource_live(api_key.resource)
        ):
            return
        # modified is when the agent reported the failure: settling a key
        # saves it, and nothing else writes an Erred key with save().
        retries = api_key.limit_pause_retries
        if timezone.now() - api_key.modified < limit_pause_retry_delay(retries):
            return
        reached = api_key_spending_limits.reached_limits(api_key)
        if not reached:
            return
        issue_command(
            api_key,
            None,
            reason=f"Its pause failed, and its usage is still over the "
            f"{spending_limits.describe(reached)}.",
            limit_resumes_at=spending_limits.resumes_at(reached),
            limit_pause_retries=retries + 1,
        )


def revoke_keys_of_deleted_user(user) -> None:
    """Withdraw the keys assigned to a user whose account is being deleted.

    Deleting the account clears the keys' assignee, which would turn each
    personal key into a shared one: everyone holding RESOURCE.REVEAL_API_KEY
    on the project or its organization could reveal it, while the departed person's copy still works. Called before the
    account is deleted, so every such key is withdrawn first:

    - where the offering manages keys, the key is deleted, as by its managers;
      one not created yet is dropped, and a command in flight gives way to
      the deletion;
    - where it does not, keys cannot be deleted, so the key is rotated: the
      departed person's copy stops working, and the key, now unassigned,
      carries a value nobody has seen;
    - a key that can take neither has its stored value dropped, so that
      nobody reveals it, and is marked ``rotation_due``: one paused, one whose
      last command failed or one with a command in flight is rotated as it
      next settles OK, so a manager resuming it does not bring back the
      departed person's copy. One settled without an acknowledgement, such
      as a key of a resource whose termination failed, is rotated by the
      hourly sweep (``rotate_due_keys``).
    """
    keys = models.ResourceApiKey.objects.filter(user=user).exclude(
        state__in=(States.DELETING, States.DELETED)
    )
    for api_key in keys:
        _revoke_for_deleted_assignee(api_key)


def _revoke_for_deleted_assignee(api_key: models.ResourceApiKey) -> None:
    with transaction.atomic():
        api_key = _lock(api_key)
        try:
            if api_key.is_managed:
                issue_command(
                    api_key,
                    Actions.DELETE,
                    reason=_DEPARTED_ASSIGNEE,
                    supersede=True,
                )
            else:
                issue_command(api_key, Actions.ROTATE, reason=_DEPARTED_ASSIGNEE)
            return
        except (IncorrectStateException, ValidationError) as error:
            logger.warning(
                "API key %s of a deleted user could not be withdrawn (%s); its "
                "stored value is dropped, and it is rotated once it settles.",
                api_key.uuid,
                error,
            )
        # Due until a rotation settles, not merely until one is issued: a
        # rotation in flight, or the one issued as the key settles, may fail.
        models.ResourceApiKey.objects.filter(pk=api_key.pk).update(
            key_ciphertext="", rotation_due=True
        )


def resource_models_changed(
    resource: marketplace_models.Resource,
    before: list[str],
    before_choices: list[str] | None,
) -> None:
    """Send the keys of a resource their new effective model lists.

    ``before`` is what the resource allowed its keys until now, and
    ``before_choices`` what its offering listed. A key whose effective list
    moves gets an ``update`` command. One that cannot take a command now — one
    is in flight, or its last one failed — is marked ``models_outdated`` and
    gets it once it settles, unless a command carrying its settings goes first.
    A paused key's resume carries the list, and a deleted key needs none. Keys
    of an offering without key management take no governed command, so they
    are left alone.
    """
    if not models.ResourceApiKey.is_managed_for(resource) or not is_resource_live(
        resource
    ):
        return
    after = model_lists.resource_models(resource)
    after_choices = model_lists.offered_models(resource.offering)
    if model_lists.same(before, after) and model_lists.same_choices(
        before_choices, after_choices
    ):
        return
    # A paused key is looked at too: _update_models locks it, so a resume
    # racing this change either waits for the new selection or is marked.
    for api_key in resource.api_keys.exclude(
        state__in=(States.DELETING, States.DELETED)
    ):
        if not model_lists.same(
            model_lists.key_models(before, api_key.allowed_models, before_choices),
            model_lists.key_models(after, api_key.allowed_models, after_choices),
        ):
            _update_models(api_key)


def _update_models(api_key: models.ResourceApiKey) -> None:
    with transaction.atomic():
        api_key = _lock(api_key)
        if (
            api_key.state == States.OK
            and not api_key.pending_action
            and api_key.client_id
        ):
            issue_command(
                api_key,
                Actions.UPDATE,
                reason="The resource's models changed.",
            )
        elif api_key.state not in (States.PAUSED, States.DELETING, States.DELETED):
            models.ResourceApiKey.objects.filter(pk=api_key.pk).update(
                models_outdated=True
            )


def offering_models_changed(
    offering: marketplace_models.Offering,
    plugin_options: dict | None,
    resource_options: dict | None,
) -> None:
    """Send an offering's keys their models after its settings changed them.

    ``plugin_options`` and ``resource_options`` are the offering's settings
    before the change: key management turned on, the models option becoming or
    stopping being a multiple choice, or models added to or removed from its
    choices. Each resource is locked while its keys are compared, so a key
    reported or a selection saved meanwhile reads the offering as saved. The
    resources are looked at one at a time, each in its own transaction, so one
    that fails leaves the others to be compared; its keys are marked
    ``models_outdated`` for the hourly sweep to update.

    Without key management nothing narrowed a key's list, so a key is taken to
    hold its own list as stored, a model the offering stopped listing included.
    """
    before_choices = (
        model_lists.offered(resource_options)
        if (plugin_options or {}).get("enable_api_key_provisioning")
        else None
    )
    resource_ids = (
        marketplace_models.Resource.objects.filter(offering=offering)
        .exclude(state__in=(ResourceStates.TERMINATING, ResourceStates.TERMINATED))
        .values_list("pk", flat=True)
    )
    for resource_id in resource_ids:
        # One resource failing must not leave the others' keys unsent.
        try:
            _offering_models_changed_for(
                resource_id, offering, plugin_options, resource_options, before_choices
            )
        except Exception:
            logger.exception(
                "Could not update the models of resource %s's API keys after "
                "offering %s changed them",
                resource_id,
                offering.uuid,
            )
            _mark_resource_keys_outdated(resource_id)


def _mark_resource_keys_outdated(resource_id: int) -> None:
    """Leave a resource's keys to the hourly sweep after comparing them failed.

    The sweep sends a marked key the models it may use under the offering as it
    is then, so a key whose models did not change gets at most a redundant
    update, and one whose models did is not left on a model it lost.
    """
    try:
        with transaction.atomic():
            models.ResourceApiKey.objects.filter(resource_id=resource_id).exclude(
                state__in=(States.PAUSED, States.DELETING, States.DELETED)
            ).update(models_outdated=True)
    except Exception:
        logger.exception(
            "Could not mark the API keys of resource %s as having outdated models",
            resource_id,
        )


def _offering_models_changed_for(
    resource_id: int,
    offering: marketplace_models.Offering,
    plugin_options: dict | None,
    resource_options: dict | None,
    before_choices: list[str] | None,
) -> None:
    with transaction.atomic():
        resource = (
            marketplace_models.Resource.objects.select_for_update()
            .filter(pk=resource_id)
            .first()
        )
        if resource is None:
            return
        # The offering as it was loaded, without a query per resource.
        resource.offering = offering
        before = model_lists.allowed(plugin_options, resource_options, resource.options)
        resource_models_changed(resource, before, before_choices)


def rotate_due_keys() -> None:
    """Rotate every settled key still marked ``rotation_due``.

    A key is rotated as it settles; this catches the ones that are settled
    without an acknowledgement, such as a key whose resource was being
    terminated when its assignee's account was deleted and whose termination
    then failed, leaving the resource live and the departed person's copy
    working. A rotation is not governed, so keys of offerings without key
    management are rotated too.
    """
    for api_key in models.ResourceApiKey.objects.filter(
        rotation_due=True, state=States.OK, pending_action=""
    ).exclude(
        resource__state__in=(ResourceStates.TERMINATING, ResourceStates.TERMINATED)
    ):
        # One key failing must not keep the others due.
        try:
            with transaction.atomic():
                _rotate_if_due(_lock(api_key))
        except Exception:
            logger.exception("Could not rotate API key %s", api_key.uuid)


def send_outdated_keys_models() -> None:
    """Send every settled key marked ``models_outdated`` its models.

    A key is marked when it could not take an update, and is sent one as it
    settles; this catches the ones nothing settles, such as keys an upgrade
    found applied wider than their resource allows. Keys on an offering
    without key management stay marked, but are left alone until it is
    turned on again.
    """
    for api_key in models.ResourceApiKey.objects.filter(
        models_outdated=True,
        state=States.OK,
        pending_action="",
        resource__offering__plugin_options__enable_api_key_provisioning=True,
    ):
        # One key failing must not keep the others outdated.
        try:
            send_outdated_models(api_key)
        except Exception:
            logger.exception("Could not send API key %s its models", api_key.uuid)


def send_outdated_models(api_key: models.ResourceApiKey) -> models.ResourceApiKey:
    """Send a key that has just settled the models its resource changed meanwhile."""
    if not api_key.models_outdated:
        return api_key
    with transaction.atomic():
        api_key = _lock(api_key)
        if (
            api_key.models_outdated
            and api_key.state == States.OK
            and not api_key.pending_action
            and api_key.client_id
            and is_resource_live(api_key.resource)
            and api_key.is_managed
        ):
            api_key = issue_command(
                api_key,
                Actions.UPDATE,
                reason="The resource's models changed.",
            )
    return api_key
