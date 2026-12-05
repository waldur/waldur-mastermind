"""AI Assistant tool: a dry run of ordering a new resource."""

from django.urls import reverse
from rest_framework import exceptions as rf_exceptions

from waldur_core.core.permissions import has_support_access
from waldur_core.permissions.enums import PermissionEnum
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.helpers import (
    accessible_projects,
    invalid_uuid_message,
    text_arguments,
    unknown_arguments,
    validate_uuid,
)
from waldur_mastermind.chat.tools.base import BaseTool, ToolDefinition
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.marketplace import order_preview
from waldur_mastermind.chat.tools.marketplace.helpers import offerings_queryset_for
from waldur_mastermind.chat.tools.output_schemas import (
    BOOLEAN,
    REF,
    STRING,
    array,
    nullable,
    obj,
)
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.marketplace.catalog.models import Offering, Plan
from waldur_mastermind.marketplace.enums import OfferingStates, OrderTypes
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders.views import OrderViewSet
from waldur_mastermind.marketplace.permissions import has_project_permission

OUTPUT_SCHEMA = obj(
    {
        "action": STRING,
        "can_submit": BOOLEAN,
        "project": REF,
        "offering": REF,
        "plan": nullable(REF),
        "price": nullable(order_preview.PRICE),
        "checks": array(order_preview.CHECK),
        "approval": nullable(order_preview.APPROVAL),
        **order_preview.NOT_CHECKED,
    }
)

_DESCRIPTION = (
    "Dry run of ordering a new resource: whether the order would be accepted, "
    "its cost, and who must approve it. Places nothing."
)


class PrepareOrderTool(BaseTool):
    """Preview a create order through the order endpoint's own checks."""

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=ToolName.PREPARE_ORDER,
            category=ToolCategory.MARKETPLACE,
            description=_DESCRIPTION,
            inputSchema={
                "type": "object",
                "properties": {
                    "project_uuid": {
                        "type": "string",
                        "format": "uuid",
                        "description": "UUID of the project to order in.",
                    },
                    "project_name": {
                        "type": "string",
                        "description": (
                            "Exact project name (case-insensitive), when the "
                            "UUID isn't known."
                        ),
                    },
                    "offering_uuid": {
                        "type": "string",
                        "format": "uuid",
                        "description": "UUID of the offering, from search_offerings.",
                    },
                    "plan_uuid": {
                        "type": "string",
                        "format": "uuid",
                        "description": (
                            "UUID of the plan, from get_offering. May be left "
                            "out when the offering has one plan."
                        ),
                    },
                    "limits": {
                        "type": "object",
                        "additionalProperties": {"type": "number"},
                        "description": (
                            "Requested amount per limit-based component type, "
                            'e.g. {"cpu": 4, "ram": 8192}.'
                        ),
                    },
                    "attributes": {
                        "type": "object",
                        "description": (
                            "Order options the offering asks for, keyed by "
                            'option name, e.g. {"name": "my-vm"}.'
                        ),
                    },
                    "accepting_terms_of_service": {
                        "type": "boolean",
                        "description": (
                            "Preview the order as if the user accepts the "
                            "offering's terms of service. Pass true only when "
                            "the user has said so; the preview records nothing."
                        ),
                    },
                },
                "required": ["offering_uuid"],
            },
            mcp_exposed=True,
            read_only=True,
            output_schema=OUTPUT_SCHEMA,
            usage_instructions=(
                "Use when the user asks what ordering an offering would cost, "
                "whether they may order it in a project, or who has to approve "
                "it. It runs the checks the order endpoint runs and orders "
                "nothing. Report failed checks verbatim. `price` is per billing "
                "`unit`, and `price.one_time_cost` is charged once on top; "
                "price is null where prices are hidden. `not_checked` lists "
                "checks against the live cloud the preview leaves to the real "
                "order. An offering that requires terms of service consent "
                "previews as refused until the user accepts its terms; pass "
                "accepting_terms_of_service only when the user has said they "
                "accept them. `approval` names roles, not people; staff may "
                "always approve. The user places the order themselves in the "
                "portal; never claim it was placed."
            ),
        )

    def execute(self, access: AccessContext, arguments: dict) -> dict:
        error = order_preview_argument_error(arguments, self.definition)
        if error:
            return {"type": "validation_error", "summary": error}
        args, error = text_arguments(
            arguments, "project_uuid", "project_name", "offering_uuid", "plan_uuid"
        )
        if error:
            return {"type": "validation_error", "summary": error}

        project, error_result = _resolve_project(access, args)
        if error_result:
            return error_result
        offering, plan, error_result = _resolve_offering_and_plan(access, args, project)
        if error_result:
            return error_result

        attributes = dict(arguments.get("attributes") or {})
        data = {
            "project": reverse("project-detail", kwargs={"uuid": project.uuid.hex}),
            "offering": reverse(
                "marketplace-public-offering-detail",
                kwargs={"uuid": offering.uuid.hex},
            ),
            "attributes": attributes,
        }
        if plan is not None:
            data["plan"] = reverse(
                "marketplace-public-offering-plan-detail",
                kwargs={"uuid": offering.uuid.hex, "plan_uuid": plan.uuid.hex},
            )
        if arguments.get("limits"):
            data["limits"] = arguments["limits"]
        if arguments.get("accepting_terms_of_service") is True:
            data["accepting_terms_of_service"] = True

        with order_preview.nothing_saved():
            try:
                result = self._preview(access, data, project, offering, plan)
            except order_preview.Refused as exc:
                return {"type": "error", "summary": str(exc)}
        return result

    def _preview(self, access, data, project, offering, plan) -> dict:
        view = order_preview.action_view(OrderViewSet, access, "create", data)
        checks = []
        try:
            # The endpoint's own check: it validates the request first, then
            # asks for ORDER.CREATE and the offering's role restriction.
            view.check_permissions(view.request)
        except (rf_exceptions.PermissionDenied, rf_exceptions.NotAuthenticated):
            raise order_preview.Refused(
                "You may not order this offering in this project."
            )
        except rf_exceptions.ValidationError as exc:
            checks.append(
                {
                    "check": "order",
                    "passed": False,
                    "message": order_preview.error_text(exc.detail),
                }
            )
            return self._result(project, offering, plan, checks)

        # The stages orders.services.place_order runs, one check each.
        actor = orders_services.OrderActor.from_request(view.request)
        serializer = view.get_serializer(data=data)
        # Validating the request runs orders.services.check_new_order.
        passed, _ = order_preview.run_check(
            checks, "order", lambda: serializer.is_valid(raise_exception=True)
        )
        if not passed:
            return self._result(project, offering, plan, checks)
        validated = serializer.validated_data
        plan = validated.get("plan")
        attributes = serializer.checked_order.attributes
        spending_limits = serializer.checked_order.spending_limits
        accepting = validated.get("accepting_terms_of_service", False)

        # Pricing the new resource asks the cost policies whether it may be
        # created.
        passed, resource = order_preview.run_check(
            checks,
            "cost_policies",
            lambda: orders_services.build_new_resource(
                project=validated["project"],
                offering=validated["offering"],
                actor=actor,
                plan=plan,
                attributes=attributes,
                limits=validated.get("limits", {}),
                spending_limits=spending_limits,
                start_date=validated.get("start_date"),
                name=None,
                slug=validated.get("slug") or "",
                end_date=orders_services.EndDate.FROM_ATTRIBUTES,
            ),
        )
        if not passed:
            return self._result(project, offering, plan, checks)
        order = orders_services.build_order(
            project=validated["project"],
            offering=validated["offering"],
            actor=actor,
            type=OrderTypes.CREATE,
            plan=plan,
            old_plan=None,
            resource=resource,
            attributes=attributes,
            limits=validated.get("limits", {}),
            start_date=validated.get("start_date"),
            request_comment=None,
            attachment=None,
            created_by=None,
            placed_automatically=False,
            consumer_reviewed_by=None,
            state=None,
        )
        # Marks the order as previewed: checks that would call the cloud are
        # left out and named here.
        order.preview_skipped_checks = []
        # The checks on the order itself: organization and project state,
        # offering availability and access, terms of service and the offering
        # type's own validation.
        passed, _ = order_preview.run_check(
            checks,
            "offering_and_project",
            lambda: orders_services.check_order(
                order,
                actor,
                accepting_terms_of_service=accepting,
                checks_limits=False,
                skip=orders_services.OrderCheckSkip.NONE,
            ),
        )
        if passed:
            order_preview.run_check(
                checks, "quotas", lambda: orders_services.check_quotas(order, actor)
            )
        order.init_cost()
        price = order_preview.price(
            None,
            None,
            plan,
            order.limits,
            one_time=order_preview.one_time_cost(order),
        )
        approval = order_preview.approval(access, order)
        return self._result(
            project,
            offering,
            plan,
            checks,
            price,
            approval,
            order.preview_skipped_checks,
        )

    @staticmethod
    def _result(
        project, offering, plan, checks, price=None, approval=None, not_checked=()
    ) -> dict:
        data = {
            "action": "create",
            "can_submit": bool(checks) and all(c["passed"] for c in checks),
            "project": order_preview.ref(project),
            "offering": order_preview.ref(offering),
            "plan": order_preview.ref(plan),
            "price": price,
            "checks": checks,
            "approval": approval,
            "not_checked": list(not_checked),
        }
        head = "Dry run: the order " + (
            "would be accepted." if data["can_submit"] else "would be refused."
        )
        lines = order_preview.summary_lines(data)
        return {"type": "success", "data": data, "summary": " ".join([head, *lines])}


def order_preview_argument_error(arguments: dict, definition) -> str:
    error = unknown_arguments(arguments, definition)
    if error:
        return error
    for name in ("limits", "attributes"):
        value = arguments.get(name)
        if value is not None and not isinstance(value, dict):
            return f"{name} must be an object."
    return ""


def _resolve_project(access: AccessContext, args: dict):
    project_uuid, project_name = args["project_uuid"], args["project_name"]
    if not project_uuid and not project_name:
        return None, {
            "type": "validation_error",
            "summary": "Pass project_uuid or project_name.",
        }
    projects = accessible_projects(access)
    if project_uuid:
        if not validate_uuid(project_uuid):
            return None, {
                "type": "validation_error",
                "summary": invalid_uuid_message("project_uuid", project_uuid),
            }
        matches = list(projects.filter(uuid=project_uuid)[:1])
    else:
        matches = list(projects.filter(name__iexact=project_name)[:6])
    if not matches:
        return None, {"type": "error", "summary": "Project not found."}
    if len(matches) > 1:
        listed = ", ".join(f"{p.name} ({p.uuid.hex})" for p in matches[:5])
        return None, {
            "type": "validation_error",
            "summary": (
                f"Several projects are named '{project_name}': {listed}. "
                "Pass project_uuid."
            ),
        }
    return matches[0], None


def _resolve_offering_and_plan(access: AccessContext, args: dict, project):
    offering_uuid, plan_uuid = args["offering_uuid"], args["plan_uuid"]
    if not offering_uuid:
        return (
            None,
            None,
            {"type": "validation_error", "summary": "Pass offering_uuid."},
        )
    for name, value in (("offering_uuid", offering_uuid), ("plan_uuid", plan_uuid)):
        if value and not validate_uuid(value):
            return (
                None,
                None,
                {
                    "type": "validation_error",
                    "summary": invalid_uuid_message(name, value),
                },
            )
    offering = offerings_queryset_for(access.user).filter(uuid=offering_uuid).first()
    # Who may order in the project, as OrderViewSet.check_create_permissions
    # decides it: support and staff anywhere, else ORDER.CREATE on the project
    # or its organization.
    if offering is None and (
        has_support_access(access.request)
        or has_project_permission(access.request, PermissionEnum.CREATE_ORDER, project)
    ):
        # The catalogue lists a private offering only with a plan, but the
        # order endpoint takes one without from the project's own
        # organization (such as a tenant's instance offering), from someone
        # who may order in the project; orders.services decides on the rest.
        offering = Offering.objects.filter(
            uuid=offering_uuid,
            shared=False,
            customer=project.customer,
            state__in=(OfferingStates.ACTIVE, OfferingStates.PAUSED),
        ).first()
    if offering is None:
        return None, None, {"type": "error", "summary": "Offering not found."}
    # The plans the project's organization may use.
    plans = (
        Plan.objects.filter(offering=offering, archived=False)
        .filter_for_customer(project.customer.uuid)
        .distinct()
        .order_by("name")
    )
    if plan_uuid:
        plan = plans.filter(uuid=plan_uuid).first()
        if plan is None:
            return (
                None,
                None,
                {
                    "type": "error",
                    "summary": "The offering has no such plan available to "
                    "the project's organization.",
                },
            )
        return offering, plan, None
    available = list(plans[:11])
    if len(available) > 1:
        listed = ", ".join(f"{p.name} ({p.uuid.hex})" for p in available[:10])
        return (
            None,
            None,
            {
                "type": "validation_error",
                "summary": f"Offering '{offering.name}' has several plans: "
                f"{listed}. Pass plan_uuid.",
            },
        )
    return offering, (available[0] if available else None), None


tool_registry.register(PrepareOrderTool())
