import logging
from typing import cast

import django_filters
from django.contrib.postgres.search import SearchQuery
from django.db import transaction
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    FloatField,
    Max,
    OuterRef,
    Q,
    StringAgg,
    Sum,
    TextField,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import decorators, status, viewsets
from rest_framework import exceptions as rf_exceptions
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from waldur_core.core import access as core_access
from waldur_core.core import filters as core_filters
from waldur_core.core import permissions as core_permissions
from waldur_core.core.auth_utils import is_delegated
from waldur_core.core.models import User
from waldur_core.core.permissions import (
    has_staff_or_support_read_access,
    has_support_access,
)
from waldur_core.core.settings_groups import SiteSettings
from waldur_core.core.views import (
    ActionsViewSet,
    ConstanceCheckExtensionMixin,
    no_count_action,
)
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.structure import permissions
from waldur_mastermind.chat import access, models, serializers
from waldur_mastermind.chat import suggestions as chat_suggestions
from waldur_mastermind.chat.budget_gate import (
    capacity_exception_handler,
    enforce_global_budget,
)
from waldur_mastermind.chat.context_assembler import (
    build_context,
    build_rejection_input,
)
from waldur_mastermind.chat.input_guards import (
    DetectionAction,
    InjectionResult,
    InputGuardResult,
    PIIResult,
    SeverityLevel,
    get_detection_service,
)
from waldur_mastermind.chat.llm_streamer import LLMStreamer, validate_tool_call
from waldur_mastermind.chat.models import TokenQuota
from waldur_mastermind.chat.prompts.rejection import build_canned_rejection
from waldur_mastermind.chat.settings_groups import AssistantModelSettings
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.executor import ToolExecutor

logger = logging.getLogger(__name__)


class LLMConfigurationMixin(ConstanceCheckExtensionMixin):
    """
    Validates that AI Assistant is enabled, the user has the required role,
    and the inference API is properly configured.

    AI_ASSISTANT_ENABLED (boolean) is the master on/off switch.
    AI_ASSISTANT_ENABLED_ROLES controls which user roles can access the feature.
    """

    extension_name = "AI_ASSISTANT"

    def get_permissions(self):
        # RBAC: AI_ASSISTANT_ENABLED_ROLES, after the view's own checks, so an
        # anonymous request is refused as unauthenticated first.
        return [*super().get_permissions(), access.AssistantRoleEnabled()]

    def initial(self, request, *args, **kwargs):
        # Check AI_ASSISTANT_ENABLED boolean via ConstanceCheckExtensionMixin;
        # the permission checks, the role gate among them, run in super().
        super().initial(request, *args, **kwargs)

        # Validate additional API settings
        assistant_model_settings = AssistantModelSettings.load()
        if not assistant_model_settings.api_url:
            exc = rf_exceptions.APIException(
                _("AI Assistant API URL is not configured."),
            )
            exc.status_code = status.HTTP_409_CONFLICT
            raise exc

        if not assistant_model_settings.api_token:
            exc = rf_exceptions.APIException(
                _("AI Assistant API token is not configured."),
            )
            exc.status_code = status.HTTP_409_CONFLICT
            raise exc


# The user message a confirmation turn stores, whatever the client sent.
CONFIRMATION_INPUT = "Create"

QUOTA_EXCEEDED_MESSAGES = {
    "daily": _("Daily token limit exceeded."),
    "weekly": _("Weekly token limit exceeded."),
    "monthly": _("Monthly token limit exceeded."),
}


class ChatViewSet(LLMConfigurationMixin, viewsets.ViewSet):
    """
    ViewSet for streaming AI chat interactions.
    """

    permission_classes = [
        IsAuthenticated,
        core_permissions.TokenCarriesUserRole,
        core_permissions.TokenNotBound,
    ]
    access_declarations = {
        "stream": [
            core_access.owned(
                "A message continues or edits only a thread of the caller's own; "
                "without a thread it starts one."
            ),
        ],
        "suggestions": [
            core_access.owned(
                "Only the caller's own quick prompts, from what the caller can see."
            ),
        ],
    }

    def get_exception_handler(self):
        # Lets ``CapacityException.headers`` (Retry-After) flow onto the
        # response when a site-wide cap fires.
        return capacity_exception_handler

    def _check_input(self, user, input_text) -> InputGuardResult:
        """Check user input for threats (injection + PII). Returns InputGuardResult.

        Fail-closed: if anything goes wrong (including reading Constance config),
        the request is blocked with a synthetic CRITICAL result.
        """
        try:
            service = get_detection_service()
            result = service.check_user_input(input_text)
        except Exception:
            logger.exception("Input guard check failed — failing closed")
            return InputGuardResult(
                injection=InjectionResult(
                    score=1.0,
                    severity=SeverityLevel.CRITICAL,
                    action=DetectionAction.BLOCK,
                    detection_method="error_failsafe",
                ),
                # Empty PIIResult (action=ALLOW) — we don't claim PII was found,
                # only that the check failed, and we're blocking out of caution.
                pii=PIIResult(),
            )

        # Emit audit events for HIGH/CRITICAL detections
        detections = [
            ("Injection", result.injection, EventType.CHAT_INJECTION_DETECTED),
            ("PII", result.pii, EventType.CHAT_PII_DETECTED),
        ]
        for label, detection, event_type in detections:
            if detection.severity >= SeverityLevel.HIGH:
                event_logger.emit(
                    f"{label} detected in chat from {{user_username}}: severity={{severity}}, action={{action}}.",
                    event_type=event_type,
                    event_context={
                        "user": user,
                        "severity": detection.severity.value,
                        "action": detection.action.value,
                    },
                    scopes=[user],
                )

        return result

    def _validate_quota(self, user: User):
        """
        Validate token quota before streaming.
        Blocks only if the user is already at or above a limit.
        """
        try:
            with transaction.atomic():
                quota = TokenQuota.for_user(user, True)
                quota.ensure_periods_reset()

                for period in ("daily", "weekly", "monthly"):
                    remaining = quota.get_remaining(period)
                    if remaining is not None and remaining <= 0:
                        exc = rf_exceptions.APIException(
                            QUOTA_EXCEEDED_MESSAGES[period]
                        )
                        exc.status_code = status.HTTP_409_CONFLICT
                        raise exc
        except ValueError as e:
            logger.error("Token quota configuration error: %s", e)
            exc = rf_exceptions.APIException(
                _("AI Token quota system is misconfigured. Please contact support.")
            )
            exc.status_code = status.HTTP_409_CONFLICT
            raise exc

    def _resolve_thread(self, user, thread_uuid):
        """Look up an existing thread or create a new one.

        Returns (thread, is_new_thread).
        """
        if thread_uuid:
            try:
                thread = models.ThreadSession.objects.get(
                    uuid=thread_uuid, chat_session__user=user
                )
            except models.ThreadSession.DoesNotExist:
                raise rf_exceptions.NotFound("Thread not found.")

            # Clear any stale cancel flag from a previous stream that may not
            # have completed cleanly (e.g. process killed mid-stream).
            if thread.cancel_requested_at is not None:
                thread.cancel_requested_at = None
                thread.save(update_fields=["cancel_requested_at"])

            return thread, False

        session, _created = models.ChatSession.objects.get_or_create(user=user)
        thread = models.ThreadSession.objects.create(chat_session=session)
        return thread, True

    def _build_llm_prompt(
        self, user, thread, raw_message, detection_result, delegated, access
    ):
        """Prepare the LLM prompt, canned response, and PII warning."""
        canned_response = None
        pii_warning = None

        if detection_result.action == DetectionAction.BLOCK:
            rejection_prompt = build_rejection_input(thread)
            if rejection_prompt:
                llm_prompt = rejection_prompt
            else:
                llm_prompt = []
                canned_response = build_canned_rejection(
                    user, SiteSettings.load().site_name, delegated
                )
            # Send PII-specific warning to frontend if the block involves PII
            if detection_result.pii.pii_detections:
                pii_warning = detection_result.pii.user_message
        else:
            is_redacted = detection_result.action == DetectionAction.REDACT
            user_input = (
                detection_result.pii.redacted_text if is_redacted else raw_message
            )
            llm_prompt = build_context(
                user=user,
                user_input=user_input,
                thread=thread,
                delegated=delegated,
                access=access,
            )
            if is_redacted or detection_result.action == DetectionAction.WARN:
                pii_warning = detection_result.pii.user_message

        return llm_prompt, canned_response, pii_warning

    def _create_edit_message(
        self, locked_thread, user, edit_message_uuid, stored_content
    ):
        """Validate and create a replacement for an edited user message.

        Must be called inside transaction.atomic() with locked_thread
        already acquired via select_for_update().
        """
        try:
            original_msg = models.Message.objects.select_for_update().get(
                uuid=edit_message_uuid,
                thread=locked_thread,
                thread__chat_session__user=user,
            )
        except models.Message.DoesNotExist:
            logger.warning(
                "Edit mode: message %s not found in thread %s for user %s",
                edit_message_uuid,
                locked_thread.uuid,
                user.username,
            )
            raise rf_exceptions.NotFound("Message not found.")

        if original_msg.role != models.Message.Role.USER:
            logger.warning(
                "Edit mode: attempted to edit non-user message %s (role=%s)",
                edit_message_uuid,
                original_msg.role,
            )
            raise ValidationError(_("Can only edit user messages."))

        last_user_msg = (
            locked_thread.messages.filter(
                role=models.Message.Role.USER,
                replaced_by__isnull=True,
            )
            .order_by("-sequence_index")
            .first()
        )
        if original_msg != last_user_msg:
            logger.warning(
                "Edit mode: attempted to edit non-last user message %s in thread %s",
                edit_message_uuid,
                locked_thread.uuid,
            )
            raise ValidationError(_("Can only edit the last user message."))

        return models.Message.objects.create(
            thread=locked_thread,
            role=models.Message.Role.USER,
            blocks=[
                {
                    "id": "blk_0",
                    "key": "markdown",
                    "status": "complete",
                    "content": stored_content,
                }
            ],
            sequence_index=original_msg.sequence_index,
            replaces=original_msg,
        )

    def _persist_messages(
        self, thread, mode, edit_message_uuid, user, stored_content, detection_result
    ):
        """Pre-create user message and assistant placeholder atomically.

        For all modes the assistant placeholder is reserved upfront so a
        reconnecting client (or a rapid follow-up request) cannot claim
        the same sequence_index before the background worker persists.

        Returns (user_msg, assistant_placeholder).
        """
        if not thread:
            return None, None

        with transaction.atomic():
            locked_thread = models.ThreadSession.objects.select_for_update().get(
                pk=thread.pk
            )

            user_msg = None
            assistant_placeholder = None

            if mode == models.ChatMode.EDIT:
                user_msg = self._create_edit_message(
                    locked_thread, user, edit_message_uuid, stored_content
                )
            elif mode != models.ChatMode.RELOAD:
                # Normal mode: create user message at next index
                last_index = (
                    locked_thread.messages.aggregate(Max("sequence_index"))[
                        "sequence_index__max"
                    ]
                    or 0
                )
                user_msg = models.Message.objects.create(
                    thread=locked_thread,
                    role=models.Message.Role.USER,
                    blocks=[
                        {
                            "id": "blk_0",
                            "key": "markdown",
                            "status": "complete",
                            "content": stored_content,
                        }
                    ],
                    sequence_index=last_index + 1,
                )

            # Create assistant placeholder for every mode
            if mode in (models.ChatMode.EDIT, models.ChatMode.RELOAD):
                # Replace the last active assistant message
                last_assistant = (
                    locked_thread.messages.filter(
                        role=models.Message.Role.ASSISTANT,
                        replaced_by__isnull=True,
                    )
                    .order_by("-sequence_index")
                    .first()
                )
                if last_assistant:
                    assistant_placeholder = models.Message.objects.create(
                        thread=locked_thread,
                        role=models.Message.Role.ASSISTANT,
                        blocks=[],
                        sequence_index=last_assistant.sequence_index,
                        replaces=last_assistant,
                    )
            else:
                # Normal mode, where the user message was created above: new
                # assistant slot at next index
                user_msg = cast(models.Message, user_msg)
                assistant_placeholder = models.Message.objects.create(
                    thread=locked_thread,
                    role=models.Message.Role.ASSISTANT,
                    blocks=[],
                    sequence_index=user_msg.sequence_index + 1,
                )

            if detection_result.is_flagged and user_msg:
                user_msg.apply_detection_result(detection_result)
                locked_thread.update_detection_flags()

        return user_msg, assistant_placeholder

    @extend_schema(
        summary="Quick prompts for the caller",
        description=(
            "The ids of the quick prompts to offer on an empty AI assistant "
            "thread, most relevant first. A prompt is offered only when the "
            "caller has every tool it needs (as the stream would for this "
            "request), the portal has the features it needs switched on, and, "
            "for some, the caller has the data it is about, such as a paused "
            "resource or a draft proposal."
        ),
        responses={200: serializers.ChatSuggestionsResponseSerializer},
    )
    @no_count_action
    @decorators.action(detail=False, methods=["get"])
    def suggestions(self, request):
        ids = chat_suggestions.suggestions_for(
            AccessContext.from_request(request), is_delegated(request)
        )
        return Response(
            serializers.ChatSuggestionsResponseSerializer(
                {"suggestions": [{"id": suggestion_id} for suggestion_id in ids]}
            ).data
        )

    @extend_schema(
        request=serializers.ChatRequestSerializer,
        responses={
            (200, "application/x-ndjson"): serializers.ChatResponseSerializer,
        },
    )
    @decorators.action(detail=False, methods=["post"])
    def stream(self, request):
        serializer = serializers.ChatRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user = request.user
        # Once per request: the prompt catalog, the canned rejection and the
        # executor must all see the same tool set.
        delegated = is_delegated(request)
        confirmation_token = serializer.validated_data.get("confirmation_token")
        if not confirmation_token:
            # A confirmation turn calls no model, so it spends no tokens: a
            # user over quota can still place the order they previewed.
            self._validate_quota(user)
            # Site-wide gate covering auth + anon traffic (per-minute burst,
            # daily/weekly/monthly token caps). Raises CapacityException
            # 429/503 with Retry-After when any cap is hit.
            with transaction.atomic():
                enforce_global_budget()

        mode = serializer.validated_data.get("mode")
        edit_message_uuid = serializer.validated_data.get("edit_message_uuid")
        if confirmation_token:
            # A confirmation runs no model. Its text is the button's, so the
            # server stores its own: nothing from the client reaches the
            # history, and no input screening can drop the confirmation.
            raw_message = CONFIRMATION_INPUT
            detection_result = InputGuardResult()
        else:
            raw_message = serializer.validated_data["input"]
            detection_result = self._check_input(user, raw_message)

        thread, is_new_thread = self._resolve_thread(
            user, serializer.validated_data.get("thread_uuid")
        )

        access = AccessContext.from_request(request)
        if confirmation_token:
            llm_prompt, canned_response, pii_warning = [], None, None
        else:
            llm_prompt, canned_response, pii_warning = self._build_llm_prompt(
                user, thread, raw_message, detection_result, delegated, access
            )

        stored_content = detection_result.pii.redacted_text or raw_message
        user_msg, assistant_placeholder = self._persist_messages(
            thread, mode, edit_message_uuid, user, stored_content, detection_result
        )

        assistant_model_settings = AssistantModelSettings.load()
        streamer = LLMStreamer(
            messages=llm_prompt,
            url=assistant_model_settings.api_url,
            token=assistant_model_settings.api_token,
            user=user,
            thread=thread,
            original_input=stored_content,
            is_new_thread=is_new_thread,
            mode=mode,
            user_msg=user_msg,
            assistant_msg=assistant_placeholder,
            canned_response=canned_response,
            pii_warning=pii_warning,
            worker_timeout=assistant_model_settings.stream_timeout_seconds,
            delegated=delegated,
            access=access,
            confirmation_token=confirmation_token,
        )

        return StreamingHttpResponse(
            streamer,
            content_type="application/x-ndjson",
        )


@core_access.describes(
    core_access.any_of(
        core_access.owned("The caller's own quota."),
        core_access.staff_or_support(),
    )
)
def can_view_token_quota(request, view, obj=None):
    """Let a caller read their own quota, and staff or support anyone's."""
    requested_user_uuid = request.query_params.get("user_uuid")
    if requested_user_uuid is None or requested_user_uuid == str(request.user.uuid):
        return
    if not has_support_access(request):
        raise rf_exceptions.PermissionDenied("You can only view your own usage.")


class TokenQuotaViewSet(ActionsViewSet):
    """
    Access to user token quota and usage.
    Provides only custom actions with no standard CRUD operations.
    """

    queryset = TokenQuota.objects.all().order_by("-created")
    serializer_class = serializers.TokenQuotaUsageResponseSerializer
    lookup_field = "uuid"
    http_method_names = ["get", "post", "options"]  # Exclude HEAD
    disabled_actions = [
        "list",
        "retrieve",
        "create",
        "update",
        "partial_update",
        "destroy",
    ]
    permission_classes = [
        IsAuthenticated,
        core_permissions.TokenCarriesUserRole,
        core_permissions.ActionsPermission,
    ]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="user_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                required=False,
                description="UUID of user to view quota for (staff/support only). Omit to view your own quota.",
                extensions={"x-waldur-operation-id": "users_retrieve"},
            ),
        ],
        responses={200: serializers.TokenQuotaUsageResponseSerializer},
        description="""
        Get current token quota and usage for the requesting user.

        Returns token quota for all periods (daily, weekly, monthly):
        - limit: User's custom limit (null = use system default, -1 = unlimited, or positive integer)
        - usage: Tokens used in current period
        - remaining: Tokens remaining (null if unlimited)
        - reset_at: When the period resets
        - system_default: System-wide default limit from configuration (for transparency when limit is null)
        """,
    )
    @decorators.action(detail=False, methods=["get"])
    def usage(self, request):
        user = request.user

        # usage_permissions let the caller read this user's quota.
        if "user_uuid" in request.query_params:
            requested_user_uuid = request.query_params.get("user_uuid")
            try:
                user = User.objects.get(uuid=requested_user_uuid)
            except User.DoesNotExist:
                raise rf_exceptions.NotFound("User not found.")

        quota = TokenQuota.for_user(user)
        serializer = serializers.TokenQuotaUsageResponseSerializer(quota)
        return Response(serializer.data)

    @extend_schema(
        summary="Set token quota for user",
        description=(
            "Allows staff/support to set token quota limits for a specific user. "
            "Configure daily, weekly, and monthly limits:\n"
            "- Omit field or send `null`: Use system default\n"
            "- `-1`: Unlimited (no quota enforcement)\n"
            "- `0` or positive integer: Specific token limit"
        ),
        responses={200: None},
    )
    @decorators.action(detail=False, methods=["post"])
    def set_quota(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user_uuid = serializer.validated_data["user_uuid"]

        # Validate user exists
        try:
            user = User.objects.get(uuid=user_uuid)
        except User.DoesNotExist:
            raise rf_exceptions.NotFound("User not found.")

        # Get or create TokenQuota for the user
        quota = TokenQuota.for_user(user)

        # Update limits only if provided in request
        if "daily_limit" in serializer.validated_data:
            quota.daily_limit = serializer.validated_data["daily_limit"]
        if "weekly_limit" in serializer.validated_data:
            quota.weekly_limit = serializer.validated_data["weekly_limit"]
        if "monthly_limit" in serializer.validated_data:
            quota.monthly_limit = serializer.validated_data["monthly_limit"]

        quota.save()

        return Response(status=status.HTTP_200_OK)

    usage_permissions = [can_view_token_quota]
    set_quota_permissions = [permissions.is_staff_or_support]
    set_quota_serializer_class = serializers.SetTokenQuotaSerializer


class ToolViewSet(LLMConfigurationMixin, viewsets.ViewSet):
    permission_classes = [
        IsAuthenticated,
        core_permissions.TokenCarriesUserRole,
        core_permissions.TokenNotBound,
    ]
    access_declarations = {
        "execute_tool": [
            core_access.custom(
                "The tool must be one the caller's role may use; it acts as the caller."
            ),
        ]
    }

    @extend_schema(
        request=serializers.ToolExecuteSerializer,
        responses={200: OpenApiTypes.OBJECT},
    )
    @decorators.action(detail=False, methods=["post"], url_path="execute")
    def execute_tool(self, request):
        """Execute a tool and return the result."""
        serializer = serializers.ToolExecuteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        tool_name = serializer.validated_data["tool"]
        arguments = serializer.validated_data["arguments"]

        delegated = is_delegated(request)
        access = AccessContext.from_request(request)
        validate_tool_call(tool_name, access, delegated)

        tool_executor = ToolExecutor(access, delegated=delegated)
        result = tool_executor.execute_tool(tool_name, arguments)

        # ToolExecutor returns {"type": "error", ...} for injection blocks and other errors.
        # Summaries don't reveal what the caller can't see: hidden and missing
        # objects read the same.
        if result.get("type") == "error":
            return Response(
                {"detail": result.get("summary") or "Unable to process this request."},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        return Response(result, status=status.HTTP_200_OK)


def _log_chat_access(event_type, request, target_user):
    """Emit an audit event when staff/support accesses another user's chat data."""
    if request.user == target_user:
        return
    event_logger.emit(
        "Chat data of {target_username} accessed by {accessor_username}.",
        event_type=event_type,
        event_context={
            "accessor_username": request.user.username,
            "target_username": target_user.username,
        },
        scopes=[target_user],
    )


def _with_title_gen(messages_sum: str, title_gen_field: str) -> Case:
    """A thread's figure: its messages' sum plus title generation's.

    Null only when neither side has one, so a thread from before a figure was
    tracked reads as unknown rather than 0.
    """
    return Case(
        When(
            **{f"{messages_sum}__isnull": True, f"{title_gen_field}__isnull": True},
            then=None,
        ),
        default=Coalesce(messages_sum, Value(0)) + Coalesce(title_gen_field, Value(0)),
    )


class _ThreadOrderingFilter(django_filters.OrderingFilter):
    """Sinks threads with no cache figure in both directions.

    Postgres puts NULLs first on a descending sort, and every thread written
    before cache tracking has one, so "best cache ratio first" would open on a
    page of dashes.
    """

    NULLS_LAST = {"cache_read_tokens", "cache_write_tokens", "cache_ratio"}

    def get_ordering_value(self, param):
        descending = param.startswith("-")
        name = param.lstrip("-")
        if name in self.NULLS_LAST:
            expr = F(name)
            return (
                expr.desc(nulls_last=True) if descending else expr.asc(nulls_last=True)
            )
        return super().get_ordering_value(param)


class ThreadSessionFilter(django_filters.FilterSet):
    user = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="chat_session__user__uuid"
    )
    # `date__gte`/`date__lte` rather than a DateTimeFilter with plain
    # `gte`/`lte`: the client sends a bare date, and a datetime comparison
    # would resolve created_before=<day> to midnight, dropping that whole day.
    created_after = django_filters.DateFilter(
        field_name="created", lookup_expr="date__gte"
    )
    created_before = django_filters.DateFilter(
        field_name="created", lookup_expr="date__lte"
    )
    modified_after = django_filters.DateFilter(
        field_name="modified", lookup_expr="date__gte"
    )
    modified_before = django_filters.DateFilter(
        field_name="modified", lookup_expr="date__lte"
    )
    query = django_filters.CharFilter(method="filter_by_query")
    is_flagged = django_filters.BooleanFilter(method="filter_is_flagged")
    has_feedback = django_filters.BooleanFilter(method="filter_has_feedback")
    max_severity = django_filters.ChoiceFilter(
        choices=SeverityLevel.choices,
        method="filter_max_severity",
    )
    input_tokens_min = django_filters.NumberFilter(
        field_name="input_tokens", lookup_expr="gte"
    )
    input_tokens_max = django_filters.NumberFilter(
        field_name="input_tokens", lookup_expr="lte"
    )
    output_tokens_min = django_filters.NumberFilter(
        field_name="output_tokens", lookup_expr="gte"
    )
    output_tokens_max = django_filters.NumberFilter(
        field_name="output_tokens", lookup_expr="lte"
    )
    total_tokens_min = django_filters.NumberFilter(
        field_name="total_tokens", lookup_expr="gte"
    )
    total_tokens_max = django_filters.NumberFilter(
        field_name="total_tokens", lookup_expr="lte"
    )
    scope = django_filters.ChoiceFilter(
        choices=[("own", "Own")],
        method="filter_scope",
    )
    o = _ThreadOrderingFilter(
        fields=(
            "created",
            "modified",
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "cache_ratio",
            # Annotated in get_queryset; ordering by it is what lets the
            # frontend's Model column render a sort control that actually works.
            "models_used",
        )
    )

    class Meta:
        model = models.ThreadSession
        fields = ["is_archived", "user"]

    def filter_has_feedback(self, queryset, name, value):
        return queryset.filter(has_feedback=value)

    def filter_is_flagged(self, queryset, name, value):
        if value:
            return queryset.filter(flags__contains={"is_flagged": True})
        return queryset.exclude(flags__contains={"is_flagged": True})

    def filter_max_severity(self, queryset, name, value):
        severity = SeverityLevel(value)
        if severity == SeverityLevel.NONE:
            return queryset.exclude(flags__contains={"is_flagged": True})
        return queryset.filter(flags__max_severity=value)

    def filter_by_query(self, queryset, name, value):
        """Search thread name, user identity, and conversation content.

        Content search uses Postgres full-text over Message.search_vector
        (a stored generated column). `websearch` syntax gives staff
        quoted-phrase support ("SLURM quota error") and tolerates arbitrary
        input without erroring.
        """
        content_match = models.Message.objects.filter(
            thread=OuterRef("pk"),
            search_vector=SearchQuery(value, search_type="websearch", config="english"),
        )
        return (
            queryset.annotate(_content_match=Exists(content_match))
            .filter(
                Q(name__icontains=value)
                | Q(chat_session__user__username__icontains=value)
                | Q(chat_session__user__first_name__icontains=value)
                | Q(chat_session__user__last_name__icontains=value)
                | Q(chat_session__user__email__icontains=value)
                | Q(_content_match=True)
            )
            .distinct()
        )

    def filter_scope(self, queryset, name, value):
        if value == "own":
            # The filter backend always passes the request.
            request = cast(Request, self.request)
            return queryset.filter(chat_session__user=request.user)
        return queryset


class MessageFilter(django_filters.FilterSet):
    thread = core_filters.RelatedUUIDFilter(
        view_name="chat-thread-detail", field_name="thread__uuid"
    )
    include_history = django_filters.BooleanFilter(method="filter_include_history")
    is_flagged = django_filters.BooleanFilter()
    feedback_score = django_filters.BooleanFilter()

    def filter_include_history(self, queryset, name, value):
        if not value:
            return queryset.filter(replaced_by__isnull=True)
        return queryset

    @property
    def qs(self):
        parent_qs = super().qs
        # Default: exclude replaced messages when include_history is not provided
        if "include_history" not in self.data:
            parent_qs = parent_qs.filter(replaced_by__isnull=True)
        return parent_qs

    class Meta:
        model = models.Message
        fields = ["thread", "is_flagged", "feedback_score"]


class ChatSessionViewSet(LLMConfigurationMixin, ActionsViewSet):
    """
    ViewSet for ChatSession model.
    Users can get or create their chat session.
    Staff/support can list all sessions.
    """

    queryset = models.ChatSession.objects.select_related("user").order_by("-created")
    serializer_class = serializers.ChatSessionSerializer
    filter_backends = [core_filters.StaffOrUserFilter]
    lookup_field = "uuid"
    http_method_names = ["get", "options"]
    permission_classes = [
        IsAuthenticated,
        core_permissions.TokenCarriesUserRole,
        core_permissions.ActionsPermission,
    ]
    disabled_actions = ["create", "update", "partial_update", "destroy"]
    access_declarations = {
        "current": [
            core_access.owned("The caller's own session, created if missing."),
        ],
    }

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        _log_chat_access(EventType.CHAT_SESSION_ACCESSED, request, instance.user)
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    @extend_schema(
        summary="Get or create current user's chat session",
        description="Returns the current user's chat session, creating it if it doesn't exist.",
        responses={200: serializers.ChatSessionSerializer},
    )
    @decorators.action(detail=False, methods=["get"])
    def current(self, request):
        """Get or create current user's chat session."""
        session, _created = models.ChatSession.objects.get_or_create(user=request.user)
        return Response(serializers.ChatSessionSerializer(session).data)


ARCHIVES_THREAD = core_access.any_of(
    core_access.owned("The caller's own thread."),
    core_access.staff(),
)


class ThreadSessionViewSet(LLMConfigurationMixin, ActionsViewSet):
    """
    ViewSet for ThreadSession model.
    Provides read-only access and archive/unarchive actions for chat threads.
    Staff and support users can view all threads; regular users see only their own.
    """

    queryset = models.ThreadSession.objects.all().order_by("-created")
    serializer_class = serializers.ThreadSessionSerializer
    lookup_field = "uuid"
    http_method_names = ["get", "post", "options"]
    permission_classes = [
        IsAuthenticated,
        core_permissions.TokenCarriesUserRole,
        core_permissions.ActionsPermission,
    ]
    disabled_actions = ["create", "destroy", "update", "partial_update"]
    filterset_class = ThreadSessionFilter
    access_filtered_actions = ("stats",)
    access_declarations = {
        # archive and unarchive look the thread up in get_queryset, where
        # support, which only reads, reaches its own threads alone.
        "archive": [ARCHIVES_THREAD],
        "unarchive": [ARCHIVES_THREAD],
        "cancel": [core_access.owned("The caller's own thread.")],
    }

    @core_access.shows("The caller's own threads; staff and support see every thread.")
    def get_queryset(self):
        """Filter threads to current user's threads; staff/support see all.

        Support only reads: a write by support reaches its own threads alone.
        """
        qs = models.ThreadSession.objects.all()

        if not has_staff_or_support_read_access(self.request):
            qs = qs.filter(chat_session__user=self.request.user)

        return (
            qs.select_related("chat_session__user")
            .annotate(
                message_count=Count("messages"),
                _msg_input=Sum("messages__input_tokens"),
                _msg_output=Sum("messages__output_tokens"),
                _msg_cache_read=Sum("messages__cache_read_tokens"),
                _msg_cache_write=Sum("messages__cache_write_tokens"),
                # Only input from turns whose provider reported a cache figure
                # can be measured against it; pre-tracking turns would otherwise
                # read as cache misses and drag the ratio down.
                _msg_cache_reported_input=Sum(
                    "messages__input_tokens",
                    filter=Q(messages__cache_read_tokens__isnull=False),
                ),
                # Aggregated rather than resolved per row: the list returns many
                # threads, so a SerializerMethodField here would be an N+1.
                # Blank models are excluded so a thread mixing tracked and
                # pre-tracking messages reads as the model it actually used.
                models_used=Coalesce(
                    StringAgg(
                        "messages__model",
                        Value(", "),
                        distinct=True,
                        filter=~Q(messages__model=""),
                    ),
                    Value(""),
                    output_field=TextField(),
                ),
            )
            .annotate(
                input_tokens=_with_title_gen("_msg_input", "title_gen_input_tokens"),
                output_tokens=_with_title_gen("_msg_output", "title_gen_output_tokens"),
                cache_read_tokens=_with_title_gen(
                    "_msg_cache_read", "title_gen_cache_read_tokens"
                ),
                cache_write_tokens=_with_title_gen(
                    "_msg_cache_write", "title_gen_cache_write_tokens"
                ),
                _cache_reported_input=Coalesce("_msg_cache_reported_input", Value(0))
                + Case(
                    When(
                        title_gen_cache_read_tokens__isnull=False,
                        then=Coalesce("title_gen_input_tokens", Value(0)),
                    ),
                    default=Value(0),
                ),
            )
            .annotate(
                cache_ratio=Case(
                    When(_cache_reported_input=0, then=None),
                    default=Cast("cache_read_tokens", FloatField())
                    / Cast("_cache_reported_input", FloatField()),
                    output_field=FloatField(),
                ),
            )
            .annotate(
                total_tokens=Case(
                    When(
                        input_tokens__isnull=True,
                        output_tokens__isnull=True,
                        then=None,
                    ),
                    default=Coalesce("input_tokens", Value(0))
                    + Coalesce("output_tokens", Value(0)),
                ),
            )
            .annotate(
                has_feedback=Exists(
                    models.Message.objects.filter(
                        thread=OuterRef("pk"),
                        feedback_score__isnull=False,
                    )
                )
            )
            .order_by("-created")
        )

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        _log_chat_access(
            EventType.CHAT_THREAD_ACCESSED, request, instance.chat_session.user
        )
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    @extend_schema(
        request=None,
        summary="Archive thread",
        description="Archive a thread (soft delete).",
        responses={204: None},
    )
    @decorators.action(detail=True, methods=["post"])
    def archive(self, request, uuid=None):
        """Archive thread (soft delete)."""
        thread = self.get_object()
        thread.is_archived = True
        thread.save(update_fields=["is_archived"])
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        request=None,
        summary="Unarchive thread",
        description="Restore an archived thread.",
        responses={204: None},
    )
    @decorators.action(detail=True, methods=["post"])
    def unarchive(self, request, uuid=None):
        """Restore archived thread."""
        thread = self.get_object()
        thread.is_archived = False
        thread.save(update_fields=["is_archived"])
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="Cancel active stream",
        description="Request cancellation of the active LLM stream for this thread.",
        responses={200: None},
    )
    @decorators.action(detail=True, methods=["post"])
    def cancel(self, request, uuid=None):
        """Request cancellation of the active LLM stream.

        Sets a DB flag that the streaming worker polls. Works across
        gunicorn workers because the flag lives in PostgreSQL.  The
        flag is idempotent and cleared automatically when the worker
        finishes, so fire-and-forget from the frontend is safe.
        """
        thread = get_object_or_404(
            models.ThreadSession.objects.filter(chat_session__user=request.user),
            uuid=uuid,
        )
        thread.cancel_requested_at = timezone.now()
        thread.save(update_fields=["cancel_requested_at"])
        logger.info(
            "Cancel requested for thread %s by user %s",
            thread.uuid,
            request.user.username,
        )
        return Response(status=status.HTTP_200_OK)

    @extend_schema(
        summary="Get statistics for visible chat threads",
        responses={200: serializers.ChatThreadStatsResponseSerializer},
        # drf-spectacular only derives filter parameters for `list` by default,
        # so without this the action honours the filterset but documents none of
        # it — and generated clients then type the query as `never`, forbidding
        # the very params the endpoint accepts.
        filters=True,
    )
    @decorators.action(detail=False, methods=["get"])
    def stats(self, request):
        """Summary statistics for the visible chat threads.

        Filters run against the annotated list queryset, then the matched
        threads are re-read as a plain queryset. Both halves are load-bearing:
        ``has_feedback`` and the token ranges resolve against annotations that
        exist only on ``get_queryset``, while the per-row annotations there
        would collide with the aggregates below. Visibility comes from
        ``get_queryset`` — staff/support see all, other users only their own.
        """
        filterset_class = cast(type[ThreadSessionFilter], self.filterset_class)
        matched = filterset_class(
            request.GET, queryset=self.get_queryset(), request=request
        ).qs
        # Ordering is cleared because the annotated queryset groups by thread,
        # and Postgres rejects an ORDER BY on a non-grouped column inside IN.
        qs = models.ThreadSession.objects.filter(pk__in=matched.values("pk").order_by())

        thread_agg = qs.aggregate(
            threads_total=Count("uuid", distinct=True),
            sessions_total=Count("chat_session", distinct=True),
            users_total=Count("chat_session__user", distinct=True),
            flagged_total=Count(
                "uuid", distinct=True, filter=Q(messages__is_flagged=True)
            ),
        )

        messages = models.Message.objects.filter(thread__in=qs)
        msg_agg = messages.aggregate(
            messages_total=Count("id"),
            input_tokens_total=Sum("input_tokens"),
            output_tokens_total=Sum("output_tokens"),
            cache_read_tokens_total=Sum("cache_read_tokens"),
            cache_write_tokens_total=Sum("cache_write_tokens"),
            # See _msg_cache_reported_input in get_queryset.
            cache_reported_input=Sum(
                "input_tokens", filter=Q(cache_read_tokens__isnull=False)
            ),
            # feedback_score is a nullable boolean: True=up, False=down.
            feedback_positive=Count("id", filter=Q(feedback_score=True)),
            feedback_negative=Count("id", filter=Q(feedback_score=False)),
        )

        positive = msg_agg["feedback_positive"] or 0
        negative = msg_agg["feedback_negative"] or 0
        total_human = positive + negative
        input_tokens_total = msg_agg["input_tokens_total"] or 0
        output_tokens_total = msg_agg["output_tokens_total"] or 0
        cache_reported_input = msg_agg["cache_reported_input"] or 0

        payload = {
            "threads_total": thread_agg["threads_total"] or 0,
            "sessions_total": thread_agg["sessions_total"] or 0,
            "users_total": thread_agg["users_total"] or 0,
            "messages_total": msg_agg["messages_total"] or 0,
            "input_tokens_total": input_tokens_total,
            "output_tokens_total": output_tokens_total,
            "total_tokens": input_tokens_total + output_tokens_total,
            # Unlike the totals above, null rather than 0 when no turn reported
            # them: vLLM never reports writes, and 0 would claim a measurement.
            "cache_read_tokens_total": msg_agg["cache_read_tokens_total"],
            "cache_write_tokens_total": msg_agg["cache_write_tokens_total"],
            "cache_ratio": (
                (msg_agg["cache_read_tokens_total"] or 0) / cache_reported_input
                if cache_reported_input
                else None
            ),
            "flagged_total": thread_agg["flagged_total"] or 0,
            "feedback_positive": positive,
            "feedback_negative": negative,
            "satisfaction_rate": (positive / total_human) if total_human else None,
        }
        serializer = serializers.ChatThreadStatsResponseSerializer(payload)
        return Response(serializer.data)


class MessageViewSet(LLMConfigurationMixin, ActionsViewSet):
    """
    ViewSet for Message model.
    Provides read-only list access for chat messages.
    Staff and support users can view all messages; regular users see only their own.
    """

    queryset = models.Message.objects.all()
    serializer_class = serializers.MessageSerializer
    filterset_class = MessageFilter
    lookup_field = "uuid"
    pagination_class = None  # Messages are thread-scoped; return all in one response
    http_method_names = ["get", "post", "options"]
    permission_classes = [
        IsAuthenticated,
        core_permissions.TokenCarriesUserRole,
        core_permissions.ActionsPermission,
    ]
    disabled_actions = ["create", "destroy", "update", "partial_update", "retrieve"]

    # Feedback permissions are enforced by thread__chat_session__user filter
    feedback_serializer_class = serializers.MessageFeedbackSerializer
    access_declarations = {
        "feedback": [
            core_access.owned("A message in one of the caller's own threads."),
        ],
    }

    @core_access.shows(
        "Messages of the caller's own threads; staff and support see every message."
    )
    def get_queryset(self):
        """Filter messages to current user's; staff/support see all."""
        if has_staff_or_support_read_access(self.request):
            qs = models.Message.objects.all()
        else:
            qs = models.Message.objects.filter(
                thread__chat_session__user=self.request.user
            )
        return qs.select_related("thread", "replaces")

    @extend_schema(
        summary="Submit or update feedback for an assistant message",
        request=serializers.MessageFeedbackSerializer,
        responses={200: serializers.MessageSerializer},
    )
    @decorators.action(detail=True, methods=["post"])
    def feedback(self, request, uuid=None):
        serializer = serializers.MessageFeedbackSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            # Lock only the Message row (of=("self",)) so the JOIN on
            # thread__chat_session__user doesn't try to lock joined tables —
            # PostgreSQL rejects FOR UPDATE against outer joins.
            message = get_object_or_404(
                models.Message.objects.select_for_update(of=("self",)).filter(
                    thread__chat_session__user=request.user,
                ),
                uuid=uuid,
            )

            if message.role != models.Message.Role.ASSISTANT:
                raise ValidationError(
                    _("Feedback can only be given on assistant messages.")
                )

            message.feedback_score = serializer.validated_data["score"]
            message.feedback_comment = serializer.validated_data.get("comment")
            if serializer.validated_data["score"]:
                message.feedback_category = None
            else:
                message.feedback_category = serializer.validated_data.get("category")
            message.feedback_submitted_at = timezone.now()
            message.save(
                update_fields=[
                    "feedback_score",
                    "feedback_comment",
                    "feedback_category",
                    "feedback_submitted_at",
                ]
            )

            event_logger.emit(
                "Chat feedback submitted by {user_username}: score={score}.",
                event_type=EventType.CHAT_FEEDBACK_SUBMITTED,
                event_context={
                    "user": request.user,
                    "score": message.feedback_score,
                    "category": message.feedback_category,
                    "has_comment": bool(message.feedback_comment),
                    "message_uuid": message.uuid.hex,
                    "thread_uuid": message.thread.uuid.hex,
                },
                scopes=[request.user],
            )

        return Response(
            serializers.MessageSerializer(message, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )


class SystemPromptViewSet(ActionsViewSet):
    """CRUD for pre-defined system prompt configurations. Staff-only access.

    Does not use LLMConfigurationMixin because prompt management should be
    available even when the AI Assistant is disabled.
    """

    queryset = models.SystemPrompt.objects.all().order_by("-created")
    serializer_class = serializers.SystemPromptSerializer
    lookup_field = "uuid"
    permission_classes = [
        IsAuthenticated,
        core_permissions.TokenCarriesUserRole,
        core_permissions.ActionsPermission,
    ]

    create_permissions = [permissions.is_staff]
    update_permissions = [permissions.is_staff]
    partial_update_permissions = [permissions.is_staff]
    destroy_permissions = [permissions.is_staff]
    list_permissions = [permissions.is_staff]
    retrieve_permissions = [permissions.is_staff]

    def perform_create(self, serializer):
        prompt = serializer.save()
        logger.info(
            "System prompt '%s' (uuid=%s) created by user %s",
            prompt.name,
            prompt.uuid.hex,
            self.request.user.username,
        )

    def perform_update(self, serializer):
        changed_fields = sorted(serializer.validated_data.keys())
        prompt = serializer.save()
        logger.info(
            "System prompt '%s' (uuid=%s) updated by user %s; changed fields: %s",
            prompt.name,
            prompt.uuid.hex,
            self.request.user.username,
            ", ".join(changed_fields) or "none",
        )

    def perform_destroy(self, instance):
        name = instance.name
        uuid_hex = instance.uuid.hex
        instance.delete()
        logger.info(
            "System prompt '%s' (uuid=%s) deleted by user %s",
            name,
            uuid_hex,
            self.request.user.username,
        )

    @extend_schema(
        summary="Activate a system prompt",
        description="Set this prompt as the active one. Deactivates any currently active prompt.",
        responses={200: serializers.SystemPromptSerializer},
    )
    @decorators.action(detail=True, methods=["post"])
    def activate(self, request, uuid=None):
        prompt = self.get_object()
        with transaction.atomic():
            models.SystemPrompt.objects.filter(is_active=True).exclude(
                pk=prompt.pk
            ).update(is_active=False)
            prompt.is_active = True
            prompt.save(update_fields=["is_active"])
        logger.info(
            "System prompt '%s' (uuid=%s) activated by user %s",
            prompt.name,
            prompt.uuid.hex,
            request.user.username,
        )
        return Response(serializers.SystemPromptSerializer(prompt).data)

    activate_permissions = [permissions.is_staff]

    @extend_schema(
        summary="Deactivate the active system prompt",
        description=(
            "Deactivate this prompt. The system will fall back to "
            "the system prompt setting or built-in defaults."
        ),
        responses={200: serializers.SystemPromptSerializer},
    )
    @decorators.action(detail=True, methods=["post"])
    def deactivate(self, request, uuid=None):
        prompt = self.get_object()
        prompt.is_active = False
        prompt.save(update_fields=["is_active"])
        logger.info(
            "System prompt '%s' (uuid=%s) deactivated by user %s",
            prompt.name,
            prompt.uuid.hex,
            request.user.username,
        )
        return Response(serializers.SystemPromptSerializer(prompt).data)

    deactivate_permissions = [permissions.is_staff]
