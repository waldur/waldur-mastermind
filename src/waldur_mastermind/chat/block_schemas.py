"""Block schema validators for Message.blocks JSONField.

Mirrors the frontend UIBlock type 1:1 so persisted blocks need no conversion
before reaching the frontend. Every block has id/key/status; key-specific
fields are validated by a per-kind serializer dispatched from BlockSerializer.
"""

import re

from rest_framework import serializers

from waldur_core.core.chart_spec import ChartSpecSerializer

BLOCK_KINDS = (
    "markdown",
    "code",
    "mermaid",
    "vm_order",
    "hpc_job",
    "chart",
    "resource_list",
    "homeport_nav",
    "ask_user_form",
    "tool",
    "reasoning",
    "narration",
)


class _BaseBlockSerializer(serializers.Serializer):
    id = serializers.CharField()
    key = serializers.CharField()
    status = serializers.ChoiceField(choices=["complete"])


class _TextBlockSerializer(_BaseBlockSerializer):
    """markdown / code / mermaid — all carry a `content` string."""

    content = serializers.CharField(allow_blank=True)
    tag = serializers.CharField(required=False)  # only code blocks use tag


class _VmOrderBlockSerializer(_BaseBlockSerializer):
    """vm_order surfaces three terminal states emitted by plan_vm/create_vm:
    `preview` (config card before commit), `success` (post-create), and
    `error` (validation_error rendering). Selection-style states moved to
    ``ask_user_form`` when list/preview/form were collapsed into plan_vm.
    """

    order_id = serializers.CharField(required=False, allow_blank=True)
    name = serializers.CharField(required=False, allow_blank=True)
    flavor = serializers.CharField(required=False, allow_blank=True)
    image = serializers.CharField(required=False, allow_blank=True)
    project = serializers.CharField(required=False, allow_blank=True)
    organization = serializers.CharField(required=False, allow_blank=True)
    project_uuid = serializers.CharField(required=False, allow_blank=True)
    order_status = serializers.CharField(required=False, allow_blank=True)
    message = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    error = serializers.CharField(required=False, allow_blank=True)
    network = serializers.CharField(required=False, allow_blank=True)
    ssh_key_name = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    system_volume_size = serializers.IntegerField(required=False, allow_null=True)
    offering = serializers.CharField(required=False, allow_blank=True)
    # Identifies the preview card; the success card of its order carries it too.
    preview_id = serializers.CharField(required=False, allow_blank=True)
    security_groups = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    has_user_data = serializers.BooleanField(required=False)
    user_data = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    user_data_excerpt = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    price = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    price_components = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    # The token itself is never stored: see LLMStreamer._chunk_to_block.
    confirmation_expires_at = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )


class _HpcJobBlockSerializer(_BaseBlockSerializer):
    """hpc_job: `preview` and `error` from plan_hpc_job, `submitted` from submit_hpc_job.

    The card's own status travels as `job_status` (like vm_order's
    `order_status`): `status` is the block lifecycle.
    """

    job_status = serializers.CharField(required=False, allow_blank=True)
    name = serializers.CharField(allow_blank=True)
    allocation = serializers.CharField(required=False, allow_blank=True)
    allocation_uuid = serializers.CharField(required=False, allow_blank=True)
    account = serializers.CharField(required=False, allow_blank=True)
    cluster = serializers.CharField(required=False, allow_blank=True)
    partition = serializers.CharField(required=False, allow_blank=True)
    script = serializers.CharField(required=False, allow_blank=True)
    files = serializers.ListField(
        required=False,
        child=serializers.DictField(child=serializers.CharField(trim_whitespace=False)),
    )
    errors = serializers.ListField(required=False, child=serializers.CharField())
    warnings = serializers.ListField(required=False, child=serializers.CharField())
    job_id = serializers.CharField(required=False, allow_blank=True)


class _ChartBlockSerializer(_BaseBlockSerializer, ChartSpecSerializer):
    """chart: a data-only chart spec (see chart_spec) emitted by insight tools."""


class _ResourceListBlockSerializer(_BaseBlockSerializer):
    """Frontend marketplace-table filter hints. All fields optional."""

    project_uuid = serializers.CharField(required=False, allow_blank=True)
    customer_uuid = serializers.CharField(required=False, allow_blank=True)
    category_uuid = serializers.CharField(required=False, allow_blank=True)
    state = serializers.ListField(required=False, child=serializers.CharField())


class HomeportNavLinkSerializer(serializers.Serializer):
    # A field named like an attribute of the base class.
    label = serializers.CharField()  # ty: ignore[invalid-assignment]
    url = serializers.CharField()
    variant = serializers.CharField(required=False, allow_blank=True)
    subtitle = serializers.CharField(required=False, allow_blank=True)
    description_excerpt = serializers.CharField(required=False, allow_blank=True)


class _HomeportNavBlockSerializer(_BaseBlockSerializer):
    """Navigation links with optional intro caption."""

    links = HomeportNavLinkSerializer(many=True)
    content = serializers.CharField(required=False, allow_blank=True)


class AskUserFormOptionSerializer(serializers.Serializer):
    id = serializers.CharField()
    # A field named like an attribute of the base class.
    label = serializers.CharField()  # ty: ignore[invalid-assignment]
    description = serializers.CharField(required=False, allow_blank=True)
    value = serializers.CharField(required=False)


class AskUserFormQuestionSerializer(serializers.Serializer):
    id = serializers.CharField()
    question = serializers.CharField()
    options = AskUserFormOptionSerializer(many=True, required=False)
    multiSelect = serializers.BooleanField(required=False)
    header = serializers.CharField(required=False, allow_blank=True)
    allowFreeText = serializers.BooleanField(required=False)


class _AskUserFormBlockSerializer(_BaseBlockSerializer):
    """Question form emitted by ``ask_user`` and ``plan_vm``."""

    questions = AskUserFormQuestionSerializer(many=True)
    context = serializers.CharField(required=False, allow_blank=True)


class _ToolMetadataSerializer(serializers.Serializer):
    call_id = serializers.CharField()
    name = serializers.CharField()
    arguments = serializers.DictField()
    summary = serializers.CharField(allow_blank=True)


class _ToolBlockSerializer(_BaseBlockSerializer):
    tool = _ToolMetadataSerializer()
    # `result` is itself a block — validated recursively by BlockSerializer
    result = serializers.DictField()

    def validate_result(self, value):
        # Recursive validation via the polymorphic dispatcher.
        inner = BlockSerializer(data=value)
        inner.is_valid(raise_exception=True)
        return inner.validated_data


class _ReasoningBlockSerializer(_BaseBlockSerializer):
    """The model's thinking during one model call. Shown to the user only,
    never sent back to the model or included in the answer text."""

    content = serializers.CharField(allow_blank=True)
    duration_ms = serializers.IntegerField(min_value=0)


_KIND_TO_SERIALIZER = {
    "markdown": _TextBlockSerializer,
    "code": _TextBlockSerializer,
    "mermaid": _TextBlockSerializer,
    "vm_order": _VmOrderBlockSerializer,
    "hpc_job": _HpcJobBlockSerializer,
    "chart": _ChartBlockSerializer,
    "resource_list": _ResourceListBlockSerializer,
    "homeport_nav": _HomeportNavBlockSerializer,
    "ask_user_form": _AskUserFormBlockSerializer,
    "tool": _ToolBlockSerializer,
    "reasoning": _ReasoningBlockSerializer,
    # What the model said it is about to do before a tool call.
    "narration": _TextBlockSerializer,
}


class BlockSerializer(serializers.Serializer):
    """Polymorphic dispatcher — validates any block by its `key`."""

    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise serializers.ValidationError("Block must be a dict.")
        key = data.get("key")
        if key not in _KIND_TO_SERIALIZER:
            raise serializers.ValidationError(
                {"key": f"Invalid block key '{key}'. Must be one of {BLOCK_KINDS}."}
            )
        inner = _KIND_TO_SERIALIZER[key](data=data)
        inner.is_valid(raise_exception=True)
        return inner.validated_data

    def to_representation(self, instance):
        # Blocks are stored as already-validated dicts mirroring the frontend
        # shape, so output passes through untouched.
        return instance


_TEXT_BLOCK_KINDS = ("markdown", "code", "mermaid", "narration")


def blocks_to_text(blocks: list[dict] | None) -> str:
    """Concatenate text from text-bearing blocks (markdown/code/mermaid and
    narration).

    Code and mermaid blocks are rendered as fenced blocks, matching the way
    ``context_assembler._block_to_text`` feeds them to the LLM. Used by
    anything that needs the assistant's plain-text answer (e.g. the
    validation management command and tests).
    """
    text = ""
    prev_key = None
    for b in blocks or []:
        key = b.get("key")
        if key not in _TEXT_BLOCK_KINDS:
            continue
        content = b.get("content", "")
        if key == "code":
            part = f"```{b.get('tag', '')}\n{content}\n```"
        elif key == "mermaid":
            part = f"```mermaid\n{content}\n```"
        else:
            part = content
        # Narration is a sentence of its own, stored without surrounding space.
        if text and "narration" in (key, prev_key):
            text += "\n\n"
        text += part
        prev_key = key
    return text


# Some models emit a tool call as literal text (the older XML-ish syntax)
# instead of using native function calling. When that text is not intercepted
# as a real tool call it would otherwise render to the user verbatim. Strip
# these fragments from the displayed answer.
_TOOL_CALL_ARTIFACT_RE = re.compile(
    r"<tool_call\b[^>]*>.*?</tool_call>"  # full <tool_call>…</tool_call>
    r"|<function=[^>]*>.*?</function>"  # <function=…>…</function>
    r"|</?(?:tool_call|function|parameter)\b[^>]*>",  # stray opening/closing tags
    re.DOTALL | re.IGNORECASE,
)


def strip_tool_call_artifacts(text: str) -> str:
    """Remove text-form tool-call XML a model may emit instead of using
    native function calling, so it never reaches the user."""
    if not text:
        return text
    return _TOOL_CALL_ARTIFACT_RE.sub("", text).strip()


def clean_answer_blocks(blocks: list[dict] | None) -> list[dict]:
    """Return the user-facing blocks for a finalized assistant message.

    Strips text-form tool-call artifacts from markdown content, dropping the
    block if nothing is left. Tool blocks and tool-result UI blocks are
    preserved; ``code`` / ``mermaid`` content is left untouched (an angle
    bracket inside a code block is intended).
    """
    cleaned: list[dict] = []
    for b in blocks or []:
        if b.get("key") in ("markdown", "narration"):
            content = strip_tool_call_artifacts(b.get("content", ""))
            if not content.strip():
                continue
            b = {**b, "content": content}
        cleaned.append(b)
    return cleaned
