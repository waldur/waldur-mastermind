"""AI Assistant tool: a dry run of switching a resource to another plan."""

from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.helpers import (
    invalid_uuid_message,
    text_arguments,
    unknown_arguments,
    validate_uuid,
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
from waldur_mastermind.marketplace import utils as marketplace_utils
from waldur_mastermind.marketplace.catalog.models import Plan
from waldur_mastermind.marketplace.enums import OrderTypes
from waldur_mastermind.marketplace.resources.views import ConsumerResourceViewSet

ACTION = "switch_plan"

OUTPUT_SCHEMA = obj(
    {
        "action": STRING,
        "can_submit": BOOLEAN,
        "resource": REF,
        "project": REF,
        "offering": REF,
        "current_plan": nullable(REF),
        "plan": REF,
        "price": nullable(order_preview.PRICE),
        "checks": array(order_preview.CHECK),
        "approval": nullable(order_preview.APPROVAL),
        **order_preview.DEPENDENTS,
        **order_preview.NOT_CHECKED,
    }
)


class PreparePlanChangeTool(BaseTool):
    """Preview a plan switch through the switch_plan action's own checks."""

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=ToolName.PREPARE_PLAN_CHANGE,
            category=ToolCategory.MARKETPLACE,
            description=(
                "Dry run of switching a resource to another plan of its "
                "offering: whether it would be accepted, the cost difference, "
                "what depends on the resource and who must approve. Changes "
                "nothing."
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
                    "plan_uuid": {
                        "type": "string",
                        "format": "uuid",
                        "description": (
                            "UUID of the plan to switch to, a plan of the "
                            "resource's offering (get_offering lists them)."
                        ),
                    },
                },
                "required": ["plan_uuid"],
            },
            mcp_exposed=True,
            read_only=True,
            output_schema=OUTPUT_SCHEMA,
            usage_instructions=(
                "Use when the user asks what moving a resource to another "
                "plan would cost or whether they may do it. It runs the checks "
                "the plan switch runs and changes nothing. `price` compares "
                "the cost per billing `unit` under the current and the new "
                "plan, with the resource's limits, and `price.one_time_cost` "
                "is the plan's switch charge; null where prices are hidden or "
                "the plan check fails. Only active plans the resource's "
                "organization may use are accepted. Report failed checks "
                "verbatim. The user switches the plan themselves in the "
                "portal; never claim it was switched."
            ),
        )

    def execute(self, access: AccessContext, arguments: dict) -> dict:
        error = unknown_arguments(arguments, self.definition)
        if error:
            return {"type": "validation_error", "summary": error}
        args, error = text_arguments(
            arguments, "resource_uuid", "resource_name", "plan_uuid"
        )
        if error:
            return {"type": "validation_error", "summary": error}
        plan_uuid = args["plan_uuid"]
        if not plan_uuid:
            return {"type": "validation_error", "summary": "Pass plan_uuid."}
        if not validate_uuid(plan_uuid):
            return {
                "type": "validation_error",
                "summary": invalid_uuid_message("plan_uuid", plan_uuid),
            }
        resource, error_result = order_preview.resolve_resource(access, args)
        if error_result:
            return error_result
        # An active plan of the resource's offering that its organization may
        # use.
        plan = (
            Plan.objects.filter(
                uuid=plan_uuid, offering=resource.offering, archived=False
            )
            .filter_for_customer(resource.project.customer.uuid)
            .select_related("offering")
            .first()
        )
        if plan is None:
            return {
                "type": "error",
                "summary": "The resource's offering has no such plan available "
                "to its organization.",
            }

        with order_preview.nothing_saved():
            try:
                return self._preview(access, resource, plan)
            except order_preview.Refused as exc:
                return {"type": "error", "summary": str(exc)}

    def _preview(self, access, resource, plan) -> dict:
        data = {
            "plan": order_preview.reverse_public_plan(plan),
        }
        view = order_preview.action_view(
            ConsumerResourceViewSet, access, ACTION, data, uuid=resource.uuid.hex
        )
        resource, checks = order_preview.authorize_resource_action(
            view, resource, "switch the plan of"
        )
        passed = not checks
        if passed:
            # The action's validators: the resource must be OK.
            passed, _ = order_preview.run_check(
                checks,
                "resource_state",
                lambda: view.validate_object_action(ACTION, resource),
            )
        if passed:
            serializer = view.get_serializer(data=data)
            passed, _ = order_preview.run_check(
                checks, "plan", lambda: serializer.is_valid(raise_exception=True)
            )
        limits = None
        if passed:
            # The new plan may round a derived limit differently, or not bill
            # its component as a limit at all, which refuses the switch.
            passed, limits = order_preview.run_check(
                checks,
                "limits",
                lambda: marketplace_utils.apply_derived_limits(
                    resource.limits or {},
                    resource.offering,
                    marketplace_utils.derived_limit_inputs(resource),
                    plan=plan,
                    fallback=resource.limits,
                ),
            )
        order = None
        # The price is only meaningful for a plan the switch would accept.
        plan_accepted = passed
        skipped = []
        if passed:
            passed, order = order_preview.run_check(
                checks,
                "order",
                lambda: view.build_resource_order(
                    view.request,
                    resource,
                    old_plan=resource.plan,
                    plan=plan,
                    type=OrderTypes.UPDATE,
                    limits=limits,
                    preview_skipped_checks=skipped,
                ),
            )

        data = {
            "action": "switch_plan",
            "can_submit": all(c["passed"] for c in checks),
            "resource": order_preview.ref(resource),
            "project": order_preview.ref(resource.project),
            "offering": order_preview.ref(resource.offering),
            "current_plan": order_preview.ref(resource.plan),
            "plan": order_preview.ref(plan),
            "price": (
                order_preview.price(
                    resource.plan,
                    resource.limits,
                    plan,
                    limits,
                    one_time=order_preview.one_time_cost(order),
                )
                if plan_accepted
                else None
            ),
            "checks": checks,
            "approval": order_preview.approval(access, order) if order else None,
            **order_preview.dependents(access, resource),
            "not_checked": skipped,
        }
        head = "Dry run: the plan switch " + (
            "would be accepted." if data["can_submit"] else "would be refused."
        )
        if data["dependents_total"]:
            head += f" {data['dependents_total']} resource(s) depend on it."
        return {
            "type": "success",
            "data": data,
            "summary": " ".join([head, *order_preview.summary_lines(data)]),
        }


tool_registry.register(PreparePlanChangeTool())
