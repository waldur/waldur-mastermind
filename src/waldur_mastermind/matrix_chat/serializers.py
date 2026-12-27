import re
from datetime import timedelta
from typing import Any, cast

from django.contrib.contenttypes.models import ContentType
from django.core.validators import RegexValidator
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from waldur_core.structure.models import Project

from . import (
    chat_mail,
    matrix_client,
    models,
    recovery_keys,
    room_provisioning,
    scopes,
    tickets,
)
from .enums import ExternalLoginMethods
from .models import CryptoLeaseKinds

# Matrix appservice registration regexes are built by string interpolation into
# YAML the homeserver compiles as Python re. Validate inputs up front so a
# crafted localpart like ".*" cannot claim the entire user namespace.
SENDER_LOCALPART_RE = re.compile(r"^[a-z0-9._=\-/]+$")
HOMESERVER_DOMAIN_RE = re.compile(r"^[a-zA-Z0-9.\-]+$")


def validate_sender_localpart(value):
    if not SENDER_LOCALPART_RE.fullmatch(value):
        raise serializers.ValidationError(
            "Localpart may only contain lowercase letters, digits, "
            "and the characters . _ = - /"
        )
    return value


def validate_homeserver_domain(value):
    if not HOMESERVER_DOMAIN_RE.fullmatch(value):
        raise serializers.ValidationError(
            "Domain may only contain letters, digits, dots, and hyphens."
        )
    return value


class MatrixCredentialsSerializer(serializers.Serializer):
    method = serializers.ChoiceField(choices=ExternalLoginMethods.choices)
    homeserver_url = serializers.CharField()
    matrix_user_id = serializers.CharField()


class MatrixPasswordSerializer(serializers.Serializer):
    homeserver_url = serializers.CharField()
    matrix_user_id = serializers.CharField()
    password = serializers.CharField()


class MatrixSessionSerializer(serializers.Serializer):
    homeserver_url = serializers.CharField()
    matrix_user_id = serializers.CharField()
    device_id = serializers.CharField()
    access_token = serializers.CharField()
    refresh_token = serializers.CharField(allow_null=True)
    expires_in_ms = serializers.IntegerField(allow_null=True)
    recovery_key = serializers.CharField(
        allow_null=True,
        help_text="The user's secret-storage recovery key, or null before "
        "encryption is set up. Only ever returned to its owner.",
    )


class MatrixRecoveryKeySerializer(serializers.Serializer):
    recovery_key = serializers.CharField(
        allow_null=True,
        help_text="The user's secret-storage recovery key, for unlocking chat "
        "history in another Matrix client. Null while Waldur holds no key that "
        "opens the user's secret storage.",
    )


class MatrixCryptoLeaseRequestSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=CryptoLeaseKinds.choices)


class MatrixCryptoLeaseSerializer(serializers.Serializer):
    lease = serializers.CharField()
    expires_at = serializers.DateTimeField()
    temporary_password = serializers.CharField(
        allow_null=True,
        help_text="For a reset only: the password to answer the homeserver's "
        "interactive auth with. Replaced once the new key is escrowed.",
    )


LEASE_FIELD: dict[str, Any] = dict(
    max_length=64,
    validators=[RegexValidator(r"^[A-Za-z0-9_-]+$", "Not a lease.")],
)


class MatrixCryptoEscrowSerializer(serializers.Serializer):
    lease = serializers.CharField(**LEASE_FIELD)
    recovery_key = serializers.CharField(
        max_length=recovery_keys.MAX_RECOVERY_KEY_LENGTH
    )

    def validate_recovery_key(self, value):
        try:
            recovery_keys.decode_recovery_key(value)
        except recovery_keys.InvalidRecoveryKey as e:
            raise serializers.ValidationError(str(e))
        return value


class MatrixCryptoLeaseReleaseSerializer(serializers.Serializer):
    lease = serializers.CharField(**LEASE_FIELD)


class MatrixEmailUnsubscribeSerializer(serializers.Serializer):
    # Not required: a one-click POST from a mail provider carries the token in
    # the URL's query instead, and its body is the List-Unsubscribe pair.
    token = serializers.CharField(
        required=False,
        help_text="The token of the unsubscribe link in a chat mail.",
    )


class MatrixEmailUnsubscribeResultSerializer(serializers.Serializer):
    email_level = serializers.ChoiceField(choices=models.EmailLevels.choices)


# The browser's clock may run a few minutes ahead of the server's.
PAUSE_CLOCK_SLACK = timedelta(minutes=10)


class MatrixEmailSettingsSerializer(serializers.Serializer):
    email_level = serializers.ChoiceField(
        choices=models.EmailLevels.choices,
        help_text="Which chat activity the user is emailed about.",
    )
    pause_until = serializers.DateTimeField(
        allow_null=True,
        help_text="No chat mail is sent before this time; at most "
        f"{chat_mail.PAUSE_MAX.days} days ahead. A past time ends the pause.",
    )
    mail_available = serializers.BooleanField(
        read_only=True,
        help_text="Whether the operator has switched chat mail on; if not, no "
        "level sends anything.",
    )

    def validate_pause_until(self, value):
        if value is None:
            return None
        now = timezone.now()
        # The pause can't outlast the ask log, or it would drop asks unmailed.
        if value > now + chat_mail.PAUSE_MAX + PAUSE_CLOCK_SLACK:
            raise serializers.ValidationError(
                f"A pause can last at most {chat_mail.PAUSE_MAX.days} days."
            )
        return value if value > now else None


class MatrixCryptoConflictSerializer(serializers.Serializer):
    state = serializers.ChoiceField(
        choices=[
            "set_up",
            "locked",
            "not_locked",
            "in_progress",
            "no_lease",
            "wrong_key",
        ]
    )
    detail = serializers.CharField()


class MatrixRoomOpenSerializer(serializers.Serializer):
    room_id = serializers.CharField()


class MatrixRoomMemberSummarySerializer(serializers.Serializer):
    user_full_name = serializers.CharField()
    matrix_user_id = serializers.CharField()
    membership_state = serializers.CharField()


@extend_schema_field(OpenApiTypes.STR)
class RoomScopeField(serializers.Field):
    """The room's scope as its API URL, by its registration in `scopes`;
    null for a kind of object with no API route of its own."""

    def to_representation(self, obj):
        return scopes.scope_url(obj, self.context.get("request"))


class MatrixRoomSerializer(serializers.HyperlinkedModelSerializer):
    scope = RoomScopeField(read_only=True)
    scope_uuid = serializers.SerializerMethodField()
    scope_name = serializers.SerializerMethodField()
    scope_type = serializers.SerializerMethodField(
        help_text="The kind of room: 'project' for a project's team room, "
        "'step_discussion' for a proposal workflow step's discussion. Null "
        "for a room of a kind of object no app registered."
    )
    scope_subtitle = serializers.SerializerMethodField(
        help_text="A short line saying what the room is for: the "
        "organization of a project room, the step and proposal or round of a "
        "discussion."
    )
    customer_uuid = serializers.SerializerMethodField()
    customer_name = serializers.SerializerMethodField()
    members_count = serializers.SerializerMethodField()
    members = serializers.SerializerMethodField()
    current_user_membership_state = serializers.SerializerMethodField()
    bot_user_id = serializers.SerializerMethodField(
        help_text="The Matrix user ID of Waldur's bot in the room: only its "
        "events carry Waldur's blocks."
    )

    class Meta:
        model = models.MatrixRoom
        fields = (
            "uuid",
            "url",
            "room_id",
            "room_name",
            "room_alias",
            "state",
            "error_message",
            "scope",
            "scope_uuid",
            "scope_name",
            "scope_type",
            "scope_subtitle",
            "customer_uuid",
            "customer_name",
            "members_count",
            "members",
            "current_user_membership_state",
            "bot_user_id",
            "created",
            "modified",
        )
        read_only_fields = (
            "uuid",
            "room_id",
            "room_alias",
            "state",
            "error_message",
            "created",
            "modified",
        )
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "matrix-room-detail"},
        }

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_scope_uuid(self, obj):
        if obj.scope and hasattr(obj.scope, "uuid"):
            return obj.scope.uuid.hex
        return None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_scope_name(self, obj):
        if obj.scope:
            return scopes.scope_name(obj.scope)
        return None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_scope_type(self, obj):
        if obj.scope:
            return scopes.scope_type(obj.scope)
        return None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_scope_subtitle(self, obj):
        if obj.scope:
            return scopes.scope_subtitle(obj.scope)
        return None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_customer_uuid(self, obj):
        if obj.project and obj.project.customer:
            return obj.project.customer.uuid.hex
        return None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_customer_name(self, obj):
        if obj.project and obj.project.customer:
            return obj.project.customer.name
        return None

    def get_bot_user_id(self, obj) -> str:
        return matrix_client.get_bot_user_id()

    @extend_schema_field(serializers.IntegerField())
    def get_members_count(self, obj):
        return obj.members.exclude(
            membership_state=models.MembershipStates.LEFT
        ).count()

    @extend_schema_field(MatrixRoomMemberSummarySerializer(many=True))
    def get_members(self, obj):
        qs = obj.members.select_related("user").order_by("membership_state", "created")[
            :10
        ]
        return [
            {
                "user_full_name": m.user.full_name,
                "matrix_user_id": m.matrix_user_id,
                "membership_state": m.membership_state,
            }
            for m in qs
        ]

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_current_user_membership_state(self, obj):
        request = self.context.get("request")
        if not request or not request.user.is_authenticated:
            return None
        member = obj.members.filter(user=request.user).first()
        return member.membership_state if member else None


class EligibleProjectSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()
    customer_uuid = serializers.CharField(source="customer.uuid")
    customer_name = serializers.CharField(source="customer.name")


class EligibleCustomerSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()


class MatrixRoomCreateSerializer(serializers.Serializer):
    project = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=Project.available_objects.all(),
    )

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        if request is None or getattr(
            self.context.get("view"), "swagger_fake_view", False
        ):
            return fields
        # A project the caller cannot create for gets the same "does not
        # exist" as a made-up UUID, so the endpoint reveals neither whether it
        # exists nor whether it already has a room.
        project = cast(serializers.SlugRelatedField, fields["project"])
        project.queryset = room_provisioning.creatable_projects(request.user)
        return fields

    def validate_project(self, project):
        if not room_provisioning.can_create_room(self.context["request"], project):
            raise PermissionDenied()
        ct = ContentType.objects.get_for_model(project)
        if models.MatrixRoom.objects.filter(
            content_type=ct, object_id=project.id
        ).exists():
            raise serializers.ValidationError(
                "A Matrix room already exists for this project."
            )
        return project


class MatrixRoomMemberSerializer(serializers.HyperlinkedModelSerializer):
    user_uuid = serializers.ReadOnlyField(source="user.uuid")
    user_full_name = serializers.ReadOnlyField(source="user.full_name")
    user_image = serializers.ImageField(source="user.image", read_only=True)
    role_label = serializers.SerializerMethodField(
        help_text=(
            "What the member takes part as, by the room's kind: in a step "
            "discussion, say, Panel chair, Call manager or Reviewer. Null "
            "where the kind of room names none."
        )
    )

    class Meta:
        model = models.MatrixRoomMember
        fields = (
            "uuid",
            "user_uuid",
            "user_full_name",
            "user_image",
            "matrix_user_id",
            "power_level",
            "membership_state",
            "role_label",
            "created",
            "modified",
        )
        read_only_fields = fields

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_role_label(self, member) -> str | None:
        # The room's scope, loaded once for the list (``context["scope"]``),
        # answers for every member of it.
        scope = self.context.get("scope")
        if scope is None:
            return None
        return scopes.role_label(member.user, scope)


class MatrixHistoryExportSerializer(serializers.HyperlinkedModelSerializer):
    room_uuid = serializers.ReadOnlyField(source="room.uuid")
    room_name = serializers.ReadOnlyField(source="room.room_name")
    export_file_url = serializers.SerializerMethodField()
    media_file_url = serializers.SerializerMethodField()

    class Meta:
        model = models.MatrixHistoryExport
        fields = (
            "uuid",
            "url",
            "room_uuid",
            "room_name",
            "export_type",
            "message_count",
            "media_count",
            "state",
            "error_message",
            "export_file_url",
            "media_file_url",
            "started_at",
            "completed_at",
            "created",
        )
        read_only_fields = fields
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "matrix-export-detail",
            },
        }

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_export_file_url(self, obj):
        if not obj.export_file:
            return None
        return self._download_url(obj, "export")

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_media_file_url(self, obj):
        if not obj.media_file:
            return None
        return self._download_url(obj, "media")

    def _download_url(self, obj, kind):
        # Route through MatrixHistoryExportDownloadView so the file is gated by
        # the same room-access check as the export itself. The raw FileField
        # URL would be served by the storage backend without any auth check.
        from django.urls import reverse

        path = reverse(
            "matrix-export-download",
            kwargs={"uuid": str(obj.uuid), "kind": kind},
        )
        request = self.context.get("request")
        if request:
            return request.build_absolute_uri(path)
        return path


class MatrixRoomDisableSerializer(serializers.Serializer):
    delete_history = serializers.BooleanField(default=False)


class MatrixAppserviceSetupSerializer(serializers.Serializer):
    url = serializers.CharField(
        required=False,
        help_text="Waldur URL reachable by the Matrix homeserver (for webhook callbacks)",
    )
    sender_localpart = serializers.CharField(
        required=False,
        help_text="Localpart for the appservice bot user, e.g. 'waldur-bot'",
    )
    homeserver_url = serializers.URLField(
        required=False,
        allow_blank=True,
        help_text=(
            "Matrix homeserver base URL. Only persisted if MATRIX_HOMESERVER_URL "
            "is not already configured; a different value is refused."
        ),
    )
    homeserver_public_url = serializers.URLField(
        required=False,
        allow_blank=True,
        help_text=(
            "Optional. Matrix homeserver URL used by browser clients. Leave "
            "blank when the homeserver URL above is reachable from both "
            "servers and browsers. Set this for deployments where the two "
            "differ (e.g. Docker-internal vs. Caddy-proxied). Only persisted "
            "if MATRIX_HOMESERVER_PUBLIC_URL is not already configured; a "
            "different value is refused."
        ),
    )
    homeserver_domain = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "Matrix homeserver server_name domain. Only persisted if "
            "MATRIX_HOMESERVER_DOMAIN is not already configured; a different "
            "value is refused."
        ),
    )
    user_registration_secret = serializers.CharField(
        required=False,
        allow_blank=True,
        write_only=True,
        help_text=(
            "Registration token the homeserver requires for sign-up (its "
            "registration_token). "
            "Only persisted if MATRIX_USER_REGISTRATION_SECRET is not already "
            "configured; a different value is refused."
        ),
    )

    def validate_sender_localpart(self, value):
        if not value:
            return value
        return validate_sender_localpart(value)

    def validate_homeserver_domain(self, value):
        if not value:
            return value
        return validate_homeserver_domain(value)


class MatrixAppserviceSetupResponseSerializer(serializers.Serializer):
    registration_yaml = serializers.CharField()
    as_token = serializers.CharField()
    hs_token = serializers.CharField()
    sender_localpart = serializers.CharField()
    webhook_url = serializers.CharField()
    bot_provision_status = serializers.CharField()


class MatrixAppserviceStatusSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()
    as_token_configured = serializers.BooleanField()
    hs_token_configured = serializers.BooleanField()
    sender_localpart = serializers.CharField()
    tokens_managed_by = serializers.CharField(allow_blank=True)
    bot_user_id = serializers.CharField()
    webhook_path = serializers.CharField()
    homeserver_url = serializers.CharField()
    homeserver_domain = serializers.CharField()
    transaction_count = serializers.IntegerField()


class MatrixDiagnosticCheckSerializer(serializers.Serializer):
    name = serializers.CharField()
    # Serializer field name shadows DRF Field attribute.
    label = serializers.CharField()  # ty: ignore[invalid-assignment]
    ok = serializers.BooleanField()
    detail = serializers.CharField()
    metrics = serializers.DictField(
        child=serializers.IntegerField(),
        required=False,
        help_text="The check's numbers, for monitoring: "
        '{"round_trip_ms": 12} for appservice_ping, {"failed": 2} for '
        'history_exports and {"4xx": 3, "5xx": 0} for webhook_errors. '
        "Absent on other checks, and on appservice_ping when the ping failed.",
    )


class MatrixDiagnosticsResponseSerializer(serializers.Serializer):
    ok = serializers.BooleanField()
    checks = MatrixDiagnosticCheckSerializer(many=True)


class MatrixReprovisionResponseSerializer(serializers.Serializer):
    rooms_reprovisioned = serializers.IntegerField()
    users_reset = serializers.IntegerField()


class LiveKitTrackSerializer(serializers.Serializer):
    sid = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    type = serializers.CharField()
    muted = serializers.BooleanField()
    width = serializers.IntegerField()
    height = serializers.IntegerField()
    # Serializer field name shadows DRF Field attribute.
    source = serializers.CharField(  # ty: ignore[invalid-assignment]
        help_text="What the track carries, as LiveKit names it: CAMERA, "
        "MICROPHONE, SCREEN_SHARE, SCREEN_SHARE_AUDIO or UNKNOWN."
    )
    encryption = serializers.CharField(
        help_text="How the publisher encrypts the track's media end to end, "
        "as LiveKit names it: GCM (LiveKit's end-to-end encryption, which "
        "Matrix calls in encrypted rooms use), CUSTOM (another scheme) or "
        "NONE (only encrypted between the browser and LiveKit)."
    )


class LiveKitParticipantSerializer(serializers.Serializer):
    sid = serializers.CharField()
    identity = serializers.CharField()
    state = serializers.CharField()
    is_publisher = serializers.BooleanField()
    joined_at = serializers.IntegerField()
    tracks = LiveKitTrackSerializer(many=True)


class LiveKitRoomSummarySerializer(serializers.Serializer):
    sid = serializers.CharField()
    name = serializers.CharField()
    num_participants = serializers.IntegerField()
    num_publishers = serializers.IntegerField()
    creation_time = serializers.IntegerField()
    max_participants = serializers.IntegerField()
    metadata = serializers.CharField(allow_blank=True)


class LiveKitTotalsSerializer(serializers.Serializer):
    room_count = serializers.IntegerField()
    participant_count = serializers.IntegerField()
    publisher_count = serializers.IntegerField()


class LiveKitOverviewResponseSerializer(serializers.Serializer):
    rooms = LiveKitRoomSummarySerializer(many=True)
    totals = LiveKitTotalsSerializer()
    livekit_url = serializers.CharField()


class MatrixTicketDraftSerializer(serializers.Serializer):
    """A support ticket draft made by the ``!ticket`` bot command, as its
    requester sees it: what the drawer shows and the support form starts from.

    The draft's content is erased once it is no longer pending, so the text
    fields are blank then; a sent draft names its issue.
    """

    uuid = serializers.CharField(read_only=True)
    state = serializers.ChoiceField(
        choices=models.TicketDraftStates.values,
        read_only=True,
    )
    title = serializers.CharField(read_only=True, allow_blank=True)
    description = serializers.CharField(read_only=True, allow_blank=True)
    request_type = serializers.CharField(read_only=True, allow_blank=True)
    priority = serializers.CharField(read_only=True, allow_blank=True)
    project_uuid = serializers.CharField(read_only=True)
    project_name = serializers.CharField(read_only=True)
    customer_uuid = serializers.CharField(read_only=True)
    customer_name = serializers.CharField(read_only=True)
    resource_uuid = serializers.CharField(read_only=True, allow_null=True)
    resource_name = serializers.CharField(read_only=True, allow_blank=True)
    resource_offering_name = serializers.CharField(read_only=True, allow_blank=True)
    helpdesk = serializers.CharField(read_only=True)
    expires_at = serializers.DateTimeField(read_only=True)
    issue_uuid = serializers.CharField(read_only=True, allow_null=True)
    issue_key = serializers.CharField(read_only=True, allow_null=True)
    issue_url = serializers.CharField(read_only=True, allow_null=True)

    def to_representation(self, instance):
        draft_fields = tickets.stored_fields(instance)
        project = instance.room.project
        state = instance.state
        if state == models.TicketDraftStates.PENDING and instance.is_expired:
            state = models.TicketDraftStates.EXPIRED
        issue = instance.issue
        return super().to_representation(
            {
                "uuid": instance.uuid.hex,
                "state": state,
                "title": draft_fields.get("title", ""),
                "description": draft_fields.get("description", ""),
                "request_type": draft_fields.get("type", ""),
                "priority": draft_fields.get("priority", ""),
                "project_uuid": project.uuid.hex,
                "project_name": project.name,
                "customer_uuid": project.customer.uuid.hex,
                "customer_name": project.customer.name,
                "resource_uuid": draft_fields.get("resource_uuid") or None,
                "resource_name": draft_fields.get("resource_name", ""),
                "resource_offering_name": draft_fields.get(
                    "resource_offering_name", ""
                ),
                "helpdesk": tickets.helpdesk_label(),
                "expires_at": instance.expires_at,
                "issue_uuid": issue.uuid.hex if issue else None,
                "issue_key": (issue.key or None) if issue else None,
                "issue_url": tickets.issue_url(issue) if issue else None,
            }
        )


class MatrixTicketDraftCreateIssueSerializer(serializers.Serializer):
    summary = serializers.CharField(
        required=False, help_text="Replaces the draft's title."
    )
    description = serializers.CharField(
        required=False, help_text="Replaces the draft's description."
    )
    type = serializers.CharField(
        required=False, help_text="Replaces the draft's request type."
    )
    resource_uuid = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="Replaces the draft's resource: one of the room's project, "
        "or blank or null for none.",
    )


class MatrixTicketDraftIssueSerializer(serializers.Serializer):
    issue_uuid = serializers.CharField()
    issue_key = serializers.CharField(allow_blank=True)
    issue_url = serializers.CharField()


class MatrixBotCommandSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="As typed after `!`, e.g. `ticket send`.")
    description = serializers.CharField()
    hint = serializers.CharField(
        allow_blank=True, help_text="Arguments: `[optional]`, `<required>`."
    )
    available = serializers.BooleanField()
    reason = serializers.CharField(
        allow_blank=True, help_text="Why the command is not available; blank if it is."
    )
