"""AI Assistant tool: a dry run of terminating a resource."""

from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.helpers import (
    text_arguments,
    unknown_arguments,
)
from waldur_mastermind.chat.tools.base import BaseTool, ToolDefinition
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.marketplace import order_preview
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
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resources.views import ConsumerResourceViewSet

ACTION = "terminate"

OUTPUT_SCHEMA = obj(
    {
        "action": STRING,
        "can_submit": BOOLEAN,
        "resource": REF,
        "project": REF,
        "offering": REF,
        "plan": nullable(REF),
        "pending_order_uuid": nullable(STRING),
        "price": nullable(order_preview.PRICE),
        "checks": array(order_preview.CHECK),
        "approval": nullable(order_preview.APPROVAL),
        **order_preview.DEPENDENTS,
        **order_preview.NOT_CHECKED,
    }
)


class PrepareTerminationTool(BaseTool):
    """Preview a termination through the terminate action's own checks."""

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=ToolName.PREPARE_TERMINATION,
            category=ToolCategory.MARKETPLACE,
            description=(
                "Dry run of terminating a resource: whether it would be "
                "accepted, the cost it stops, what depends on the resource and "
                "who must approve. Terminates nothing."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "resource_uuid": {
                        "type": "string",
                        "format": "uuid",
                        "description": "UUID of the resource.",
                    },
                    "resource_name": {
                        "type": "string",
                        "description": (
                            "Exact resource name (case-insensitive), when the "
                            "UUID isn't known."
                        ),
                    },
                },
                "required": [],
            },
            mcp_exposed=True,
            read_only=True,
            output_schema=OUTPUT_SCHEMA,
            usage_instructions=(
                "Use when the user asks what terminating a resource would "
                "affect or whether they may do it. It runs the checks the "
                "terminate action runs and terminates nothing. List the "
                "`dependents` before anything else: they stop working or are "
                "left behind. `price.difference` is the cost per billing "
                "`unit` the termination stops; null where prices are hidden. "
                "The user terminates the resource themselves in the portal; "
                "never claim it was terminated."
            ),
        )

    def execute(self, access: AccessContext, arguments: dict) -> dict:
        error = unknown_arguments(arguments, self.definition)
        if error:
            return {"type": "validation_error", "summary": error}
        args, error = text_arguments(arguments, "resource_uuid", "resource_name")
        if error:
            return {"type": "validation_error", "summary": error}
        resource, error_result = order_preview.resolve_resource(access, args)
        if error_result:
            return error_result

        with order_preview.nothing_saved():
            try:
                return self._preview(access, resource)
            except order_preview.Refused as exc:
                return {"type": "error", "summary": str(exc)}

    def _preview(self, access, resource) -> dict:
        view = order_preview.action_view(
            ConsumerResourceViewSet, access, ACTION, {}, uuid=resource.uuid.hex
        )
        resource, checks = order_preview.authorize_resource_action(
            view, resource, "terminate"
        )
        passed = not checks
        if passed:
            # The action's validator: OK or erred, or terminating with a
            # termination order waiting for consumer approval.
            passed, _ = order_preview.run_check(
                checks,
                "resource_state",
                lambda: view.validate_object_action(ACTION, resource),
            )

        order = None
        pending_order = None
        if passed:
            pending_order = orders_utils.get_pending_consumer_terminate_order(resource)
        preview = orders_services.Preview()
        if passed and pending_order:
            # The action approves a termination already waiting for the
            # consumer, after the checks it makes before approving it.
            order_preview.run_check(
                checks,
                "pending_order",
                lambda: view.check_pending_termination(
                    view.request, resource, pending_order
                ),
                passed_message="A termination order is already waiting for "
                "consumer approval; terminating approves it.",
            )
        elif passed:
            passed, order = order_preview.run_check(
                checks,
                "order",
                lambda: view.build_resource_order(
                    view.request,
                    resource,
                    type=OrderTypes.TERMINATE,
                    attributes={},
                    preview=preview,
                ),
            )

        data = {
            "action": "terminate",
            "can_submit": all(c["passed"] for c in checks),
            "resource": order_preview.ref(resource),
            "project": order_preview.ref(resource.project),
            "offering": order_preview.ref(resource.offering),
            "plan": order_preview.ref(resource.plan),
            "pending_order_uuid": pending_order.uuid.hex if pending_order else None,
            "price": order_preview.price(resource.plan, resource.limits, None, None),
            "checks": checks,
            "approval": order_preview.approval(access, order) if order else None,
            **order_preview.dependents(access, resource),
            "not_checked": preview.skipped_checks,
        }
        head = "Dry run: the termination " + (
            "would be accepted." if data["can_submit"] else "would be refused."
        )
        if data["dependents_total"]:
            head += (
                f" {data['dependents_total']} resource(s) depend on it; see dependents."
            )
        return {
            "type": "success",
            "data": data,
            "summary": " ".join([head, *order_preview.summary_lines(data)]),
        }


tool_registry.register(PrepareTerminationTool())
