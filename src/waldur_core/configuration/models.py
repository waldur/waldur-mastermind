import copy
import logging
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import DatabaseError, connections, models, transaction
from rest_framework.exceptions import ValidationError

from waldur_core.configuration import overrides, registry, secrets
from waldur_core.configuration.signals import setting_updated

if TYPE_CHECKING:
    from waldur_core.core import models as core_models  # noqa: F401

logger = logging.getLogger(__name__)


class Source(models.TextChoices):
    """Who wrote a setting's current value.

    - ``api``: a person, through ``/api/override-settings/`` or another
      endpoint that changes settings; ``updated_by`` holds them.
    - ``admin``: a person, through the Django admin settings page;
      ``updated_by`` holds them.
    - ``deployment``: the deployment's configuration, applied by
      ``override_settings`` or ``init_matrix_settings`` on every
      deploy (``--if-unset`` files only seed a setting without a value);
      ``source_detail`` holds the file or command.
    - ``cli``: an operator running a management command; ``source_detail``
      names it where the command records it.
    - ``application``: Waldur itself, with no person acting, such as a
      refreshed token.
    - ``migration``: a data migration; ``source_detail`` names what it copied
      from.

    A source records the last writer only.

    Apart from the last writer, a setting records what re-applies it on every
    deploy, in ``managed_by``: the file ``override_settings --lock``
    applied it from, or ``init_matrix_settings``. A change made elsewhere does
    not outlast the next deploy. A setting from a ``--lock`` file is also
    locked: people cannot change it through the API or the Django admin.
    Applying the file without the setting, or with ``--if-unset``, releases
    it; ``--unlock`` only lifts the lock until the next deploy.
    ``init_matrix_settings`` does not lock: the Matrix settings have a
    hand-over of their own, ``MATRIX_TOKENS_MANAGED_BY``.
    """

    API = "api", "API"
    ADMIN = "admin", "Django admin"
    DEPLOYMENT = "deployment", "Deployment configuration"
    CLI = "cli", "Management command"
    APPLICATION = "application", "Waldur itself"
    MIGRATION = "migration", "Migration"


# Sources that a lock keeps out: the ones through which people change settings.
LOCKABLE_SOURCES = (Source.API, Source.ADMIN)

# Changes not written to the system log: Waldur's own (a refreshed token) and
# data migrations. Every other source, including one added later, is logged.
UNLOGGED_CHANGE_SOURCES = (Source.APPLICATION, Source.MIGRATION)


def normalized(key, value):
    """``value`` as the setting ``key`` stores it."""
    if isinstance(value, set | frozenset):
        value = list(value)
    rule = registry.rules().get(key)
    return value if rule is None else rule.normalize(value)


def setting_value_differs(key, old, new):
    """Whether ``new`` reads differently from ``old`` for setting ``key``.

    A multiple choice is a set of choices stored as a list in no particular
    order, so a reordered list is the same value. Values that compare equal in
    Python across numeric/boolean types (``False == 0``, ``True == 1``,
    ``1 == 1.0``) differ in JSON and in typed groups, so they count as
    different.
    """
    old, new = normalized(key, old), normalized(key, new)
    if registry.field_type(key) == registry.MULTIPLE_CHOICE_FIELD_TYPE:
        try:
            return set(old or ()) != set(new or ())
        except TypeError:
            # Not a list of choices.
            return old != new
    if (isinstance(old, int | float) or isinstance(new, int | float)) and type(
        old
    ) is not type(new):
        return True
    return old != new


def locked_message(key, manager):
    return (
        f"{key} is managed by the deployment ({manager or 'unknown'}). "
        "Change it in the deployment configuration."
    )


class SettingLocked(ValidationError):
    """A person tried to change a setting that the deployment manages."""

    def __init__(self, key, manager):
        super().__init__({key: [locked_message(key, manager)]})


class SettingRefused(ValidationError):
    """A new value breaks the rule its settings group declares."""

    def __init__(self, key, errors=None):
        if isinstance(key, dict):
            super().__init__(key)
        else:
            super().__init__({key: errors})


def _rule_errors(key, value):
    """Why ``value`` breaks the rule of ``key``. None, which resets a setting to
    its default, never does; a setting outside typed groups has no rule."""
    rule = registry.rules().get(key)
    if rule is None or value is None:
        return []
    return rule.errors(value)


_unavailable_logged = False

# Stored values when CONFIGURATION_IN_MEMORY is on: a harness that must never
# read settings from, or write them to, whatever database it is pointed at.
_memory = {}


def _in_memory():
    return getattr(settings, "CONFIGURATION_IN_MEMORY", False)


def _log_unavailable(exc):
    global _unavailable_logged
    if not _unavailable_logged:
        # Set first: log handlers read settings too, and would come back here.
        _unavailable_logged = True
        logger.warning("Settings table is not readable, using defaults: %s", exc)


# Whether the settings table is known to exist. Until it is, a read inside a
# transaction checks for the table first instead of querying it: a failed query
# aborts the transaction, and on a fresh database migrations run in
# transactions, log through handlers that read settings, and may run before
# the table is created.
_table_exists = False


def mark_table_exists(**kwargs):
    global _table_exists
    _table_exists = True


class SettingManager(models.Manager):
    def _decode(self, key, stored):
        """What a stored value reads as. A setting without a value reads as its
        default, whether it has no row or a row holding null."""
        if stored is None:
            # A copy: callers may change a list or dict they read in place.
            return copy.deepcopy(registry.default(key))
        if registry.is_secret(key):
            return secrets.decrypt_secret(key, stored)
        return stored

    def _changed(self, key, old_value, value):
        """Whether writing ``value`` changes how ``key`` reads.

        Compared as read, since a secret is encrypted afresh on every write. An
        old secret no key decrypts counts as changed, without the error a read
        of it logs: it is being replaced.
        """
        if old_value is not None and registry.is_secret(key):
            old = secrets.decrypt_stored(old_value)
            if old is None:
                return True
        else:
            old = self._decode(key, old_value)
        new = registry.default(key) if value is None else value
        return setting_value_differs(key, old, new)

    def _unavailable(self, key):
        """What ``key`` reads as while the table cannot be read.

        A secret reads as an unguessable stand-in rather than its empty
        default: several checks take an empty secret to mean "not configured,
        let the request through".
        """
        if registry.is_secret(key):
            return secrets.undecryptable_value(key)
        return copy.deepcopy(registry.default(key))

    def _stored(self, *keys):
        """Stored values by key: of ``keys``, or of every setting if none are
        given. None while the table cannot be read."""
        if _in_memory():
            return _memory
        global _table_exists
        connection = connections[self.db]
        if not _table_exists and connection.in_atomic_block:
            if self.model._meta.db_table not in connection.introspection.table_names():
                return None
        try:
            queryset = self.filter(key__in=keys) if keys else self.all()
            stored = dict(queryset.values_list("key", "value"))
        except DatabaseError as exc:
            # Tolerated only until the table has been read once: before migrate
            # has created it, or while collectstatic and schema generation run
            # without a database. Later on a failed read is an error, as with
            # any other model, not a reason to fall back to defaults.
            if _table_exists:
                raise
            _log_unavailable(exc)
            return None
        _table_exists = True
        return stored

    def get_value(self, key):
        """The current value of ``key``. Reading never writes."""
        overridden = overrides.lookup(key)
        if overridden is not overrides.MISSING:
            return overridden
        stored = self._stored(key)
        if stored is None:
            return self._unavailable(key)
        return self._decode(key, stored.get(key))

    def get_values(self, *keys):
        """The current value of each of ``keys``, in one query."""
        # As in get_value(), an overridden setting is not looked for.
        wanted = [key for key in keys if overrides.lookup(key) is overrides.MISSING]
        return self._read(keys, self._stored(*wanted) if wanted else {})

    def values_with_defaults(self):
        """The current value of every setting, in one query."""
        return self._read(registry.definitions(), self._stored())

    def _read(self, keys, stored):
        """What each of ``keys`` reads as, given what ``_stored`` returned."""
        values = {}
        for key in keys:
            overridden = overrides.lookup(key)
            if overridden is not overrides.MISSING:
                values[key] = overridden
            elif stored is None:
                values[key] = self._unavailable(key)
            else:
                values[key] = self._decode(key, stored.get(key))
        return values

    def sources(self, *keys):
        """``(source, source_detail, locked, managed_by)`` of the stored rows
        of ``keys``."""
        if _in_memory():
            return {}
        rows = self.filter(key__in=keys).values_list(
            "key", "source", "source_detail", "locked", "managed_by"
        )
        return {key: tuple(rest) for key, *rest in rows}

    def locks(self, *keys):
        """What manages each of ``keys`` that is locked."""
        if _in_memory():
            return {}
        return dict(
            self.filter(key__in=keys, locked=True).values_list("key", "managed_by")
        )

    def unlock(self, *keys):
        """Let people change ``keys`` again. Their values stay as they are,
        and a deploy that re-applies them locks them again."""
        return self.filter(key__in=keys, locked=True).update(locked=False)

    def release(self, *keys):
        """Hand ``keys`` over to administrators: no deploy re-applies them any
        more. Their values stay as they are."""
        return self.filter(key__in=keys).update(locked=False, managed_by="")

    def _rule_refusal(self, key, old_value, value):
        errors = _rule_errors(key, value)
        if errors and self._changed(key, old_value, value):
            return errors
        return []

    def refusal(self, key, value):
        """Why ``set`` would refuse ``value``, as messages, for a form to show
        next to the field.

        The value ``key`` has now is never refused, also when it breaks a rule
        added after it was stored: a form that submits every setting must still
        be able to change the others.
        """
        errors = _rule_errors(key, value)
        if not errors:
            return []
        overridden = overrides.lookup(key)
        if overridden is not overrides.MISSING:
            return errors if setting_value_differs(key, overridden, value) else []
        stored = self._stored(key)
        old_value = None if stored is None else stored.get(key)
        return errors if self._changed(key, old_value, value) else []

    def _check_rule(self, key, old_value, value):
        errors = self._rule_refusal(key, old_value, value)
        if errors:
            raise SettingRefused(key, errors)

    def set(
        self,
        key,
        value,
        *,
        source,
        source_detail="",
        user=None,
        locked=None,
        managed_by=None,
    ):
        """Store ``value`` as the value of ``key``.

        ``locked`` and ``managed_by`` are set when given and kept when None:
        they say what re-applies the setting, not who wrote it last. A locked
        setting cannot be changed through a source in ``LOCKABLE_SOURCES``;
        writing the value it already has is a no-op.

        Raises ``SettingRefused`` if ``value`` is new and breaks the rule that
        the typed group of ``key`` declares.
        """
        if not registry.has(key):
            raise AttributeError(key)
        value = normalized(key, value)
        stored = value
        if registry.is_secret(key):
            # A form that re-submits every setting sends back what it read,
            # which for an undecryptable secret is its stand-in: keep the
            # stored value rather than make the stand-in the real secret.
            if secrets.is_undecryptable_value(value):
                return
            stored = secrets.encrypt_secret(value)
        if user is not None and not getattr(user, "is_authenticated", False):
            user = None

        if _in_memory():
            old_value = _memory.get(key)
            self._check_rule(key, old_value, value)
            _memory[key] = stored
        else:
            old = list(
                self.filter(key=key).values_list("value", "locked", "managed_by")[:1]
            )
            old_value, was_locked, old_manager = old[0] if old else (None, False, "")
            if was_locked and source in LOCKABLE_SOURCES:
                if not setting_value_differs(key, self._decode(key, old_value), value):
                    return
                raise SettingLocked(key, old_manager)
            self._check_rule(key, old_value, value)
            if managed_by is not None and managed_by != old_manager and locked is None:
                # The lock belongs to what set it; another manager taking the
                # setting over does not inherit it.
                locked = False
            defaults = {
                "value": stored,
                "source": source,
                "source_detail": source_detail,
                "updated_by": user,
            }
            if locked is not None:
                defaults["locked"] = locked
            if managed_by is not None:
                defaults["managed_by"] = managed_by
            self.update_or_create(key=key, defaults=defaults)
        overrides.release(key)
        setting_updated.send(
            sender=Setting,
            key=key,
            old_value=old_value,
            new_value=stored,
            changed=source not in UNLOGGED_CHANGE_SOURCES
            and self._changed(key, old_value, value),
            source=source,
            source_detail=source_detail,
            user=user,
        )

    def set_many(self, values, *, source, source_detail="", user=None):
        """Store ``values`` by key: all of them, or none if one is refused."""
        writer = {"source": source, "source_detail": source_detail, "user": user}
        for key in values:
            if not registry.has(key):
                raise AttributeError(key)
        if _in_memory():
            # No transaction: this mode never opens a connection. Nothing is
            # locked in it either, so only a rule can refuse a value.
            refused = {}
            for key, value in values.items():
                if registry.is_secret(key) and secrets.is_undecryptable_value(value):
                    continue
                errors = self._rule_refusal(key, _memory.get(key), value)
                if errors:
                    refused[key] = errors
            if refused:
                raise SettingRefused(refused)
            for key, value in values.items():
                self.set(key, value, **writer)
            return
        with transaction.atomic(using=self.db):
            existing = {
                key: (old_value, was_locked, old_manager)
                for key, old_value, was_locked, old_manager in self.filter(
                    key__in=values
                ).values_list("key", "value", "locked", "managed_by")
            }
            refused = {}
            for key, value in values.items():
                if registry.is_secret(key) and secrets.is_undecryptable_value(value):
                    continue
                old_value, was_locked, old_manager = existing.get(
                    key, (None, False, "")
                )
                if was_locked and source in LOCKABLE_SOURCES:
                    if setting_value_differs(key, self._decode(key, old_value), value):
                        raise SettingLocked(key, old_manager)
                    continue
                errors = self._rule_refusal(key, old_value, value)
                if errors:
                    refused[key] = errors
            if refused:
                raise SettingRefused(refused)
            for key, value in values.items():
                self.set(key, value, **writer)


class Setting(models.Model):
    """A setting someone has given a value. Settings nobody has set have no
    row and read as their default from the registry."""

    key = models.CharField(max_length=255, unique=True)
    value = models.JSONField(null=True, blank=True)
    source = models.CharField(max_length=20, choices=Source.choices)
    source_detail = models.CharField(
        max_length=255,
        blank=True,
        help_text="File, command or other origin within the source.",
    )
    # db_default too: migrations insert rows with raw SQL that predates the
    # column (migration_utils.write_setting).
    locked = models.BooleanField(
        default=False,
        db_default=False,
        help_text="Managed by the deployment: cannot be changed through the "
        "API or the Django admin.",
    )
    managed_by = models.CharField(
        max_length=255,
        blank=True,
        default="",
        db_default="",
        help_text="File or command that re-applies the setting on every "
        "deploy, so a change made elsewhere does not last. Empty when no "
        "deploy does, such as for a value the deployment only seeded.",
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey["core_models.User | None"](
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    objects = SettingManager()

    class Meta:
        ordering = ("key",)

    def __str__(self):
        return self.key
