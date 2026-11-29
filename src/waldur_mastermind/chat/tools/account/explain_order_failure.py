"""AI Assistant tool: why an order failed or is stuck, and who it waits for."""

from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account import order_diagnosis
from waldur_mastermind.chat.tools.account.helpers import (
    accessible_orders,
    invalid_uuid_message,
    iso_or_none,
    text_arguments,
    unknown_arguments,
    validate_uuid,
)
from waldur_mastermind.chat.tools.base import BaseTool, ToolDefinition
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.output_schemas import (
    BOOLEAN,
    REF,
    STRING,
    array,
    nullable,
    obj,
)
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.marketplace.enums import OrderTypes

OUTPUT_SCHEMA = obj(
    {
        "order": obj(
            {
                "uuid": STRING,
                "type": STRING,
                "state": STRING,
                "error_message": STRING,
                # Null when REST hides it from the caller.
                "error_traceback": nullable(STRING),
                # The traceback is its last MAX_TRACEBACK_CHARS when true.
                "error_traceback_truncated": BOOLEAN,
                "error_updated_at": nullable(STRING),
                "consumer_rejection_comment": STRING,
                "provider_rejection_comment": STRING,
                "created": nullable(STRING),
            }
        ),
        "waiting": order_diagnosis.WAITING_SCHEMA,
        "waiting_on": order_diagnosis.WAITING_ON_SCHEMA,
        "offering": order_diagnosis.OFFERING_SCHEMA,
        "offering_health": order_diagnosis.OFFERING_HEALTH_SCHEMA,
        "resource": REF,
        "project": REF,
        "organization": REF,
        "diagnosis": {"type": "string", "enum": order_diagnosis.DIAGNOSES},
        "hints": array(STRING),
    }
)


def order_summary(order, data: dict) -> str:
    """One paragraph for the model: state, wait, error, verdict."""
    wait = data["waiting"]
    summary = (
        f"{data['order']['type']} order for '{order.resource.name}' on "
        f"'{order.offering.name}' is {data['order']['state']} "
        f"(for {order_diagnosis.humanize_seconds(wait['seconds'])})."
    )
    if order.error_message:
        summary += f" Error: {order.error_message}"
    waiting_on = data["waiting_on"]
    if waiting_on and waiting_on["party"] != "date":
        summary += (
            f" Waiting for {waiting_on['party']} approval: "
            f"{waiting_on['approver_count']} people can approve"
        )
        if waiting_on["roles"]:
            summary += f" (roles: {', '.join(waiting_on['roles'])})"
        summary += "."
    elif waiting_on:
        summary += f" Waiting until {waiting_on['date']}."
    summary += f" Diagnosis: {data['diagnosis']}. " + " ".join(data["hints"])
    return summary.strip()


def explain_order(access: AccessContext, order) -> dict:
    """The tool's ``data`` for an order the caller sees."""
    wait = order_diagnosis.waiting(order)
    traceback, truncated = order_diagnosis.traceback_for(access, order)
    health = order_diagnosis.offering_health(access, order)
    diagnosis, hints = order_diagnosis.diagnose_order(order, wait, health)
    return {
        "order": {
            "uuid": str(order.uuid),
            "type": dict(OrderTypes.CHOICES).get(order.type, str(order.type)),
            "state": order_diagnosis.ORDER_STATE_NAMES.get(
                order.state, str(order.state)
            ),
            "error_message": order.error_message or "",
            "error_traceback": traceback,
            "error_traceback_truncated": truncated,
            "error_updated_at": iso_or_none(order.error_updated_at),
            "consumer_rejection_comment": order.consumer_rejection_comment,
            "provider_rejection_comment": order.provider_rejection_comment,
            "created": iso_or_none(order.created),
        },
        "waiting": wait,
        "waiting_on": order_diagnosis.waiting_on(access, order),
        "offering": order_diagnosis.offering_ref(order.offering),
        "offering_health": health,
        "resource": {"uuid": str(order.resource.uuid), "name": order.resource.name},
        "project": {"uuid": str(order.project.uuid), "name": order.project.name},
        "organization": {
            "uuid": str(order.project.customer.uuid),
            "name": order.project.customer.name,
        },
        "diagnosis": diagnosis,
        "hints": hints,
    }


class ExplainOrderFailureTool(BaseTool):
    """Explain an erred, pending or executing order."""

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=ToolName.EXPLAIN_ORDER_FAILURE,
            category=ToolCategory.ACCOUNT,
            description=(
                "Explains why a marketplace order failed or is stuck: its "
                "error (and backend traceback for staff and support), the step "
                "it waits at and for how long, who has to approve it, and "
                "whether other orders on the same offering are failing too, "
                "which tells a provider-side problem from one specific to "
                "this order."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "order_uuid": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Order UUID.",
                    },
                },
                "required": ["order_uuid"],
            },
            mcp_exposed=True,
            read_only=True,
            output_schema=OUTPUT_SCHEMA,
            usage_instructions=(
                "Use for 'why did my order fail', 'why is my order still "
                "pending', 'who has to approve my order', 'is the provider "
                "down'. Find the order UUID with list_orders first. Quote "
                "error_message verbatim, state the diagnosis and the waiting "
                "time, and when the diagnosis is provider_side_likely say so "
                "rather than suggesting a retry. offering_health holds counts "
                "only: never present them as other users' orders."
                " When counts_withheld_reason is set the comparison is unavailable: "
                "say so, and don't guess whether others are affected."
            ),
        )

    def execute(self, access: AccessContext, arguments: dict) -> dict:
        error = unknown_arguments(arguments, self.definition)
        if error:
            return {"type": "validation_error", "summary": error}
        args, error = text_arguments(arguments, "order_uuid")
        if error:
            return {"type": "validation_error", "summary": error}
        order_uuid = args["order_uuid"]
        if not order_uuid:
            return {"type": "validation_error", "summary": "Pass order_uuid."}
        if not validate_uuid(order_uuid):
            return {
                "type": "validation_error",
                "summary": invalid_uuid_message("order_uuid", order_uuid),
            }

        order = (
            accessible_orders(access)
            .select_related(
                "offering", "offering__customer", "resource", "project__customer"
            )
            .filter(uuid=order_uuid)
            .first()
        )
        if order is None:
            # Hidden and missing look the same, so neither is confirmed.
            return {
                "type": "error",
                "summary": "Order not found or not visible to you.",
            }

        data = explain_order(access, order)
        return {"type": "success", "data": data, "summary": order_summary(order, data)}


tool_registry.register(ExplainOrderFailureTool())
