"""AI Assistant tool: why a resource is erred, stuck or unavailable."""

from django.utils import timezone

from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account import order_diagnosis
from waldur_mastermind.chat.tools.account.explain_order_failure import (
    OUTPUT_SCHEMA as ORDER_SCHEMA,
)
from waldur_mastermind.chat.tools.account.explain_order_failure import (
    explain_order,
)
from waldur_mastermind.chat.tools.account.helpers import (
    accessible_orders,
    consumer_resources,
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
    INTEGER,
    REF,
    STRING,
    array,
    nullable,
    obj,
)
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
    OrderStates,
    ResourceStates,
)

RESOURCE_DIAGNOSES = [
    *order_diagnosis.DIAGNOSES,
    "stuck_without_order",
    "paused",
    "project_ended",
    "healthy",
]

TRANSITIONAL_STATES = (
    ResourceStates.CREATING,
    ResourceStates.UPDATING,
    ResourceStates.TERMINATING,
)

OUTPUT_SCHEMA = obj(
    {
        "resource": obj(
            {
                "uuid": STRING,
                "name": STRING,
                "state": STRING,
                "backend_id": STRING,
                "error_message": STRING,
                # Null when REST hides it from the caller.
                "error_traceback": nullable(STRING),
                # The traceback is its last MAX_TRACEBACK_CHARS when true.
                "error_traceback_truncated": BOOLEAN,
                "paused": BOOLEAN,
                "modified": nullable(STRING),
                "seconds_since_modified": nullable(INTEGER),
            }
        ),
        "project": obj(
            {
                "uuid": STRING,
                "name": STRING,
                "end_date": nullable(STRING),
                "is_expired": BOOLEAN,
            }
        ),
        "organization": REF,
        "offering": order_diagnosis.OFFERING_SCHEMA,
        # The order in progress, else the latest one, if the caller sees it.
        "order": nullable(ORDER_SCHEMA),
        "diagnosis": {"type": "string", "enum": RESOURCE_DIAGNOSES},
        "hints": array(STRING),
    }
)


def _latest_visible_order(access, resource):
    """The order in progress, else the latest one, if the caller sees it."""
    orders = (
        accessible_orders(access)
        .filter(resource=resource)
        .select_related(
            "offering", "offering__customer", "resource", "project__customer"
        )
        .order_by("-created")
    )
    return orders.filter(state__in=OrderStates.PENDING_STATES).first() or orders.first()


def _diagnose(resource, order_data) -> tuple[str, list[str]]:
    state = resource.state
    project = resource.project
    offering_state = resource.offering.state
    hints: list[str] = []
    order_failing = order_data and order_data["diagnosis"] in (
        "provider_side_likely",
        "isolated_failure",
        "undetermined",
    )
    order_active = order_data and order_data["order"]["state"] in {
        order_diagnosis.ORDER_STATE_NAMES[s] for s in OrderStates.PENDING_STATES
    }

    if state == ResourceStates.ERRED or state in TRANSITIONAL_STATES:
        if order_data and (order_active or order_failing):
            return order_data["diagnosis"], list(order_data["hints"])
        if state in TRANSITIONAL_STATES:
            hints.append(
                "The resource is in a transitional state but no order is "
                "processing it; support or the provider has to reset it."
            )
            return "stuck_without_order", hints
        hints.append(
            "The resource is erred and its latest order did not fail; the "
            "error came from a backend sync. Ask the provider or support."
        )
        if offering_state != OfferingStates.ACTIVE:
            return "provider_side_likely", hints
        return "isolated_failure", hints
    if resource.paused:
        hints.append(
            "The resource is paused: use explain_resource_paused_reason for the cause."
        )
        return "paused", hints
    if project.end_date and project.is_expired:
        hints.append(f"The project ended on {project.end_date.isoformat()}.")
        return "project_ended", hints
    return "healthy", hints


class DiagnoseResourceTool(BaseTool):
    """Explain an erred, stuck or unavailable resource."""

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=ToolName.DIAGNOSE_RESOURCE,
            category=ToolCategory.ACCOUNT,
            description=(
                "Diagnoses a marketplace resource that is erred, stuck in "
                "Creating/Updating/Terminating, or unavailable: its error (and "
                "backend traceback for staff and support), how long it has been "
                "in its state, the order processing it with who has to approve "
                "it, and whether other orders on the same offering are failing "
                "too. Accepts resource_uuid or resource_name."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "resource_uuid": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Resource UUID (exact match).",
                    },
                    "resource_name": {
                        "type": "string",
                        "description": (
                            "Resource name (icontains) when no UUID is known."
                        ),
                    },
                    "project_name": {
                        "type": "string",
                        "description": (
                            "Optional project name to disambiguate when several "
                            "resources share the same name across projects."
                        ),
                    },
                },
                "required": [],
            },
            mcp_exposed=True,
            read_only=True,
            output_schema=OUTPUT_SCHEMA,
            usage_instructions=(
                "Use for 'why is my resource erred', 'my VM has been creating "
                "for hours', 'what is wrong with resource X'. Quote "
                "error_message verbatim and state the diagnosis. For a paused "
                "resource follow up with explain_resource_paused_reason; for "
                "the order itself explain_order_failure gives the same order "
                "block. offering_health holds counts only: never present them "
                "as other users' orders."
                " When counts_withheld_reason is set the comparison is unavailable: "
                "say so, and don't guess whether others are affected."
            ),
        )

    def execute(self, access: AccessContext, arguments: dict) -> dict:
        error = unknown_arguments(arguments, self.definition)
        if error:
            return {"type": "validation_error", "summary": error}
        args, error = text_arguments(
            arguments, "resource_uuid", "resource_name", "project_name"
        )
        if error:
            return {"type": "validation_error", "summary": error}
        resource_uuid = args["resource_uuid"]
        resource_name = args["resource_name"]
        project_name = args["project_name"]
        if not resource_uuid and not resource_name:
            return {
                "type": "validation_error",
                "summary": "Pass resource_uuid or resource_name.",
            }
        if resource_uuid and not validate_uuid(resource_uuid):
            return {
                "type": "validation_error",
                "summary": invalid_uuid_message("resource_uuid", resource_uuid),
            }

        qs = consumer_resources(access).select_related(
            "project", "project__customer", "offering"
        )
        if resource_uuid:
            resource = qs.filter(uuid=resource_uuid).first()
        else:
            qs = qs.filter(name__icontains=resource_name)
            if project_name:
                qs = qs.filter(project__name__icontains=project_name)
            resource = qs.order_by("-created").first()
        if resource is None:
            return {
                "type": "error",
                "summary": "Resource not found or not visible to you.",
            }

        order = _latest_visible_order(access, resource)
        traceback, truncated = order_diagnosis.traceback_for(access, resource)
        order_data = explain_order(access, order) if order is not None else None
        diagnosis, hints = _diagnose(resource, order_data)

        project = resource.project
        state = dict(ResourceStates.CHOICES).get(resource.state, str(resource.state))
        seconds = (
            int((timezone.now() - resource.modified).total_seconds())
            if resource.modified
            else None
        )
        data = {
            "resource": {
                "uuid": str(resource.uuid),
                "name": resource.name,
                "state": state,
                "backend_id": resource.backend_id or "",
                "error_message": resource.error_message or "",
                "error_traceback": traceback,
                "error_traceback_truncated": truncated,
                "paused": bool(resource.paused),
                "modified": iso_or_none(resource.modified),
                "seconds_since_modified": seconds,
            },
            "project": {
                "uuid": str(project.uuid),
                "name": project.name,
                "end_date": iso_or_none(project.end_date),
                "is_expired": bool(project.end_date and project.is_expired),
            },
            "organization": {
                "uuid": str(project.customer.uuid),
                "name": project.customer.name,
            },
            "offering": order_diagnosis.offering_ref(resource.offering),
            "order": order_data,
            "diagnosis": diagnosis,
            "hints": hints,
        }

        summary = (
            f"Resource '{resource.name}' is {state} (last changed "
            f"{order_diagnosis.humanize_seconds(seconds)} ago)."
        )
        if resource.error_message:
            summary += f" Error: {resource.error_message}"
        if order_data:
            summary += (
                f" Its {order_data['order']['type']} order is "
                f"{order_data['order']['state']}."
            )
            if order_data["order"]["error_message"]:
                summary += f" Order error: {order_data['order']['error_message']}"
        summary += f" Diagnosis: {diagnosis}. " + " ".join(hints)
        return {"type": "success", "data": data, "summary": summary.strip()}


tool_registry.register(DiagnoseResourceTool())
