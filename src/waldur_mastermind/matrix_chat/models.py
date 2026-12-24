from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.utils import timezone
from django_fsm import FSMField, transition
from model_utils.models import TimeStampedModel

from waldur_core.core import fields as core_fields
from waldur_core.core import models as core_models
from waldur_core.core.models import User
from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.models import UserRole
from waldur_core.structure.models import Customer, Project

from . import scopes

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager


class CryptoLeaseKinds:
    BOOTSTRAP = "bootstrap"
    RESET = "reset"
    # Escrowing a recovery key the user brings from another client.
    IMPORT = "import"
    CHOICES = ((BOOTSTRAP, "Set up"), (RESET, "Reset"), (IMPORT, "Import"))


class EmailLevels:
    OFF = "off"
    MENTIONS = "mentions"
    ALL = "all"

    CHOICES = ((OFF, "Off"), (MENTIONS, "Mentions"), (ALL, "All"))


class MatrixUserProfile(core_models.UuidMixin, TimeStampedModel):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="matrix_profile",
    )
    matrix_user_id = models.CharField(
        max_length=255,
        unique=True,
        help_text="Full Matrix user ID, e.g. @user:domain",
    )
    provisioned = models.BooleanField(
        default=False,
        help_text="True after the user has been provisioned via Admin API",
    )
    provisioned_at = models.DateTimeField(null=True, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_web_session_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When Waldur last signed the user in on a web chat device. "
        "Cleared once none of those devices is left, so the daily prune only "
        "asks the homeserver about users who may still have one.",
    )
    # End-to-end encryption. The recovery key unlocks the user's secret storage
    # (cross-signing keys, key backup, dehydrated device) and is returned only in
    # the user's own web chat session. The lease admits one browser at a time to
    # setting encryption up, or resetting it, so two tabs can't each write secret
    # storage and leave neither recovery key working.
    recovery_key = core_fields.EncryptedTextField(blank=True, default="")
    crypto_lease = models.CharField(max_length=64, blank=True, default="")
    crypto_lease_kind = models.CharField(
        max_length=16, blank=True, default="", choices=CryptoLeaseKinds.CHOICES
    )
    crypto_lease_expires_at = models.DateTimeField(null=True, blank=True)
    # Set while a reset's temporary Matrix password may still work; a periodic
    # sweep replaces any left past this time, so a lost task can't leave it.
    crypto_temporary_password_until = models.DateTimeField(null=True, blank=True)
    # The user's master cross-signing key as the bot first saw it, for users
    # whose recovery key Waldur doesn't hold. The bot writes room history only
    # into a backup this key vouches for, until a key escrowed through Waldur
    # clears it.
    pinned_master_key = models.CharField(max_length=255, blank=True, default="")
    # db_default too: during a rolling upgrade, pods still on the code from
    # before this column insert profiles without it.
    email_level = models.CharField(
        max_length=16,
        choices=EmailLevels.CHOICES,
        default=EmailLevels.OFF,
        db_default=EmailLevels.OFF,
        help_text="Which chat activity the user is emailed about.",
    )
    email_level_changed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the email level last changed; the first mail at level "
        "All lists nothing older.",
    )
    pause_until = models.DateTimeField(
        null=True, blank=True, help_text="No chat mail is sent before this time."
    )
    last_chat_mail_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the last chat mail went out; the next waits a while after it.",
    )
    morning_done_on = models.DateField(
        null=True,
        blank=True,
        help_text="The day the morning check last ran for the user, so it runs "
        "once a day.",
    )

    class Meta:
        verbose_name = "Matrix user profile"
        verbose_name_plural = "Matrix user profiles"

    def __str__(self):
        return f"{self.user} -> {self.matrix_user_id}"

    def mark_provisioned(self):
        self.provisioned = True
        self.provisioned_at = timezone.now()
        self.save(update_fields=["provisioned", "provisioned_at"])


class ParkedMatrixProfile(TimeStampedModel):
    """The Matrix profile of a user a demo preset load deleted, kept until a
    load brings a user of that name back (demo_presets.matrix_links).

    The homeserver keeps the account, and Waldur refuses one it has no record
    of creating.
    """

    username = models.CharField(max_length=255, unique=True)
    # The profile's fields as JSON, the recovery key among them.
    profile_data = core_fields.EncryptedTextField()

    class Meta:
        verbose_name = "Parked Matrix profile"

    def __str__(self):
        return self.username


class ParkedMatrixRoom(models.Model):
    """The room of a scope a demo preset load deleted, and who was in it, kept
    until a load brings the scope back (demo_presets.matrix_links)."""

    room_id = models.CharField(max_length=255, unique=True)
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    scope_uuid = models.CharField(max_length=36)
    # The room's and its memberships' fields, users by username.
    room_data = models.JSONField()

    class Meta:
        verbose_name = "Parked Matrix room"

    def __str__(self):
        return self.room_id


# Localpart prefix for project room aliases. The appservice registration
# declares a namespace covering it and tasks.create_room generates addresses
# inside it; both read this so the two cannot drift, which is exactly how the
# namespace ended up not covering the generated aliases.
ROOM_ALIAS_PREFIX = "waldur-"


class RoomStates:
    CREATING = "creating"
    ACTIVE = "active"
    DISABLING = "disabling"
    ARCHIVED = "archived"
    ERROR = "error"

    CHOICES = (
        (CREATING, "Creating"),
        (ACTIVE, "Active"),
        (DISABLING, "Disabling"),
        (ARCHIVED, "Archived"),
        (ERROR, "Error"),
    )


class MatrixRoom(core_models.UuidMixin, TimeStampedModel):
    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        exports: RelatedManager["MatrixHistoryExport"]
        members: RelatedManager["MatrixRoomMember"]

    room_id = models.CharField(
        max_length=255,
        unique=True,
        blank=True,
        # null=True is required alongside unique=True: unprovisioned rooms have
        # no room_id, and Postgres treats multiple NULLs as distinct (multiple
        # empty strings would collide on the unique constraint).
        null=True,
        default=None,
        help_text="Matrix room ID, e.g. !abc:domain",
    )
    room_name = models.CharField(max_length=255, blank=True)
    room_alias = models.CharField(
        max_length=255,
        blank=True,
        help_text="Matrix room alias, e.g. #project-name:domain",
    )
    state = FSMField(
        max_length=20,
        choices=RoomStates.CHOICES,
        default=RoomStates.CREATING,
    )
    error_message = models.TextField(blank=True)
    # The history export of the room's current disable, asked for once however
    # often disabling is retried; cleared when the room is archived, so the next
    # disable after a reactivation exports again.
    closing_export = models.ForeignKey(
        "MatrixHistoryExport",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_by = models.ForeignKey["core_models.User | None"](
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # When the bot welcomed the room's members. Members are joined without
    # being asked, so without a message the new room shows nothing unread and
    # goes unnoticed; set once, so later syncs do not welcome them again.
    announced_at = models.DateTimeField(null=True, blank=True)

    # Generic relation to scope (Project, Customer, etc.)
    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
    )
    object_id = models.PositiveIntegerField()
    scope = GenericForeignKey("content_type", "object_id")

    class Meta:
        verbose_name = "Matrix room"
        verbose_name_plural = "Matrix rooms"
        unique_together = ("content_type", "object_id")

    class Permissions:
        customer_path = "project__customer"
        project_path = "project"

    def __str__(self):
        return f"{self.room_name} ({self.room_id})"

    @transition(field=state, source=RoomStates.CREATING, target=RoomStates.ACTIVE)
    def set_active(self):
        pass

    @transition(
        field=state,
        source=[RoomStates.ACTIVE, RoomStates.ERROR],
        target=RoomStates.DISABLING,
    )
    def begin_disabling(self):
        # From an active room this is a new disable: any export left from an
        # earlier one covers older history only. Every way back to an active
        # room clears it already (retry_creating, begin_reprovisioning,
        # reactivate); this is the last line. From an error it is the same
        # disable tried again, which keeps its export: no other way into an
        # error keeps one.
        if self.state == RoomStates.ACTIVE:
            self.closing_export = None

    @transition(field=state, source="*", target=RoomStates.ERROR)
    def set_erred(self):
        pass

    @transition(field=state, source=RoomStates.ERROR, target=RoomStates.CREATING)
    def retry_creating(self):
        self.error_message = ""
        self.closing_export = None

    @transition(field=state, source=RoomStates.ARCHIVED, target=RoomStates.ACTIVE)
    def reactivate(self):
        self.closing_export = None

    @transition(field=state, source=RoomStates.ACTIVE, target=RoomStates.CREATING)
    def begin_reprovisioning(self):
        """Reset room for reprovisioning on a new homeserver."""
        self.error_message = ""
        self.closing_export = None

    @property
    def project(self):
        from waldur_core.structure.models import Project

        if isinstance(self.scope, Project):
            return self.scope
        return None


class MembershipStates:
    INVITED = "invited"
    JOINED = "joined"
    LEFT = "left"
    BANNED = "banned"
    # No longer in the room.
    GONE = (LEFT, BANNED)

    CHOICES = (
        (INVITED, "Invited"),
        (JOINED, "Joined"),
        (LEFT, "Left"),
        (BANNED, "Banned"),
    )


class MatrixRoomMember(core_models.UuidMixin, TimeStampedModel):
    room = models.ForeignKey(
        MatrixRoom,
        on_delete=models.CASCADE,
        related_name="members",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="+",
    )
    matrix_user_id = models.CharField(max_length=255)
    power_level = models.IntegerField(default=0)
    membership_state = models.CharField(
        max_length=20,
        choices=MembershipStates.CHOICES,
        default=MembershipStates.INVITED,
    )
    # Joined through the staff Join button rather than through a role. Member
    # sync and role revocation leave such staff and support users in the room
    # while they are active staff or support.
    manually_joined = models.BooleanField(default=False)
    # The room's earlier history, written into the member's key backup by the
    # bot: due from history_due_at; history_backup_version is the backup last
    # handled, written into or refused as untrusted.
    history_due_at = models.DateTimeField(null=True, blank=True)
    history_attempts = models.PositiveSmallIntegerField(default=0)
    history_backup_version = models.CharField(max_length=255, blank=True, default="")
    new_chat_pending_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Set while a "you were added to a new chat" mail is pending '
        "for the member.",
    )

    class Meta:
        verbose_name = "Matrix room member"
        verbose_name_plural = "Matrix room members"
        unique_together = ("room", "user")
        indexes = [
            models.Index(
                fields=["history_due_at"],
                condition=models.Q(history_due_at__isnull=False),
                name="matrix_member_history_due",
            ),
            models.Index(
                fields=["new_chat_pending_at"],
                condition=models.Q(new_chat_pending_at__isnull=False),
                name="matrix_member_new_chat_pending",
            ),
        ]

    def __str__(self):
        return f"{self.matrix_user_id} in {self.room}"


def get_customer_roles_in_project_rooms(customer):
    """Active roles on the customer whose holders belong in its project rooms."""
    # Whoever may create the customer's chat rooms runs its chat, so they sit
    # in every room; other customer roles (support, reader) stay out.
    # A role that gains or loses the permission has its rooms synced by
    # tasks.sync_rooms_of_role.
    return UserRole.objects.filter(
        scope=customer,
        is_active=True,
        role__permissions__permission=PermissionEnum.CREATE_MATRIX_ROOM,
    )


def get_project_rooms(user_roles):
    """Active project rooms the roles are on: a project role's room, and every
    room of a customer role's projects."""
    project_ct = ContentType.objects.get_for_model(Project)
    customer_ct = ContentType.objects.get_for_model(Customer)
    projects = Project.objects.filter(
        id__in=user_roles.filter(content_type=project_ct).values("object_id")
    ) | Project.objects.filter(
        customer_id__in=user_roles.filter(content_type=customer_ct).values("object_id")
    )
    return MatrixRoom.objects.filter(
        content_type=project_ct,
        object_id__in=projects.values("id"),
        state=RoomStates.ACTIVE,
    )


def project_room_members(project):
    """Who belongs in a project's room: everyone with an active role on the
    project, and the customer roles of get_customer_roles_in_project_rooms."""
    return User.all_objects.filter(
        models.Q(
            id__in=UserRole.objects.filter(scope=project, is_active=True).values(
                "user_id"
            )
        )
        | models.Q(
            id__in=get_customer_roles_in_project_rooms(project.customer).values(
                "user_id"
            )
        )
    )


def project_power_level(user, project):
    """50 for the project admin, or anyone who may create the project's room;
    0 for everyone else.

    No Waldur user gets the bot's 100: the bot is not a Waldur user, and one
    named like its localpart is someone else, possibly linked to another
    Matrix account.
    """
    if UserRole.objects.filter(
        user=user,
        scope=project,
        role__name=RoleEnum.PROJECT_ADMIN,
        is_active=True,
    ).exists():
        return 50
    # Whoever may create the project's room runs it. Only role grants
    # count: staff and support become moderators by joining the room.
    for room_scope in (project, project.customer):
        if UserRole.objects.filter(
            user=user,
            scope=room_scope,
            role__permissions__permission=PermissionEnum.CREATE_MATRIX_ROOM,
            is_active=True,
        ).exists():
            return 50
    return 0


def project_room_subtitle(project):
    """A project room's line under its name: the project's organization."""
    return project.customer.name if project.customer_id else None


def has_room_role(user, room):
    """Whether the room's scope puts the user in it, by the member sync rule
    (scopes.members)."""
    scope = room.scope
    if scope is None:
        return False
    return scopes.members(scope).filter(pk=user.pk).exists()


# A membership that member sync and role revocation leave alone: staff or support
# who joined with the staff Join button and are still staff or support.
STAFF_JOINED = (
    models.Q(manually_joined=True)
    & models.Q(user__is_active=True)
    & (models.Q(user__is_staff=True) | models.Q(user__is_support=True))
)


def keeps_room_access(user, room):
    """Whether the user may stay in the room: an active user whom a role puts
    in it, or staff or support who joined with the Join button, while they
    still may join it (scopes.may_join): support whom the room's scope has
    since kept out lose it."""
    if not user.is_active:
        return False
    if has_room_role(user, room):
        return True
    if not MatrixRoomMember.objects.filter(STAFF_JOINED, room=room, user=user).exists():
        return False
    return scopes.may_join(user, room.scope)


class AskKinds:
    MENTION = "mention"
    ROOM_MENTION = "room_mention"

    CHOICES = ((MENTION, "Mention"), (ROOM_MENTION, "Room mention"))


class MatrixAsk(models.Model):
    """A message that asked a member's attention, kept until a chat mail lists
    it or drops it.

    A room-wide mention is one row per joined member, so each member's mail
    settles their own row. Ids and timestamps only, never the message.
    """

    room = models.ForeignKey(MatrixRoom, on_delete=models.CASCADE, related_name="asks")
    event_id = models.CharField(max_length=255)
    sender = models.CharField(
        max_length=255, help_text="Matrix user ID of the message's sender."
    )
    target = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="matrix_asks"
    )
    kind = models.CharField(max_length=16, choices=AskKinds.CHOICES)
    origin_ts = models.DateTimeField(help_text="When the message was sent.")
    settled_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the ask was mailed or dropped; pending until then.",
    )
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Matrix ask"
        constraints = [
            models.UniqueConstraint(
                fields=["event_id", "target"], name="matrix_ask_event_target"
            )
        ]
        indexes = [
            models.Index(
                fields=["target"],
                condition=models.Q(settled_at__isnull=True),
                name="matrix_ask_pending",
            )
        ]

    def __str__(self):
        return f"{self.kind} {self.event_id} -> {self.target}"


class ExportTypes:
    PERIODIC = "periodic"
    ON_DELETION = "on_deletion"
    MANUAL = "manual"

    CHOICES = (
        (PERIODIC, "Periodic"),
        (ON_DELETION, "On deletion"),
        (MANUAL, "Manual"),
    )


class ExportStates:
    PENDING = "pending"
    EXPORTING = "exporting"
    COMPLETED = "completed"
    FAILED = "failed"

    CHOICES = (
        (PENDING, "Pending"),
        (EXPORTING, "Exporting"),
        (COMPLETED, "Completed"),
        (FAILED, "Failed"),
    )


class MatrixHistoryExport(core_models.UuidMixin, TimeStampedModel):
    room = models.ForeignKey(
        MatrixRoom,
        on_delete=models.CASCADE,
        related_name="exports",
    )
    export_file = models.FileField(
        upload_to="matrix_exports/%Y/%m/",
        blank=True,
        null=True,
    )
    media_file = models.FileField(
        upload_to="matrix_exports/%Y/%m/media/",
        blank=True,
        null=True,
        help_text="ZIP archive containing downloaded media files",
    )
    media_count = models.IntegerField(default=0)
    export_type = models.CharField(
        max_length=20,
        choices=ExportTypes.CHOICES,
        default=ExportTypes.MANUAL,
    )
    message_count = models.IntegerField(default=0)
    state = models.CharField(
        max_length=20,
        choices=ExportStates.CHOICES,
        default=ExportStates.PENDING,
    )
    error_message = models.TextField(blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    # The key the export's files are encrypted under (base64), itself encrypted
    # under FIELD_ENCRYPTION_KEY. Empty for exports written before files were
    # encrypted, which are stored and served as they are. A row whose key no
    # configured FIELD_ENCRYPTION_KEY decrypts holds the token itself here, and
    # a full save() would encrypt that token again: save such rows only with
    # update_fields that leave data_key out.
    data_key = core_fields.EncryptedTextField(blank=True, default="")

    class Meta:
        verbose_name = "Matrix history export"
        verbose_name_plural = "Matrix history exports"
        ordering = ["-created", "id"]

    def __str__(self):
        return f"Export {self.uuid} for {self.room}"


class MatrixAppserviceTransaction(models.Model):
    txn_id = models.CharField(max_length=255, unique=True, db_index=True)
    processed_at = models.DateTimeField(auto_now_add=True)
    event_count = models.IntegerField(default=0)

    class Meta:
        ordering = ["-processed_at", "id"]

    def __str__(self):
        return f"Transaction {self.txn_id} ({self.event_count} events)"


class MatrixBotIdentity(TimeStampedModel):
    """The bot's own Matrix device and the secrets only the bot uses.

    The bot's Olm account and sessions live in its crypto store, pickled under
    ``pickle_key``. Without that key the store is useless, and with a wrong one
    the bot refuses to start rather than reset the store. The cross-signing seeds
    let the bot sign its device again after a restart.

    The lease admits one bot process at a time. It is a row and not a Postgres
    advisory lock, which a transaction-pooling PgBouncer would not hold.
    """

    user_id = models.CharField(max_length=255, unique=True)
    device_id = models.CharField(max_length=64)
    pickle_key = core_fields.EncryptedTextField()
    cross_signing_seeds = core_fields.EncryptedTextField(blank=True, default="")
    # Reused across restarts: signing in again would leave one more live token
    # for the device each time, and logging out would delete the device.
    access_token = core_fields.EncryptedTextField(blank=True, default="")
    access_token_homeserver = models.CharField(max_length=255, blank=True, default="")
    lease_holder = models.CharField(max_length=64, blank=True, default="")
    lease_expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Matrix bot identity"

    def __str__(self):
        return f"{self.user_id} ({self.device_id})"


class OutboxStates:
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"

    CHOICES = ((PENDING, "Pending"), (SENT, "Sent"), (FAILED, "Failed"))


class MatrixOutboxMessage(core_models.UuidMixin, TimeStampedModel):
    """A message for the bot to post, encrypted, into a room.

    Only the bot process holds the keys to send into an encrypted room, so
    everything Waldur posts as the bot is queued here and the bot drains it.
    """

    room = models.ForeignKey(
        MatrixRoom, on_delete=models.CASCADE, related_name="outbox_messages"
    )
    body = models.TextField()
    reply_to = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Event the message replies to; a command is answered once.",
    )
    thread_root = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Root of the thread the message is posted in, if any.",
    )
    extra_content = models.JSONField(
        blank=True,
        default=dict,
        help_text="Further keys of the message's content, such as its msgtype "
        "or blocks Waldur's own chat renders. Never conversation content.",
    )
    state = models.CharField(
        max_length=16, choices=OutboxStates.CHOICES, default=OutboxStates.PENDING
    )
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    error_message = models.TextField(blank=True)
    event_id = models.CharField(max_length=255, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created", "id"]
        indexes = [models.Index(fields=["state", "next_attempt_at"])]
        constraints = [
            models.UniqueConstraint(
                fields=["room", "reply_to"],
                condition=~models.Q(reply_to=""),
                name="matrix_outbox_one_reply_per_event",
            )
        ]

    def __str__(self):
        return f"{self.room} [{self.state}]"


class TicketDraftStates:
    PENDING = "pending"
    SENT = "sent"
    CANCELLED = "cancelled"
    EXPIRED = "expired"

    CHOICES = (
        (PENDING, "Pending"),
        (SENT, "Sent"),
        (CANCELLED, "Cancelled"),
        (EXPIRED, "Expired"),
    )


class MatrixTicketDraft(core_models.UuidMixin, TimeStampedModel):
    """A support ticket the bot drafted from a room's conversation.

    It waits for the member who asked for it to send or cancel it. Its content
    holds a summary of the conversation, so it is stored encrypted, and it is
    erased when the draft is sent, cancelled or expires; the row stays a while
    longer, without it, to tell the requester's client what became of the
    draft.
    """

    room = models.ForeignKey(
        MatrixRoom, on_delete=models.CASCADE, related_name="ticket_drafts"
    )
    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    requester_matrix_id = models.CharField(max_length=255)
    source_event_id = models.CharField(
        max_length=255, help_text="The command the draft answers."
    )
    thread_root = models.CharField(
        max_length=255, help_text="The thread the draft is discussed in."
    )
    preview_event_id = models.CharField(max_length=255, blank=True, default="")
    content = core_fields.EncryptedTextField(
        blank=True,
        default="",
        help_text="The draft as JSON: title, description, type, resource. "
        "Erased once the draft is no longer pending.",
    )
    state = models.CharField(
        max_length=16,
        choices=TicketDraftStates.CHOICES,
        default=TicketDraftStates.PENDING,
    )
    issue = models.ForeignKey(
        "support.Issue",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    expires_at = models.DateTimeField()

    class Meta:
        verbose_name = "Matrix ticket draft"
        constraints = [
            models.UniqueConstraint(
                fields=["room", "source_event_id"],
                name="matrix_ticket_draft_one_per_command",
            )
        ]

    def __str__(self):
        return f"{self.room} [{self.uuid.hex}]"

    @property
    def is_expired(self):
        return self.expires_at <= timezone.now()

    def close(self, state, issue=None):
        """Erase the content and record what became of the draft, if it is
        still pending; whether it was. A draft sent meanwhile stays sent."""
        closed = MatrixTicketDraft.objects.filter(
            pk=self.pk, state=TicketDraftStates.PENDING
        ).update(content="", state=state, issue=issue, modified=timezone.now())
        if closed:
            self.content, self.state, self.issue = "", state, issue
        return bool(closed)
