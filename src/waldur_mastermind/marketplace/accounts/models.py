from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Literal, cast

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Index, Q, UniqueConstraint
from django.utils.translation import gettext_lazy as _
from django_fsm import FSMIntegerField, transition
from model_utils import FieldTracker
from model_utils.models import TimeStampedModel
from model_utils.tracker import FieldInstanceTracker

from waldur_core.core import fields as core_fields
from waldur_core.core import models as core_models
from waldur_core.core.models import User
from waldur_core.logging.mixins import LoggableMixin
from waldur_core.structure import models as structure_models
from waldur_mastermind.common import mixins as common_mixins
from waldur_mastermind.marketplace.enums import (
    DELETION_FLOW_OFFERING_USER_STATES,
    CourseAccountState,
    OfferingUserRuntimeStates,
    OfferingUserStates,
    RobotAccountStates,
    ServiceAccountState,
)


class BaseAccount(
    TimeStampedModel,
    core_models.UuidMixin,
    common_mixins.BackendMetadataMixin,
    LoggableMixin,
):
    """
    A login/POSIX account held by a Waldur user within one namespace.

    Subclasses supply the namespace: :class:`OfferingUser` scopes the account to a
    single offering, :class:`ServiceProviderAccount` to a whole service provider. The
    provider scope exists for the shared-directory topology, where one LDAP tree
    fronts several offerings and the same person must resolve to one username, one
    UID and one home directory everywhere.

    Everything that describes the *account* lives here. What stays on the subclass
    is the scope FK — and, on OfferingUser, the per-service facts (terms-of-service
    consent, checklists, restriction) that are deliberately not shared.
    """

    if TYPE_CHECKING:
        # Each subclass tracks its own fields.
        tracker: FieldInstanceTracker

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    username = models.CharField(max_length=100, blank=True, null=True)
    is_restricted = models.BooleanField(
        default=False,
        help_text=_("Signal to service if the user account is restricted or not"),
    )
    state = FSMIntegerField(
        default=OfferingUserStates.CREATION_REQUESTED,
        choices=OfferingUserStates.choices,
    )
    runtime_state = models.CharField(
        max_length=50,
        default=OfferingUserRuntimeStates.ACTIVE,
        choices=OfferingUserRuntimeStates.choices,
        help_text=_(
            "Operational/access state of the user account. "
            "Separate from lifecycle state; can be set by the service provider at any time."
        ),
    )
    service_provider_comment = models.TextField(
        blank=True,
        help_text=_(
            "Additional comment for pending states like validation or account linking"
        ),
    )
    service_provider_comment_url = models.URLField(
        blank=True,
        help_text=_(
            "URL link for additional information or actions related to service provider comment"
        ),
    )

    class Meta:
        app_label = "marketplace"
        abstract = True
        ordering = ["username", "id"]

    # The comment explains a pending state; it no longer applies once the account is OK.
    SERVICE_PROVIDER_COMMENT_FIELDS = (
        "service_provider_comment",
        "service_provider_comment_url",
    )

    def _clear_service_provider_comment(self):
        self.service_provider_comment = ""
        self.service_provider_comment_url = ""

    @transition(
        field=state,
        source=[
            OfferingUserStates.CREATION_REQUESTED,
            OfferingUserStates.ERROR_CREATING,
        ],
        target=OfferingUserStates.CREATING,
    )
    def begin_creating(self):
        pass

    @transition(
        field=state,
        source=[
            OfferingUserStates.CREATION_REQUESTED,
            OfferingUserStates.CREATING,
            OfferingUserStates.PENDING_ACCOUNT_LINKING,
            OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
            OfferingUserStates.ERROR_CREATING,
            OfferingUserStates.ERROR_DELETING,
            OfferingUserStates.DELETION_REQUESTED,
            OfferingUserStates.DELETING,
        ],
        target=OfferingUserStates.OK,
    )
    def set_ok(self):
        self._clear_service_provider_comment()

    @transition(
        field=state,
        source=[
            OfferingUserStates.CREATING,
            OfferingUserStates.ERROR_CREATING,
            OfferingUserStates.PENDING_ACCOUNT_LINKING,
        ],
        target=OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
    )
    def set_pending_additional_validation(self, comment=None, comment_url=None):
        if comment is not None:
            self.service_provider_comment = comment
        if comment_url is not None:
            self.service_provider_comment_url = comment_url

    @transition(
        field=state,
        source=[
            OfferingUserStates.CREATING,
            OfferingUserStates.ERROR_CREATING,
            OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
        ],
        target=OfferingUserStates.PENDING_ACCOUNT_LINKING,
    )
    def set_pending_account_linking(self, comment=None, comment_url=None):
        if comment is not None:
            self.service_provider_comment = comment
        if comment_url is not None:
            self.service_provider_comment_url = comment_url

    @transition(
        field=state,
        source=[
            OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
            OfferingUserStates.PENDING_ACCOUNT_LINKING,
        ],
        target=OfferingUserStates.OK,
    )
    def set_validation_complete(self):
        self._clear_service_provider_comment()

    @transition(
        field=state,
        source=[
            OfferingUserStates.OK,
            OfferingUserStates.CREATING,
            OfferingUserStates.PENDING_ACCOUNT_LINKING,
            OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
            OfferingUserStates.ERROR_CREATING,
        ],
        target=OfferingUserStates.DELETION_REQUESTED,
    )
    def request_deletion(self):
        pass

    @transition(
        field=state,
        source=[
            OfferingUserStates.DELETION_REQUESTED,
            OfferingUserStates.ERROR_DELETING,
        ],
        target=OfferingUserStates.DELETING,
    )
    def set_deleting(self):
        pass

    @transition(
        field=state,
        source=[
            OfferingUserStates.CREATION_REQUESTED,
            OfferingUserStates.DELETING,
        ],
        target=OfferingUserStates.DELETED,
    )
    def set_deleted(self):
        pass

    @transition(
        field=state,
        source=list(DELETION_FLOW_OFFERING_USER_STATES),
        target=OfferingUserStates.OK,
    )
    def restore(self):
        """A departed member is back: the account is live again under its old name.

        Distinct from ``set_ok`` in accepting DELETED as a source. A provider that
        parks a departing account (disables the directory entry, keeps uid and
        username) re-enables it when the account is presented live again, so the
        record must be able to come back from DELETED rather than asking for a
        brand-new account under a new name.
        """
        self._clear_service_provider_comment()

    @transition(
        field=state,
        source=[
            OfferingUserStates.CREATION_REQUESTED,
            OfferingUserStates.CREATING,
            OfferingUserStates.PENDING_ACCOUNT_LINKING,
            OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
        ],
        target=OfferingUserStates.ERROR_CREATING,
    )
    def set_error_creating(self):
        pass

    @transition(
        field=state,
        source=[OfferingUserStates.DELETION_REQUESTED, OfferingUserStates.DELETING],
        target=OfferingUserStates.ERROR_DELETING,
    )
    def set_error_deleting(self):
        pass

    @transition(field=state, source="*", target=OfferingUserStates.ERROR_CREATING)
    def set_error(self):
        """Legacy method for backward compatibility - defaults to creation error."""
        pass

    def save(self, *args, **kwargs):
        # Set state to OK when username is known at creation time or when changed
        # This is triggered by:
        # 1. Creation with username (not self.pk)
        # 2. Direct username field updates (self.tracker.has_changed("username"))
        # 3. Signal handlers that call save() without update_fields (e.g., FreeIPA profile creation)
        if (
            self.username
            and self.state
            in (
                OfferingUserStates.CREATION_REQUESTED,
                OfferingUserStates.CREATING,
                OfferingUserStates.PENDING_ACCOUNT_LINKING,
                OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
                OfferingUserStates.ERROR_CREATING,
            )
            and (self.tracker.has_changed("username") or not self.pk)
        ):
            self.set_ok()
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = {*kwargs["update_fields"], "state"}
        # Moving to OK clears the comment in memory; persist that even when
        # the caller only listed "state".
        update_fields = kwargs.get("update_fields")
        if (
            update_fields is not None
            and "state" in update_fields
            and self.state == OfferingUserStates.OK
            and self.tracker.has_changed("state")
        ):
            kwargs["update_fields"] = {
                *update_fields,
                *(
                    field
                    for field in self.SERVICE_PROVIDER_COMMENT_FIELDS
                    if self.tracker.has_changed(field)
                ),
            }
        super().save(*args, **kwargs)

    def get_log_fields(self):
        return (
            "user",
            "username",
            "is_restricted",
            "get_state_display",
            "runtime_state",
            "service_provider_comment",
            "service_provider_comment_url",
        )


class ServiceProviderAccount(BaseAccount):
    """
    One account per user per service provider, for providers running a shared directory.

    An offering resolves to a provider account when its scope resolves to
    ``provider`` (see :meth:`Offering.resolve_account_scope`). Every
    :class:`OfferingUser` of that provider then points here and reads its username
    and POSIX attributes through, so the provider's directory sees one entry per
    person however many of its offerings they use.

    The provider scope is the same one :class:`PosixIdPool` already uses by default,
    so a provider account and its UID/GID come from the same boundary.
    """

    service_provider = models.ForeignKey(
        "marketplace.ServiceProvider",
        on_delete=models.CASCADE,
        related_name="provider_accounts",
    )

    tracker = cast(
        FieldInstanceTracker,
        FieldTracker(
            fields=[
                "username",
                "state",
                "runtime_state",
                "is_restricted",
                "service_provider_comment",
                "service_provider_comment_url",
                # Tracked so a POSIX identity change fires the update event: the
                # payload carries uidnumber/primarygroup, and a directory writer
                # that never hears about them is the whole point missed.
                "backend_metadata",
            ]
        ),
    )

    class Meta(BaseAccount.Meta):
        app_label = "marketplace"
        abstract = False
        verbose_name = _("Service provider account")
        unique_together = ("service_provider", "user")
        indexes = [
            Index(
                fields=["service_provider", "user"],
                name="mp_spaccount_provider_user_idx",
            ),
        ]
        constraints = [
            # One name per directory: two people at the same provider must never
            # share a username. Unnamed accounts (still awaiting one) are exempt.
            UniqueConstraint(
                fields=["service_provider", "username"],
                condition=Q(username__isnull=False) & ~Q(username=""),
                name="marketplace_spaccount_unique_username",
            ),
        ]

    @classmethod
    def get_url_name(cls):
        return "marketplace-service-provider-account"

    def get_log_fields(self):
        return ("service_provider", *super().get_log_fields())

    def __str__(self) -> str:
        return f"{self.service_provider}: {self.username}"


class OfferingUser(BaseAccount):
    """
    User accounts within offerings.

    Manages user accounts with username mapping and restriction flags.
    Provides user management functionality for offering-specific
    access control and account management.

    When ``service_provider_account`` is set the account is owned at provider level:
    ``username`` and ``backend_metadata`` are projections of that row, kept as
    columns so existing querysets, filters and ordering keep working, and written
    only through the parent. ``is_restricted`` and the consent/checklist records
    stay per offering — they are facts about a service, not about an account.
    """

    offering = models.ForeignKey("marketplace.Offering", on_delete=models.CASCADE)
    service_provider_account = models.ForeignKey(
        ServiceProviderAccount,
        # RESTRICT, not PROTECT: both models hang off User with CASCADE, so
        # deleting a user collects the provider account and its offering
        # accounts in one pass. PROTECT refuses that even though the
        # referencing rows are themselves being deleted; RESTRICT allows it
        # while still refusing a direct delete that would orphan a live one,
        # which is the ordering guarantee this FK exists for.
        on_delete=models.RESTRICT,
        null=True,
        blank=True,
        related_name="offering_users",
        help_text=_(
            "Provider-level account backing this one. When set, the username and "
            "POSIX attributes are owned there and must not be written here."
        ),
    )
    # The password the site agent created the user's account with at the backend
    # (e.g. an Open WebUI chat account), Fernet-encrypted. Only the user reveals
    # it. It is the *initial* password: a change the user makes at the backend
    # never reaches Waldur, so after one it no longer works. Wiped on deletion
    # and on a username change (_initial_password_is_stale). db_default keeps the
    # default in Postgres, so an insert that does not name the column (a pod still
    # on the old code during a rolling deploy, or raw SQL) still gets ''.
    initial_password_ciphertext = core_fields.CiphertextField(
        blank=True, default="", db_default=""
    )

    tracker = cast(
        FieldInstanceTracker,
        FieldTracker(
            fields=[
                "username",
                "state",
                "runtime_state",
                "is_restricted",
                "service_provider_comment",
                "service_provider_comment_url",
            ]
        ),
    )

    class Meta(BaseAccount.Meta):
        app_label = "marketplace"
        abstract = False
        unique_together = ("offering", "user")
        indexes = [
            Index(fields=["offering", "user"], name="mp_offeringuser_offer_user_idx"),
        ]

    @property
    def is_provider_backed(self) -> bool:
        """Whether the account is owned by a ServiceProviderAccount rather than here."""
        return self.service_provider_account_id is not None

    def pull_from_provider_account(self) -> bool:
        """Copy the provider account's **identity** down onto this row.

        Only ``username`` and ``backend_metadata`` are delegated: they describe the
        person's account at the provider, and the columns here are a cache of them
        so querysets, the ordering and ``OfferingUserFilter`` (which searches
        ``backend_metadata__uidnumber``) keep working.

        ``state``, ``runtime_state`` and ``is_restricted`` are deliberately NOT
        delegated. They describe *this association* -- whether the user still holds
        this offering, and whether they are restricted on it -- and the provider
        account's own release works by counting offering accounts that are still
        live. Delegating ``state`` makes that count constant and the two-stage
        deletion impossible.

        Returns whether anything changed, so callers can skip a pointless save.
        """
        parent = self.service_provider_account
        if parent is None:
            return False
        changed = False
        if self.username != parent.username:
            self.username = parent.username
            changed = True
        if self.backend_metadata != parent.backend_metadata:
            self.backend_metadata = dict(parent.backend_metadata or {})
            changed = True
        return changed

    def save(self, *args, **kwargs):
        """Refuse a delegated write on a backed account.

        The serializer refuses one on the API path, but several older paths set
        ``username`` straight on the model — ``set_offerings_username``,
        ``refresh_offering_usernames``, the FreeIPA and identity-claim signal
        handlers, and the remote-sync task. This used to re-sync them silently,
        which stopped the divergence but left the caller believing a write had
        landed: the remote sync rewrote a username every hour and had it
        reverted every hour, logging nothing.

        A caller's own write is told apart from a legitimate one by comparing
        against the parent rather than by inspecting the caller. Every path that
        is allowed to touch these columns — ``propagate_provider_account``,
        adoption, the provider-aware creator — calls
        ``pull_from_provider_account()`` first, so the values already match and
        nothing here fires. A path that assigned its own value does not match,
        and that is exactly the case worth refusing.

        On insert there is nothing to refuse: a new backed row simply takes the
        parent's values, which is how the creator builds one.
        """
        if self.service_provider_account_id:
            if self._state.adding:
                self.pull_from_provider_account()
            else:
                self._refuse_delegated_write()
        if self._initial_password_is_stale():
            self.initial_password_ciphertext = ""
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = {
                    *kwargs["update_fields"],
                    "initial_password_ciphertext",
                }
        return super().save(*args, **kwargs)

    def _initial_password_is_stale(self) -> bool:
        """Whether the stored initial password no longer opens the account it was for.

        It belongs to the backend account the agent created: once the account is
        gone (DELETED) or replaced (a set username changed, or was removed), the
        password is wiped. The agent stores the new account's password on its
        next pass. A first username wipes nothing, and DELETION_REQUESTED and
        DELETING keep it, since both can still go back to OK.

        Decided from the tracked state and username, not from the value held in
        memory: an instance loaded before the agent stored a password still
        wipes the stored one.
        """
        if not self.pk:
            return False
        deleted = (
            self.tracker.has_changed("state")
            and self.state == OfferingUserStates.DELETED
        )
        renamed = self.tracker.has_changed("username") and bool(
            self.tracker.previous("username")
        )
        return deleted or renamed

    def _refuse_delegated_write(self):
        parent = self.service_provider_account
        if parent is None:
            return
        diverged = [
            field
            for field in ("username", "backend_metadata")
            if getattr(self, field) != getattr(parent, field)
        ]
        if diverged:
            raise ValidationError(
                f"{', '.join(sorted(diverged))} on offering account {self.pk} "
                f"{'is' if len(diverged) == 1 else 'are'} owned by service "
                f"provider account {parent.uuid.hex}. Change it there and let it "
                f"propagate; writing it here would be undone."
            )

    def get_log_fields(self):
        return ("offering", *super().get_log_fields())

    def __str__(self) -> str:
        return f"{self.offering.name}: {self.username}"


class AccountCreationFailure(models.Model):
    """Why Waldur last failed to create a user's account in an offering.

    One row per (offering, user), overwritten on every failure, so the offering
    page can say why a member is still without an account. It is kept apart from
    the event log on purpose: events are a history, may be pruned by
    ``EVENT_RETENTION_DAYS``, and finding the latest one per member means
    searching JSON context. The row is removed once the account exists.
    """

    offering = models.ForeignKey(
        "marketplace.Offering",
        on_delete=models.CASCADE,
        related_name="+",
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="+")
    reason = models.TextField(blank=True)
    first_failed_at = models.DateTimeField()
    last_failed_at = models.DateTimeField()

    class Meta:
        app_label = "marketplace"
        constraints = [
            UniqueConstraint(
                fields=["offering", "user"],
                name="marketplace_account_creation_failure_unique",
            )
        ]

    def __str__(self):
        return f"{self.user} on {self.offering}: {self.reason}"


class OfferingUserGroup(TimeStampedModel, common_mixins.BackendMetadataMixin):
    """
    User groups for offerings.

    Provides user group functionality for offerings with project
    associations. Used for managing group-based access control
    and permissions within offerings.
    """

    projects = models.ManyToManyField(structure_models.Project, blank=True)
    offering = models.ForeignKey("marketplace.Offering", on_delete=models.CASCADE)

    def __str__(self):
        return "Offering user group for %s" % self.offering


class OfferingRoleGroup(TimeStampedModel, common_mixins.BackendMetadataMixin):
    """
    Per-(offering, scope, role) groups materialised in glauth output.

    Each row corresponds to one LDAP group exposed by the offering's
    glauth integration. The scope is a Resource or a ResourceProject;
    the role is an offering-custom Role. ``backend_metadata`` carries
    the allocated ``gid`` and the cached rendered ``name`` so renames
    of role/resource don't break already-published TOML.

    Rows are created lazily on first matching UserRole assignment and
    purged when the scope is deleted. Distinct from OfferingUserGroup
    (project-mapped, gid-only naming) — the two coexist.
    """

    offering = models.ForeignKey(
        "marketplace.Offering", on_delete=models.CASCADE, related_name="role_groups"
    )
    content_type = models.ForeignKey(
        ContentType, on_delete=models.CASCADE, related_name="+"
    )
    object_id = models.PositiveIntegerField()
    scope = GenericForeignKey("content_type", "object_id")
    role = models.ForeignKey(
        "permissions.Role", on_delete=models.CASCADE, related_name="+"
    )

    class Meta:
        app_label = "marketplace"
        unique_together = ("offering", "content_type", "object_id", "role")
        indexes = [models.Index(fields=["content_type", "object_id"])]

    def __str__(self):
        return f"Offering role group {self.role.name} on {self.scope} ({self.offering})"


class BaseServiceAccount(
    TimeStampedModel,
    core_models.UuidMixin,
    LoggableMixin,
    core_models.ErrorMessageMixin,
):
    """
    Abstract base class for service accounts.

    Provides common functionality for service accounts with username,
    description, and error handling. Used as base for different
    service account types.
    """

    username = models.CharField(max_length=32, blank=True)
    description = models.TextField(blank=True)
    state = FSMIntegerField(
        default=ServiceAccountState.OK,
        choices=ServiceAccountState.choices,
    )
    get_state_display: Callable[[], Literal["OK", "Closed", "Erred"]]

    class Meta:
        app_label = "marketplace"
        abstract = True
        ordering = ["created", "id"]

    def get_log_fields(self):
        return ("username",)

    @transition(
        field=state, source=ServiceAccountState.ERRED, target=ServiceAccountState.OK
    )
    def set_state_ok(self):
        pass

    @transition(
        field=state,
        source=[ServiceAccountState.OK, ServiceAccountState.ERRED],
        target=ServiceAccountState.CLOSED,
    )
    def set_state_closed(self):
        pass

    @transition(field=state, source="*", target=ServiceAccountState.ERRED)
    def set_state_erred(self):
        pass


class ScopedServiceAccount(BaseServiceAccount):
    """
    Abstract scoped service account.

    Extends BaseServiceAccount with email and identifier fields.
    Provides scoped service account functionality with additional
    user details and scope-specific management.
    """

    class Meta(BaseServiceAccount.Meta):
        app_label = "marketplace"
        abstract = True

    email = models.EmailField(max_length=320, default="", blank=True)
    preferred_identifier = models.CharField(max_length=32, blank=True)

    @property
    def scope(self) -> structure_models.Project | structure_models.Customer | None:
        """The project or the customer the account belongs to."""
        raise NotImplementedError

    def __str__(self):
        return f"Service account {self.username} for {self.scope}"


class ProjectServiceAccount(ScopedServiceAccount):
    """
    Service account scoped to projects.

    Provides service account functionality scoped to specific projects.
    Used for project-level resource access management and automation.
    """

    project = models.ForeignKey(
        on_delete=models.CASCADE,
        to=structure_models.Project,
        null=True,
        blank=True,
    )

    tracker = cast(
        FieldInstanceTracker,
        FieldTracker(
            fields=["username", "email", "description", "preferred_identifier", "state"]
        ),
    )

    class Meta(ScopedServiceAccount.Meta):
        app_label = "marketplace"
        verbose_name = _("Project service account")

    def __str__(self):
        return f"Project service account {self.username} for {self.project}"

    @property
    def scope(self) -> structure_models.Project | None:
        return self.project


class CustomerServiceAccount(ScopedServiceAccount):
    """
    Service account scoped to customers.

    Provides service account functionality scoped to specific customers.
    Used for organization-level access management and automation.
    """

    customer = models.ForeignKey(
        on_delete=models.CASCADE,
        to=structure_models.Customer,
        null=True,
        blank=True,
    )

    tracker = cast(
        FieldInstanceTracker,
        FieldTracker(
            fields=["username", "email", "description", "preferred_identifier", "state"]
        ),
    )

    class Meta(ScopedServiceAccount.Meta):
        app_label = "marketplace"
        verbose_name = _("Customer service account")

    def __str__(self):
        return f"Customer service account {self.username} for {self.customer}"

    @property
    def scope(self) -> structure_models.Customer | None:
        return self.customer


class RobotAccount(
    BaseServiceAccount, common_mixins.BackendMetadataMixin, core_models.BackendMixin
):
    """
    Automated service account for resources.

    Provides automated service account functionality with state management,
    key storage, and user access control. Used for automated resource
    access and API integration.
    """

    resource = models.ForeignKey("marketplace.Resource", on_delete=models.CASCADE)
    keys = models.JSONField(blank=True, default=list)
    get_state_display: Callable[[], str]
    responsible_user = models.ForeignKey(
        on_delete=models.SET_NULL,
        to=User,
        null=True,
        blank=True,
        related_name="+",
    )

    # Get base fields from BaseServiceAccount's tracker and add new ones
    tracker = cast(
        FieldInstanceTracker,
        FieldTracker(fields=["username", "state", "resource", "type", "keys"]),
    )

    users = models.ManyToManyField(
        User, blank=True, help_text=_("Users who have access to this robot account.")
    )

    type = models.CharField(max_length=5, help_text=_("Type of the robot account."))

    state = FSMIntegerField(
        default=RobotAccountStates.REQUESTED, choices=RobotAccountStates.choices
    )

    @transition(
        field=state,
        source=RobotAccountStates.REQUESTED,
        target=RobotAccountStates.CREATING,
    )
    def begin_creating(self):
        pass

    @transition(
        field=state,
        source=[RobotAccountStates.CREATING, RobotAccountStates.ERROR],
        target=RobotAccountStates.OK,
    )
    def set_ok(self):
        pass

    @transition(
        field=state,
        source=RobotAccountStates.OK,
        target=RobotAccountStates.REQUESTED_DELETION,
    )
    def request_deletion(self):
        pass

    @transition(
        field=state,
        source=RobotAccountStates.REQUESTED_DELETION,
        target=RobotAccountStates.DELETED,
    )
    def set_deleted(self):
        pass

    @transition(field=state, source="*", target=RobotAccountStates.ERROR)
    def set_error(self):
        pass

    class Meta:
        app_label = "marketplace"
        unique_together = ("resource", "type")
        ordering = ["created", "id"]

    def get_log_fields(self):
        return super().get_log_fields() + ("type",)

    def __str__(self):
        return f"Robot account {self.username} for {self.resource}"


class CourseAccount(
    core_models.UuidMixin,
    TimeStampedModel,
    LoggableMixin,
    core_models.ErrorMessageMixin,
    core_models.DescribableMixin,
):
    project = models.ForeignKey(
        to=structure_models.Project,
        on_delete=models.CASCADE,
    )
    user = models.ForeignKey(
        to=core_models.User,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
    )
    state = FSMIntegerField(
        default=CourseAccountState.OK,
        choices=CourseAccountState.choices,
    )
    email = models.EmailField(max_length=320, default="")
    tracker = cast(
        FieldInstanceTracker,
        FieldTracker(fields=["email", "description", "state", "user"]),
    )
    get_state_display: Callable[[], Literal["OK", "Closed", "Erred"]]

    class Meta:
        app_label = "marketplace"
        verbose_name = _("Course account")
        ordering = ["created", "id"]

    def __str__(self):
        user_name = self.user.username if self.user else "unknown"
        return f"Course account for {user_name} in {self.project}"

    @transition(
        field=state,
        source=[CourseAccountState.ERRED, CourseAccountState.PENDING],
        target=CourseAccountState.OK,
    )
    def set_state_ok(self):
        pass

    @transition(
        field=state,
        # PENDING is included because closing goes through it too: the
        # destroy action and the project pre_delete handler both move the
        # account to PENDING before the close task actually runs.
        source=[
            CourseAccountState.OK,
            CourseAccountState.ERRED,
            CourseAccountState.PENDING,
        ],
        target=CourseAccountState.CLOSED,
    )
    def set_state_closed(self):
        pass

    @transition(field=state, source="*", target=CourseAccountState.ERRED)
    def set_state_erred(self):
        pass

    @transition(field=state, source="*", target=CourseAccountState.PENDING)
    def set_state_pending(self):
        pass
