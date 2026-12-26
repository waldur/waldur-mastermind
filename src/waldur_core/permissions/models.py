import contextlib
from contextvars import ContextVar
from typing import TYPE_CHECKING, cast

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from model_utils import FieldTracker
from model_utils.models import TimeStampedModel
from model_utils.tracker import FieldInstanceTracker

from waldur_core.core.managers import GenericKeyMixin
from waldur_core.core.mixins import ScopeMixin
from waldur_core.core.models import DescribableMixin, User, UuidMixin
from waldur_core.logging.mixins import LoggableMixin

from . import signals
from .atomic_scopes import role_change_transaction
from .enums import ROLE_DESCRIPTIONS, ROLE_TEMPLATES

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager

# Whether system roles found in this context may be cached: not inside work
# that is always rolled back, whose roles the process must never see.
_caching_system_roles = ContextVar("caching_system_roles", default=True)


class RoleManager(models.Manager):
    _cache: dict[str, "Role"] = {}

    @staticmethod
    @contextlib.contextmanager
    def uncached():
        """Look system roles up without caching them, in this context only:
        for work that is rolled back, so that a role it creates -- or reads
        back after creating it -- never reaches another thread through the
        process-wide cache."""
        token = _caching_system_roles.set(False)
        try:
            yield
        finally:
            _caching_system_roles.reset(token)

    def get_system_role(self, name: str, content_type) -> "Role":
        cache_key = cast("str", name.value) if hasattr(name, "value") else name
        if cache_key in self._cache:
            return self._cache[cache_key]
        defaults = {
            "is_system_role": True,
            "content_type": content_type,
            # Without this a role first created here (rather than by a
            # seeding migration) has a blank description, and the UI falls
            # back to showing the raw enum name.
            "description": ROLE_DESCRIPTIONS.get(cache_key, ""),
        }
        template_name = ROLE_TEMPLATES.get(cache_key)
        if template_name:
            defaults["template"] = self.get_system_role(template_name, content_type)
        role, created = self.get_or_create(name=cache_key, defaults=defaults)
        # A role created here is in a transaction that may yet roll back, and
        # the cache is shared by every thread of the process: it is cached
        # once it is read back.
        if not created and _caching_system_roles.get():
            self._cache[cache_key] = role
        return role

    @classmethod
    def clear_cache(cls):
        cls._cache.clear()


class Role(DescribableMixin, UuidMixin):
    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        availability: RelatedManager["RoleAvailability"]

    permissions: models.Manager["RolePermission"]

    name = models.CharField(db_index=True, max_length=150)
    is_system_role = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    objects: RoleManager = RoleManager()
    content_type = models.ForeignKey(
        to=ContentType,
        on_delete=models.CASCADE,
        null=False,
        blank=False,
        related_name="+",
    )
    # The role this one was cloned from (organization-scoped clones only).
    # SET_NULL so removing a template never cascades away its clones.
    template = models.ForeignKey(
        to="self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="clones",
    )

    class Meta:
        ordering = ["name", "id"]

    def save(self, *args, **kwargs):
        # Enforce name+content_type uniqueness for non-resource scopes.
        # Resource/ResourceProject roles can have duplicate names
        # because different offerings define their own roles.
        if self.content_type_id:
            model_name = self.content_type.model
            if model_name not in ("resource", "resourceproject"):
                qs = Role.objects.filter(name=self.name, content_type=self.content_type)
                if self.pk:
                    qs = qs.exclude(pk=self.pk)
                if qs.exists():
                    raise ValidationError(
                        {
                            "name": "A role with this name already exists for this scope type."
                        }
                    )
        super().save(*args, **kwargs)

    def add_permission(self, name):
        RolePermission.objects.get_or_create(role=self, permission=name)

    def delete_permission(self, name):
        RolePermission.objects.filter(role=self, permission=name).delete()

    def __str__(self):
        return f"{self.name} ({self.is_active})"


class RoleAvailability(UuidMixin):
    """Controls where a Role can be assigned.

    When no RoleAvailability records exist for a role, it is available
    everywhere (system role behavior). When records exist, the role is
    only usable in those scopes (typically a specific Offering, Customer
    or similar).

    Logical "kind" grouping (e.g. all offerings of a Rancher-cluster
    profile) is expressed via :class:`marketplace.OfferingProfile` —
    binding an offering to a profile creates one RoleAvailability per
    catalog role on that offering, reconciled via Celery tasks.
    """

    role = models.ForeignKey(
        Role, on_delete=models.CASCADE, related_name="availability"
    )
    content_type = models.ForeignKey(
        ContentType, on_delete=models.CASCADE, related_name="+"
    )
    object_id = models.PositiveIntegerField()
    scope = GenericForeignKey("content_type", "object_id")

    class Meta:
        unique_together = ("role", "content_type", "object_id")


class CustomerRoleConcealment(UuidMixin):
    """Hides a role within a specific scope (deny-list).

    :class:`RoleAvailability` is an allow-list and cannot subtract a
    globally-available (system) role from a single organization. A concealment
    record does exactly that: when one exists for ``(role, scope)``, the role can
    no longer be granted on that scope or its descendants, and it is hidden from
    that scope's role pickers. Existing grants are left untouched
    (block-new-only).

    The scope is generic (mirroring :class:`RoleAvailability`) to keep the
    permissions app independent of ``structure``; in practice it is always a
    Customer.
    """

    role = models.ForeignKey(
        Role, on_delete=models.CASCADE, related_name="concealments"
    )
    content_type = models.ForeignKey(
        ContentType, on_delete=models.CASCADE, related_name="+"
    )
    object_id = models.PositiveIntegerField()
    scope = GenericForeignKey("content_type", "object_id")

    class Meta:
        unique_together = ("role", "content_type", "object_id")


class UserRoleManager(GenericKeyMixin, models.Manager):
    pass


class UserRole(TimeStampedModel, ScopeMixin, UuidMixin):
    user = models.ForeignKey[User](
        on_delete=models.CASCADE, to=settings.AUTH_USER_MODEL, db_index=True
    )
    role = models.ForeignKey(on_delete=models.CASCADE, to=Role, db_index=True)
    created_by = models.ForeignKey["User | None"](
        on_delete=models.CASCADE,
        to=settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        related_name="+",
    )
    revoked_by = models.ForeignKey["User | None"](
        on_delete=models.SET_NULL,
        to=settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        related_name="+",
    )
    revoke_reason = models.CharField(max_length=255, blank=True, default="")
    grant_reason = models.TextField(
        blank=True,
        default="",
        help_text=(
            "Why the role was granted, as given by whoever granted it, e.g. "
            "the signed contract a reviewer's access rests on. Empty when no "
            "reason was given."
        ),
    )
    source = models.CharField(
        max_length=150,
        blank=True,
        default="",
        db_index=True,
        help_text=(
            "Provenance of a machine-issued grant, e.g. 'rule:<uuid>'. Empty for "
            "grants made by a person. Only rows carrying a source are eligible "
            "for automatic reconciliation."
        ),
    )
    expiration_time = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(null=True, default=True, db_index=True)
    tracker = cast(
        FieldInstanceTracker, FieldTracker(fields=["expiration_time", "is_active"])
    )
    objects = UserRoleManager()

    def set_expiration_time(self, expiration_time, current_user=None, reason=None):
        # Saving resets the field tracker, so receivers are told the old value.
        old_expiration_time = self.expiration_time
        self.expiration_time = expiration_time
        self.save(update_fields=["expiration_time"])
        if not reason:
            if current_user:
                reason = "Manual role update via API"
            else:
                reason = "System-initiated role update"
        signals.role_updated.send(
            sender=self.__class__,
            instance=self,
            current_user=current_user,
            reason=reason,
            old_expiration_time=old_expiration_time,
        )

    def revoke(self, current_user=None, reason=None, scope_deleted=False):
        """End the grant. ``scope_deleted`` tells the signal's receivers that
        it ends because its scope is being deleted, so that they leave alone
        what is deleted along with the scope."""
        if not self.is_active:
            # user role is already revoked
            return
        self.is_active = False
        self.expiration_time = timezone.now()
        self.revoked_by = current_user
        self.revoke_reason = reason or ""
        self.save(
            update_fields=[
                "is_active",
                "expiration_time",
                "revoked_by",
                "revoke_reason",
            ]
        )
        signals.role_revoked.send(
            sender=self.__class__,
            instance=self,
            current_user=current_user,
            reason=reason,
            scope_deleted=scope_deleted,
        )

    def restore(self, current_user=None, reason=None, grant_reason=None):
        """Reactivate a revoked grant. ``reason`` goes to the audit event;
        ``grant_reason``, when given, replaces the reason stored on the grant,
        which otherwise still says why it was first made."""
        if self.is_active:
            # user role is already active
            return
        self.is_active = True
        self.expiration_time = None
        self.revoked_by = None
        self.revoke_reason = ""
        update_fields = ["is_active", "expiration_time", "revoked_by", "revoke_reason"]
        if grant_reason:
            self.grant_reason = grant_reason
            update_fields.append("grant_reason")
        with role_change_transaction(self.scope):
            self.save(update_fields=update_fields)
            signals.role_granted.send(
                sender=self.__class__,
                instance=self,
                current_user=current_user,
                reason=reason,
            )

    class Meta:
        ordering = ["created", "id"]

    def __str__(self):
        return f"{self.user.username} ({self.role}, {self.expiration_time}, {self.is_active})"


class GlobalRoleScope(LoggableMixin, UuidMixin):
    """The one site-wide scope a global role is granted on.

    A permission held here applies to every object. See
    ``permissions.utils.has_permission``. A model's ``list_permission``,
    held here, lists every row of that model. ``User.is_support`` remains
    the blanket read that does not depend on a particular permission.

    ``singleton`` keeps the table to one row, which is the scope
    ``get_global_role_scope`` grants on. Grant with
    ``permissions.utils.grant_global_role``.
    """

    singleton = models.BooleanField(default=True, unique=True, editable=False)

    class Meta:
        verbose_name = "Global role scope"

    # No organisation. ``_get_customer`` reads Permissions.customer_path and
    # returns None when it is unset, so granting the role still logs.
    class Permissions:
        customer_path = None
        project_path = None

    @property
    def name(self):
        return "Global"

    def __str__(self):
        return self.name


class RolePermission(models.Model):
    role = models.ForeignKey(
        on_delete=models.CASCADE, to=Role, db_index=True, related_name="permissions"
    )
    permission = models.CharField(max_length=100, db_index=True)

    class Meta:
        unique_together = ("role", "permission")
