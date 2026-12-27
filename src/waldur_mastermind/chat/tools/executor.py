import logging
from typing import cast

from django.core.exceptions import PermissionDenied

from waldur_core.core.models import User
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_mastermind.chat.input_guards import (
    DetectionAction,
    SeverityLevel,
    get_detection_service,
)
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.arguments import argument_error, without_nulls
from waldur_mastermind.chat.tools.base import NEEDS_CONFIRMATION
from waldur_mastermind.chat.tools.enums import ToolName
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.chat.tools.tool_sets import get_tool_set_for_access

logger = logging.getLogger(__name__)

_INJECTION_BLOCK_MESSAGE = "Unable to process this request. Please try rephrasing."


# The ``error`` of a result for a tool that raised. Results the executor refuses
# carry their reason there too; results a tool returns itself carry none.
INTERNAL_ERROR = "Internal error"


class ToolExecutor:
    """Executes tools internally — data never leaves Waldur.

    Responsibilities:
    - Argument check against the tool's inputSchema (see arguments.py)
    - Injection detection on tool arguments (fail-closed)
    - Role check: only tools in the caller's tool set run, and for a personal
      access token only those whose permissions it carries, whatever the origin
      of the call (chat, REST execute endpoint, MCP). Callers must run tools
      through here, never ``tool.execute`` directly: not every tool repeats
      the check itself.
    - Confirmation: a tool that ``requires_confirmation`` runs only with the
      token the caller passes as ``confirmation_token``, from the user's own
      request; the model's tool calls never pass one (chat/confirmations.py)
    - Dispatch to registered tools via tool_registry
    - Consistent error handling (permission denied, unexpected exceptions)
    """

    def __init__(self, access: AccessContext, delegated=False):
        self.access = access
        self.user = access.user
        # The caller is not the user's own sign-in (see is_delegated).
        self.delegated = delegated
        # Computed once, so the check here and what search_tools offers the
        # model cannot disagree. A token gets only the tools whose permissions
        # it carries, as on MCP.
        self.permitted = frozenset(get_tool_set_for_access(access, delegated))

    @property
    def _is_anonymous(self) -> bool:
        return self.user is None or getattr(self.user, "is_anonymous", False)

    def _user_log_extra(self) -> dict:
        if self._is_anonymous:
            return {"user_id": None, "username": "anonymous"}
        user = cast(User, self.user)
        return {"user_id": user.id, "username": user.username}

    def execute_tool(
        self, tool_name: str, arguments: dict, confirmation_token: str | None = None
    ) -> dict:
        """Route a tool call to its registered handler.

        ``confirmation_token`` is for a tool that ``requires_confirmation``
        and must come from the user's own request, never from a model's tool
        call: it confirms the action that token was issued for.
        """
        log_extra = self._user_log_extra()
        logger.debug(
            "Tool execution: %s",
            tool_name,
            extra={**log_extra, "tool_name": tool_name, "arguments": arguments},
        )

        try:
            tool = tool_registry.get(tool_name)
            if not tool:
                # Like every other error here: the model reads ``summary``
                # and recovers, the user sees nothing. A ui_component put
                # the internal tool name in the chat.
                error_msg = f"Unknown tool: {tool_name}"
                return {
                    "type": "error",
                    "error": error_msg,
                    "summary": error_msg,
                }

            # Before the guards, so a forbidden call is a plain denial, not
            # an injection block with an audit event.
            if ToolName.parse(tool_name) not in self.permitted:
                raise PermissionDenied

            if isinstance(arguments, dict):
                arguments = without_nulls(arguments)
            # Before the guard, which reads the arguments as an object, and
            # before the tool, which trusts them to match its schema. Refused
            # arguments are never scanned, so they leave no injection event.
            if error := argument_error(tool.definition, arguments):
                return {"type": "validation_error", "summary": error}

            injection_block = self._check_injection(tool_name, arguments)
            if injection_block:
                return injection_block

            if tool.definition.requires_confirmation:
                if not confirmation_token:
                    return tool.refusal(NEEDS_CONFIRMATION)
                # A tool that requires confirmation takes the token.
                return tool.execute(
                    self.access,
                    arguments,
                    # Tools requiring confirmation accept confirmation_token on execute.
                    confirmation_token=confirmation_token,  # ty: ignore[unknown-argument]
                )
            if tool.name is ToolName.SEARCH_TOOLS:
                # The one tool whose answer is the caller's tool set.
                return tool.execute(
                    self.access,
                    arguments,
                    # SearchToolsTool accepts permitted on execute.
                    permitted=self.permitted,  # ty: ignore[unknown-argument]
                )
            return tool.execute(self.access, arguments)

        except PermissionDenied:
            logger.warning(
                "Permission denied for tool: %s",
                tool_name,
                extra=log_extra,
            )
            return {
                "type": "error",
                "error": "Permission denied",
                "summary": "You don't have permission to perform this action.",
            }

        except Exception:
            logger.exception(
                "Tool execution failed: %s",
                tool_name,
                extra=log_extra,
            )
            return {
                "type": "error",
                "error": INTERNAL_ERROR,
                "summary": "An error occurred while executing the tool.",
            }

    def _check_injection(self, tool_name: str, arguments: dict) -> dict | None:
        """Check tool arguments for injection and PII. Returns error dict or None."""
        try:
            service = get_detection_service()
            result = service.check_tool_arguments(tool_name, arguments)

            detections = [
                ("Injection", result.injection, EventType.CHAT_INJECTION_DETECTED),
                ("PII", result.pii, EventType.CHAT_PII_DETECTED),
            ]
            for label, detection, event_type in detections:
                if not detection.is_detected:
                    continue
                logger.warning(
                    "%s detected in tool arguments [%s] tool=%s score=%.2f",
                    label,
                    detection.severity.value,
                    tool_name,
                    detection.score,
                )
                if detection.severity >= SeverityLevel.HIGH and not self._is_anonymous:
                    # Audit emit requires a real authenticated user for the
                    # scope hookup; anonymous detections are tracked in the
                    # AnonymousChatBudget strike counter, not the audit log.
                    event_logger.emit(
                        f"{label} detected in tool arguments from {{user_username}}: severity={{severity}}, score={{score}}, tool={{tool_name}}.",
                        event_type=event_type,
                        event_context={
                            "user": self.user,
                            "severity": detection.severity.value,
                            "score": f"{detection.score:.2f}",
                            "tool_name": tool_name,
                        },
                        scopes=[self.user],
                    )
                if detection.action == DetectionAction.BLOCK:
                    return {
                        "type": "error",
                        "error": _INJECTION_BLOCK_MESSAGE,
                        "summary": _INJECTION_BLOCK_MESSAGE,
                    }

        except Exception:
            logger.exception(
                "Injection detection failed in tool executor — failing closed"
            )
            return {
                "type": "error",
                "error": _INJECTION_BLOCK_MESSAGE,
                "summary": _INJECTION_BLOCK_MESSAGE,
            }

        return None
