import logging

import reversion
from django.conf import settings
from django.contrib.admin.models import ADDITION, CHANGE, DELETION, LogEntry
from django.contrib.auth.hashers import is_password_usable
from django.core.cache import cache
from django.db import transaction
from django.db.models import F, Value
from django.db.models.fields.files import FieldFile
from django.db.models.functions import Greatest
from django.forms import model_to_dict
from django.utils import timezone
from rest_framework.authtoken.models import Token

from waldur_core.configuration.models import Source
from waldur_core.core import hooks as core_hooks
from waldur_core.core import public_settings_cache
from waldur_core.core import utils as core_utils
from waldur_core.core.enums import CoreStates
from waldur_core.core.fields import DATING_EMAIL
from waldur_core.core.models import SshPublicKey, User
from waldur_core.logging import event_logger, matching
from waldur_core.logging.enums import EventType
from waldur_core.logging.middleware import get_event_context
from waldur_core.permissions.enums import RoleEnum

logger = logging.getLogger(__name__)

# Fields rewritten by routine traffic (every login, every IdP sync) that carry no
# audit value on their own. They are still captured inside every snapshot - they
# just never open one, otherwise each login would produce a revision.
REVISION_IGNORED_USER_FIELDS = {
    "attribute_sources",
    # Set with every change of the email, which is recorded itself.
    "email_changed_at",
    "email_changed_for",
    "last_login",
    "last_sync",
    "modified",
    "password",
    # Denormalised search index recomputed from the name by User.save() on every
    # single save. It holds nothing first_name/last_name do not, and - since
    # normalize_unicode() preserves case - tracking it would reintroduce exactly
    # the IdP re-casing noise the case-insensitive comparison below filters out.
    "query_field",
}

# Name fields that federated IdPs are known to re-case between logins - e.g.
# eduTEAMS returning "JOHN SNOW" for a name the authoritative ISD owns as
# "John Snow" (see FEDERATED_IDENTITY_LOCKED_FIELDS in waldur_auth_social).
# The value is still written to the row; it just does not count as a change.
# Identity-bearing fields (username, email) are deliberately absent: a case
# change there is significant and must be recorded.
REVISION_CASE_INSENSITIVE_USER_FIELDS = {
    "first_name",
    "last_name",
    "native_name",
}


def get_field_snapshot(instance, exclude=()):
    """Return a comparable dict of an instance's own (non-m2m) field values."""
    meta = instance._meta
    excluded_fields = [field.name for field in meta.many_to_many]
    excluded_fields.append(meta.pk.name)
    excluded_fields.extend(exclude)
    return model_to_dict(instance, exclude=excluded_fields)


def _is_meaningful_change(field, old_value, new_value):
    old_value = _normalize(old_value)
    new_value = _normalize(new_value)
    if old_value == new_value:
        return False
    if field in REVISION_CASE_INSENSITIVE_USER_FIELDS:
        return _casefold(old_value) != _casefold(new_value)
    return True


def _normalize(value):
    """Make a value comparable across an in-memory instance and a fresh fetch."""
    if isinstance(value, FieldFile):
        # FieldFile compares by name, but an untouched file field carries None
        # in memory where a database round-trip yields "".
        return value.name or ""
    return value


def _casefold(value):
    if value is None:
        return ""
    return value.casefold() if isinstance(value, str) else value


def _get_revision_actor():
    """Resolve who to credit, as (author, note), if this is inside a request.

    The event context is populated per request and reset in
    CaptureEventContextMiddleware.process_response, so - unlike a bare
    thread-local - it cannot leak an actor across requests. Outside a request
    (login flows, Celery tasks, management commands) there is no actor and the
    revision is attributed by its comment instead.

    Under impersonation the accountable human is the impersonator, not the
    account being acted as: crediting the impersonated user would make a staff
    edit read as if that user had changed their own profile. The account being
    impersonated goes into the comment so the pair stays visible.
    """
    context = get_event_context() or {}
    impersonator_uuid = context.get("user_impersonator_uuid")
    actor_uuid = impersonator_uuid or context.get("user_uuid")
    if not actor_uuid:
        return None, None
    # all_objects, not objects: an actor deactivated mid-request would
    # otherwise silently drop off their own revision.
    author = User.all_objects.filter(uuid=actor_uuid).first()
    if not impersonator_uuid:
        return author, None
    return author, "impersonating {}".format(context.get("user_username") or "?")


def create_revision_on_update(sender, instance: User, created=False, **kwargs):
    """Snapshot a user whenever an audited field actually changes. See
    _create_revision_on_update; this wrapper only clears the one-shot marker."""
    try:
        _create_revision_on_update(instance, created)
    finally:
        # _change_source describes the save that just happened. Left in place it
        # would be inherited by the next save of the same in-memory instance,
        # mislabelling an unrelated change. Cleared here because this handler is
        # connected after log_user_save, the only other reader.
        instance.__dict__.pop("_change_source", None)


def _create_revision_on_update(instance: User, created: bool):
    """Snapshot a user whenever an audited field actually changes.

    User rows are written from a couple of dozen call sites - REST API, Django
    admin, OIDC/SAML2 login, SCIM, the Identity Bridge, invitation acceptance,
    role-driven (de)activation, management commands. Wrapping each of them in an
    explicit revision block does not scale and silently misses every new sync
    path, so history is recorded centrally here instead: pre_save has already
    stashed the previous values, and any save that changes something worth
    keeping opens a revision.
    """
    if created:
        # create_initial_revision already snapshots the newly created row.
        return
    if getattr(instance, "_skip_revision", False):
        return
    if reversion.is_active():
        # Already inside an explicit revision block - the Django admin change
        # form (VersionAdmin) or OIDC account adoption. Let it own the snapshot
        # so a single logical change does not produce two versions. Nothing is
        # lost: reversion's own post_save receiver adds the instance to that
        # revision.
        return
    old_values = getattr(instance, "_old_values", None)
    if not old_values:
        return

    # Deferred fields are excluded rather than compared: reading one would
    # trigger a query per field, and a field that was never loaded cannot have
    # been assigned in memory, so it cannot be what changed.
    new_values = get_field_snapshot(instance, exclude=instance.get_deferred_fields())
    changed_fields = sorted(
        field
        for field, old_value in old_values.items()
        if field not in REVISION_IGNORED_USER_FIELDS
        and field in new_values
        and _is_meaningful_change(field, old_value, new_values[field])
    )
    if not changed_fields:
        return

    annotations = []
    change_source = getattr(instance, "_change_source", None)
    if change_source:
        annotations.append(f"source: {change_source}")
    create_change_revision(instance, changed_fields, annotations)


def create_change_revision(instance, changed_fields, annotations=()):
    """Snapshot an instance in a revision of its own, naming what changed.

    Shared by the handlers that record history centrally on post_save rather
    than per call site. The revision is credited to the request's actor (see
    _get_revision_actor); outside a request it has no author and the comment
    alone describes it.
    """
    with reversion.create_revision():
        reversion.add_to_revision(instance)
        author, impersonation = _get_revision_actor()
        if author is not None:
            reversion.set_user(author)
        annotations = list(annotations)
        if impersonation:
            annotations.append(impersonation)
        comment = "Changed: {}".format(", ".join(changed_fields))
        if annotations:
            comment = "{} ({})".format(comment, "; ".join(annotations))
        reversion.set_comment(comment)


def create_initial_revision(sender, instance, created=False, **kwargs):
    """Create an initial reversion snapshot when an object is first created.

    This ensures that the history API returns the initial state of the object,
    rather than only recording changes from the first update onward.
    """
    if not created:
        return
    if not reversion.is_registered(sender):
        return
    with reversion.create_revision():
        reversion.add_to_revision(instance)
        reversion.set_comment("Initial version")


def create_auth_token(sender, instance: User, created=False, **kwargs):
    """Create a token for a new user."""
    if created:
        Token.objects.create(user=instance)


def preserve_fields_before_update(sender, instance: User, **kwargs):
    """Preserve fields of a user instance before it is updated."""
    if instance.pk is None:
        return

    try:
        old_instance = instance._meta.model.all_objects.get(pk=instance.pk)
    except instance._meta.model.DoesNotExist:
        # A deleted account restored with its old primary key (reversion's
        # recovery in the admin): it takes its address now.
        instance._stored_row_missing = True
        return
    setattr(instance, "_old_values", get_field_snapshot(old_instance))
    # Not editable, so not in the snapshot; track_email_change keeps them.
    instance._stored_email_changed_at = old_instance.email_changed_at
    instance._stored_email_changed_for = old_instance.email_changed_for


def delete_error_message(sender, instance, name, source, target, **kwargs):
    """Delete error message if instance state changed from erred"""
    # ERRED -> ERRED is not a change: the instance is still erred, and the
    # caller may just have set a new error message.
    if source != CoreStates.ERRED or target == CoreStates.ERRED:
        return
    instance.error_message = ""
    instance.save(update_fields=["error_message"])


def set_default_token_lifetime(sender, instance: User, created=False, **kwargs):
    """Set the default token lifetime for a new user."""
    # Skip if token_lifetime was explicitly set (e.g., during import)
    if getattr(instance, "_token_lifetime_explicitly_set", False):
        return
    if created and instance.token_lifetime is None:
        # if settings used directly in model - django creates new migration every time settings change
        # Therefore - set default token_lifetime value in handler.
        seconds = None
        if settings.WALDUR_CORE["TOKEN_LIFETIME"]:
            seconds = int(settings.WALDUR_CORE["TOKEN_LIFETIME"].total_seconds())
        # The default is held to the same limit as the user's own choice.
        max_lifetime = core_utils.get_api_token_max_lifetime()
        if max_lifetime and not instance.is_staff:
            seconds = min(seconds or max_lifetime, max_lifetime)
        if seconds:
            instance.token_lifetime = seconds
            # Applying the system default is part of creating the user, not a
            # change to it: the initial revision must stay the only one.
            instance._skip_revision = True
            try:
                instance.save(update_fields=["token_lifetime"])
            finally:
                instance._skip_revision = False


def _log_terms_of_service_accepted(instance: User):
    # The request context names who sent it; the source says when a policy
    # rather than the user did, e.g. AUTO_APPROVE_USER_TOS at sign-in.
    change_source = getattr(instance, "_change_source", None)
    source_suffix = (
        f" Source: {event_logger.literal(change_source)}." if change_source else ""
    )
    event_logger.emit(
        "Terms of Service acceptance has been recorded for user {affected_user_username}.%s"
        % source_suffix,
        event_type=EventType.USER_TERMS_OF_SERVICE_ACCEPTED,
        # An empty source is the user's own acceptance.
        event_context={"affected_user": instance, "source": change_source or ""},
        scopes=[instance],
    )


def log_user_save(sender, instance: User, created=False, **kwargs):
    """Log user creation, update, and activation/deactivation events."""
    if created:
        event_logger.emit(
            "User {affected_user_username} has been created.",
            event_type=EventType.USER_CREATION_SUCCEEDED,
            event_context={"affected_user": instance},
            scopes=[instance],
        )
        if instance.agreement_date:
            _log_terms_of_service_accepted(instance)
    else:
        old_values = instance._old_values

        if old_values["agreement_date"] is None and instance.agreement_date:
            _log_terms_of_service_accepted(instance)

        password_changed = (
            is_password_usable(old_values["password"])
            and instance.password != old_values["password"]
        )
        activation_changed = instance.is_active != old_values["is_active"]
        token_lifetime_changed = bool(
            old_values["token_lifetime"]
            and instance.token_lifetime != old_values["token_lifetime"]
        )
        user_details_changed = instance.details != old_values["details"]
        user_updated = any(
            old_value != getattr(instance, field_name)
            for field_name, old_value in old_values.items()
            if field_name in User.WHITELIST_FIELDS
        )

        if password_changed:
            event_logger.emit(
                "Password has been changed for user {affected_user_username}.",
                event_type=EventType.USER_PASSWORD_UPDATED,
                event_context={"affected_user": instance},
                scopes=[instance],
            )

        if activation_changed:
            if instance.is_active:
                event_logger.emit(
                    "User {affected_user_username} has been activated.",
                    event_type=EventType.USER_ACTIVATED,
                    event_context={"affected_user": instance},
                    scopes=[instance],
                )
            else:
                event_logger.emit(
                    "User {affected_user_username} has been deactivated.",
                    event_type=EventType.USER_DEACTIVATED,
                    event_context={"affected_user": instance},
                    scopes=[instance],
                )

        if token_lifetime_changed:
            event_logger.emit(
                "Token lifetime has been changed for {affected_user_username} to {affected_user_token_lifetime}",
                event_type=EventType.TOKEN_LIFETIME_UPDATED,
                event_context={"affected_user": instance},
                scopes=[instance],
            )

        if user_details_changed:
            event_logger.emit(
                "Details for {{affected_user_username}} have been updated from {} to {}.".format(
                    event_logger.literal(str(old_values["details"]).strip("{}")),
                    event_logger.literal(str(instance.details).strip("{}")),
                ),
                event_type=EventType.USER_DETAILS_UPDATE_SUCCEEDED,
                event_context={"affected_user": instance},
                scopes=[instance],
            )

        if user_updated:
            diff = [
                f"{field_name}: {old_value} -> {getattr(instance, field_name)}"
                for field_name, old_value in old_values.items()
                if field_name in User.WHITELIST_FIELDS
                and old_value != getattr(instance, field_name)
            ]

            change_source = getattr(instance, "_change_source", None)
            source_suffix = (
                f" Source: {event_logger.literal(change_source)}."
                if change_source
                else ""
            )

            safe_diff = event_logger.literal("\n".join(diff))

            event_logger.emit(
                "User {affected_user_username} has been updated.%s Details:\n%s"
                % (source_suffix, safe_diff),
                event_type=EventType.USER_UPDATE_SUCCEEDED,
                event_context={"affected_user": instance},
                scopes=[instance],
            )

            organizations = core_hooks.get_connected_customers(
                instance, RoleEnum.CUSTOMER_OWNER
            )
            customer_model = core_hooks.get_customer_model()
            has_organizations = (
                organizations.exists()
                if hasattr(organizations, "exists")
                else bool(organizations)
            )

            if (
                has_organizations
                and customer_model is not None
                and settings.WALDUR_CORE["NOTIFICATIONS_PROFILE_CHANGES"][
                    "ENABLE_OPERATOR_OWNER_NOTIFICATIONS"
                ]
                and settings.WALDUR_CORE["NOTIFICATIONS_PROFILE_CHANGES"][
                    "OPERATOR_NOTIFICATION_EMAILS"
                ]
            ):
                # We add the fields that have changed to the context for the notification email
                fields = []
                for field_name, old_value in old_values.items():
                    if field_name in User.WHITELIST_FIELDS and old_value != getattr(
                        instance, field_name
                    ):
                        fields.append(
                            {
                                "name": field_name,
                                "old_value": old_value,
                                "new_value": getattr(instance, field_name),
                            }
                        )

                context = {
                    "user": instance,
                    "fields": fields,
                    "organizations": customer_model.objects.filter(
                        id__in=organizations
                    ),
                }

                emails = settings.WALDUR_CORE["NOTIFICATIONS_PROFILE_CHANGES"][
                    "OPERATOR_NOTIFICATION_EMAILS"
                ]
                core_utils.broadcast_mail(
                    "structure",
                    "notifications_profile_changes_operator",
                    context,
                    emails,
                )


def log_user_delete(sender, instance: User, **kwargs):
    """Log user deletion events."""
    event_logger.emit(
        "User {affected_user_username} has been deleted.",
        event_type=EventType.USER_DELETION_SUCCEEDED,
        event_context={"affected_user": instance},
        scopes=[instance],
    )


def log_ssh_key_save(sender, instance: SshPublicKey, created=False, **kwargs):
    """Log SSH key creation events."""
    if created:
        event_logger.emit(
            "SSH key {ssh_key_name} has been created for user%s with username {user_username}."
            % (" {user_full_name}" if instance.user.full_name else ""),
            event_type=EventType.SSH_KEY_CREATION_SUCCEEDED,
            event_context={"ssh_key": instance, "user": instance.user},
            scopes=[instance.user],
        )


def log_ssh_key_delete(sender, instance: SshPublicKey, **kwargs):
    """Log SSH key deletion events."""
    event_logger.emit(
        "SSH key {ssh_key_name} has been deleted for user%s with username {user_username}."
        % (" {user_full_name}" if instance.user.full_name else ""),
        event_type=EventType.SSH_KEY_DELETION_SUCCEEDED,
        event_context={"ssh_key": instance, "user": instance.user},
        scopes=[instance.user],
    )


def log_token_create(sender, instance: Token, created=False, **kwargs):
    """Log token creation events."""
    if created:
        event_logger.emit(
            "Token has been updated for {affected_user_username}",
            event_type=EventType.TOKEN_CREATED,
            event_context={"affected_user": instance.user},
            scopes=[instance.user],
        )


# What the save that dates the email writes.
DATED_FIELDS = {"email_changed_at", "email_changed_for"}


def track_email_change(sender, instance: User, update_fields=None, **kwargs):
    """Date the user's taking of their email, whenever it differs from the
    one last dated (``email_changed_for``): a change by any path that saves,
    and on the next save also one that skipped this handler -- a queryset
    update, or a process on older code during a rolling deploy. Until then
    matching by address refuses the user (``logging.matching``).

    Case alone is not a change (``fold_address_case``). Connected after
    preserve_fields_before_update, whose snapshot of the stored row it
    compares with. Only the save that dates the email writes the date and
    the address it dates (``core.fields.EmailDatingFieldMixin``), and the
    date never moves backwards.
    """
    instance._email_change = None
    setattr(instance, DATING_EMAIL, False)
    stored = getattr(instance, "_old_values", None) or {}
    stored_for = instance.__dict__.pop("_stored_email_changed_for", "")
    if instance.pk is not None and stored:
        # What a raw save (reversion) writes unless the email is dated below.
        instance.email_changed_for = stored_for
        stored_changed_at = instance.__dict__.pop("_stored_email_changed_at", None)
        if stored_changed_at and (
            instance.email_changed_at is None
            or instance.email_changed_at < stored_changed_at
        ):
            instance.email_changed_at = stored_changed_at
    email_written = (
        update_fields is None or "email" in update_fields
    ) and "email" not in instance.get_deferred_fields()
    row_missing = instance.__dict__.pop("_stored_row_missing", False)
    if instance.pk is None or row_missing:
        # A new account dates from date_joined; one restored after deletion
        # takes its address now. Others with the address are dated now.
        new = instance.email or ""
        instance.email_changed_for = core_utils.fold_address_case(new)
        setattr(instance, DATING_EMAIL, True)
        if row_missing:
            instance.email_changed_at = timezone.now()
        if new:
            instance._email_change = [new]
        return
    old = stored.get("email") or ""
    new = (instance.email or "") if email_written else old
    folded = core_utils.fold_address_case(new)
    if core_utils.fold_address_case(old) == folded and stored_for == folded:
        return
    # Every address the user left or took, including one taken earlier
    # without being dated.
    instance._email_change = [old, stored_for, new]
    instance.email_changed_at = timezone.now()
    instance.email_changed_for = folded
    setattr(instance, DATING_EMAIL, True)


def apply_email_change(
    sender, instance: User, created=False, update_fields=None, **kwargs
):
    """Persist the date of a change of the email, forget what the user read
    of the mail matched to the address they left, and date every other
    account with an address this one took or left."""
    change = instance.__dict__.pop("_email_change", None)
    setattr(instance, DATING_EMAIL, False)
    if not change:
        return
    if not created:
        if update_fields is not None and not DATED_FIELDS <= set(update_fields):
            # save(update_fields=["email", ...]) leaves out what pre_save set.
            User.all_objects.filter(pk=instance.pk).update(
                email_changed_at=Greatest(
                    F("email_changed_at"), Value(instance.email_changed_at)
                ),
                email_changed_for=instance.email_changed_for,
            )
        matching.forget_matched_reads(instance.pk)
    addresses = {
        core_utils.fold_address_case(address): address for address in change if address
    }
    date_other_holders(instance, list(addresses.values()))


def date_other_holders(user: User, addresses) -> None:
    """Date every other account, active or not, with one of ``addresses`` as
    having taken it now, so that the mail ``user`` was sent there can never
    be matched to that account, whatever user history is kept later; and
    forget what those accounts read of the mail matched to them."""
    now = timezone.now()
    for address in addresses:
        others = list(
            User.holders_of_address(address)
            .exclude(pk=user.pk)
            .values_list("pk", flat=True)
        )
        if others:
            User.all_objects.filter(pk__in=others).update(
                email_changed_at=Greatest(F("email_changed_at"), Value(now))
            )
            matching.forget_matched_reads(*others)


def release_address_of_deleted_user(sender, instance: User, **kwargs):
    """A deleted account's notification records go with it, so the mail it
    was sent becomes mail sent to its address alone. Every other account
    with that address is dated as having taken it now, so that none of that
    mail can be matched to it."""
    if instance.email:
        date_other_holders(instance, [instance.email])


def revoke_user_pats_on_deactivation(sender, instance: User, **kwargs):
    """Revoke all active PATs when a user is deactivated."""
    if instance.pk is None:
        return
    old_values = getattr(instance, "_old_values", None)
    if old_values is None:
        return
    # Only act when is_active changes from True to False
    if old_values.get("is_active") and not instance.is_active:
        count = instance.personal_access_tokens.filter(is_active=True).update(
            is_active=False
        )
        if count:
            from waldur_core.logging import event_logger as _event_logger
            from waldur_core.logging.enums import EventType

            _event_logger.emit(
                f"All personal access tokens ({_event_logger.literal(count)}) for user "
                "{affected_user_username} "
                "have been revoked due to user deactivation.",
                event_type=EventType.PAT_REVOKED,
                event_context={"affected_user": instance},
                scopes=[instance],
            )


def emit_user_blocked_event(username, ip_address, dedup_timeout):
    """Emit a user_blocked event at most once per (username, IP) lockout window.

    Both lockout paths call this: the django-axes signal and the token-auth
    failure counter. django-axes re-sends user_locked_out on every attempt made
    while a lockout is already in force, so without a guard a single lockout
    would log one event per attack request. cache.add is atomic, so it also
    collapses the two paths (and concurrent requests) into a single event.

    The lockout may not correspond to an existing user (the username can be
    unknown), so the event carries the raw username and IP rather than a user
    scope, mirroring the failed-login event.
    """
    username = username or ""
    ip_address = ip_address or ""
    dedup_key = f"USER_BLOCKED_EMITTED_OF_{username}_AT_{ip_address}"
    if not cache.add(dedup_key, True, dedup_timeout):
        return
    event_logger.emit(
        "User {username} has been blocked after too many failed login attempts "
        "from {ip_address}.",
        event_type=EventType.USER_BLOCKED,
        event_context={"username": username, "ip_address": ip_address},
        scopes=[],
    )


def log_user_locked_out(sender, username=None, ip_address=None, request=None, **kwargs):
    """Emit a user_blocked event when django-axes locks out a username/IP."""
    # AXES_COOLOFF_TIME may be a timedelta, an int (hours), or None (no cool-off).
    cooloff = settings.AXES_COOLOFF_TIME
    if hasattr(cooloff, "total_seconds"):
        dedup_timeout = cooloff.total_seconds()
    elif cooloff:
        dedup_timeout = cooloff * 3600
    else:
        dedup_timeout = 600
    emit_user_blocked_event(username, ip_address, dedup_timeout)


def setting_updated(
    sender,
    key,
    old_value,
    new_value,
    changed=False,
    source=None,
    source_detail="",
    user=None,
    **kwargs,
):
    """Clear the API configuration cache and log the change of a setting.

    A setting change goes to the system log, not to the event log, once the
    write is committed. The record names the setting and the user's UUID, not
    the values or the username: those include e-mail addresses and URLs, and
    the log is not a copy of the configuration.
    """
    public_settings_cache.drop()
    if not changed:
        return
    try:
        source_label = Source(source).label
    except ValueError:
        source_label = source
    user_uuid = user.uuid.hex if user else None

    def log_change():
        logger.info(
            "Setting %s has been changed through %s.",
            key,
            source_label,
            extra={
                "setting_key": key,
                "setting_source": str(source),
                "setting_source_detail": source_detail,
                "user_uuid": user_uuid,
            },
        )

    transaction.on_commit(log_change)


def drop_public_settings_cache(sender, **kwargs):
    """Settings and feature flags are part of the public configuration."""
    public_settings_cache.drop()


ADMIN_ACTION_EVENTS = {
    ADDITION: (EventType.ADMIN_OBJECT_CREATED, "created"),
    CHANGE: (EventType.ADMIN_OBJECT_UPDATED, "updated"),
    DELETION: (EventType.ADMIN_OBJECT_DELETED, "deleted"),
}


def emit_admin_action_event(log_entry: LogEntry):
    """Emit an audit event for an add, change or delete made in the admin site."""
    event_type, verb = ADMIN_ACTION_EVENTS[log_entry.action_flag]
    content_type = log_entry.content_type
    event_logger.emit(
        "{admin_object_type} {admin_object_repr} has been %s "
        "in the admin site by {user_username}." % verb,
        event_type=event_type,
        event_context={
            "user": log_entry.user,
            "admin_object_type": (
                f"{content_type.app_label}.{content_type.model}" if content_type else ""
            ),
            # A freshly created entry still holds obj.pk as given, not as text.
            "admin_object_id": (
                "" if log_entry.object_id is None else str(log_entry.object_id)
            ),
            "admin_object_repr": log_entry.object_repr,
            "admin_change_message": log_entry.get_change_message(),
        },
        scopes=[],
    )


def log_admin_action(sender, instance: LogEntry, created=False, **kwargs):
    if created and instance.action_flag in ADMIN_ACTION_EVENTS:
        emit_admin_action_event(instance)
