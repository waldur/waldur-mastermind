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
  proposals and not yet reviewed.

Who may read it, and which panels, is the caller's to decide.
"""

from collections import defaultdict

from waldur_mastermind.proposal import (
    expert_availability,
    models,
    panels,
)
from waldur_mastermind.proposal.enums import (
    COIStatuses,
    PickApprovalStates,
    ProposalRoleEligibility,
    ProposalStates,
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
    holdings = defaultdict(list)
    by_proposal = defaultdict(list)
    for assignment in assignments:
        holdings[(assignment.proposal.panel_id, assignment.user_id)].append(
            {
                "proposal_uuid": assignment.proposal.uuid,
                "proposal_name": assignment.proposal.name,
                "proposal_slug": assignment.proposal.slug,
                "role_uuid": assignment.role.uuid,
                "role_name": assignment.role.name,
                "is_lead": assignment.is_lead,
                "approval_state": assignment.approval_state,
            }
        )
        by_proposal[(assignment.proposal_id, assignment.role_id)].append(assignment)

    availability = expert_availability.by_user(call_round, expert_ids)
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
            "proposal_uuid": coi.proposal.uuid,
            "proposal_name": coi.proposal.name,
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
    "Proposals in round",
    "As lead",
    "As second",
    "Over workload limit",
    "Proposal",
    "Proposal ID",
    "Role",
    "Lead or second",
    "Approval",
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


def export_rows(data):
    """The summary as one table: a row per expert and proposal they hold a
    role on (or one for an expert holding none), a row per gap and a row
    per pending conflict, told apart by the first column."""
    yield EXPORT_HEADERS
    blank = [""] * (len(EXPORT_HEADERS) - 1)
    for expert in data["experts"]:
        head = [
            "Expert",
            expert["panel_name"],
            expert["full_name"],
            _yes(expert["is_chair"]),
            expert["availability"] or "",
            expert["round_count"],
            expert["round_lead_count"],
            expert["round_second_count"],
            _yes(expert["workload_warning"]),
        ]
        if not expert["holdings"]:
            yield head + [""] * (len(EXPORT_HEADERS) - len(head))
        for holding in expert["holdings"]:
            yield (
                head
                + [
                    holding["proposal_name"],
                    holding["proposal_slug"],
                    holding["role_name"],
                    "lead" if holding["is_lead"] else "second",
                    holding["approval_state"],
                ]
                + [""] * (len(EXPORT_HEADERS) - len(head) - 5)
            )
    for gap in data["gaps"]:
        row = ["Gap", gap["panel_name"]] + blank[:7]
        row += [gap["proposal_name"], gap["proposal_slug"], gap["role_name"], ""]
        row += [
            f"{gap['proposed']} proposed" if gap["proposed"] else "",
            gap["holders"],
            gap["min_holders"],
            gap["missing_holders"],
            _yes(gap["missing_lead"]),
            "",
            "",
            "",
        ]
        yield row
    for coi in data["pending_conflicts"]:
        row = ["Pending conflict", "", coi["user_full_name"]] + blank[:6]
        row += [coi["proposal_name"], "", "", "", "", "", "", "", ""]
        row += [coi["coi_type"], coi["detection_method"], coi["evidence_description"]]
        yield row
