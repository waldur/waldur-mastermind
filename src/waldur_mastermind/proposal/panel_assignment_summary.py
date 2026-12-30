"""Who holds a round's panel-based evaluator roles, per panel.

The roles held through the members of the proposal's panel -- the
rapporteurs, a lead and a second -- are picked per proposal by the panel's
chair. This module answers, for one round and one panel or every panel of the
call, what the chair and the call's managers check the picks against:

- each of the panel's experts, with their availability for the round, their
  workload in it (how many proposals of the round they hold these roles on,
  lead and second apart, against the call's workload limit) and the panel's
  proposals they hold a role on;
- the panel's proposals still short of a role's required holders or of its
  lead, or with picks waiting for a call manager's approval;
- the conflicts of interest recorded between the panel's experts and its
  proposals and not yet reviewed;
- where each pick stands past the pick: the expert's contract for the round
  (``contract_state``) and their report on the proposal (``report_state``,
  ``report_due_at``) -- states only, no contract reference, notes or dates,
  nor anything of the report itself.

Who may read it, and which panels, is the caller's to decide.
"""

from collections import defaultdict
from typing import cast

from django.db.models import Q
from django.db.models.functions import Coalesce

from waldur_mastermind.proposal import (
    expert_availability,
    exports,
    models,
    panels,
    proposal_roles,
)
from waldur_mastermind.proposal.enums import (
    COIStatuses,
    ContractStates,
    ContributorSources,
    PickApprovalStates,
    ProposalRoleEligibility,
    ProposalStates,
    ReportStates,
    StepContributionStatuses,
)

OPEN_CONTRIBUTION_STATES = (
    StepContributionStatuses.PENDING,
    StepContributionStatuses.ACCEPTED,
)

# The proposals whose evaluators are still being picked.
OPEN_STATES = (ProposalStates.SUBMITTED, ProposalStates.IN_REVIEW)
# Proposals listed with their holders: everything but drafts and canceled.
LISTED_EXCLUDED_STATES = (ProposalStates.DRAFT, ProposalStates.CANCELED)


def summary_roles(call):
    """The call's evaluator roles held through the panel's members."""
    return list(
        models.CallProposalRole.objects.filter(
            call=call, eligible_from=ProposalRoleEligibility.PANEL_MEMBER
        ).order_by("created", "id")
    )


def _panel_experts(panel, call_round):
    """``(user, is_chair)`` of the panel's chair and members for the round,
    the chair first."""
    chair = panels.chair_of_panel(panel, call_round)
    members = panels.members_of(panel, call_round).order_by(
        "first_name", "last_name", "username", "id"
    )
    experts = [(chair, True)] if chair is not None else []
    experts += [(user, False) for user in members if chair is None or user != chair]
    return experts


def contract_states(call, call_round, user_ids):
    """``{user_id: ContractStates}`` for ``user_ids`` in ``call_round``: a
    contract for the round or for the whole call covers it, signed before
    sent."""
    if not call.requires_expert_contract:
        return {user_id: ContractStates.NOT_REQUIRED for user_id in user_ids}
    states = {user_id: ContractStates.NONE for user_id in user_ids}
    for user_id, signed_on in models.ExpertContract.objects.filter(
        Q(round__isnull=True) | Q(round=call_round),
        call=call,
        user_id__in=user_ids,
    ).values_list("user_id", "signed_on"):
        if signed_on is not None:
            states[user_id] = ContractStates.SIGNED
        elif states[user_id] == ContractStates.NONE:
            states[user_id] = ContractStates.SENT
    return states


def _role_sources(roles):
    """``{contributor_source: role_pk}``: each way a step names one of
    ``roles`` as its contributors -- by pk or by uuid."""
    prefix = f"{ContributorSources.PROPOSAL_ROLE}:"
    sources = {}
    for role in roles:
        for ref in (str(role.pk), role.uuid.hex, str(role.uuid)):
            sources[f"{prefix}{ref}"] = role.pk
    return sources


def report_states(assignments, roles):
    """``{assignment_pk: (ReportStates, due_at)}``: the report each holding
    owes through its role -- a slot of the holder's own on a step the role
    contributes to, or the form of a step it completes -- since the role was
    given to them: a slot of another role, or of an earlier holding they
    lost, does not count. Due while such a slot is open, at its earliest due
    date (the step's deadline when the slot has none); else submitted once
    one is. Absent before a step of the role starts, and for a holder with
    no slot of their own there (a second on a step for the lead alone)."""
    if not assignments:
        return {}
    sources = _role_sources(roles)
    role_ids = [role.pk for role in roles]
    step = "proposal_step__call_step__"
    contributions = (
        models.StepContribution.objects.filter(
            proposal_step__proposal_id__in={a.proposal_id for a in assignments},
            contributor_id__in={a.user_id for a in assignments},
            status__in=OPEN_CONTRIBUTION_STATES + (StepContributionStatuses.SUBMITTED,),
        )
        .filter(
            Q(**{f"{step}contributor_source__in": list(sources)})
            | (
                proposal_roles.evaluator_form_q()
                & Q(**{f"{step}completer_proposal_role_id__in": role_ids})
            )
        )
        .annotate(effective_due_at=Coalesce("due_at", "proposal_step__deadline"))
        .values_list(
            "proposal_step__proposal_id",
            "contributor_id",
            f"{step}contributor_source",
            f"{step}completer_proposal_role_id",
            "created",
            "status",
            "effective_due_at",
        )
    )
    by_holding = {(a.proposal_id, a.user_id, a.role_id): a for a in assignments}
    states = {}
    for (
        proposal_id,
        user_id,
        source,
        completer_role_id,
        created,
        status,
        due_at,
    ) in contributions:
        role_id = sources.get(source, completer_role_id)
        assignment = by_holding.get((proposal_id, user_id, role_id))
        if assignment is None or created < assignment.created:
            continue
        state, current_due = states.get(assignment.pk, (None, None))
        if status in OPEN_CONTRIBUTION_STATES:
            if state != ReportStates.DUE or (
                due_at is not None and (current_due is None or due_at < current_due)
            ):
                states[assignment.pk] = (ReportStates.DUE, due_at)
        elif state is None:
            states[assignment.pk] = (ReportStates.SUBMITTED, None)
    return states


def build(call, call_round, call_panels, hidden_proposal_ids=frozenset()):
    """The summary of ``call_round`` over ``call_panels``, as
    ``PanelAssignmentSummarySerializer`` reads it. The proposals
    ``hidden_proposal_ids`` -- those the reader applies with -- are left
    out: nobody learns who evaluates their own proposal."""
    roles = summary_roles(call)
    role_ids = [role.pk for role in roles]
    limit = call.evaluator_workload_limit
    panel_ids = [panel.pk for panel in call_panels]

    experts = [
        (panel, user, is_chair)
        for panel in call_panels
        for user, is_chair in _panel_experts(panel, call_round)
    ]
    expert_ids = {user.pk for _, user, _ in experts}

    # The whole round's workload: what the call's limit is about.
    workload: dict[int, dict[str, int]] = defaultdict(lambda: {"lead": 0, "second": 0})
    for user_id, is_lead in models.ProposalRoleAssignment.objects.filter(
        role_id__in=role_ids,
        proposal__round=call_round,
        revoked_at__isnull=True,
        user_id__in=expert_ids,
    ).values_list("user_id", "is_lead"):
        workload[user_id]["lead" if is_lead else "second"] += 1

    # The holdings listed are the panel's own proposals only.
    assignments = (
        models.ProposalRoleAssignment.objects.filter(
            role_id__in=role_ids,
            proposal__round=call_round,
            proposal__panel_id__in=panel_ids,
            revoked_at__isnull=True,
        )
        .exclude(proposal__state__in=LISTED_EXCLUDED_STATES)
        .exclude(proposal_id__in=hidden_proposal_ids)
        .select_related("proposal", "role")
        .order_by("proposal__slug", "proposal_id", "-is_lead", "created")
    )
    assignments = list(assignments)
    reports = report_states(assignments, roles)
    holdings = defaultdict(list)
    by_proposal = defaultdict(list)
    for assignment in assignments:
        report_state, report_due_at = reports.get(assignment.pk, (None, None))
        holdings[(assignment.proposal.panel_id, assignment.user_id)].append(
            {
                "proposal_uuid": assignment.proposal.uuid,
                "proposal_name": assignment.proposal.name,
                "proposal_slug": assignment.proposal.slug,
                "role_uuid": assignment.role.uuid,
                "role_name": assignment.role.name,
                "is_lead": assignment.is_lead,
                "approval_state": assignment.approval_state,
                "report_state": report_state,
                "report_due_at": report_due_at,
            }
        )
        by_proposal[(assignment.proposal_id, assignment.role_id)].append(assignment)

    availability = expert_availability.by_user(call_round, expert_ids)
    contracts = contract_states(call, call_round, expert_ids)
    expert_rows = []
    for panel, user, is_chair in experts:
        row = availability.get(user.pk)
        counts = workload.get(user.pk, {"lead": 0, "second": 0})
        total = counts["lead"] + counts["second"]
        expert_rows.append(
            {
                "user_uuid": user.uuid,
                "full_name": user.full_name or user.username,
                "panel_uuid": panel.uuid,
                "panel_name": panel.name,
                "is_chair": is_chair,
                "availability": (row.effective_answer or None) if row else None,
                "availability_set_by_office": bool(row and row.office_decision),
                "contract_state": contracts[user.pk],
                "round_count": total,
                "round_lead_count": counts["lead"],
                "round_second_count": counts["second"],
                "workload_limit": limit,
                "workload_warning": limit is not None and total >= limit,
                "holdings": holdings.get((panel.pk, user.pk), []),
            }
        )

    panel_by_id = {panel.pk: panel for panel in call_panels}
    gaps = []
    open_proposals = (
        models.Proposal.objects.filter(
            round=call_round, panel_id__in=panel_ids, state__in=OPEN_STATES
        )
        .exclude(id__in=hidden_proposal_ids)
        .order_by("slug", "id")
        .only("id", "uuid", "name", "slug", "panel_id")
    )
    for proposal in open_proposals:
        for role in roles:
            held = by_proposal.get((proposal.pk, role.pk), [])
            proposed = sum(
                1
                for assignment in held
                if assignment.approval_state == PickApprovalStates.PROPOSED
            )
            missing = max(0, (role.min_holders or 0) - len(held))
            missing_lead = role.allows_lead and not any(a.is_lead for a in held)
            if not (missing or missing_lead or proposed):
                continue
            panel = panel_by_id[proposal.panel_id]
            gaps.append(
                {
                    "proposal_uuid": proposal.uuid,
                    "proposal_name": proposal.name,
                    "proposal_slug": proposal.slug,
                    "panel_uuid": panel.uuid,
                    "panel_name": panel.name,
                    "role_uuid": role.uuid,
                    "role_name": role.name,
                    "holders": len(held),
                    "min_holders": role.min_holders,
                    "proposed": proposed,
                    "missing_holders": missing,
                    "missing_lead": missing_lead,
                }
            )

    conflicts = (
        models.ConflictOfInterest.objects.filter(
            status=COIStatuses.PENDING,
            proposal__round=call_round,
            proposal__panel_id__in=panel_ids,
            user_id__in=expert_ids,
        )
        .exclude(proposal_id__in=hidden_proposal_ids)
        .select_related("proposal", "user")
        .order_by("proposal__slug", "user__last_name", "id")
    )
    pending_conflicts = [
        {
            "uuid": coi.uuid,
            # The filter leaves out conflicts without a proposal.
            "proposal_uuid": cast(models.Proposal, coi.proposal).uuid,
            "proposal_name": cast(models.Proposal, coi.proposal).name,
            "user_uuid": coi.user.uuid,
            "user_full_name": coi.user.full_name or coi.user.username,
            "coi_type": coi.coi_type,
            "severity": coi.severity,
            "detection_method": coi.detection_method,
            "evidence_description": coi.evidence_description,
            "created": coi.created,
        }
        for coi in conflicts
    ]

    return {
        "round_uuid": call_round.uuid,
        "round_name": call_round.name,
        "workload_limit": limit,
        "experts": expert_rows,
        "gaps": gaps,
        "pending_conflicts": pending_conflicts,
    }


EXPORT_HEADERS = [
    "Section",
    "Panel",
    "Expert",
    "Chair",
    "Availability",
    "Contract",
    "Proposals in round",
    "As lead",
    "As second",
    "Over workload limit",
    "Proposal",
    "Proposal ID",
    "Role",
    "Lead or second",
    "Approval",
    "Report",
    "Report due",
    "Holders",
    "Required holders",
    "Missing holders",
    "Missing lead",
    "Conflict type",
    "Detection",
    "Evidence",
]


def _yes(value) -> str:
    return "yes" if value else "no"


def export_rows(call, data):
    """The summary as one table: a row per expert and proposal they hold a
    role on (or one for an expert holding none), a row per gap and a row
    per pending conflict, told apart by the first column."""
    yield exports.labelled_headers(call, EXPORT_HEADERS, [])
    width = len(EXPORT_HEADERS)

    def padded(row):
        return row + [""] * (width - len(row))

    for expert in data["experts"]:
        head = [
            "Expert",
            expert["panel_name"],
            expert["full_name"],
            _yes(expert["is_chair"]),
            expert["availability"] or "",
            expert["contract_state"],
            expert["round_count"],
            expert["round_lead_count"],
            expert["round_second_count"],
            _yes(expert["workload_warning"]),
        ]
        if not expert["holdings"]:
            yield padded(head)
        for holding in expert["holdings"]:
            due_at = holding["report_due_at"]
            yield padded(
                head
                + [
                    holding["proposal_name"],
                    holding["proposal_slug"],
                    holding["role_name"],
                    "lead" if holding["is_lead"] else "second",
                    holding["approval_state"],
                    holding["report_state"] or "",
                    due_at.isoformat() if due_at else "",
                ]
            )
    for gap in data["gaps"]:
        row = ["Gap", gap["panel_name"]] + [""] * 8
        row += [gap["proposal_name"], gap["proposal_slug"], gap["role_name"], ""]
        row += [
            f"{gap['proposed']} proposed" if gap["proposed"] else "",
            "",
            "",
            gap["holders"],
            gap["min_holders"],
            gap["missing_holders"],
            _yes(gap["missing_lead"]),
        ]
        yield padded(row)
    for coi in data["pending_conflicts"]:
        row = ["Pending conflict", "", coi["user_full_name"]] + [""] * 7
        row += [coi["proposal_name"]] + [""] * 10
        row += [coi["coi_type"], coi["detection_method"], coi["evidence_description"]]
        yield row
