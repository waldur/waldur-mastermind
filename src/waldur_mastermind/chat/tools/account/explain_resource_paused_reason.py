"""AI Assistant tool: explain why a resource is in paused state.

Combines independent mechanisms that can leave a resource unavailable, in
the order Homeport explains them on the resource page:

  1. A policy: ProjectEstimatedCostPolicy (limit_cost exceeded by project
     spend), SlurmPeriodicUsagePolicy (usage% over (1+grace_ratio)*100), or
     any other, named by its type.
  2. The usage limit (``Resource.usage_limit_restriction``).
  3. Project end-date / grace-period expiry (included as compounding context
     even when 1 or 2 is the primary cause).
  4. Staff, or nobody on record.

Unlike Homeport, a policy is passed over while the grace period holds the
pause (``paused_by_grace_period``): a cost policy that stops requiring its
pause hands it over and leaves its entry
(``marketplace/resources/backend_sync.py::hand_over_pause_to_grace_period``).

None of these records proves that its holder still needs the pause: each may
stay while another one holds it. So the summary also names the other holders
on record next to a policy or the usage limit.

Reads the structured ``Resource.attributes._policy_attribution.paused``
entry. Policies write one naming the policy
(``policy/resource_flags.py::save_flag_changes``); every other writer names a
``source`` (``marketplace/resources/flag_attribution.py``).
"""

from __future__ import annotations

from datetime import UTC
from decimal import Decimal, InvalidOperation

from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.helpers import (
    consumer_resources,
    sum_invoice_item_totals,
    validate_uuid,
)
from waldur_mastermind.chat.tools.base import BaseTool, ToolDefinition
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.output_schemas import BOOLEAN, STRING, nullable, obj
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.invoices.models import InvoiceItem
from waldur_mastermind.marketplace.enums import ResourceStates, UsageLimitAction
from waldur_mastermind.marketplace.resources.services import (
    STAFF_ATTRIBUTION_SOURCE,
    AttributedLimitReader,
    attribution_records_lift,
    get_flag_attributions,
)

# Policies without a branch of their own, as the summary names them. A type not
# listed here is named by its class.
POLICY_NAMES = {
    "CustomerEstimatedCostPolicy": "organization cost policy",
    "CustomerComponentUsagePolicy": "organization usage policy",
}


def _project_grace_context(project) -> dict | None:
    """Return end-date / grace-period info for a project, or None."""
    if not project or not project.end_date:
        return None
    return {
        "end_date": project.end_date.isoformat(),
        "is_expired": bool(project.is_expired),
        "is_in_grace_period": bool(project.is_in_grace_period),
        "effective_end_date": (
            project.end_date_with_grace.isoformat()
            if project.end_date_with_grace
            else None
        ),
    }


# attribution and the limit_cost/grace_ratio values are copied as stored
# in Resource.attributes, so they are left open.
OUTPUT_SCHEMA = obj(
    {
        "resource": obj(
            {
                "uuid": STRING,
                "name": STRING,
                "paused": BOOLEAN,
                "downscaled": BOOLEAN,
                "restrict_member_access": BOOLEAN,
                "state": STRING,
            }
        ),
        "project": obj(
            {"name": STRING, "uuid": STRING},
            optional={
                "end_date": STRING,
                "is_expired": BOOLEAN,
                "is_in_grace_period": BOOLEAN,
                "effective_end_date": nullable(STRING),
            },
        ),
        "primary_cause": {
            "type": "string",
            "enum": [
                "not_paused",
                "project_end_date",
                "project_grace_period",
                "cost_policy",
                "slurm_grace",
                "policy",
                "usage_limit",
                "manual",
            ],
        },
        "attribution": nullable({"type": "object"}),
        "policy_details": nullable(
            obj(
                {"policy_kind": STRING},
                optional={
                    "limit_cost": {},
                    "current_spend": STRING,
                    "exceeded_by": nullable(STRING),
                    "grace_ratio": {},
                },
            )
        ),
    },
    optional={"usage_limit_resumes_at": STRING},
)


class ExplainResourcePausedReasonTool(BaseTool):
    """Explain why a resource is paused (policy, usage limit, end date, staff)."""

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=ToolName.EXPLAIN_RESOURCE_PAUSED_REASON,
            category=ToolCategory.ACCOUNT,
            description=(
                "Authoritative tool for any question about a resource's "
                "paused state — reports the primary cause (cost policy "
                "fired, SLURM grace ratio exceeded, another policy, usage "
                "limit reached, project grace period, manual pause, or "
                "'not paused') along with supporting numbers (limit cost "
                "vs spend; usage % vs grace limit) and the project's "
                "end-date / grace-period context. ALWAYS use this for "
                "'is X paused?' / 'why is X paused?' / 'when was X "
                "paused?' — never use get_project_resources for a "
                "paused-status check, it doesn't surface the cause. "
                "Accepts resource_uuid or resource_name."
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
                "Use when the user asks 'why is resource X paused?', "
                "'when did resource X get paused?', or 'is resource X "
                "available?'. Always cite the primary cause AND the "
                "project-end-date context — both can compound."
            ),
        )

    def execute(self, access: AccessContext, arguments: dict) -> dict:
        resource_uuid = (arguments.get("resource_uuid") or "").strip()
        resource_name = (arguments.get("resource_name") or "").strip()
        project_name = (arguments.get("project_name") or "").strip()

        if not resource_uuid and not resource_name:
            return {
                "type": "validation_error",
                "summary": "Pass resource_uuid or resource_name.",
            }
        if resource_uuid and not validate_uuid(resource_uuid):
            return {
                "type": "validation_error",
                "summary": f"Invalid UUID for resource_uuid: {resource_uuid}",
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
            resource = qs.first()
        if resource is None:
            return {"type": "error", "summary": "Resource not found."}

        project = resource.project
        state_labels = dict(ResourceStates.choices)
        grace_context = _project_grace_context(project)

        # Mechanism C — end-date expiry. Surfaced regardless of paused
        # status because it can independently make a resource unusable.
        end_date_alone = (
            grace_context is not None
            and grace_context["is_expired"]
            and not resource.paused
        )

        # Resource not paused → return early with the project end-date
        # context anyway (a user asking "why is X paused" might be wrong
        # about the premise, in which case stating it cleanly matters).
        if not resource.paused:
            primary_cause = "project_end_date" if end_date_alone else "not_paused"
            summary = (
                f"{resource.name} is NOT paused (state="
                f"{state_labels.get(resource.state, resource.state)})."
            )
            if end_date_alone:
                summary += (
                    f" Note: project '{project.name}' has end_date "
                    f"{grace_context['end_date']} which is past — "
                    f"resource is likely unavailable for this reason."
                )
            return {
                "type": "success",
                "data": {
                    "resource": {
                        "uuid": str(resource.uuid),
                        "name": resource.name,
                        "paused": False,
                        "downscaled": resource.downscaled,
                        "restrict_member_access": resource.restrict_member_access,
                        "state": state_labels.get(resource.state, resource.state),
                    },
                    "project": {
                        "name": project.name,
                        "uuid": str(project.uuid),
                        **(grace_context or {}),
                    },
                    "primary_cause": primary_cause,
                    "attribution": None,
                    "policy_details": None,
                },
                "summary": summary,
            }

        # Resource IS paused — read attribution blob.
        attributes = AttributedLimitReader(access.user).redact(
            resource, resource.attributes
        )
        attribution = get_flag_attributions(attributes).get("paused")
        if attribution_records_lift(attribution):
            # The policy lifted its pause; somebody else set this one.
            attribution = None
        primary_cause = "manual"
        policy_details: dict = {}
        set_by_staff = bool(
            attribution and attribution.get("source") == STAFF_ATTRIBUTION_SOURCE
        )

        klass = attribution.get("policy_class") if attribution else None

        limit_holds = (
            resource.usage_limit_restriction
            == UsageLimitAction.FLAG[UsageLimitAction.PAUSE]
        )

        if attribution and klass and not resource.paused_by_grace_period:
            if klass == "ProjectEstimatedCostPolicy":
                primary_cause = "cost_policy"
                policy_details["policy_kind"] = klass
                # Kept from those who may not see the project's costs, who
                # then get the cause alone.
                if "limit_cost" in attribution:
                    policy_details["limit_cost"] = attribution.get("limit_cost")
                    # Compare current spend vs limit so the LLM has fresh
                    # numbers, not the snapshot at pause time.
                    # Customer-role scoped: project membership alone must not
                    # surface customer billing totals (staff/support see all).
                    spent_to_date = sum_invoice_item_totals(
                        access.scope(InvoiceItem.objects.all()).filter(project=project)
                    )
                    policy_details["current_spend"] = str(spent_to_date)
                    try:
                        limit = Decimal(attribution.get("limit_cost") or "0")
                        policy_details["exceeded_by"] = str(
                            max(Decimal("0"), spent_to_date - limit)
                        )
                    except (ValueError, TypeError, InvalidOperation):
                        policy_details["exceeded_by"] = None
            elif klass == "SlurmPeriodicUsagePolicy":
                primary_cause = "slurm_grace"
                policy_details["policy_kind"] = klass
                policy_details["grace_ratio"] = attribution.get("grace_ratio")
                # The exact "Usage: X%" value is in the reversion comment;
                # we don't read django-reversion here to keep the tool
                # lightweight. The attribution timestamp is enough for
                # the chat-flow narrative.
            else:
                # No spend here: an organization's or an offering's total goes
                # beyond this project.
                primary_cause = "policy"
                policy_details["policy_kind"] = klass
        elif limit_holds:
            primary_cause = "usage_limit"
        elif resource.paused_by_grace_period:
            # Set only by the grace-period lifecycle; any policy entry is left
            # over from a policy that handed its pause over.
            primary_cause = "project_grace_period"

        resumes_at = None
        if primary_cause == "usage_limit" and resource.usage_limit_resumes_at:
            resumes_at = resource.usage_limit_resumes_at.astimezone(UTC)

        # Build summary + return
        timestamp_part = ""
        if attribution and attribution.get("timestamp"):
            timestamp_part = f" on {attribution['timestamp'][:10]}"
        if primary_cause == "cost_policy":
            summary = f"{resource.name} is paused{timestamp_part} by cost policy"
            if "limit_cost" in policy_details:
                summary += (
                    f" (limit {policy_details['limit_cost']}, current spend "
                    f"{policy_details.get('current_spend')}, exceeded by "
                    f"{policy_details.get('exceeded_by')})."
                )
            else:
                summary += "; the caller may not see the project's cost figures."
        elif primary_cause == "slurm_grace":
            summary = (
                f"{resource.name} is paused{timestamp_part} by SLURM grace-ratio "
                f"policy (grace_ratio={policy_details.get('grace_ratio')})."
            )
        elif primary_cause == "policy":
            summary = (
                f"{resource.name} is paused{timestamp_part} by the "
                f"{POLICY_NAMES.get(klass, klass)}."
            )
        elif primary_cause == "usage_limit":
            summary = (
                f"{resource.name} is paused automatically because its reported "
                "usage reached the usage limit."
            )
            if resumes_at:
                summary += (
                    f" The limit resets at {resumes_at:%Y-%m-%d %H:%M} UTC; the "
                    "pause lifts then, unless something else still requires it."
                )
        elif primary_cause == "project_grace_period":
            summary = (
                f"{resource.name} is paused because project '{project.name}' "
                "is in its grace period after its end date. Extending the "
                "project end date lifts this pause, unless a usage limit or a "
                "policy still requires the resource to stay paused."
            )
        elif set_by_staff:
            summary = f"{resource.name} was paused manually by staff{timestamp_part}."
        elif primary_cause == "manual":
            summary = (
                f"{resource.name} is paused but no policy attribution is "
                "recorded — likely a manual pause via the API/admin."
            )
        else:
            summary = f"{resource.name} is paused (cause={primary_cause})."

        if limit_holds and primary_cause != "usage_limit":
            summary += (
                " The usage limit is also recorded as holding this pause, so the "
                "resource may stay paused after the policy lets go."
            )
        elif limit_holds and resource.paused_by_grace_period:
            summary += (
                " The end date of the resource or its project also holds this pause."
            )
        elif limit_holds and set_by_staff:
            summary += f" Staff also paused it{timestamp_part}."

        if grace_context:
            if grace_context["is_in_grace_period"]:
                summary += (
                    f" Project '{project.name}' is "
                    + ("" if primary_cause == "project_grace_period" else "also ")
                    + "in grace period "
                    f"(end_date {grace_context['end_date']}, "
                    f"effective_end_date {grace_context['effective_end_date']})."
                )
            elif grace_context["is_expired"]:
                summary += (
                    f" Project '{project.name}' is past end_date "
                    f"({grace_context['end_date']}) — compounds the pause."
                )

        return {
            "type": "success",
            "data": {
                "resource": {
                    "uuid": str(resource.uuid),
                    "name": resource.name,
                    "paused": True,
                    "downscaled": resource.downscaled,
                    "restrict_member_access": resource.restrict_member_access,
                    "state": state_labels.get(resource.state, resource.state),
                },
                "project": {
                    "name": project.name,
                    "uuid": str(project.uuid),
                    **(grace_context or {}),
                },
                "primary_cause": primary_cause,
                "attribution": attribution,
                "policy_details": policy_details or None,
                **(
                    {"usage_limit_resumes_at": resumes_at.isoformat()}
                    if resumes_at
                    else {}
                ),
            },
            "summary": summary,
        }


tool_registry.register(ExplainResourcePausedReasonTool())
