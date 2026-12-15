"""Provider account and offering user commands.

Transactional functions that own state-changing operations on
``OfferingUser``, ``ServiceProviderAccount`` and ``CourseAccount``. Views and
serializers check permissions and parse requests, then delegate here; each
command takes its row locks, re-checks state invariants under the lock,
persists the change, and emits the audit event.

Locks
    Commands on an ``OfferingUser`` lock only the ``OfferingUser`` row via
    ``select_for_update(of=("self",))`` (never the nullable joined
    ``service_provider_account`` side of the outer join). Across models,
    commands follow the strict lock hierarchy
    ``ServiceProvider -> PosixIdPool -> ServiceProviderAccount -> OfferingUser``
    (ordered by PK within each table): ``update_provider_account`` locks
    ``ServiceProvider`` before ``ServiceProviderAccount`` when renaming;
    ``set_posix_attributes`` and ``set_provider_username`` lock candidate
    ``PosixIdPool`` rows before any ``ServiceProviderAccount`` or
    ``OfferingUser`` row; and parent ``ServiceProviderAccount`` rows are always
    locked before backed ``OfferingUser`` rows so concurrent writes cannot
    deadlock.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, cast

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils.translation import gettext_lazy as _
from django_fsm import TransitionNotAllowed
from rest_framework import exceptions as rf_exceptions

from waldur_core.core import encryption
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.models import User
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.structure import models as structure_models
from waldur_core.structure.enums import ProjectKind
from waldur_core.structure.managers import get_connected_projects
from waldur_mastermind.marketplace import utils as marketplace_utils
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.accounts import tasks as accounts_tasks
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.accounts.options import OfferingUserPluginOptions
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    CourseAccountState,
    OfferingStates,
    OfferingUserRuntimeStates,
    OfferingUserStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.posix import ids as posix_ids
from waldur_mastermind.marketplace.posix import maintenance as posix_maintenance
from waldur_mastermind.marketplace.posix import models as posix_models
from waldur_mastermind.marketplace.resources import models as resources_models

logger = logging.getLogger(__name__)

OFFERING_USER_MUTABLE_FIELDS: Final[frozenset[str]] = frozenset({"username"})
PROVIDER_ACCOUNT_MUTABLE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "username",
        "runtime_state",
        "service_provider_comment",
        "service_provider_comment_url",
    }
)

BEGIN_CREATING_VALID_STATES: Final[tuple[int, ...]] = (
    OfferingUserStates.CREATION_REQUESTED,
    OfferingUserStates.ERROR_CREATING,
)
PENDING_ADDITIONAL_VALIDATION_VALID_STATES: Final[tuple[int, ...]] = (
    OfferingUserStates.CREATING,
    OfferingUserStates.ERROR_CREATING,
    OfferingUserStates.PENDING_ACCOUNT_LINKING,
)
PENDING_ACCOUNT_LINKING_VALID_STATES: Final[tuple[int, ...]] = (
    OfferingUserStates.CREATING,
    OfferingUserStates.ERROR_CREATING,
    OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
)
VALIDATION_COMPLETE_VALID_STATES: Final[tuple[int, ...]] = (
    OfferingUserStates.PENDING_ACCOUNT_LINKING,
    OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
)
MARK_OK_VALID_STATES: Final[tuple[int, ...]] = (
    OfferingUserStates.CREATION_REQUESTED,
    OfferingUserStates.CREATING,
    OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
    OfferingUserStates.PENDING_ACCOUNT_LINKING,
    OfferingUserStates.ERROR_CREATING,
    OfferingUserStates.ERROR_DELETING,
)
ERROR_CREATING_VALID_STATES: Final[tuple[int, ...]] = (
    OfferingUserStates.CREATION_REQUESTED,
    OfferingUserStates.CREATING,
    OfferingUserStates.PENDING_ACCOUNT_LINKING,
    OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
)
ERROR_DELETING_VALID_STATES: Final[tuple[int, ...]] = (
    OfferingUserStates.DELETION_REQUESTED,
    OfferingUserStates.DELETING,
)
REQUEST_DELETION_VALID_STATES: Final[tuple[int, ...]] = (OfferingUserStates.OK,)
BEGIN_DELETING_VALID_STATES: Final[tuple[int, ...]] = (
    OfferingUserStates.DELETION_REQUESTED,
    OfferingUserStates.ERROR_DELETING,
)
ACKNOWLEDGE_DELETION_VALID_STATES: Final[tuple[int, ...]] = (
    OfferingUserStates.DELETING,
)


class _UnsetType:
    """Sentinel distinguishing an omitted optional argument from ``None``."""


_UNSET: Final = _UnsetType()

type MaybeUnset[T] = T | _UnsetType


@dataclass(frozen=True)
class PosixAttributesResult:
    """Persisted POSIX identifiers and non-fatal advisories from an override."""

    uidnumber: int | None
    primarygroup: int | None
    warnings: list[str]


def _actor_label(actor: User | None) -> str:
    return actor.username if actor is not None else "system"


def _actor_uuid_hex(actor: User | None) -> str | None:
    actor_uuid = getattr(actor, "uuid", None)
    return actor_uuid.hex if actor_uuid is not None else None


def _lock_offering_user(
    offering_user: accounts_models.OfferingUser,
) -> accounts_models.OfferingUser:
    # of=("self",) is required because service_provider_account is nullable:
    # PostgreSQL rejects FOR UPDATE on the nullable side of a LEFT OUTER JOIN.
    return (
        accounts_models.OfferingUser.objects.select_for_update(of=("self",))
        .select_related(
            "offering", "offering__customer", "user", "service_provider_account"
        )
        .get(pk=offering_user.pk)
    )


def _lock_provider_account(
    account_pk: int,
) -> accounts_models.ServiceProviderAccount:
    return (
        accounts_models.ServiceProviderAccount.objects.select_for_update(of=("self",))
        .select_related("service_provider", "user")
        .get(pk=account_pk)
    )


def refuse_deletion_ack_on_live_account(
    offering_user: accounts_models.OfferingUser,
) -> None:
    """Refuse a deletion acknowledgement for an account that is already live again.

    The member may regain access while the provider is still tearing the
    account down: the row is restored to ``OK``, and the provider's
    ``set_deleting`` / ``set_deleted`` / ``set_error_deleting`` then arrives
    for a deletion that no longer stands. A 409 conflict tells the provider to
    re-read the account and keep it enabled rather than remove it.
    """
    if offering_user.state == OfferingUserStates.OK:
        raise IncorrectStateException(
            _(
                "The account was restored after its deletion was requested and is "
                "live again; the deletion no longer stands. Re-read the account "
                "and keep it enabled."
            )
        )


def check_offering_user_state_transition(
    offering_user: accounts_models.OfferingUser,
    valid_states: Collection[int],
    target_state_name: str,
    *,
    refuse_live_deletion_ack: bool = False,
) -> None:
    """Verify ``offering_user`` may move to ``target_state_name``."""
    if refuse_live_deletion_ack:
        refuse_deletion_ack_on_live_account(offering_user)
    if offering_user.state not in valid_states:
        states_names = dict(OfferingUserStates.CHOICES)
        current_state_name = str(
            states_names.get(offering_user.state, offering_user.state)
        )
        valid_states_names = [str(states_names[state]) for state in valid_states]
        raise rf_exceptions.ValidationError(
            {
                "detail": (
                    f"Cannot transition to {target_state_name} from current state: "
                    f"{current_state_name}. "
                    f"Valid states for operation: {', '.join(valid_states_names)}."
                )
            }
        )


def check_offering_username_generation_policy(
    offering: catalog_models.Offering,
) -> None:
    """Refuse refreshing generated usernames when the provider assigns them."""
    service_provider_policy = (
        marketplace_utils.UsernameGenerationPolicy.SERVICE_PROVIDER.value
    )
    if (
        offering.resolve_account_setting("username_generation_policy")
        == service_provider_policy
    ):
        raise rf_exceptions.ValidationError(
            _("Invalid generation policy service_provider_policy %s")
            % service_provider_policy
        )


def _is_custom_home_dir(
    current_home: Any,
    *,
    prefix: str,
    username: str | None,
) -> bool:
    """Whether ``current_home`` is an explicit operator override rather than derived."""
    return current_home not in (None, "", f"{prefix}{username}")


def _derive_home_dir_on_username_change(
    backend_metadata: dict[str, Any] | None,
    *,
    prefix: str,
    old_username: str | None,
    new_username: str | None,
) -> dict[str, Any] | None:
    """Return updated ``backend_metadata`` if ``homeDir`` should follow ``new_username``.

    Returns ``None`` when no change is needed (either ``new_username`` is empty
    or an operator explicitly pinned a custom ``homeDir``).
    """
    metadata = dict(backend_metadata or {})
    current_home = metadata.get("homeDir")
    if new_username and not _is_custom_home_dir(
        current_home, prefix=prefix, username=old_username
    ):
        metadata["homeDir"] = f"{prefix}{new_username}"
        return metadata
    return None


def _validate_mutable_fields(
    updates: Mapping[str, Any],
    allowed: frozenset[str],
) -> None:
    invalid = sorted(set(updates) - allowed)
    if invalid:
        raise rf_exceptions.ValidationError(
            {
                field: _("Field '%(field)s' cannot be modified directly.")
                % {"field": field}
                for field in invalid
            }
        )


def _offering_user_scopes(
    offering_user: accounts_models.OfferingUser,
) -> list[Any]:
    return [offering_user.offering, offering_user.offering.customer]


def _transition_offering_user(
    *,
    offering_user: accounts_models.OfferingUser,
    valid_states: Collection[int],
    target_state_name: str,
    transition_fn: Callable[[accounts_models.OfferingUser], None],
    update_fields: list[str],
    event_message_template: str,
    refuse_live_deletion_ack: bool = False,
    cascade_provider_account_deletion: bool = False,
    log_message: str | None = None,
    log_level: int = logging.INFO,
    actor: User | None = None,
) -> accounts_models.OfferingUser:
    """Lock ``offering_user``, validate and apply a state transition, and log."""
    with transaction.atomic():
        locked = _lock_offering_user(offering_user)
        check_offering_user_state_transition(
            locked,
            valid_states,
            target_state_name,
            refuse_live_deletion_ack=refuse_live_deletion_ack,
        )
        try:
            transition_fn(locked)
        except TransitionNotAllowed as exc:
            states_names = dict(OfferingUserStates.CHOICES)
            current_state_name = str(states_names.get(locked.state, locked.state))
            raise rf_exceptions.ValidationError(
                {
                    "detail": (
                        f"Cannot transition to {target_state_name} from current state: "
                        f"{current_state_name}."
                    )
                }
            ) from exc
        locked.save(update_fields=update_fields)

    if cascade_provider_account_deletion and locked.is_provider_backed:
        # The provider account outlives its offering associations, so
        # releasing it is a second stage that only runs once nothing live
        # still reads through it. It runs after the transition has committed:
        # it decides from the states of the account's other offering users, and
        # inside this transaction two concurrent acknowledgements of an
        # account's last two offering users would each still see the other one
        # deleting, so neither would complete the account.
        provider_account = locked.service_provider_account
        accounts_tasks.request_provider_account_deletion_for_user(
            locked.user,
            account_id=provider_account.pk if provider_account is not None else None,
        )

    def _emit_audit_and_log() -> None:
        event_logger.emit(
            event_message_template.format(
                user=event_logger.literal(locked.user),
                offering=event_logger.literal(locked.offering.name),
            ),
            event_type=EventType.MARKETPLACE_OFFERING_USER_UPDATED,
            event_context={"offering_user": locked},
            scopes=_offering_user_scopes(locked),
        )
        if log_message is not None:
            logger.log(
                log_level,
                log_message,
                locked.user.username,
                locked.offering.name,
                _actor_label(actor),
            )

    transaction.on_commit(_emit_audit_and_log)
    return locked


def create_offering_user(
    *,
    user: User,
    offering: catalog_models.Offering,
    username: str | None = None,
) -> accounts_models.OfferingUser:
    """Create an ``OfferingUser`` through the provider-scope-aware creator."""
    if not OfferingUserPluginOptions.of(
        offering
    ).service_provider_can_create_offering_user:
        raise rf_exceptions.ValidationError(
            _("It is not allowed to create users for current offering.")
        )

    with transaction.atomic():
        # Through the shared creator, so an offering in provider scope gets a
        # backed account here too. Creating the row directly would insert an
        # unbacked one, which is the divergence provider scope exists to
        # remove -- and this is the one public route into it.
        instance, created = accounts_utils.create_offering_user(
            user,
            offering,
            username=username,
        )
        if not created:
            raise rf_exceptions.ValidationError(
                _("An account for this user on this offering already exists.")
            )

    return instance


def update_offering_user(
    *,
    offering_user: accounts_models.OfferingUser,
    updates: Mapping[str, Any],
) -> accounts_models.OfferingUser:
    """Apply validated field updates to an ``OfferingUser`` atomically.

    When ``username`` changes, re-derives ``backend_metadata['homeDir']``
    unless POSIX accounts are disabled or an explicit per-user override was pinned.
    """
    _validate_mutable_fields(updates, OFFERING_USER_MUTABLE_FIELDS)
    with transaction.atomic():
        locked = _lock_offering_user(offering_user)
        if (
            locked.is_provider_backed
            and locked.service_provider_account is not None
            and "username" in updates
        ):
            raise rf_exceptions.ValidationError(
                {
                    "username": _(
                        "This account is owned by the service provider account "
                        "%(uuid)s. Change it there instead; every offering "
                        "account of this user at the provider follows it."
                    )
                    % {"uuid": locked.service_provider_account.uuid.hex}
                }
            )
        old_username = locked.username
        for attr, value in updates.items():
            setattr(locked, attr, value)

        new_username = locked.username
        if (
            "username" in updates
            and old_username != new_username
            and (locked.offering.plugin_options or {}).get("enable_posix_account", True)
        ):
            # Under the service_provider username policy the account is
            # materialized before a username exists and therefore carries no
            # homeDir at all, so derive it once the provider assigns one.
            prefix = locked.offering.resolve_account_setting("homedir_prefix", "/home/")
            updated_metadata = _derive_home_dir_on_username_change(
                locked.backend_metadata,
                prefix=prefix,
                old_username=old_username,
                new_username=new_username,
            )
            if updated_metadata is not None:
                locked.backend_metadata = updated_metadata

        locked.save()

    return locked


def update_provider_account(
    *,
    account: accounts_models.ServiceProviderAccount,
    updates: Mapping[str, Any],
    actor: User | None = None,
) -> accounts_models.ServiceProviderAccount:
    """Apply validated field updates to a ``ServiceProviderAccount`` and propagate."""
    _validate_mutable_fields(updates, PROVIDER_ACCOUNT_MUTABLE_FIELDS)
    with transaction.atomic():
        if "username" in updates and updates["username"] != account.username:
            # Lock the ServiceProvider before ServiceProviderAccount so concurrent
            # renames at the same provider serialize and respect case-insensitive
            # uniqueness (ServiceProvider -> ServiceProviderAccount -> OfferingUser).
            catalog_models.ServiceProvider.objects.select_for_update(of=("self",)).get(
                pk=getattr(account, "service_provider_id")
            )
        locked = _lock_provider_account(account.pk)
        old_username = locked.username

        if "username" in updates:
            proposed_username = updates["username"]
            if proposed_username and proposed_username != old_username:
                taken = (
                    accounts_models.ServiceProviderAccount.objects.filter(
                        service_provider=locked.service_provider,
                        username__iexact=proposed_username,
                    )
                    .exclude(pk=locked.pk)
                    .exists()
                )
                if taken:
                    raise rf_exceptions.ValidationError(
                        {
                            "username": _(
                                "Another account at this service provider already has this username."
                            )
                        }
                    )

        for attr, value in updates.items():
            setattr(locked, attr, value)

        new_username = locked.username
        username_changed = "username" in updates and old_username != new_username
        if username_changed:
            # Home directory is derived from the username, so re-derive it unless
            # an operator pinned an explicit one. Same rule as OfferingUser updates.
            prefix = (locked.service_provider.account_options or {}).get(
                "homedir_prefix"
            ) or catalog_models.Offering.ACCOUNT_SETTING_DEFAULTS["homedir_prefix"]
            updated_metadata = _derive_home_dir_on_username_change(
                locked.backend_metadata,
                prefix=prefix,
                old_username=old_username,
                new_username=new_username,
            )
            if updated_metadata is not None:
                locked.backend_metadata = updated_metadata

        try:
            with transaction.atomic():
                locked.save()
        except IntegrityError as exc:
            raise rf_exceptions.ValidationError(
                {
                    "username": _(
                        "Another account at this service provider already has this username."
                    )
                }
            ) from exc

        if username_changed:
            logger.info(
                "ServiceProviderAccount username update: uuid=%s provider_uuid=%s "
                "old_username=%r new_username=%r source_user_uuid=%s",
                locked.uuid.hex,
                locked.service_provider.uuid.hex,
                old_username,
                new_username,
                _actor_uuid_hex(actor),
            )

        # The backed offering users cache these values for filtering and ordering,
        # so they have to follow the parent rather than drift from it.
        accounts_utils.propagate_provider_account(locked)

    return locked


def set_posix_attributes(
    *,
    offering_user: accounts_models.OfferingUser,
    login_shell: MaybeUnset[str] = _UNSET,
    home_directory: MaybeUnset[str] = _UNSET,
    uidnumber: int | None = None,
    primarygroup: int | None = None,
) -> PosixAttributesResult:
    """Override POSIX attributes for an offering user atomically.

    Updates ``loginShell`` / ``homeDir`` in ``backend_metadata`` and pins UID
    and/or primary GID in the offering's resolved POSIX ID pool. All-or-nothing:
    a conflict on the second identifier rolls back the change made for the
    first.
    """
    warnings: list[str] = []
    shared_changes: list[Any] = []
    pinned_namespaces: list[str] = []
    posix_id_overrides: tuple[tuple[str, int | None, str, str], ...] = (
        ("uidnumber", uidnumber, posix_ids.UID, "UID"),
        ("primarygroup", primarygroup, posix_ids.GID, "primary GID"),
    )

    with transaction.atomic():
        offering_id: int = getattr(offering_user, "offering_id")
        user_id: int = getattr(offering_user, "user_id")
        parent_pk: int | None = getattr(
            offering_user, "service_provider_account_id", None
        )

        offering_customer_ids = catalog_models.Offering.objects.filter(
            pk=offering_id
        ).values("customer_id")

        # Follow global lock order: PosixIdPool -> ServiceProviderAccount -> OfferingUser.
        # Pre-locking candidate pools before OfferingUser serializes concurrent
        # POSIX pins on sibling offerings of the same user so project_shared_values
        # cannot deadlock with another pin or set_provider_username.
        if uidnumber is not None or primarygroup is not None:
            list(
                posix_models.PosixIdPool.objects.select_for_update(of=("self",))
                .filter(
                    Q(offering_id=offering_id)
                    | Q(service_provider__customer_id__in=offering_customer_ids)
                )
                .order_by("pk")
            )

        # Lock any candidate ServiceProviderAccount before OfferingUser so the
        # parent-first lock order holds even if offering_user was stale and
        # concurrently adopted (and so any backed sibling updated by
        # project_shared_values already has its parent locked).
        parent_filter = Q(
            service_provider__customer_id__in=offering_customer_ids,
            user_id=user_id,
        )
        if parent_pk is not None:
            parent_filter |= Q(pk=parent_pk)
        locked_parents = {
            account.pk: account
            for account in accounts_models.ServiceProviderAccount.objects.select_for_update(
                of=("self",)
            )
            .select_related("service_provider", "user")
            .filter(parent_filter)
            .order_by("pk")
        }
        locked = _lock_offering_user(offering_user)
        if locked.state == OfferingUserStates.DELETED:
            raise IncorrectStateException(
                _("Cannot update POSIX attributes for a deleted offering user.")
            )
        locked_parent = locked.service_provider_account
        parent = (
            locked_parents.get(locked_parent.pk) if locked_parent is not None else None
        )
        if locked.is_provider_backed and locked_parent is not None and parent is None:
            parent = _lock_provider_account(locked_parent.pk)

        base_metadata = (
            parent.backend_metadata
            if locked.is_provider_backed and parent is not None
            else locked.backend_metadata
        )
        backend_metadata: dict[str, Any] = dict(base_metadata or {})
        if not isinstance(login_shell, _UnsetType):
            backend_metadata["loginShell"] = login_shell
        if not isinstance(home_directory, _UnsetType):
            backend_metadata["homeDir"] = home_directory

        for field, value, namespace, label in posix_id_overrides:
            if value is None:
                continue
            try:
                posix_ids.set_value(locked, namespace, value, locked.offering)
            except posix_ids.PosixIdValueConflict:
                raise rf_exceptions.ValidationError(
                    {
                        field: _("%(value)s is already allocated to another account.")
                        % {"value": value}
                    }
                )
            except DjangoValidationError as exc:
                raise rf_exceptions.ValidationError({field: exc.messages[0]})
            backend_metadata[field] = value
            warnings.extend(posix_ids.posix_value_advisories(label, value))
            pinned_namespaces.append(namespace)

        # On a backed account these columns are a cache of the provider
        # account, which owns them: the parent is written first and pushed
        # back down. Writing the child first would diverge it from its
        # parent, which the model refuses -- so the write-through below
        # would never have run.
        if locked.is_provider_backed and parent is not None:
            parent.backend_metadata = dict(backend_metadata)
            parent.save(update_fields=["backend_metadata"])
            accounts_utils.propagate_provider_account(parent)
            locked.refresh_from_db()
        else:
            locked.backend_metadata = backend_metadata
            locked.save(update_fields=["backend_metadata"])

        if pinned_namespaces:
            # The pin lands on the user's identity in the pool, which every
            # account of theirs on an offering resolving there shares. Push
            # the new value into those accounts' projections too, or the
            # ledger and their directory entries drift apart.
            pool = posix_ids.resolve(locked.offering)
            shared_changes = posix_maintenance.project_shared_values(locked, pool)

    if shared_changes:
        transaction.on_commit(
            lambda: posix_maintenance.emit_change_events(shared_changes)
        )

    return PosixAttributesResult(
        uidnumber=backend_metadata.get("uidnumber"),
        primarygroup=backend_metadata.get("primarygroup"),
        warnings=warnings,
    )


def set_offering_user_restricted(
    *,
    offering_user: accounts_models.OfferingUser,
    is_restricted: bool,
) -> accounts_models.OfferingUser:
    """Mark an offering user as restricted or unrestricted."""
    with transaction.atomic():
        locked = _lock_offering_user(offering_user)
        if locked.is_restricted == is_restricted:
            return locked
        locked.is_restricted = is_restricted
        locked.save(update_fields=["is_restricted"])

    transaction.on_commit(
        lambda: event_logger.emit(
            f"Restriction status for user {event_logger.literal(locked.user)} in offering "
            f"{event_logger.literal(locked.offering.name)} has been set to {event_logger.literal(locked.is_restricted)}.",
            event_type=EventType.MARKETPLACE_OFFERING_USER_RESTRICTION_UPDATED,
            event_context={"offering_user": locked},
            scopes=_offering_user_scopes(locked),
        )
    )
    return locked


def begin_creating_offering_user(
    *,
    offering_user: accounts_models.OfferingUser,
) -> accounts_models.OfferingUser:
    """Transition an offering user from Requested or Error Creating to Creating."""
    return _transition_offering_user(
        offering_user=offering_user,
        valid_states=BEGIN_CREATING_VALID_STATES,
        target_state_name="CREATING",
        transition_fn=lambda ou: ou.begin_creating(),
        update_fields=["state"],
        event_message_template=(
            "User {user} in offering {offering} creation has begun."
        ),
    )


def set_offering_user_pending_additional_validation(
    *,
    offering_user: accounts_models.OfferingUser,
    comment: str | None = None,
    comment_url: str | None = None,
) -> accounts_models.OfferingUser:
    """Transition an offering user to Pending Additional Validation."""
    return _transition_offering_user(
        offering_user=offering_user,
        valid_states=PENDING_ADDITIONAL_VALIDATION_VALID_STATES,
        target_state_name="PENDING_ADDITIONAL_VALIDATION",
        transition_fn=lambda ou: ou.set_pending_additional_validation(
            comment=comment, comment_url=comment_url
        ),
        update_fields=[
            "state",
            "service_provider_comment",
            "service_provider_comment_url",
        ],
        event_message_template=(
            "User {user} in offering {offering} set to pending additional validation."
        ),
    )


def set_offering_user_pending_account_linking(
    *,
    offering_user: accounts_models.OfferingUser,
    comment: str | None = None,
    comment_url: str | None = None,
) -> accounts_models.OfferingUser:
    """Transition an offering user to Pending Account Linking."""
    return _transition_offering_user(
        offering_user=offering_user,
        valid_states=PENDING_ACCOUNT_LINKING_VALID_STATES,
        target_state_name="PENDING_ACCOUNT_LINKING",
        transition_fn=lambda ou: ou.set_pending_account_linking(
            comment=comment, comment_url=comment_url
        ),
        update_fields=[
            "state",
            "service_provider_comment",
            "service_provider_comment_url",
        ],
        event_message_template=(
            "User {user} in offering {offering} set to pending account linking."
        ),
    )


def complete_offering_user_validation(
    *,
    offering_user: accounts_models.OfferingUser,
    actor: User | None = None,
) -> accounts_models.OfferingUser:
    """Transition an offering user from a pending validation state to OK."""
    return _transition_offering_user(
        offering_user=offering_user,
        valid_states=VALIDATION_COMPLETE_VALID_STATES,
        target_state_name="VALIDATION_COMPLETE",
        transition_fn=lambda ou: ou.set_validation_complete(),
        update_fields=[
            "state",
            "service_provider_comment",
            "service_provider_comment_url",
        ],
        event_message_template=(
            "User {user} in offering {offering} validation completed."
        ),
        log_message="User %s in offering %s validation completed by %s.",
        actor=actor,
    )


def mark_offering_user_ok(
    *,
    offering_user: accounts_models.OfferingUser,
    actor: User | None = None,
) -> accounts_models.OfferingUser:
    """Transition an offering user to OK."""
    return _transition_offering_user(
        offering_user=offering_user,
        valid_states=MARK_OK_VALID_STATES,
        target_state_name="OK",
        transition_fn=lambda ou: ou.set_ok(),
        update_fields=["state"],
        event_message_template="User {user} in offering {offering} set to OK.",
        log_message="User %s in offering %s set to OK by %s.",
        actor=actor,
    )


def mark_offering_user_error_creating(
    *,
    offering_user: accounts_models.OfferingUser,
    actor: User | None = None,
) -> accounts_models.OfferingUser:
    """Transition an offering user to Error Creating."""
    return _transition_offering_user(
        offering_user=offering_user,
        valid_states=ERROR_CREATING_VALID_STATES,
        target_state_name="ERROR_CREATING",
        transition_fn=lambda ou: ou.set_error_creating(),
        update_fields=["state"],
        event_message_template=(
            "User {user} in offering {offering} set to error creating state."
        ),
        log_message="User %s in offering %s set to ERROR_CREATING by %s.",
        log_level=logging.WARNING,
        actor=actor,
    )


def mark_offering_user_error_deleting(
    *,
    offering_user: accounts_models.OfferingUser,
    actor: User | None = None,
) -> accounts_models.OfferingUser:
    """Transition an offering user to Error Deleting."""
    return _transition_offering_user(
        offering_user=offering_user,
        valid_states=ERROR_DELETING_VALID_STATES,
        target_state_name="ERROR_DELETING",
        transition_fn=lambda ou: ou.set_error_deleting(),
        update_fields=["state"],
        event_message_template=(
            "User {user} in offering {offering} set to error deleting state."
        ),
        refuse_live_deletion_ack=True,
        log_message="User %s in offering %s set to ERROR_DELETING by %s.",
        log_level=logging.WARNING,
        actor=actor,
    )


def request_offering_user_deletion(
    *,
    offering_user: accounts_models.OfferingUser,
    actor: User | None = None,
) -> accounts_models.OfferingUser:
    """Initiate deletion for an OK offering user and cascade to provider account."""
    return _transition_offering_user(
        offering_user=offering_user,
        valid_states=REQUEST_DELETION_VALID_STATES,
        target_state_name="DELETION_REQUESTED",
        transition_fn=lambda ou: ou.request_deletion(),
        update_fields=["state"],
        event_message_template=(
            "Deletion requested for user {user} in offering {offering}."
        ),
        cascade_provider_account_deletion=True,
        log_message="Deletion requested for user %s in offering %s by %s.",
        actor=actor,
    )


def begin_deleting_offering_user(
    *,
    offering_user: accounts_models.OfferingUser,
    actor: User | None = None,
) -> accounts_models.OfferingUser:
    """Acknowledge start of deletion (transition to Deleting)."""
    return _transition_offering_user(
        offering_user=offering_user,
        valid_states=BEGIN_DELETING_VALID_STATES,
        target_state_name="DELETING",
        transition_fn=lambda ou: ou.set_deleting(),
        update_fields=["state"],
        event_message_template=(
            "User {user} in offering {offering} deletion process started."
        ),
        refuse_live_deletion_ack=True,
        log_message="User %s in offering %s set to DELETING by %s.",
        actor=actor,
    )


def acknowledge_offering_user_deletion(
    *,
    offering_user: accounts_models.OfferingUser,
    actor: User | None = None,
) -> accounts_models.OfferingUser:
    """Acknowledge completed deletion (transition to Deleted) and release provider account."""
    return _transition_offering_user(
        offering_user=offering_user,
        valid_states=ACKNOWLEDGE_DELETION_VALID_STATES,
        target_state_name="DELETED",
        transition_fn=lambda ou: ou.set_deleted(),
        update_fields=["state"],
        event_message_template=(
            "User {user} in offering {offering} marked as deleted."
        ),
        refuse_live_deletion_ack=True,
        cascade_provider_account_deletion=True,
        log_message="User %s in offering %s set to DELETED by %s.",
        actor=actor,
    )


def update_offering_user_comments(
    *,
    offering_user: accounts_models.OfferingUser,
    service_provider_comment: MaybeUnset[str] = _UNSET,
    service_provider_comment_url: MaybeUnset[str] = _UNSET,
    actor: User | None = None,
) -> accounts_models.OfferingUser:
    """Update service provider comment fields on a non-deleted offering user."""
    with transaction.atomic():
        locked = _lock_offering_user(offering_user)
        if locked.state == OfferingUserStates.DELETED:
            raise IncorrectStateException(
                "Cannot update comments for a deleted offering user."
            )
        update_fields: list[str] = []
        if not isinstance(service_provider_comment, _UnsetType):
            locked.service_provider_comment = service_provider_comment
            update_fields.append("service_provider_comment")
        if not isinstance(service_provider_comment_url, _UnsetType):
            locked.service_provider_comment_url = service_provider_comment_url
            update_fields.append("service_provider_comment_url")
        if update_fields:
            locked.save(update_fields=update_fields)

    if update_fields:
        logger.info(
            "Service provider comments updated for user %s in offering %s by %s.",
            locked.user.username,
            locked.offering.name,
            _actor_label(actor),
        )
    return locked


def set_initial_password(
    *,
    offering_user: accounts_models.OfferingUser,
    password: str,
    derived_for: str | None = None,
) -> accounts_models.OfferingUser:
    """Encrypt and store the initial backend password under a row lock.

    Refuses with 409 for a deleted offering user or when ``derived_for`` does
    not match the offering user's current username.
    """
    if not password:
        raise rf_exceptions.ValidationError(
            {"password": _("Password cannot be empty.")}
        )
    ciphertext = encryption.encrypt_value(password)
    # Locked, so a store and a wipe (deletion, username change) on the same
    # row run one after the other rather than interleaved.
    with transaction.atomic():
        locked = _lock_offering_user(offering_user)
        if locked.state == OfferingUserStates.DELETED:
            raise IncorrectStateException(
                "An initial password cannot be stored for a deleted offering user."
            )
        # The agent read the username before sending; if it has changed since,
        # the password is for an account the offering user no longer has.
        if derived_for is not None and derived_for != locked.username:
            raise IncorrectStateException(
                "The offering user's username has changed since the password "
                "was created; it is for another account."
            )
        locked.initial_password_ciphertext = ciphertext
        locked.save(update_fields=["initial_password_ciphertext"])

    transaction.on_commit(
        lambda: event_logger.emit(
            f"Initial password of user {event_logger.literal(locked.user)} "
            f"in offering {event_logger.literal(locked.offering.name)} "
            "has been set.",
            event_type=EventType.MARKETPLACE_OFFERING_USER_INITIAL_PASSWORD_SET,
            event_context={"offering_user": locked},
            scopes=_offering_user_scopes(locked),
        )
    )
    return locked


def clear_initial_password(
    *,
    offering_user: accounts_models.OfferingUser,
) -> bool:
    """Clear the stored initial password if present; returns whether one was cleared."""
    with transaction.atomic():
        locked = _lock_offering_user(offering_user)
        if not locked.initial_password_ciphertext:
            return False
        locked.initial_password_ciphertext = ""
        locked.save(update_fields=["initial_password_ciphertext"])

    transaction.on_commit(
        lambda: event_logger.emit(
            f"Initial password of user {event_logger.literal(locked.user)} "
            f"in offering {event_logger.literal(locked.offering.name)} "
            "has been cleared.",
            event_type=EventType.MARKETPLACE_OFFERING_USER_INITIAL_PASSWORD_CLEARED,
            event_context={"offering_user": locked},
            scopes=_offering_user_scopes(locked),
        )
    )
    return True


def update_offering_user_runtime_state(
    *,
    offering_user: accounts_models.OfferingUser,
    runtime_state: str,
    service_provider_comment: MaybeUnset[str] = _UNSET,
    service_provider_comment_url: MaybeUnset[str] = _UNSET,
    actor: User | None = None,
) -> accounts_models.OfferingUser:
    """Update the operational runtime state and optional provider comment."""
    if runtime_state not in OfferingUserRuntimeStates.VALUES:
        raise rf_exceptions.ValidationError(
            {
                "runtime_state": _("Invalid runtime state '%(state)s'.")
                % {"state": runtime_state}
            }
        )
    with transaction.atomic():
        locked = _lock_offering_user(offering_user)
        if locked.state == OfferingUserStates.DELETED:
            raise rf_exceptions.ValidationError(
                _("Cannot update runtime state of a deleted offering user.")
            )
        locked.runtime_state = runtime_state
        update_fields = ["runtime_state"]
        if not isinstance(service_provider_comment, _UnsetType):
            locked.service_provider_comment = service_provider_comment
            update_fields.append("service_provider_comment")
        if not isinstance(service_provider_comment_url, _UnsetType):
            locked.service_provider_comment_url = service_provider_comment_url
            update_fields.append("service_provider_comment_url")
        locked.save(update_fields=update_fields)

    logger.info(
        "Runtime state for user %s in offering %s set to %s by %s.",
        locked.user.username,
        locked.offering.name,
        locked.runtime_state,
        _actor_label(actor),
    )
    return locked


def create_course_accounts_bulk(
    *,
    project: structure_models.Project,
    course_accounts: Sequence[Mapping[str, Any]],
    owner_username: str,
) -> list[accounts_models.CourseAccount]:
    """Create pending ``CourseAccount`` rows for unseen emails and enqueue provisioning."""
    seen_emails_lower: set[str] = set()
    unique_accounts_data: list[tuple[str, str, str]] = []
    for account_data in course_accounts:
        email = str(account_data["email"]).strip()
        email_lower = email.lower()
        if email_lower not in seen_emails_lower:
            seen_emails_lower.add(email_lower)
            unique_accounts_data.append(
                (email, email_lower, str(account_data.get("description") or ""))
            )

    # Create placeholder CourseAccount records in PENDING state under a
    # project lock so concurrent bulk imports cannot race on existing_emails,
    # then enqueue one Celery task per record on commit.
    created_accounts: list[accounts_models.CourseAccount] = []
    with transaction.atomic():
        locked_project = cast(
            structure_models.Project,
            structure_models.Project.objects.select_for_update().get(pk=project.pk),
        )
        if locked_project.is_removed:
            raise rf_exceptions.ValidationError(
                _("Cannot create course accounts for a deleted project.")
            )
        if locked_project.kind != ProjectKind.COURSE:
            raise rf_exceptions.ValidationError(
                _("Course accounts can only be created for course projects.")
            )
        if locked_project.end_date is None:
            raise rf_exceptions.ValidationError(
                _(
                    "Unable to create a course account for a course project "
                    "%(project)s without an end_date."
                )
                % {"project": locked_project}
            )
        # Skip emails already recorded in Waldur for this project (case-insensitive).
        existing_emails_lower = set(
            accounts_models.CourseAccount.objects.filter(project=locked_project)
            .annotate(email_lower=Lower("email"))
            .filter(email_lower__in=seen_emails_lower)
            .values_list("email_lower", flat=True)
        )
        new_accounts_data = [
            (email, description)
            for email, email_lower, description in unique_accounts_data
            if email_lower not in existing_emails_lower
        ]
        for email, description in new_accounts_data:
            course_account = accounts_models.CourseAccount.objects.create(
                project=locked_project,
                email=email,
                description=description,
                state=CourseAccountState.PENDING,
            )
            created_accounts.append(course_account)
            uuid_hex = course_account.uuid.hex
            transaction.on_commit(
                lambda hex=uuid_hex: accounts_tasks.create_course_account_task.delay(
                    hex, owner_username
                )
            )

    return created_accounts


CLOSABLE_COURSE_ACCOUNT_STATES = (CourseAccountState.OK, CourseAccountState.ERRED)


def request_course_account_closure(
    *,
    course_account: accounts_models.CourseAccount,
) -> accounts_models.CourseAccount:
    """Move a course account to PENDING and enqueue asynchronous backend closure."""
    with transaction.atomic():
        locked = accounts_models.CourseAccount.objects.select_for_update(
            of=("self",)
        ).get(pk=course_account.pk)
        # set_state_pending accepts any source state, so the view's
        # StateValidator is the only guard, and it reads the row before this
        # lock: re-check here, or two concurrent closes would both enqueue the
        # backend closure, and a late one would reopen a CLOSED account.
        if locked.state not in CLOSABLE_COURSE_ACCOUNT_STATES:
            raise IncorrectStateException(
                "Course account cannot be closed in its current state."
            )
        locked.set_state_pending()
        locked.error_message = ""
        locked.error_traceback = ""
        locked.save(update_fields=["state", "error_message", "error_traceback"])

        uuid_hex = locked.uuid.hex
        transaction.on_commit(
            lambda hex=uuid_hex: accounts_tasks.close_course_account_task.delay(hex)
        )

    return locked


def retry_course_account(
    *,
    course_account: accounts_models.CourseAccount,
    owner_username: str,
) -> accounts_models.CourseAccount:
    """Retry a failed course account creation or closure."""
    with transaction.atomic():
        # of=("self",) is required because CourseAccount.user is nullable.
        locked = (
            accounts_models.CourseAccount.objects.select_for_update(of=("self",))
            .select_related("user")
            .get(pk=course_account.pk)
        )
        if locked.state != CourseAccountState.ERRED:
            raise IncorrectStateException("Only erred course accounts can be retried.")
        locked.set_state_pending()
        locked.error_message = ""
        locked.error_traceback = ""
        locked.save(update_fields=["state", "error_message", "error_traceback"])

        uuid_hex = locked.uuid.hex
        # instance.user is only ever set once creation has already succeeded
        # (create_course_account_task sets it on success and never clears
        # it). So an ERRED account with a user got there from a *failed
        # close*, not a failed create - retrying it must re-attempt the
        # close, not create a second backend account for the same person.
        if locked.user is not None:
            transaction.on_commit(
                lambda hex=uuid_hex: accounts_tasks.close_course_account_task.delay(hex)
            )
        else:
            transaction.on_commit(
                lambda hex=uuid_hex: accounts_tasks.create_course_account_task.delay(
                    hex, owner_username
                )
            )

    return locked


def _raise_provider_backed_username_error(
    offering: catalog_models.Offering,
    parent: accounts_models.ServiceProviderAccount | None,
) -> None:
    if parent is not None:
        raise rf_exceptions.ValidationError(
            _(
                "The account for %(offering)s is owned by service "
                "provider account %(uuid)s. Change the username "
                "there; every offering account of this user at the "
                "provider follows it."
            )
            % {"offering": offering.name, "uuid": parent.uuid.hex}
        )
    raise rf_exceptions.ValidationError(
        _(
            "The offering %(offering)s uses service provider accounts. "
            "Change the username on the user's service provider account "
            "instead."
        )
        % {"offering": offering.name}
    )


def set_provider_username(
    *,
    service_provider: catalog_models.ServiceProvider,
    user_uuid: uuid.UUID,
    username: str,
    actor: User | None = None,
) -> list[accounts_models.OfferingUser]:
    """Set or create a user's username across all offerings of a service provider."""
    try:
        user = User.objects.get(uuid=user_uuid)
    except User.DoesNotExist:
        raise rf_exceptions.ValidationError(
            _("A user with the uuid [%s] is not found.") % user_uuid
        )

    user_projects_ids = get_connected_projects(user)
    offering_ids = (
        resources_models.Resource.objects.exclude(state=ResourceStates.TERMINATED)
        .filter(
            project_id__in=user_projects_ids,
            offering__customer=service_provider.customer,
        )
        .values_list("offering_id", flat=True)
    )

    offering_ids_set = set(offering_ids)
    if not offering_ids_set:
        return []

    updated: list[accounts_models.OfferingUser] = []
    # One transaction: the allocator can raise 409 when a pool is exhausted,
    # and this action is the entry point of the Terraform provisioning flow —
    # failing on the third of five offerings must not leave the first two
    # half-applied. Lock candidate PosixIdPools before OfferingUser rows in
    # deterministic PK order to preserve the global PosixIdPool -> OfferingUser
    # lock hierarchy shared with set_posix_attributes.
    with transaction.atomic():
        list(
            posix_models.PosixIdPool.objects.select_for_update(of=("self",))
            .filter(
                Q(service_provider=service_provider)
                | Q(offering_id__in=offering_ids_set)
            )
            .order_by("pk")
        )
        for offering in (
            catalog_models.Offering.objects.filter(id__in=offering_ids_set)
            .select_related("customer", "customer__serviceprovider")
            .order_by("pk")
        ):
            existing = (
                accounts_models.OfferingUser.objects.select_for_update(of=("self",))
                .select_related("offering", "user", "service_provider_account")
                .filter(user=user, offering=offering)
                .first()
            )
            if (
                existing is not None
                and existing.is_provider_backed
                and existing.service_provider_account is not None
            ):
                _raise_provider_backed_username_error(
                    offering, existing.service_provider_account
                )
            if (
                offering.uses_provider_accounts
                and offering.service_provider is not None
            ):
                parent = accounts_models.ServiceProviderAccount.objects.filter(
                    service_provider=offering.service_provider,
                    user=user,
                ).first()
                _raise_provider_backed_username_error(offering, parent)

            if not username:
                logger.info(
                    "ServiceProvider set_offerings_username called with empty username: "
                    "service_provider_uuid=%s user_uuid=%s offering_id=%s actor_uuid=%s",
                    service_provider.uuid.hex,
                    user_uuid.hex,
                    offering.id,
                    _actor_uuid_hex(actor),
                )

            if existing is None:
                # Newly created unbacked account: create_offering_user already
                # assigns the username, sets the state (OK when non-empty), and
                # populates POSIX attributes via setup_linux_related_data.
                offering_user, created = accounts_utils.create_offering_user(
                    user, offering, username=username
                )
                if created:
                    updated.append(offering_user)
                    continue
                existing = _lock_offering_user(offering_user)
                if (
                    existing.is_provider_backed
                    and existing.service_provider_account is not None
                ):
                    _raise_provider_backed_username_error(
                        offering, existing.service_provider_account
                    )

            old_username = existing.username
            previous_home_dir = (existing.backend_metadata or {}).get("homeDir")
            # Update username - only set if non-empty to avoid unwanted state transitions.
            if username:
                existing.username = username
            # Populate the POSIX projection (UID, primary GID, home directory,
            # login shell). Without this an account first materialized here
            # carries a username and empty backend_metadata, so the site agent
            # has nothing to write into the provider's directory. The allocator
            # is idempotent and shares the user's identity across the provider's
            # offerings, so repeated calls keep handing out the same values.
            accounts_utils.setup_linux_related_data(existing, offering)
            # Same rule as OfferingUser updates: the derived home directory is
            # re-applied only when the stored one was absent or still matched
            # the previous username. An operator's explicit override survives.
            prefix = offering.resolve_account_setting("homedir_prefix", "/home/")
            if _is_custom_home_dir(
                previous_home_dir, prefix=prefix, username=old_username
            ):
                existing.backend_metadata["homeDir"] = previous_home_dir
            # BaseAccount.save() automatically appends "state" when username
            # transitions the row to OK, and OfferingUser.save() appends
            # "initial_password_ciphertext" on rename.
            existing.save(update_fields=["username", "backend_metadata"])
            updated.append(existing)

    return updated


def refresh_offering_usernames(*, offering: catalog_models.Offering) -> int:
    """Regenerate usernames for all live, unbacked, non-restricted users of ``offering``."""
    if offering.state != OfferingStates.ACTIVE:
        raise IncorrectStateException(
            _("Offering must be in Active state to refresh offering usernames.")
        )
    check_offering_username_generation_policy(offering)
    candidate_pks = list(
        accounts_models.OfferingUser.objects.filter(
            is_restricted=False,
            offering=offering,
            # A backed account's username is owned by its provider account and
            # refreshed by propagation; writing it here is refused.
            service_provider_account__isnull=True,
        )
        .exclude(state__in=OfferingUserStates.DELETION_FLOW_STATES)
        .order_by("pk")
        .values_list("pk", flat=True)
    )

    enable_posix = (offering.plugin_options or {}).get("enable_posix_account", True)
    prefix = offering.resolve_account_setting("homedir_prefix", "/home/")
    updated_count = 0
    for pk in candidate_pks:
        with transaction.atomic():
            offering_user = (
                accounts_models.OfferingUser.objects.select_for_update(of=("self",))
                .select_related("user", "offering")
                .filter(
                    pk=pk,
                    is_restricted=False,
                    service_provider_account__isnull=True,
                )
                .exclude(state__in=OfferingUserStates.DELETION_FLOW_STATES)
                .first()
            )
            if offering_user is None:
                continue
            new_username = accounts_utils.generate_username(
                offering_user.user, offering_user.offering, offering_user
            )
            if new_username != offering_user.username:
                old_username = offering_user.username
                logger.info("Updating %s username to %s", offering_user, new_username)
                offering_user.username = new_username
                update_fields = ["username"]
                if enable_posix:
                    updated_metadata = _derive_home_dir_on_username_change(
                        offering_user.backend_metadata,
                        prefix=prefix,
                        old_username=old_username,
                        new_username=new_username,
                    )
                    if updated_metadata is not None:
                        offering_user.backend_metadata = updated_metadata
                        update_fields.append("backend_metadata")
                # BaseAccount.save() appends "state" when transitioning to OK,
                # and OfferingUser.save() appends "initial_password_ciphertext"
                # when a set username changes.
                offering_user.save(update_fields=update_fields)
                updated_count += 1

    return updated_count
