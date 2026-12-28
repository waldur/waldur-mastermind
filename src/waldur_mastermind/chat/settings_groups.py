"""Runtime settings of the AI assistant. Imported while Django settings load: no models here."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from waldur_core.configuration.groups import SettingsGroup, setting
from waldur_core.configuration.rules import SettingKind
from waldur_mastermind.chat.enums import AssistantEnabledRoles

AI_ASSISTANT_ENABLED_ROLES_CHOICES = AssistantEnabledRoles.choices


@dataclass(frozen=True)
class AssistantSettings(
    SettingsGroup,
    slug="assistant",
    fieldset="AI assistant general",
    prefix="AI_ASSISTANT_",
):
    enabled: bool = setting(
        default=False,
        public=True,
        help_text="Enable AI Assistant feature and calls to the inference service.",
    )
    enabled_roles: str = setting(
        default=AssistantEnabledRoles.DISABLED.value,
        public=True,
        choices=AI_ASSISTANT_ENABLED_ROLES_CHOICES,
        help_text="Controls which user roles can access the AI Assistant. "
        "'disabled': No role-based access. "
        "'staff': Staff users only. "
        "'staff_and_support': Staff and support users. "
        "'all': All authenticated users. "
        "'anonymous': All users including anonymous (enables the public anonymous chat endpoint).",
    )
    name: str = setting(
        default="Waldur Assistant",
        public=True,
        help_text="Display name for the AI Assistant persona (e.g. 'Mari', 'Waldur Assistant').",
    )
    system_prompt_custom_instructions: str = setting(
        default="",
        kind=SettingKind.TEXT,
        help_text="Additional instructions injected into the AI Assistant system prompt. "
        "Use this for organization-specific context, terminology, FAQ content, "
        "or behavioral guidelines. Supports {assistant_name} and {organization} "
        "placeholders. Overridden by the active SystemPrompt record when set.",
    )
    docs_search_enabled: bool = setting(
        key="DOCS_SEARCH_ENABLED",
        default=True,
        public=True,
        help_text="Let users search the bundled Waldur documentation: the AI assistant's "
        "and MCP's search_docs tool, and the /api/docs-search/ endpoint. Turn it "
        "off to keep the Waldur documentation out of answers, for example when "
        "this portal provides its own documentation to end users.",
    )


@dataclass(frozen=True)
class AssistantModelSettings(
    SettingsGroup,
    slug="assistant-model",
    fieldset="AI assistant model",
    prefix="AI_ASSISTANT_",
):
    """Which model answers, and how to reach it."""

    api_url: str = setting(
        default="",
        kind=SettingKind.URL,
        help_text="Base URL for AI Assistant service API.",
    )
    api_token: str = setting(
        default="",
        secret=True,
        help_text="API key for authenticating with the AI Assistant service.",
    )
    backend_type: str = setting(
        default="vllm",
        help_text="Type of AI Assistant backend. For example: vllm, openai, ollama.",
    )
    model: str = setting(
        default="",
        help_text="Name of the AI Assistant model to use for inference.",
    )
    completion_kwargs: Mapping[str, Any] = setting(
        default={},
        help_text="Override keyword arguments merged on top of provider defaults for AI Assistant chat completion. "
        "Supported keys: temperature, top_p, top_k, max_tokens, max_completion_tokens, "
        "presence_penalty, frequency_penalty, repetition_penalty, stop, seed, "
        "reasoning_effort, extra_body. "
        "Leave empty to use provider defaults.",
    )
    stream_timeout_seconds: int = setting(
        default=120,
        help_text="Seconds a streaming request may go without receiving anything from the LLM or sending anything to the client before it times out.",
    )
    show_reasoning: bool = setting(
        default=False,
        help_text="Stream and store a thinking model's reasoning for logged-in users, and show what the model says before a tool call as narration. Anonymous users get neither.",
    )


@dataclass(frozen=True)
class AssistantLimitSettings(
    SettingsGroup,
    slug="ai-assistant-limits",
    fieldset="AI assistant limits",
    prefix="AI_ASSISTANT_",
):
    token_limit_daily: int = setting(
        default=-1,
        help_text="Per-actor daily token cap (authenticated OR anonymous). -1 means unlimited.",
    )
    token_limit_weekly: int = setting(
        default=-1,
        help_text="Per-actor (authenticated OR anonymous) weekly token cap. -1 means unlimited.",
    )
    token_limit_monthly: int = setting(
        default=-1,
        help_text="Per-actor (authenticated OR anonymous) monthly token cap. -1 means unlimited.",
    )
    global_daily_token_budget: int = setting(
        default=5000000,
        help_text="Site-wide daily token cap across all assistant traffic (auth + "
        "anonymous). -1 means unlimited.",
    )
    global_requests_per_minute: int = setting(
        default=60,
        help_text="Site-wide burst cap across all assistant traffic.",
    )


@dataclass(frozen=True)
class AssistantConversationSettings(
    SettingsGroup,
    slug="ai-assistant-conversations",
    fieldset="AI assistant conversations",
    prefix="AI_ASSISTANT_",
):
    history_limit: int = setting(
        default=50,
        help_text="Maximum number of past messages included in the AI Assistant context window.",
    )
    session_retention_days: int = setting(
        default=90,
        help_text="Number of days to retain AI Assistant sessions before automatic deletion. Set to -1 to disable automatic cleanup.",
    )
    injection_allowlist: str = setting(
        default="",
        help_text="Comma-separated allowlist phrases that bypass injection detection.",
    )


@dataclass(frozen=True)
class PublicChatSettings(
    SettingsGroup,
    slug="public-chat",
    fieldset="AI assistant public chat",
    prefix="ANONYMOUS_CHAT_",
):
    catalog_max_entries: int = setting(
        default=50,
        help_text="Hard cap on the number of offerings injected into the anonymous "
        "assistant's system prompt catalog summary. Past this, drop the tail.",
    )
    review_enabled: bool = setting(
        default=True,
        help_text="Master toggle for the nightly LLM-as-judge review of completed "
        "anonymous sessions. On by default — cost is bounded by "
        "ANONYMOUS_CHAT_REVIEW_DAILY_TOKEN_BUDGET.",
    )
    review_daily_token_budget: int = setting(
        default=2000000,
        help_text="Independent budget for the LLM judge so review can't starve "
        "user-facing traffic. Reuses AI_ASSISTANT_API_URL/TOKEN/MODEL.",
    )
    artifact_retention_days: int = setting(
        default=30,
        help_text="Days of inactivity after which pseudonymous bookkeeping rows "
        "(SessionBinding, AnonymousChatBudget) are purged. Active blocks "
        "are always retained until they expire. Set to -1 to disable.",
    )
    user_slug_salt: str = setting(
        default="",
        secret=True,
        help_text="Scrypt salt for per-IP user_slug derivation. Empty disables slug "
        "computation (interactions are written without it).",
    )
    feedback_token_secret: str = setting(
        default="",
        secret=True,
        help_text="HMAC-SHA256 secret for /feedback/ anti-replay tokens. Loss of "
        "secrecy invalidates all in-flight feedback submissions.",
    )
