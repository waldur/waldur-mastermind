import logging

from django.core.exceptions import PermissionDenied
from django.db import transaction
from rest_framework import exceptions as rf_exceptions
from rest_framework.settings import api_settings

from waldur_mastermind.chat import confirmations
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.base import BaseTool, ToolDefinition
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.marketplace_openstack.chat_tools.helpers import (
    format_vm_error,
    format_vm_success,
    place_planned_order,
)

logger = logging.getLogger(__name__)


class CreateVMTool(BaseTool):
    """Places the VM order of a plan_vm preview the user confirmed.

    It takes no arguments from anyone: the order is the one plan_vm stored
    with the preview, found by the confirmation token the user's request
    carried (chat/confirmations.py). The model never sees this tool, and
    ToolExecutor refuses it without a token, so neither a model mistake nor
    a prompt injection can place an order the user didn't confirm.
    """

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=ToolName.CREATE_VM,
            category=ToolCategory.VM,
            description=(
                "Place the VM order of a plan_vm preview the user confirmed "
                "with its Create button."
            ),
            inputSchema={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            requires_confirmation=True,
            # Places an order: never on the remote MCP server, which serves
            # read-only tools.
            mcp_exposed=False,
        )

    def refusal(self, message: str) -> dict:
        return format_vm_error(message)

    def execute(
        self,
        access: AccessContext,
        arguments: dict,
        confirmation_token: str | None = None,
    ) -> dict:
        """Place the confirmed order, once.

        The token is claimed, the order placed and the token consumed in one
        transaction: a failed order leaves the token usable until it
        expires, and the same token confirmed twice at once orders once.
        """
        try:
            with transaction.atomic():
                pending = confirmations.claim(
                    confirmation_token,
                    access.user,
                    ToolName.CREATE_VM,
                    thread=access.thread,
                )
                order = place_planned_order(access, pending.payload)
                confirmations.consume(pending)
        except confirmations.ConfirmationRefused as e:
            return format_vm_error(str(e))
        except (ValueError, PermissionDenied) as e:
            return format_vm_error(str(e))
        except (
            rf_exceptions.ValidationError,
            rf_exceptions.PermissionDenied,
        ) as e:
            return format_vm_error(error_text(e.detail))

        return format_vm_success(
            order,
            {**(pending.payload.get("preview") or {}), "preview_id": pending.uuid.hex},
        )


def error_text(detail, field: str = "") -> str:
    """The messages of a DRF error detail, each after its field's dotted path."""
    if isinstance(detail, dict):
        return " ".join(
            error_text(value, field_path(field, key)) for key, value in detail.items()
        )
    if isinstance(detail, list):
        return " ".join(error_text(item, field) for item in detail)
    return f"{field}: {detail}" if field else str(detail)


def field_path(parent: str, key) -> str:
    if key == api_settings.NON_FIELD_ERRORS_KEY:
        return parent
    return f"{parent}.{key}" if parent else str(key)


tool_registry.register(CreateVMTool())
