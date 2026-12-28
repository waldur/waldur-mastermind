"""What an offering merge asks of the calls that took a merged offering in:
how their rows read in its preview, and what forbids undoing it.

Marketplace does not import this app, so both are registered with
``marketplace.dependents``. Which columns a merge rewrites is declared in
``marketplace.offering_merge.coverage``.
"""

from waldur_mastermind.marketplace import dependents as marketplace_dependents
from waldur_mastermind.proposal import models


def _with_offering(text: str, requested_offering) -> str:
    """Append the offering, for an assessment made per call offering."""
    if requested_offering is None:
        return text
    return f"{text}, {requested_offering.offering.name}"


def _describe_requested_offerings(model, pks) -> dict[int, tuple[str | None, str]]:
    return {
        row.pk: (
            row.uuid.hex,
            f"Offering {row.offering.name} in call {row.call.name}",
        )
        for row in model._base_manager.filter(pk__in=pks).select_related(
            "call", "offering"
        )
    }


def _describe_call_offering_components(model, pks) -> dict[int, tuple[str | None, str]]:
    return {
        rule.pk: (
            rule.uuid.hex,
            f"Component rule for {rule.requested_offering.offering.name} "
            f"in call {rule.requested_offering.call.name}",
        )
        for rule in model._base_manager.filter(pk__in=pks).select_related(
            "requested_offering__call", "requested_offering__offering"
        )
    }


def _describe_call_resource_templates(model, pks) -> dict[int, tuple[str | None, str]]:
    return {
        template.pk: (
            template.uuid.hex,
            f"Template {template.name} of {template.requested_offering.offering.name} "
            f"in call {template.call.name}",
        )
        for template in model._base_manager.filter(pk__in=pks).select_related(
            "call", "requested_offering__offering"
        )
    }


def _offering_item(label: str):
    def describe(model, pks) -> dict[int, tuple[str | None, str]]:
        return {
            item.pk: (
                item.uuid.hex,
                f"{label} for {item.requested_offering.offering.name} "
                f"in proposal {item.proposal.name}",
            )
            for item in model._base_manager.filter(pk__in=pks).select_related(
                "proposal", "requested_offering__offering"
            )
        }

    return describe


def _describe_step_contributions(model, pks) -> dict[int, tuple[str | None, str]]:
    return {
        row.pk: (
            row.uuid.hex,
            _with_offering(
                f"Assessment in proposal {row.proposal_step.proposal.name} "
                f"({row.proposal_step.call_step.name})",
                row.requested_offering,
            ),
        )
        for row in model._base_manager.filter(pk__in=pks).select_related(
            "proposal_step__proposal",
            "proposal_step__call_step",
            "requested_offering__offering",
        )
    }


def _describe_step_contribution_versions(
    model, pks
) -> dict[int, tuple[str | None, str]]:
    return {
        row.pk: (
            row.uuid.hex,
            _with_offering(
                f"Submitted assessment in proposal "
                f"{row.contribution.proposal_step.proposal.name} "
                f"({row.contribution.proposal_step.call_step.name})",
                row.contribution.requested_offering,
            ),
        )
        for row in model._base_manager.filter(pk__in=pks).select_related(
            "contribution__proposal_step__proposal",
            "contribution__proposal_step__call_step",
            "contribution__requested_offering__offering",
        )
    }


def _describe_proposal_rankings(model, pks) -> dict[int, tuple[str | None, str]]:
    return {
        ranking.pk: (
            ranking.uuid.hex,
            f"Rank {ranking.rank} for {ranking.proposal.name} "
            f"in call {ranking.round.call.name}",
        )
        for ranking in model._base_manager.filter(pk__in=pks).select_related(
            "proposal", "round__call"
        )
    }


def _describe_proposal_runs(model, pks) -> dict[int, tuple[str | None, str]]:
    return {
        run.pk: (
            run.uuid.hex,
            f"{run.proposal.name}, {run.phase} ({run.state})",
        )
        for run in model._base_manager.filter(pk__in=pks).select_related("proposal")
    }


ROW_DESCRIBERS = {
    "proposal.RequestedOffering": _describe_requested_offerings,
    "proposal.CallOfferingComponent": _describe_call_offering_components,
    "proposal.CallResourceTemplate": _describe_call_resource_templates,
    "proposal.RequestedResource": _offering_item("Request"),
    "proposal.AwardedResource": _offering_item("Award"),
    "proposal.StepContribution": _describe_step_contributions,
    "proposal.StepContributionVersion": _describe_step_contribution_versions,
    "proposal.ProposalRanking": _describe_proposal_rankings,
    "proposal.ProposalRun": _describe_proposal_runs,
}


def provisioned_since_merge(
    undo: marketplace_dependents.MergeUndo,
) -> list[marketplace_dependents.Stranded]:
    """Refuse undo when a moved call offering ordered resources on the target.

    Those resources were created on the target since the merge, so moving the
    call offering back would leave the awards pointing at resources on another
    offering.
    """
    moved_offerings = undo.moved_rows(models.RequestedOffering._meta.label)
    if not moved_offerings:
        return []
    found = []
    for model, only in (
        (models.AwardedResource, {}),
        # A request that was awarded is told by its award.
        (models.RequestedResource, {"awarded_resources__isnull": True}),
    ):
        rows = list(
            model._base_manager.filter(
                requested_offering_id__in=moved_offerings,
                resource__offering_id=undo.target_id,
                **only,
            )
            .exclude(resource_id__in=undo.moved_resources)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        if rows:
            found.append(
                marketplace_dependents.Stranded(
                    model._meta.label,
                    rows,
                    "they provisioned resources on the target since the merge.",
                )
            )
    return found
