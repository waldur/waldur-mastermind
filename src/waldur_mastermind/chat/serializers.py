from datetime import datetime

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from waldur_core.core import serializers as core_serializers
from waldur_mastermind.chat import models
from waldur_mastermind.chat import suggestions as chat_suggestions
from waldur_mastermind.chat.block_schemas import BLOCK_KINDS, BlockSerializer
from waldur_mastermind.chat.input_guards import SeverityLevel
from waldur_mastermind.chat.settings_groups import AssistantLimitSettings


class ChatRequestSerializer(serializers.Serializer):
    input = serializers.CharField(
        required=True,
        max_length=50000,
        help_text="User input text for the chat model.",
    )
    thread_uuid = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Existing thread UUID. If omitted, a new thread is created.",
    )
    mode = serializers.ChoiceField(
        choices=models.ChatMode.choices,
        required=False,
        allow_null=True,
        default=None,
        help_text="'reload': replace the last assistant response. 'edit': edit a user message and re-stream. Omit for normal new-message behavior.",
    )
    edit_message_uuid = serializers.UUIDField(
        required=False,
        allow_null=True,
        default=None,
        help_text="UUID of the user message to edit. Required when mode='edit'.",
    )
    confirmation_token = serializers.CharField(
        required=False,
        allow_null=True,
        default=None,
        max_length=128,
        help_text=(
            "The confirmation_token of a preview frame (vm_order with "
            "status='preview') the user confirmed, from the thread it was "
            "shown in. The server performs the previewed action itself, "
            "without the model, and streams its result; `input` is then "
            "ignored and stored as 'Create', and no token quota is used. "
            "Requires thread_uuid; not allowed with mode."
        ),
    )

    def validate(self, attrs):
        """Validate mode-specific requirements."""
        mode = attrs.get("mode")
        edit_message_uuid = attrs.get("edit_message_uuid")

        if mode and not attrs.get("thread_uuid"):
            raise serializers.ValidationError(
                {"mode": "mode requires thread_uuid to be provided."}
            )
        if mode == models.ChatMode.EDIT and not edit_message_uuid:
            raise serializers.ValidationError(
                {"edit_message_uuid": "edit_message_uuid is required when mode='edit'."}
            )
        if mode and attrs.get("confirmation_token"):
            raise serializers.ValidationError(
                {"confirmation_token": "confirmation_token is not allowed with mode."}
            )
        if attrs.get("confirmation_token") and not attrs.get("thread_uuid"):
            raise serializers.ValidationError(
                {"confirmation_token": "confirmation_token requires thread_uuid."}
            )
        if edit_message_uuid and mode != models.ChatMode.EDIT:
            raise serializers.ValidationError(
                {
                    "edit_message_uuid": "edit_message_uuid is only valid with mode='edit'."
                }
            )
        return attrs


class ToolExecuteSerializer(serializers.Serializer):
    tool = serializers.CharField(
        required=True, max_length=100, help_text="Name of the tool to execute."
    )
    arguments = serializers.JSONField(default=dict, help_text="Tool arguments.")

    def validate_arguments(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Expected an object.")
        return value


class ChatResponseSerializer(serializers.Serializer):
    """
    NDJSON streaming response format for chat messages.

    Uses single-character keys for bandwidth optimization. Each line is a JSON object
    containing one or more of these fields.

    Generic fields (all component types):
    - k: Component key (markdown, code, mermaid, load, vm_order, resource_list)
    - c: Content payload (text/markdown)
    - t: Type/tag (language for code blocks, component for loading)
    - e: Error message (string)
    - w: Warning message (PII detected, content redacted, etc.)
    - m: System metadata (thread_uuid, message UUIDs)

    reasoning component fields (k='reasoning'):
    - c: A fragment of the model's thinking
    - d: Thinking time in milliseconds, sent once with an empty c when the
      thinking of one model call ends

    narration component (k='narration'):
    - c: What the model said before a tool call ("Let me check…"), shown as a
      status rather than as part of the answer

    vm_order component fields (k='vm_order'):
    - status: 'form' | 'project_form' | 'preview' | 'success' | 'error'
    - name: VM name
    - flavor: Flavor display string (e.g. 'm1.small (2 vCPU, 4GB RAM)')
    - image: Image name
    - project: Project name
    - organization: Organization/customer name
    - project_uuid: Project UUID
    - order_id: Order UUID (success only)
    - message: Success message (success only)
    - error: Error detail (error only)
    - flavors: Available flavor options [{name, cores, ram}] (form only)
    - images: Available image options [{name, min_disk, min_ram}] (form only)
    - projects: Available project options [{name, organization, uuid}] (project_form only)
    - preview_id: Identifies the preview card (preview/success); stored too
    - offering: Offering the VM is ordered from (preview/success)
    - ssh_key_name: SSH key name, or null
    - security_groups: Security group names ([] when none)
    - has_user_data / user_data / user_data_excerpt: Cloud-init script flag,
      full text and folded start (false / null / null without a script)
    - price / price_components: Plan price per period and priced components
      (null / [] when the portal hides prices)
    Every preview field is present, empty when unset.
    - confirmation_token: Sent back as the stream request's confirmation_token
      when the user confirms the preview (live preview frame only; never in
      stored messages)
    - confirmation_expires_at: When confirmation_token expires, ISO 8601 (preview only)

    resource_list component fields (k='resource_list'):
    - project_uuid: Project UUID filter hint (optional)
    - customer_uuid: Customer/organization UUID filter hint (optional)
    - category_uuid: Category UUID filter hint (optional)
    - state: List of state display names to pre-filter (optional, e.g. ['OK', 'Erred'])

    The frontend resource_list component fetches and renders resources
    directly from the marketplace API using these filter hints as the
    initial table filter — the backend tool does not query the database.

    Examples:
        {"k":"markdown","c":"Hello!"}
        {"k":"code","c":"print('hi')","t":"python"}
        {"k":"vm_order","status":"project_form","name":"","projects":[...]}
        {"k":"vm_order","status":"form","name":"my-vm","project":"Acme","flavors":[...],"images":[...]}
        {"k":"vm_order","status":"preview","name":"my-vm","flavor":"m1.small (2 vCPU, 4GB RAM)","image":"Ubuntu 22.04"}
        {"k":"vm_order","status":"success","name":"my-vm","order_id":"uuid","message":"VM order created."}
        {"k":"vm_order","status":"error","name":"","error":"No offering available."}
        {"k":"reasoning","c":"The user wants"}
        {"k":"reasoning","c":"","d":6200}
        {"k":"narration","c":"Let me check your projects."}
        {"k":"resource_list"}
        {"k":"resource_list","project_uuid":"abc...","state":["Erred"]}
        {"m":{"thread_uuid":"uuid"}}
        {"e":"Request failed"}
    """

    k = serializers.CharField(
        required=False,
        help_text="Component key (e.g. 'markdown', 'code', 'vm_order', 'resource_list').",
    )
    c = serializers.CharField(required=False, help_text="Content payload.")
    t = serializers.CharField(
        required=False, help_text="Tag or language for dynamic blocks."
    )
    e = serializers.CharField(required=False, help_text="Error message.")
    m = serializers.DictField(
        required=False, help_text="System metadata (thread_uuid, message UUIDs)."
    )
    w = serializers.CharField(
        required=False, help_text="PII detection warning message."
    )
    d = serializers.IntegerField(
        required=False,
        help_text="reasoning: thinking time in milliseconds, sent when the thinking ends.",
    )
    # vm_order fields
    status = serializers.CharField(
        required=False,
        help_text="vm_order status: 'form' | 'project_form' | 'preview' | 'success' | 'error'.",
    )
    name = serializers.CharField(required=False, help_text="VM name.")
    flavor = serializers.CharField(
        required=False,
        help_text="Flavor display string (e.g. 'm1.small (2 vCPU, 4GB RAM)').",
    )
    image = serializers.CharField(required=False, help_text="Image name.")
    content = serializers.CharField(
        required=False, help_text="Intro text or form instructions."
    )
    project = serializers.CharField(required=False, help_text="Project name.")
    organization = serializers.CharField(
        required=False, help_text="Organization/customer name."
    )
    project_uuid = serializers.CharField(
        required=False,
        help_text="Project UUID. Present when k='vm_order' or k='resource_list'.",
    )
    order_id = serializers.CharField(
        required=False, help_text="Order UUID (present on success)."
    )
    message = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Success message (present on success).",
    )
    error = serializers.CharField(
        required=False, help_text="Error detail (present on error)."
    )
    flavors = serializers.ListField(
        required=False,
        help_text="Available flavor options [{name, cores, ram}]. Present when status='form'.",
    )
    images = serializers.ListField(
        required=False,
        help_text="Available image options [{name, min_disk, min_ram}]. Present when status='form'.",
    )
    projects = serializers.ListField(
        required=False,
        help_text="Available project options [{name, organization, uuid}]. Present when status='project_form'.",
    )
    offerings = serializers.ListField(
        required=False,
        help_text="Available offering options [{uuid, name}]. Present when status='offering_form'.",
    )
    network = serializers.CharField(
        required=False,
        help_text="Network name (e.g. 'default'). Present when status='preview'.",
    )
    ssh_key_name = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="SSH key name. Present when status='preview'.",
    )
    system_volume_size = serializers.IntegerField(
        required=False,
        help_text="System volume size in GB. Present when status='preview'.",
    )
    preview_id = serializers.CharField(
        required=False,
        help_text=(
            "Identifies a vm_order preview card, in the live frame and in "
            "stored messages; the success card of its order carries it too. "
            "Not a secret."
        ),
    )
    offering = serializers.CharField(
        required=False, help_text="Offering the VM is ordered from."
    )
    security_groups = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Security group names attached to the VM.",
    )
    has_user_data = serializers.BooleanField(
        required=False,
        help_text="True when the VM gets a cloud-init script; show it prominently.",
    )
    user_data = serializers.CharField(
        required=False, allow_null=True, help_text="The full cloud-init script."
    )
    user_data_excerpt = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="The start of the cloud-init script, ending in '…' when cut.",
    )
    price = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Plan price per period, e.g. '10.00 EUR per day', or 'No charge'.",
    )
    price_components = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Each priced plan component, e.g. 'Cores: 1.00 EUR per core'.",
    )
    confirmation_token = serializers.CharField(
        required=False,
        allow_null=True,
        help_text=(
            "Present in the live stream frame when k='vm_order' and "
            "status='preview', never in stored messages. Send it back as the "
            "stream request's confirmation_token, with the same thread_uuid, "
            "when the user confirms the preview; it is single-use and expires."
        ),
    )
    confirmation_expires_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text="When confirmation_token expires. Present with confirmation_token.",
    )
    # resource_list fields
    customer_uuid = serializers.CharField(
        required=False,
        help_text="Customer/organization UUID filter hint. Present when k='resource_list'.",
    )
    category_uuid = serializers.CharField(
        required=False,
        help_text="Category UUID filter hint. Present when k='resource_list'.",
    )
    state = serializers.ListField(
        required=False,
        help_text="State display name filters (e.g. ['OK', 'Erred']). Present when k='resource_list'.",
    )


class ChatSuggestionSerializer(serializers.Serializer):
    id = serializers.ChoiceField(
        choices=chat_suggestions.SUGGESTION_IDS,
        help_text=(
            "A quick prompt the caller may be offered. The client holds the "
            "wording for each id and skips ids it does not know."
        ),
    )


class ChatSuggestionsResponseSerializer(serializers.Serializer):
    suggestions = ChatSuggestionSerializer(many=True)


class TokenQuotaUsageResponseSerializer(serializers.ModelSerializer):
    """
    Serializer for TokenQuota showing user's all period limits and usage.
    User limits can be:
    - Null = use the system default setting
    - -1 = unlimited (no quota enforcement)
    - Non-negative integer = specific token limit

    System defaults are included to provide transparency when user limits are null.
    """

    daily_remaining = serializers.SerializerMethodField()
    weekly_remaining = serializers.SerializerMethodField()
    monthly_remaining = serializers.SerializerMethodField()
    daily_system_default = serializers.SerializerMethodField()
    weekly_system_default = serializers.SerializerMethodField()
    monthly_system_default = serializers.SerializerMethodField()
    # for UI display purposes
    daily_reset_at = serializers.SerializerMethodField()
    weekly_reset_at = serializers.SerializerMethodField()
    monthly_reset_at = serializers.SerializerMethodField()

    class Meta:
        model = models.TokenQuota
        fields = [
            "daily_limit",
            "daily_usage",
            "daily_remaining",
            "daily_reset_at",
            "daily_system_default",
            "weekly_limit",
            "weekly_usage",
            "weekly_remaining",
            "weekly_reset_at",
            "weekly_system_default",
            "monthly_limit",
            "monthly_usage",
            "monthly_remaining",
            "monthly_reset_at",
            "monthly_system_default",
        ]

    def get_daily_remaining(self, obj) -> int | None:
        """Get remaining daily tokens."""
        return obj.get_remaining("daily")

    def get_weekly_remaining(self, obj) -> int | None:
        """Get remaining weekly tokens."""
        return obj.get_remaining("weekly")

    def get_monthly_remaining(self, obj) -> int | None:
        """Get remaining monthly tokens."""
        return obj.get_remaining("monthly")

    def get_daily_system_default(self, obj) -> int:
        """Get system default daily token limit setting."""
        return AssistantLimitSettings.load().token_limit_daily

    def get_weekly_system_default(self, obj) -> int:
        """Get system default weekly token limit setting."""
        return AssistantLimitSettings.load().token_limit_weekly

    def get_monthly_system_default(self, obj) -> int:
        """Get system default monthly token limit setting."""
        return AssistantLimitSettings.load().token_limit_monthly

    def get_daily_reset_at(self, obj) -> datetime:
        """Calculate next midnight (00:00:00)."""
        return models.TokenQuota.calculate_next_reset("daily")

    def get_weekly_reset_at(self, obj) -> datetime:
        """Calculate next Monday at midnight."""
        return models.TokenQuota.calculate_next_reset("weekly")

    def get_monthly_reset_at(self, obj) -> datetime:
        """Calculate first day of next month at midnight."""
        return models.TokenQuota.calculate_next_reset("monthly")


class SetTokenQuotaSerializer(serializers.Serializer):
    """
    Serializer for setting token quota limits for a specific user.

    Allows staff/support to configure daily, weekly, and monthly token limits.
    - Null = use the system default setting
    - -1 = unlimited (no quota enforcement)
    - Non-negative integer = specific token limit
    """

    user_uuid = serializers.UUIDField(
        required=True,
        help_text="UUID of the user to set quota for.",
    )
    daily_limit = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=-1,
        help_text="Daily token limit. Omit or null = system default, -1 = unlimited.",
    )
    weekly_limit = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=-1,
        help_text="Weekly token limit. Omit or null = system default, -1 = unlimited.",
    )
    monthly_limit = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=-1,
        help_text="Monthly token limit. Omit or null = system default, -1 = unlimited.",
    )


@extend_schema_field(
    {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "key": {"type": "string", "enum": list(BLOCK_KINDS)},
                "status": {"type": "string"},
            },
            "required": ["id", "key", "status"],
            "additionalProperties": True,
        },
    }
)
class _BlocksField(serializers.ListField):
    """Typed list field for Message.blocks — schema hint for drf-spectacular.

    The polymorphic BlockSerializer has no declared fields (it dispatches on
    ``key``), so drf-spectacular can't auto-infer a schema. We annotate a
    minimal shape here: every block has id/key/status, and the rest is free
    (additionalProperties: true).
    """


class MessageSerializer(serializers.ModelSerializer):
    thread = serializers.SlugRelatedField(slug_field="uuid", read_only=True)
    replaces = serializers.SlugRelatedField(
        slug_field="uuid",
        read_only=True,
        allow_null=True,
    )
    blocks = _BlocksField(child=BlockSerializer(), read_only=True)
    warning = serializers.CharField(allow_blank=True, read_only=True)

    class Meta:
        model = models.Message
        fields = (
            "uuid",
            "thread",
            "role",
            "blocks",
            "warning",
            "sequence_index",
            "replaces",
            "created",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "is_flagged",
            "severity",
            "injection_categories",
            "pii_categories",
            "action_taken",
            "feedback_score",
            "feedback_comment",
            "feedback_category",
            "feedback_submitted_at",
        )
        read_only_fields = (
            "uuid",
            "created",
            "sequence_index",
            "role",
            "blocks",
            "warning",
            "replaces",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "is_flagged",
            "severity",
            "injection_categories",
            "pii_categories",
            "action_taken",
            "feedback_score",
            "feedback_comment",
            "feedback_category",
            "feedback_submitted_at",
        )

    def get_fields(self):
        fields = super().get_fields()
        # Schema generation: show all fields for OpenAPI docs
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields
        request = self.context.get("request")
        if request and not (request.user.is_staff or request.user.is_support):
            for field_name in (
                "is_flagged",
                "severity",
                "injection_categories",
                "pii_categories",
                "action_taken",
            ):
                fields.pop(field_name, None)
        return fields


class MessageFeedbackSerializer(serializers.Serializer):
    score = serializers.BooleanField(
        required=True,
        help_text="Feedback score: true=thumbs up, false=thumbs down.",
    )
    comment = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        default=None,
        max_length=2000,
        help_text="Optional comment.",
    )
    category = serializers.ChoiceField(
        choices=models.FeedbackCategory.choices,
        required=False,
        allow_null=True,
        default=None,
        help_text="Optional category tag (only accepted when score=false).",
    )

    def validate(self, attrs):
        if attrs["score"] and attrs.get("category"):
            raise serializers.ValidationError(
                {
                    "category": "A category is only allowed with a negative score (thumbs down)."
                }
            )
        return attrs


class ThreadSessionSerializer(
    core_serializers.RestrictedSerializerMixin, serializers.ModelSerializer
):
    chat_session = serializers.SlugRelatedField(slug_field="uuid", read_only=True)

    message_count = serializers.IntegerField(read_only=True)
    input_tokens = serializers.IntegerField(
        read_only=True, required=False, allow_null=True
    )
    output_tokens = serializers.IntegerField(
        read_only=True, required=False, allow_null=True
    )
    total_tokens = serializers.IntegerField(
        read_only=True, required=False, allow_null=True
    )
    title_gen_input_tokens = serializers.IntegerField(
        read_only=True, required=False, allow_null=True
    )
    title_gen_output_tokens = serializers.IntegerField(
        read_only=True, required=False, allow_null=True
    )
    cache_read_tokens = serializers.IntegerField(
        read_only=True,
        required=False,
        allow_null=True,
        help_text=(
            "Part of input_tokens served from the provider's prompt cache, title "
            "generation included. Null when the provider never reported it."
        ),
    )
    title_gen_cache_read_tokens = serializers.IntegerField(
        read_only=True, required=False, allow_null=True
    )
    cache_write_tokens = serializers.IntegerField(
        read_only=True,
        required=False,
        allow_null=True,
        help_text=(
            "Part of input_tokens written to the provider's prompt cache, title "
            "generation included. Null when the provider never reported it."
        ),
    )
    title_gen_cache_write_tokens = serializers.IntegerField(
        read_only=True, required=False, allow_null=True
    )
    cache_ratio = serializers.FloatField(
        read_only=True,
        required=False,
        allow_null=True,
        help_text=(
            "cache_read_tokens / input_tokens, counting only turns whose provider "
            "reported a cache figure. Null when none did."
        ),
    )
    user_username = serializers.CharField(
        source="chat_session.user.username", read_only=True
    )
    user_full_name = serializers.CharField(
        source="chat_session.user.full_name", read_only=True
    )
    models_used = serializers.CharField(
        read_only=True,
        allow_blank=True,
        help_text=(
            "Comma-separated distinct LLM models across the thread's messages. "
            "More than one when an admin switched AI_ASSISTANT_MODEL mid-thread; "
            "blank for threads written before model tracking existed."
        ),
    )
    is_flagged = serializers.SerializerMethodField()
    max_severity = serializers.SerializerMethodField()
    has_feedback = serializers.BooleanField(read_only=True)

    class Meta:
        model = models.ThreadSession
        fields = (
            "uuid",
            "name",
            "chat_session",
            "flags",
            "is_archived",
            "message_count",
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "title_gen_input_tokens",
            "title_gen_output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "title_gen_cache_read_tokens",
            "title_gen_cache_write_tokens",
            "cache_ratio",
            "models_used",
            "is_flagged",
            "max_severity",
            "has_feedback",
            "user_username",
            "user_full_name",
            "created",
            "modified",
        )
        read_only_fields = (
            "uuid",
            "created",
            "modified",
            "chat_session",
            "flags",
            "message_count",
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "title_gen_input_tokens",
            "title_gen_output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "title_gen_cache_read_tokens",
            "title_gen_cache_write_tokens",
            "cache_ratio",
            "user_username",
            "user_full_name",
        )

    def get_fields(self):
        fields = super().get_fields()
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields
        return fields

    def get_is_flagged(self, obj) -> bool:
        return obj.flags.get("is_flagged", False)

    @extend_schema_field(serializers.ChoiceField(choices=SeverityLevel.choices))
    def get_max_severity(self, obj) -> str:
        return obj.flags.get("max_severity", SeverityLevel.NONE)


class ChatThreadStatsResponseSerializer(serializers.Serializer):
    """Summary statistics for authenticated chat threads (mirrors the anonymous KPI)."""

    threads_total = serializers.IntegerField()
    sessions_total = serializers.IntegerField()
    users_total = serializers.IntegerField(
        help_text="Distinct owners of the threads in the filtered window."
    )
    messages_total = serializers.IntegerField()
    input_tokens_total = serializers.IntegerField()
    output_tokens_total = serializers.IntegerField()
    total_tokens = serializers.IntegerField()
    cache_read_tokens_total = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "Part of input_tokens_total served from the provider's prompt cache; "
            "null when no turn reported it."
        ),
    )
    cache_write_tokens_total = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "Part of input_tokens_total written to the provider's prompt cache; "
            "null when no turn reported it."
        ),
    )
    cache_ratio = serializers.FloatField(
        allow_null=True,
        help_text=(
            "cache_read_tokens_total over the input of turns whose provider reported "
            "a cache figure; null when none did."
        ),
    )
    flagged_total = serializers.IntegerField(
        help_text="Threads carrying at least one flagged message."
    )
    feedback_positive = serializers.IntegerField()
    feedback_negative = serializers.IntegerField()
    satisfaction_rate = serializers.FloatField(
        allow_null=True,
        help_text="positive / (positive + negative); null when no human feedback.",
    )


class ChatSessionSerializer(
    core_serializers.RestrictedSerializerMixin, serializers.ModelSerializer
):
    user = serializers.SlugRelatedField(slug_field="uuid", read_only=True)
    user_username = serializers.CharField(source="user.username", read_only=True)
    user_full_name = serializers.CharField(source="user.full_name", read_only=True)

    class Meta:
        model = models.ChatSession
        fields = (
            "uuid",
            "user",
            "user_username",
            "user_full_name",
            "created",
            "modified",
        )
        read_only_fields = ("uuid", "user", "created", "modified")


class SystemPromptSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.SystemPrompt
        fields = (
            "uuid",
            "name",
            "description",
            "custom_instructions",
            "is_active",
            "created",
            "modified",
        )
        read_only_fields = ("uuid", "is_active", "created", "modified")
