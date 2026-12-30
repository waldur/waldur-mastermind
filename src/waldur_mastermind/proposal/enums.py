import uuid

from django.db import models
from django.utils.translation import gettext_lazy as _

from .structures import DefaultCallStep, StepKindDefinition


class WorkflowStepInstanceStatuses(models.TextChoices):
    PENDING = "pending", "Pending"
    ACTIVE = "active", "Active"
    COMPLETED = "completed", "Completed"
    EXPIRED = "expired", "Expired"
    SKIPPED = "skipped", "Skipped"
    # Stopped while running beside a step of its stage whose outcome ended
    # the workflow: it never finished, and nobody works on it any more.
    WITHDRAWN = "withdrawn", "Withdrawn"


# A step that has ended, one way or another: its stage no longer waits
# for it.
ENDED_STEP_STATUSES = frozenset(
    {
        WorkflowStepInstanceStatuses.COMPLETED,
        WorkflowStepInstanceStatuses.EXPIRED,
        WorkflowStepInstanceStatuses.SKIPPED,
        WorkflowStepInstanceStatuses.WITHDRAWN,
    }
)


class StepDiscussionStates(models.TextChoices):
    """Where a step's discussion stands, as its step shows it."""

    NOT_OPENED = "not_opened", "Not opened"
    OPEN = "open", "Open"
    CLOSED = "closed", "Closed"


class CheckRunStatuses(models.TextChoices):
    """Whether checks or scenarios asked to run in the background are still
    on their way."""

    IDLE = "idle", "idle"
    RUNNING = "running", "running"


class WorkflowPhases(models.TextChoices):
    """When a call step runs in a proposal's life.

    ``evaluation`` steps run from submission to the award. The other two run
    on an accepted proposal, each in a run of its own (``ProposalRun``):
    ``extension`` whenever the applicant asks to extend the allocation,
    ``closing`` once, for the final report at the end of the allocation.
    """

    EVALUATION = "evaluation", "Evaluation"
    EXTENSION = "extension", "Extension"
    CLOSING = "closing", "Closing"


# Phases that run on an accepted proposal, in runs.
POST_AWARD_PHASES = frozenset({WorkflowPhases.EXTENSION, WorkflowPhases.CLOSING})


class ProposalRunStates(models.TextChoices):
    """Where a post-award run of an accepted proposal stands."""

    OPEN = "open", "Open"
    # The extension was granted, or the final report accepted.
    APPROVED = "approved", "Approved"
    # The extension was not granted, or the final report not accepted.
    REJECTED = "rejected", "Rejected"
    # The applicant let the request lapse, or it was called off.
    WITHDRAWN = "withdrawn", "Withdrawn"
    # The decision lapsed; nothing was granted.
    EXPIRED = "expired", "Expired"


class PostAwardStatuses(models.TextChoices):
    """What an accepted proposal's dashboard says of its post-award work."""

    EXTENSION_REQUESTED = "extension_requested", "Extension request open"
    EXTENSION_IN_ASSESSMENT = (
        "extension_in_assessment",
        "Pending extension request assessment",
    )
    EXTENSION_PENDING_RESULTS = (
        "extension_pending_results",
        "Pending extension request results",
    )
    PROJECT_EXTENDED = "project_extended", "Project extended"
    PENDING_FINAL_REPORT = "pending_final_report", "Pending final report"
    FINAL_REPORT_SUBMITTED = "final_report_submitted", "Final report submitted"
    PROJECT_COMPLETED = "project_completed", "Project completed"


class ResponsibleRoles(models.TextChoices):
    CALL_MANAGER = "call_manager", "Call manager"
    OFFERING_MANAGER = "offering_manager", "Offering manager"
    REVIEWER = "reviewer", "Reviewer"
    PANEL_MEMBER = "panel_member", "Panel member"
    # The call's panel chair and vice-chair (Call.panel_chair and
    # Call.panel_vice_chair), while they sit on its panel.
    PANEL_CHAIR = "panel_chair", "Panel chair or vice-chair"
    APPLICANT = "applicant", "Applicant"
    # The holders of one of the call's evaluator roles on the proposal; the
    # call step names which one (completer_proposal_role).
    PROPOSAL_ROLE = "proposal_role", "Evaluator role on the proposal"


class ProposalRoleEligibility(models.TextChoices):
    """Who may hold one of a call's evaluator roles on a proposal."""

    CALL_MANAGER = "call_role:manager", "Call managers of the call"
    CALL_REVIEWER = "call_role:reviewer", "Reviewers of the call"
    CALL_PANEL_MEMBER = "call_role:panel_member", "Panel members of the call"
    # Reviewers of the call who submitted a review of the proposal.
    PROPOSAL_REVIEWERS = (
        "proposal_reviewers",
        "Reviewers who submitted a review of the proposal",
    )
    ANY_USER = "any_user", "Any user"
    # The chair, or the members, of the call panel the proposal is routed to.
    PANEL_CHAIR = "panel:chair", "The chair of the proposal's panel"
    PANEL_MEMBER = "panel:member", "Members of the proposal's panel"


# Who may hold the role is known only once the proposal has its panel.
PANEL_BASED_ELIGIBILITY = frozenset(
    {
        ProposalRoleEligibility.PANEL_CHAIR,
        ProposalRoleEligibility.PANEL_MEMBER,
    }
)


class ExpertAvailabilityAnswers(models.TextChoices):
    """Whether an expert is available to evaluate a round's proposals, as
    they answer it themselves or as the call's managers decide it."""

    AVAILABLE = "available", "Available"
    UNAVAILABLE = "unavailable", "Not available"


class PickApprovalStates(models.TextChoices):
    """Where a pick of an evaluator stands on a call whose picks wait for a
    call manager's approval (``Call.evaluator_picks_need_approval``).

    Empty for a pick that needed no approval: it took effect when made.
    """

    NOT_REQUIRED = "", "Not required"
    PROPOSED = "proposed", "Proposed"
    APPROVED = "approved", "Approved"
    REJECTED = "rejected", "Rejected"


class NotificationRuleTriggers(models.TextChoices):
    """Workflow events a call's notification rule can react to."""

    STEP_STARTED = "step_started", "Step started"
    STEP_COMPLETED = "step_completed", "Step completed"
    STEP_REJECTED = "step_rejected", "Step rejected"
    STEP_EXPIRED = "step_expired", "Step expired"
    DEADLINE_APPROACHING = "deadline_approaching", "Deadline approaching"
    # The step's actor sent the proposal back to the applicant for changes.
    CHANGES_REQUESTED = "changes_requested", "Changes requested from the applicant"
    # The applicant submitted the changes asked of them.
    CHANGES_SUBMITTED = "changes_submitted", "Changes submitted by the applicant"
    # A submitted contribution to the step was reopened for its contributor.
    CONTRIBUTION_REOPENED = "contribution_reopened", "Contribution reopened"
    # One contribution to the step was submitted: a review, a rapporteur's
    # report, one offering's assessment. The mail never names who.
    CONTRIBUTION_SUBMITTED = "contribution_submitted", "Contribution submitted"
    # A contributor declined their contribution to the step, which now needs
    # someone else. The mail never names who.
    CONTRIBUTION_DECLINED = "contribution_declined", "Contribution declined"


class ChangeRequestResolutions(models.TextChoices):
    """How a request for changes was closed."""

    # The applicant (or contributor) handed the changes in.
    SUBMITTED = "submitted", "Submitted"
    # Its due date passed without them; the step went back to its actor.
    LAPSED = "lapsed", "Lapsed"
    # The proposal was withdrawn, or the contribution taken out of the work.
    WITHDRAWN = "withdrawn", "Withdrawn"
    # Called off by those overseeing the step, or ended with the step.
    CANCELLED = "cancelled", "Cancelled"


class ChangeRequestParts:
    """The parts of a submitted proposal a request for changes can unlock.

    A Project details field is named ``field:<name>``; the rest by name.
    """

    FIELD_PREFIX = "field:"
    # The Project details fields the applicant edits through
    # update_project_details, besides those the call configures
    # (PROPOSAL_CONFIGURABLE_FIELDS).
    FIELDS = (
        "name",
        "project_summary",
        "description",
        "science_fields",
        "contact_emails",
    )
    DURATION_FIELD = "requested_duration_months"
    DOCUMENTS = "documents"
    RESOURCES = "resources"
    TEAM = "team"
    COMPLIANCE = "compliance"

    OTHER_PARTS = (DOCUMENTS, RESOURCES, TEAM, COMPLIANCE)

    # On a post-award run: the answers of its applicant step -- the
    # extension request's form, the final report -- and what an extension
    # asks for, its end date and limits. The proposal itself stays locked.
    RUN_FORM = "run_form"
    RUN_REQUEST = "run_request"
    RUN_PARTS = (RUN_FORM, RUN_REQUEST)

    @classmethod
    def field(cls, name):
        return f"{cls.FIELD_PREFIX}{name}"


class ManagerMessageRecipients(models.TextChoices):
    """Who a call manager's own message to a proposal reaches."""

    APPLICANT = "applicant", "The applicant, with the roles the call copies"
    TEAM = "team", "Everyone on the proposal team"
    REVIEWERS = (
        "reviewers",
        "The reviewers of its reviews in progress or submitted, each "
        "written to separately",
    )


class NotificationRuleRecipients(models.TextChoices):
    """Who a call's notification rule addresses. Resolved per proposal at send time."""

    APPLICANT = "applicant", "Applicant"
    RESPONSIBLE_ROLE = "responsible_role", "Responsible role"
    ASSIGNED_REVIEWERS = "assigned_reviewers", "Assigned reviewers"
    CALL_MANAGERS = "call_managers", "Call managers"
    ALL_POOL_REVIEWERS = "all_pool_reviewers", "All pool reviewers"
    PANEL_CHAIR = "panel_chair", "Panel chair and vice-chair"
    # The holders of the evaluator role the rule names (proposal_role).
    PROPOSAL_ROLE = "proposal_role", "Holders of an evaluator role"
    # The lead of the evaluator role the rule names (proposal_role).
    PROPOSAL_ROLE_LEAD = "proposal_role_lead", "Lead of an evaluator role"
    # The managers of the offerings the proposal involves: requested before
    # the allocation decision, awarded once it is approved.
    OFFERING_TEAMS = "offering_teams", "Teams of the proposal's offerings"


# Recipients naming an evaluator role.
ROLE_NAMING_RECIPIENTS = frozenset(
    {
        NotificationRuleRecipients.PROPOSAL_ROLE,
        NotificationRuleRecipients.PROPOSAL_ROLE_LEAD,
    }
)

# Recipients addressing those who contribute to a step, rather than those who
# complete it, oversee it or applied.
CONTRIBUTOR_RECIPIENTS = frozenset(
    {
        NotificationRuleRecipients.ASSIGNED_REVIEWERS,
        NotificationRuleRecipients.ALL_POOL_REVIEWERS,
        NotificationRuleRecipients.PROPOSAL_ROLE,
        NotificationRuleRecipients.PROPOSAL_ROLE_LEAD,
        NotificationRuleRecipients.OFFERING_TEAMS,
    }
)


class TransitionModes(models.TextChoices):
    # "Automatic" governs only whether advancing to the next step needs a
    # second manual action once a human completes this step — it does NOT
    # auto-decide from review scores (min_reviewers / min_score_threshold
    # remain completion gates a human must clear).
    AUTOMATIC_ON_COMPLETION = (
        "automatic_on_completion",
        "Advance to the next step as soon as this one is completed",
    )
    MANUAL = "manual", "Hold for a separate manual advance after completion"


class AllocationTimes(models.TextChoices):
    """When a granted proposal's project/resources take effect.

    A call-level allocation *policy*, configured on the ``allocation_decision``
    workflow step: ``on_decision`` starts the allocation immediately, while
    ``fixed_date`` dates it to the round's ``allocation_date``.
    """

    ON_DECISION = "on_decision", "On decision"
    FIXED_DATE = "fixed_date", "Fixed date"


class AutomaticDecisionGuards(models.TextChoices):
    """What stops an unsuitable proposal before an automatic allocation
    decision awards it.

    ``earlier_step``: an enabled step before the decision that can reject the
    proposal, decided on the proposal's path. ``provider_fulfilment``: a
    person at the provider acts on every order the award places -- the
    provider reviews it, or it is fulfilled through a helpdesk ticket -- on
    every accepted offering of the call
    (``marketplace.utils.offering_orders_need_provider_action``).
    """

    EARLIER_STEP = "earlier_step", "An earlier step that can reject the proposal"
    PROVIDER_FULFILMENT = "provider_fulfilment", "The provider fulfilling each order"


class WorkflowStepOutcomes(models.TextChoices):
    """Allowed outcome values for completed workflow steps.

    Outcomes are validated against the call step's outcome set (see
    ``OutcomeSets``). ``REJECTED``
    and ``EXPIRED`` are reserved for system-driven transitions (reject endpoint,
    expiry task) and cannot be supplied via complete_workflow_step.
    """

    ELIGIBLE = "eligible", "Eligible"
    INELIGIBLE = "ineligible", "Ineligible"
    FEASIBLE = "feasible", "Feasible"
    INFEASIBLE = "infeasible", "Infeasible"
    REVIEWED = "reviewed", "Reviewed"
    APPROVED = "approved", "Approved"
    DECLINED = "declined", "Declined"
    ACCEPTED = "accepted", "Accepted"
    SUBMITTED = "submitted", "Submitted"
    DONE = "done", "Done"
    REJECTED = "rejected", "Rejected"
    EXPIRED = "expired", "Expired"
    # The applicant let a response step lapse without answering; the workflow
    # goes on as if they had answered.
    NO_RESPONSE = "no_response", "No response"


# System-only outcomes; complete_workflow_step rejects them.
SYSTEM_RESERVED_OUTCOMES = frozenset(
    {
        WorkflowStepOutcomes.REJECTED,
        WorkflowStepOutcomes.EXPIRED,
        WorkflowStepOutcomes.NO_RESPONSE,
    }
)

# User-submittable outcomes that terminate the workflow negatively: the
# proposal is rejected, or canceled where the step says so (on_negative),
# instead of advancing / allocating. See workflow_service.complete_step.
NEGATIVE_STEP_OUTCOMES = frozenset(
    {
        WorkflowStepOutcomes.INELIGIBLE,
        WorkflowStepOutcomes.INFEASIBLE,
        WorkflowStepOutcomes.DECLINED,
    }
)


class OutcomeSets(models.TextChoices):
    """Named sets of outcomes a call step may be completed with."""

    ELIGIBILITY = "eligibility", "Eligible / ineligible"
    FEASIBILITY = "feasibility", "Feasible / infeasible"
    REVIEWED = "reviewed", "Reviewed"
    APPROVAL = "approval", "Approved / declined"
    ACCEPTANCE = "acceptance", "Accepted / declined"
    SUBMITTED = "submitted", "Submitted"
    DONE = "done", "Done"
    PER_OFFERING = "per_offering", "Per requested offering"


STEP_OUTCOMES_BY_SET: dict[str, tuple[WorkflowStepOutcomes, ...]] = {
    OutcomeSets.ELIGIBILITY: (
        WorkflowStepOutcomes.ELIGIBLE,
        WorkflowStepOutcomes.INELIGIBLE,
    ),
    OutcomeSets.FEASIBILITY: (
        WorkflowStepOutcomes.FEASIBLE,
        WorkflowStepOutcomes.INFEASIBLE,
    ),
    OutcomeSets.REVIEWED: (WorkflowStepOutcomes.REVIEWED,),
    OutcomeSets.APPROVAL: (
        WorkflowStepOutcomes.APPROVED,
        WorkflowStepOutcomes.DECLINED,
    ),
    OutcomeSets.ACCEPTANCE: (
        WorkflowStepOutcomes.ACCEPTED,
        WorkflowStepOutcomes.DECLINED,
    ),
    OutcomeSets.SUBMITTED: (WorkflowStepOutcomes.SUBMITTED,),
    OutcomeSets.DONE: (WorkflowStepOutcomes.DONE,),
    # Derived from the contributions' outcomes; see ContributionOutcomes.
    OutcomeSets.PER_OFFERING: (
        WorkflowStepOutcomes.FEASIBLE,
        WorkflowStepOutcomes.INFEASIBLE,
    ),
}

# Outcome sets whose step outcome is derived from the outcomes of its
# contributions rather than picked by the completer.
DERIVED_OUTCOME_SETS = frozenset({OutcomeSets.PER_OFFERING})


class OnNegativeOutcomes(models.TextChoices):
    """What a negative outcome of a call step does to the proposal."""

    REJECT = "reject", "Reject the proposal"
    CANCEL = "cancel", "Cancel the proposal"
    CONTINUE = "continue", "Continue to the next step"


class OnDeadline(models.TextChoices):
    """What a call step's deadline does when the step is still open."""

    LAPSE = "lapse", "Lapse and move on to the next step"
    HOLD = "hold", "Hold the proposal at the step, marked overdue"


class ContributorSources(models.TextChoices):
    """Who contributes to a call step, each with a contribution of their own.

    ``proposal_role:<id>`` names an evaluator role of the call and
    ``call_role:<role>`` a role held on the call (``call_manager``,
    ``reviewer``, ``panel_member``, or ``panel_chair`` for the panel chair
    and vice-chair); see ``parse_contributor_source``.
    """

    NONE = "none", "Whoever completes the step"
    REQUESTED_OFFERING_TEAM = (
        "requested_offering_team",
        "The team of each requested offering",
    )
    ASSIGNED_REVIEWERS = "assigned_reviewers", "Assigned reviewers"
    PROPOSAL_ROLE = "proposal_role", "Holders of an evaluator role on the proposal"
    CALL_ROLE = "call_role", "Holders of a role on the call"


# Sources that carry a parameter after a colon.
PARAMETERISED_CONTRIBUTOR_SOURCES = frozenset(
    {
        ContributorSources.PROPOSAL_ROLE,
        ContributorSources.CALL_ROLE,
    }
)
PLAIN_CONTRIBUTOR_SOURCES = frozenset(
    {
        ContributorSources.NONE,
        ContributorSources.REQUESTED_OFFERING_TEAM,
        ContributorSources.ASSIGNED_REVIEWERS,
    }
)
# Sources giving each person a contribution of their own.
PERSONAL_CONTRIBUTOR_SOURCES = frozenset(
    {
        ContributorSources.ASSIGNED_REVIEWERS,
        ContributorSources.PROPOSAL_ROLE,
        ContributorSources.CALL_ROLE,
    }
)
# Roles a call_role source may name.
CONTRIBUTOR_SOURCE_CALL_ROLES = (
    ResponsibleRoles.CALL_MANAGER,
    ResponsibleRoles.REVIEWER,
    ResponsibleRoles.PANEL_MEMBER,
    ResponsibleRoles.PANEL_CHAIR,
)


def parse_contributor_source(value):
    """Split a contributor source into ``(source, parameter)``.

    Raises ``ValueError`` for a value that names no known source.
    """
    value = value or ContributorSources.NONE
    source, _, parameter = value.partition(":")
    if source in PLAIN_CONTRIBUTOR_SOURCES and not parameter:
        return source, None
    if source in PARAMETERISED_CONTRIBUTOR_SOURCES and parameter:
        if (
            source == ContributorSources.CALL_ROLE
            and parameter not in CONTRIBUTOR_SOURCE_CALL_ROLES
        ):
            raise ValueError(
                f"'{parameter}' is not a call role; use one of "
                f"{', '.join(CONTRIBUTOR_SOURCE_CALL_ROLES)}."
            )
        return source, parameter
    raise ValueError(
        f"'{value}' is not a contributor source; use one of "
        "none, requested_offering_team, assigned_reviewers, "
        "proposal_role:<id> or call_role:<role>."
    )


class DelegationTargets(models.TextChoices):
    """Who the holder of a step's slot may hand it to.

    ``offering_team`` is the team of the slot's own offering on a step split
    per requested offering: anyone holding a role on it, its managers or a
    deployment's own offering roles such as a technical reviewer, which open
    nothing on the provider side unless they carry permissions.
    ``proposal_role:<id>``
    names an evaluator role of the call, whose holders on the proposal take
    over a person's slot (a rapporteur writing the panel chair's report).
    """

    NONE = "", "Nobody"
    OFFERING_TEAM = "offering_team", "Anyone with a role on the slot's offering"
    PROPOSAL_ROLE = "proposal_role", "Holders of an evaluator role on the proposal"


def parse_delegation_target(value):
    """Split a ``delegable_to`` value into ``(target, parameter)``.

    Raises ``ValueError`` for a value that names no known target.
    """
    value = value or DelegationTargets.NONE
    if value in (DelegationTargets.NONE, DelegationTargets.OFFERING_TEAM):
        return value, None
    target, _, parameter = value.partition(":")
    if target == DelegationTargets.PROPOSAL_ROLE and parameter:
        return target, parameter
    raise ValueError(
        f"'{value}' is not a delegation target; use offering_team or "
        "proposal_role:<id>, or leave it empty."
    )


def is_proposal_role_ref(parameter) -> bool:
    """Whether ``parameter`` names an evaluator role: a numeric id or a uuid."""
    if not parameter:
        return False
    if parameter.isdigit():
        return True
    try:
        uuid.UUID(parameter)
    except ValueError:
        return False
    return True


class StepContributionStatuses(models.TextChoices):
    """Where one contribution to a proposal's step stands.

    ``pending`` waits for its contributor, ``accepted`` is being worked on
    (a review accepted from an assignment), ``submitted`` is done. The rest
    no longer count: ``declined`` by its contributor, ``withdrawn`` by the
    call manager or with the step decided, ``expired`` with the step or with
    its contributor's standing to fill it -- their role revoked or lapsed, a
    conflict of interest recorded -- which comes back with that standing.
    """

    PENDING = "pending", "Pending"
    ACCEPTED = "accepted", "Accepted"
    SUBMITTED = "submitted", "Submitted"
    DECLINED = "declined", "Declined"
    WITHDRAWN = "withdrawn", "Withdrawn"
    EXPIRED = "expired", "Expired"


# Still waiting for work.
OPEN_CONTRIBUTION_STATUSES = frozenset(
    {
        StepContributionStatuses.PENDING,
        StepContributionStatuses.ACCEPTED,
    }
)
# No longer part of the step's work.
CLOSED_CONTRIBUTION_STATUSES = frozenset(
    {
        StepContributionStatuses.DECLINED,
        StepContributionStatuses.WITHDRAWN,
        StepContributionStatuses.EXPIRED,
    }
)


class ContributionApprovalStatuses(models.TextChoices):
    """Where one approver stands on a submitted contribution."""

    PENDING = "pending", _("Pending")
    APPROVED = "approved", _("Approved")
    RETURNED = "returned", _("Returned")
    # Asked, but no longer: another approver returned the contribution, or
    # they may not evaluate the proposal any more.
    SUPERSEDED = "superseded", _("No longer needed")


class ApprovalEvents(models.TextChoices):
    """What the people of an approval are mailed about. A returned
    contribution is announced as any reopened one."""

    REQUESTED = "approval_requested", _("Approval requested")
    APPROVED = "contribution_approved", _("Contribution approved")
    REMINDER = "approval_due", _("Approval due")


# Mailed to a reviewer whose review was closed as its step went on without it.
REVIEW_CLOSED = "review_closed"


class ContributionOutcomes(models.TextChoices):
    """What one contribution to a per-offering assessment concludes."""

    ACCEPTED = "accepted", "Accepted"
    CONDITIONALLY_ACCEPTED = "conditionally_accepted", "Conditionally accepted"
    REJECTED = "rejected", "Rejected"


NEGATIVE_CONTRIBUTION_OUTCOMES = frozenset({ContributionOutcomes.REJECTED})

# Contribution outcomes per derived outcome set.
CONTRIBUTION_OUTCOMES_BY_SET: dict[str, tuple[ContributionOutcomes, ...]] = {
    OutcomeSets.PER_OFFERING: (
        ContributionOutcomes.ACCEPTED,
        ContributionOutcomes.CONDITIONALLY_ACCEPTED,
        ContributionOutcomes.REJECTED,
    ),
}


def contribution_outcomes_for_step(
    outcome_set, allows_conditional_acceptance=True
) -> tuple[ContributionOutcomes, ...]:
    """A step's contribution outcomes: a step that takes only a yes or
    a no (``allows_conditional_acceptance`` off) drops the conditional
    one."""
    outcomes = CONTRIBUTION_OUTCOMES_BY_SET.get(outcome_set, ())
    if allows_conditional_acceptance:
        return outcomes
    return tuple(
        o for o in outcomes if o != ContributionOutcomes.CONDITIONALLY_ACCEPTED
    )


class StepKinds(models.TextChoices):
    APPLICANT_ACTION = "applicant_action", "Applicant action"
    ASSIGNMENT = "assignment", "Assignment"
    ASSESSMENT = "assessment", "Assessment"
    DECISION = "decision", "Decision"


# The scale a new call's reviews are scored on: whole points from 1 to 5. A
# call sets its own (``Call.review_score_*``, see ``review_scale``). Score
# gates, score spreads and the averages across a call compare reviews of
# different steps, so the scale is the call's, not a step's.
REVIEW_SCORE_MIN = 1
REVIEW_SCORE_MAX = 5
REVIEW_SCORE_STEP = 1
# The highest score a call's scale may reach.
REVIEW_SCORE_LIMIT = 100


class ReviewScoreAggregations(models.TextChoices):
    """How the scores of a review's criteria, or of the rating questions of a
    step's form, make one score."""

    MEAN = "mean", "Weighted average of the criteria"
    SUM = "sum", "Sum of the criteria"


# A criterion's weight in the review's overall score, relative to the other
# criteria of its step.
CRITERION_WEIGHT_MAX = 100


class ReviewRejectionCauses(models.TextChoices):
    """Why a review was closed without being submitted."""

    # The reviewer, or staff on their behalf, declined it.
    DECLINED = "declined", "Declined by the reviewer"
    # Its deadline passed before it was submitted.
    EXPIRED = "expired", "Expired at its deadline"
    # The reviewer joined the proposal's team, so it was withdrawn from them.
    WITHDRAWN = "withdrawn", "Withdrawn when the reviewer joined the proposal team"
    # The proposal was accepted, rejected or cancelled before it was submitted.
    PROPOSAL_DECIDED = "proposal_decided", "Closed when the proposal was decided"
    # The call's managers completed the step without waiting for it.
    STEP_COMPLETED = "step_completed", "Closed when the step was completed without it"


# =============================================================================
# Step kinds
# =============================================================================

# Call step fields every kind uses.
# A run condition on how far apart the scores of an earlier step's
# contributions lie (``CallWorkflowStep.run_condition``): the step runs when
# the highest and the lowest differ by more than this many points.
SCORE_SPREAD_ABOVE = "score_spread_above"
MAX_SCORE_SPREAD = 1000
# A run condition on the evaluation track an earlier step gave the proposal
# (``evaluation_tracks``): the step runs on the tracks named.
TRACKS = "tracks"


COMMON_STEP_FIELDS = (
    "name",
    "description",
    "order",
    "is_enabled",
    "duration_in_days",
    "checklist",
    "checklist_required",
    "applicant_visible",
    "applicant_visibility_timing",
    "completer",
    "completer_proposal_role",
    "transition_mode",
    "outcome_set",
    "on_negative",
    "input_steps",
    "run_condition",
    "parallel_with_previous",
    "phase",
    "project_end_offset_days",
    "status_labels",
)

# Rules every new step gets: the completer and the call managers are warned a
# day before the step lapses and again when it does.
COMMON_NOTIFICATION_RULES = (
    (
        NotificationRuleTriggers.DEADLINE_APPROACHING,
        NotificationRuleRecipients.RESPONSIBLE_ROLE,
        1,
    ),
    (
        NotificationRuleTriggers.DEADLINE_APPROACHING,
        NotificationRuleRecipients.CALL_MANAGERS,
        1,
    ),
    (
        NotificationRuleTriggers.STEP_EXPIRED,
        NotificationRuleRecipients.RESPONSIBLE_ROLE,
        None,
    ),
    (
        NotificationRuleTriggers.STEP_EXPIRED,
        NotificationRuleRecipients.CALL_MANAGERS,
        None,
    ),
)

# A panel step's chair owns the panel's consolidated recommendation, so they
# get the same reminders as the members. Keyed by completer, not kind: any
# step the panel completes involves the chair.
PANEL_CHAIR_NOTIFICATION_RULES = (
    (
        NotificationRuleTriggers.DEADLINE_APPROACHING,
        NotificationRuleRecipients.PANEL_CHAIR,
        1,
    ),
    (
        NotificationRuleTriggers.STEP_EXPIRED,
        NotificationRuleRecipients.PANEL_CHAIR,
        None,
    ),
)

# A step whose slots are named people's: one who declines leaves the step a
# contributor short, so the call managers hear of it, and on a panel step the
# panel chair too. A per-offering slot cannot be declined, and an assigned
# reviewer sends back their review instead (review_rejected).
CONTRIBUTION_DECLINED_NOTIFICATION_RULES = (
    (
        NotificationRuleTriggers.CONTRIBUTION_DECLINED,
        NotificationRuleRecipients.CALL_MANAGERS,
        None,
    ),
)
PANEL_CHAIR_CONTRIBUTION_DECLINED_NOTIFICATION_RULES = (
    (
        NotificationRuleTriggers.CONTRIBUTION_DECLINED,
        NotificationRuleRecipients.PANEL_CHAIR,
        None,
    ),
)

# The settings of a step's discussion, on every kind but the applicant's.
DISCUSSION_STEP_FIELDS = (
    "has_discussion",
    "discussion_call_managers",
    "discussion_panel_members",
)

STEP_KINDS = [
    StepKindDefinition(
        id=StepKinds.APPLICANT_ACTION,
        name="Applicant action",
        description=(
            "The applicant fills in a form or answers, e.g. accepts or declines "
            "the award."
        ),
        outcome_sets=(OutcomeSets.SUBMITTED, OutcomeSets.ACCEPTANCE, OutcomeSets.DONE),
        default_completer=ResponsibleRoles.APPLICANT,
        # The applicant is reminded before their step lapses.
        default_notification_rules=(
            (
                NotificationRuleTriggers.STEP_STARTED,
                NotificationRuleRecipients.APPLICANT,
                None,
            ),
            (
                NotificationRuleTriggers.DEADLINE_APPROACHING,
                NotificationRuleRecipients.APPLICANT,
                1,
            ),
        ),
        applicant_facing=True,
    ),
    StepKindDefinition(
        id=StepKinds.ASSIGNMENT,
        name="Assignment",
        description="Someone picks the people who act on the proposal later on.",
        outcome_sets=(OutcomeSets.DONE,),
        default_completer=ResponsibleRoles.CALL_MANAGER,
        config_fields=(
            "assigns_roles",
            "requires_coi_confirmation",
            "coi_declaration_text",
            *DISCUSSION_STEP_FIELDS,
        ),
    ),
    StepKindDefinition(
        id=StepKinds.ASSESSMENT,
        name="Assessment",
        description=(
            "Assigned people assess the proposal, e.g. a technical assessment "
            "or a peer review."
        ),
        outcome_sets=(
            OutcomeSets.REVIEWED,
            OutcomeSets.FEASIBILITY,
            OutcomeSets.DONE,
            OutcomeSets.PER_OFFERING,
        ),
        default_completer=ResponsibleRoles.REVIEWER,
        config_fields=(
            "blind_review",
            "requires_coi_confirmation",
            "coi_declaration_text",
            "contributor_source",
            "per_requested_offering",
            "allows_conditional_acceptance",
            "collects_recommended_amounts",
            "allows_additional_assessments",
            "contributors_lead_only",
            "delegable_to",
            "min_contributions",
            "max_contributions",
            "completes_on_contributions",
            "approved_by_step",
            "on_deadline",
            "min_score_threshold",
            "passing_score_total",
            "passing_score_per_criterion",
            "criteria",
            "release_to_applicant",
            "starts_from_resubmission",
            "collects_reviewer_suggestions",
            "allows_change_requests",
            "round_scoped",
            *DISCUSSION_STEP_FIELDS,
        ),
    ),
    StepKindDefinition(
        id=StepKinds.DECISION,
        name="Decision",
        description=(
            "One completer picks an outcome, e.g. an eligibility check, a panel "
            "recommendation or the allocation decision."
        ),
        outcome_sets=(OutcomeSets.APPROVAL, OutcomeSets.ELIGIBILITY),
        default_completer=ResponsibleRoles.CALL_MANAGER,
        config_fields=(
            "evaluation_tracks",
            "min_reviewers",
            "min_score_threshold",
            "is_allocation_decision",
            "decides_automatically",
            "automatic_decision_guard",
            "allocation_time",
            "include_award_response",
            "allows_change_requests",
            "round_scoped",
            *DISCUSSION_STEP_FIELDS,
        ),
    ),
]

STEP_KINDS_MAP = {kind.id: kind for kind in STEP_KINDS}

# The steps a new call starts with, in order; see DefaultCallStep.
DEFAULT_CALL_STEPS = [
    DefaultCallStep(
        key="administrative_check",
        kind=StepKinds.DECISION,
        name="Administrative check",
        description="Eligibility and completeness validation before evaluation.",
        outcome_set=OutcomeSets.ELIGIBILITY,
        completer=ResponsibleRoles.CALL_MANAGER,
        on_negative=OnNegativeOutcomes.REJECT,
    ),
    DefaultCallStep(
        key="technical_assessment",
        kind=StepKinds.ASSESSMENT,
        name="Technical assessment",
        description="Service provider verifies technical feasibility of the proposal.",
        outcome_set=OutcomeSets.FEASIBILITY,
        completer=ResponsibleRoles.OFFERING_MANAGER,
        on_negative=OnNegativeOutcomes.REJECT,
        contributor_source=ContributorSources.REQUESTED_OFFERING_TEAM,
    ),
    DefaultCallStep(
        key="expert_review",
        kind=StepKinds.ASSESSMENT,
        name="Expert review",
        description="Independent peer review by domain experts with scoring.",
        outcome_set=OutcomeSets.REVIEWED,
        completer=ResponsibleRoles.REVIEWER,
        on_negative=OnNegativeOutcomes.REJECT,
        contributor_source=ContributorSources.ASSIGNED_REVIEWERS,
    ),
    DefaultCallStep(
        key="panel_review",
        kind=StepKinds.DECISION,
        name="Panel review",
        description="Collective panel evaluation consolidating expert reviews.",
        outcome_set=OutcomeSets.APPROVAL,
        completer=ResponsibleRoles.PANEL_MEMBER,
        on_negative=OnNegativeOutcomes.REJECT,
    ),
    DefaultCallStep(
        key="allocation_decision",
        kind=StepKinds.DECISION,
        name="Allocation decision",
        description=(
            "Final decision to approve or reject the proposal and allocate resources."
        ),
        outcome_set=OutcomeSets.APPROVAL,
        completer=ResponsibleRoles.CALL_MANAGER,
        on_negative=OnNegativeOutcomes.REJECT,
        is_allocation_decision=True,
    ),
    DefaultCallStep(
        key="award_response",
        kind=StepKinds.APPLICANT_ACTION,
        name="Award response",
        description=(
            "Applicant explicitly accepts or declines the award before provisioning."
        ),
        outcome_set=OutcomeSets.ACCEPTANCE,
        completer=ResponsibleRoles.APPLICANT,
        on_negative=OnNegativeOutcomes.CANCEL,
    ),
]

DEFAULT_CALL_STEPS_MAP = {step.key: step for step in DEFAULT_CALL_STEPS}

# The applicant's answer to an award: not seeded on a new call. A call manager
# adds it by its key, and it goes right after the allocation decision.
AWARD_RESPONSE_KEY = "award_response"

# =============================================================================
# Call and Proposal States
# =============================================================================


class CallStates(models.TextChoices):
    DRAFT = "draft", "Draft"
    ACTIVE = "active", "Active"
    ARCHIVED = "archived", "Archived"


class RoundStatuses(models.TextChoices):
    SCHEDULED = "scheduled", "Round is scheduled"
    OPEN = "open", "Round is open"
    ENDED = "ended", "Round is ended"


class RoundLifecycleStates(models.TextChoices):
    """Where a round stands after its cut-off.

    Before the cut-off a round has no stored state: ``scheduled`` and ``open``
    are derived from its times (``RoundStatuses``). At the cut-off it enters
    ``evaluating``; the rest are call manager actions.
    """

    EVALUATING = "evaluating", "Evaluating"
    DECIDING = "deciding", "Deciding"
    RESULTS_PUBLISHED = "results_published", "Results published"
    CLOSED = "closed", "Closed"


# Decisions made in these states are announced as they are made.
PUBLISHED_ROUND_STATES = frozenset(
    {RoundLifecycleStates.RESULTS_PUBLISHED, RoundLifecycleStates.CLOSED}
)
# The round's ranking is what the decision body works from: fixed once
# the round goes to it.
RANKING_LOCKED_ROUND_STATES = frozenset(
    {
        RoundLifecycleStates.DECIDING,
        RoundLifecycleStates.RESULTS_PUBLISHED,
        RoundLifecycleStates.CLOSED,
    }
)


class ApplicantVisibilityTimings(models.TextChoices):
    """When the applicant team learns how a step of the evaluation ended.

    ``on_completion`` shows it as soon as the step ends: its outcome and
    conditions where the step is ``applicant_visible``, its report once
    released where it is ``release_to_applicant``. ``at_results_publication``
    keeps the step "under evaluation" for the applicant side -- no outcome,
    no conditions, no released report -- until the proposal's decision is
    released to the applicant: when it is made on a call publishing results
    immediately, when the round's results are published on one publishing
    them with the round. A proposal the workflow ends early (rejected at the
    step, say) is decided then.
    """

    ON_COMPLETION = "on_completion", "On completion of the step"
    AT_RESULTS_PUBLICATION = "at_results_publication", "At publication of the results"


class ResultsPublication(models.TextChoices):
    """When applicants learn the outcome of the allocation decision.

    ``immediately`` announces each decision as it is made. ``with_round``
    records decisions but holds them until a call manager publishes the
    round's results, which announces them all at once.
    """

    IMMEDIATELY = "immediately", "Immediately"
    WITH_ROUND = "with_round", "With the round"


class TeamScopes(models.TextChoices):
    """Where a call's panel members and reviewers are named.

    ``call``: on the call, the same people for every round. ``round``: on
    each round, its own; the call's panel chair and vice-chair are then each
    round's too. The call's managers run every round either way.
    """

    CALL = "call", "The same team for every round"
    ROUND = "round", "A team per round"


class PanelReads(models.TextChoices):
    """Which proposals a call's panel member reads as the panel.

    ``all``: every submitted proposal of the rounds they sit for.
    ``own_panel``: those routed to a panel they sit on or chair; whoever
    holds the panel chair or vice-chair seat of the round (or of the call)
    still reads every one, as the panel of panels.
    """

    ALL = "all", "Every submitted proposal of the round"
    OWN_PANEL = "own_panel", "The proposals of their own panel"


class UndecidedAtRoundCompletion(models.TextChoices):
    """What completing a round does with proposals still without a decision.

    ``refuse`` refuses to complete the round until every proposal of it is
    decided. ``reject`` rejects each of them at the step it stands in, then
    completes the round.
    """

    REFUSE = "refuse", "Refuse to complete the round"
    REJECT = "reject", "Reject them"


class EligibilityReasonCodes(models.TextChoices):
    """Which eligibility check a caller fails, so a client can tell the
    applicant why they cannot apply without showing every check's wording."""

    USER_RESTRICTIONS = (
        "user_restrictions",
        "The call's restrictions on the applicant's account",
    )
    APPLICANT_CAPACITY = (
        "applicant_capacity",
        "The managing organization's limit on proposals held per applicant",
    )


class AdministrativeCheckStatuses(models.TextChoices):
    """The verdict of an automatic administrative check on a proposal.

    A check informs whoever does the administrative check; none of these
    decides anything. ``warning`` is a check that could not tell -- a value
    missing, or the check itself failing to run.
    """

    PASS = "pass", "Pass"
    WARNING = "warning", "Warning"
    FAIL = "fail", "Fail"


# Worst last: a check over several people reports the worst of theirs.
ADMINISTRATIVE_CHECK_SEVERITY: dict[str, int] = {
    AdministrativeCheckStatuses.PASS: 0,
    AdministrativeCheckStatuses.WARNING: 1,
    AdministrativeCheckStatuses.FAIL: 2,
}


def worst_administrative_check(statuses, default=AdministrativeCheckStatuses.PASS):
    return max(statuses, key=ADMINISTRATIVE_CHECK_SEVERITY.__getitem__, default=default)


class BudgetEnforcement(models.TextChoices):
    """How a call holds its allocation decisions to its resource budgets.

    ``soft`` lets a call manager approve an award past what remains of a
    budget, with an explicit override and a reason. ``hard`` refuses such an
    award; only staff may override it, with a reason.
    """

    SOFT = "soft", "Soft: approving past the budget needs an override"
    HARD = "hard", "Hard: an award past the budget is refused"


class OnDepletedBudget(models.TextChoices):
    """What allocating a round in submission order does with a proposal whose
    award no longer fits what remains of the budgets: decline it, or leave it
    for the call managers to decide by hand."""

    DECLINE = "decline", "Decline it"
    LEAVE = "leave", "Leave it undecided"


class DeadlineRules(models.TextChoices):
    """How a proposal's step got its deadline: counted from a duration, its
    round's fixed due date, or anything else (set by hand, kept when the step
    was reopened, or none)."""

    DURATION = "duration", "Counted from a duration"
    FIXED = "fixed", "The round's due date"
    MANUAL = "", "Set otherwise"


class NonWorkingDayKinds(models.TextChoices):
    """Why a day is not worked on a call's working calendar."""

    WEEKEND = "weekend", "Weekend"
    PUBLIC_HOLIDAY = "public_holiday", "Public holiday"
    CLOSURE = "closure", "Organization closure"
    CALL = "call", "Call non-working day"


class ScheduleSources(models.TextChoices):
    """Where a step's planned due date in a round comes from."""

    CALL = "call", "The call's duration"
    ROUND_DURATION = "round_duration", "The round's duration"
    FIXED = "fixed", "The round's fixed due date"


class ScheduleWarnings(models.TextChoices):
    NON_WORKING_DAY = "non_working_day", "Moved off a non-working day"
    PAST_DECISION_DATE = "past_decision_date", "Due after the round's decision date"
    BEFORE_START = "before_start", "Due before the step starts"
    NO_DURATION = "no_duration", "No duration"


class EvaluationStart(models.TextChoices):
    """When a submitted proposal's review workflow starts.

    ``on_submission`` starts the first enabled step as soon as the applicant
    submits. ``at_cutoff`` holds every proposal in ``submitted`` until its
    round's cut-off, then starts them together, so a panel evaluates the whole
    batch of a cut-off at once and no check starts while the round is open.
    """

    ON_SUBMISSION = "on_submission", "On submission"
    AT_CUTOFF = "at_cutoff", "At the round cut-off"


class ResourceTemplateSelectionModes(models.TextChoices):
    """How many of a call's resource templates one proposal may request.

    ``multiple`` lets an applicant combine templates. ``single`` treats them as
    mutually exclusive options, such as access tiers, so a proposal holds at
    most one resource request.
    """

    SINGLE = "single", "Single"
    MULTIPLE = "multiple", "Multiple"


class OrderAuthors(models.TextChoices):
    """Who the orders a call places when it grants resources are attributed to.

    Allocation authorises the spend through the call review, not through the
    person named here; this decides whose name the resulting order carries.
    That is who the service desk talks to when the offering is fulfilled by
    raising a helpdesk ticket, and who Waldur addresses its order mail to.
    """

    APPLICANT = "applicant", "Proposal applicant"
    PROJECT_MANAGER = "project_manager", "Project manager"
    CALL_MANAGER = "call_manager", "Call manager"
    SPECIFIC_USER = "specific_user", "Named contact"


class RequestedOfferingStates(models.TextChoices):
    REQUESTED = "requested", "Requested"
    ACCEPTED = "accepted", "Accepted"
    CANCELED = "canceled", "Canceled"


class AwardedItemResponses(models.TextChoices):
    """The applicant's answer to an item awarded on a call offering they may
    decline (``RequestedOffering.optional_to_accept``). Blank when nobody was
    asked: the item is not optional, or the award response lapsed."""

    ACCEPTED = "accepted", "Accepted"
    DECLINED = "declined", "Declined"


class ProposalStates(models.TextChoices):
    DRAFT = "draft", "Draft"
    SUBMITTED = "submitted", "Submitted"
    IN_REVIEW = "in_review", "In review"
    ACCEPTED = "accepted", "Accepted"
    REJECTED = "rejected", "Rejected"
    CANCELED = "canceled", "Canceled"


# Terminal states: the allocation decision has been made, so the granted
# duration is final. Everything else is still pending and keeps following
# the call configuration.
ALLOCATED_PROPOSAL_STATES = frozenset(
    {ProposalStates.ACCEPTED, ProposalStates.REJECTED, ProposalStates.CANCELED}
)
# Submitted and not yet decided: the states in which a proposal may be
# given to reviewers.
PROPOSAL_STATES_UNDER_EVALUATION = frozenset(
    {ProposalStates.SUBMITTED, ProposalStates.IN_REVIEW}
)


class ReviewStates(models.TextChoices):
    IN_REVIEW = "in_review", "In review"
    SUBMITTED = "submitted", "Submitted"
    REJECTED = "rejected", "Rejected"


# Reviewer Profile Enums


class ReviewerAffiliationTypes(models.TextChoices):
    EMPLOYMENT = "employment", "Employment"
    EDUCATION = "education", "Education"
    VISITING = "visiting", "Visiting position"
    HONORARY = "honorary", "Honorary position"
    CONSULTING = "consulting", "Consulting"


class ExpertiseProficiencyLevels(models.TextChoices):
    EXPERT = "expert", "Expert - Can review independently"
    FAMILIAR = "familiar", "Familiar - Can review with guidance"
    BASIC = "basic", "Basic - General understanding only"


class PublicationVenueTypes(models.TextChoices):
    JOURNAL = "journal", "Journal article"
    CONFERENCE = "conference", "Conference paper"
    PREPRINT = "preprint", "Preprint"
    BOOK = "book", "Book or book chapter"
    THESIS = "thesis", "Thesis or dissertation"
    REPORT = "report", "Technical report"
    OTHER = "other", "Other"


# Conflict of Interest Enums


class COITypes(models.TextChoices):
    """COI type codes based on NIH, ERC, and industry standards."""

    # Real conflicts (must recuse)
    INST_SAME = "INST_SAME", "Same institution"
    FIN_DIRECT = "FIN_DIRECT", "Direct financial interest"
    REL_FAMILY = "REL_FAMILY", "Family relationship"
    ROLE_NAMED = "ROLE_NAMED", "Named on proposal"
    COLLAB_ACTIVE = "COLLAB_ACTIVE", "Active collaboration"
    REL_MENTOR = "REL_MENTOR", "Mentor/mentee relationship"
    REL_SUPERVISOR = "REL_SUPERVISOR", "Supervisor relationship"
    # Apparent conflicts (requires management)
    COAUTH_RECENT = "COAUTH_RECENT", "Recent co-authorship"
    INST_DEPT = "INST_DEPT", "Same department"
    INST_FORMER = "INST_FORMER", "Former institution"
    ROLE_CONF = "ROLE_CONF", "Conference organizer"
    COLLAB_GRANT = "COLLAB_GRANT", "Grant collaboration"
    REL_EDITORIAL = "REL_EDITORIAL", "Editorial relationship"
    COMPET = "COMPET", "Competitor"
    # Potential conflicts (disclosure only)
    COAUTH_OLD = "COAUTH_OLD", "Distant co-authorship"
    INST_CONSORT = "INST_CONSORT", "Consortium membership"
    CONF_ATTEND = "CONF_ATTEND", "Conference participation"
    SOC_MEMBER = "SOC_MEMBER", "Professional society"


class COISeverityLevels(models.TextChoices):
    REAL = "real", "Real conflict - must recuse"
    APPARENT = "apparent", "Apparent conflict - requires management"
    POTENTIAL = "potential", "Potential conflict - disclosure only"


# The severity a conflict of a type has unless the call says otherwise.
COI_SEVERITY_BY_TYPE: dict[str, COISeverityLevels] = {
    COITypes.INST_SAME: COISeverityLevels.REAL,
    COITypes.FIN_DIRECT: COISeverityLevels.REAL,
    COITypes.REL_FAMILY: COISeverityLevels.REAL,
    COITypes.ROLE_NAMED: COISeverityLevels.REAL,
    COITypes.COLLAB_ACTIVE: COISeverityLevels.REAL,
    COITypes.REL_MENTOR: COISeverityLevels.REAL,
    COITypes.REL_SUPERVISOR: COISeverityLevels.REAL,
    COITypes.COAUTH_RECENT: COISeverityLevels.APPARENT,
    COITypes.INST_DEPT: COISeverityLevels.APPARENT,
    COITypes.INST_FORMER: COISeverityLevels.APPARENT,
    COITypes.ROLE_CONF: COISeverityLevels.APPARENT,
    COITypes.COLLAB_GRANT: COISeverityLevels.APPARENT,
    COITypes.REL_EDITORIAL: COISeverityLevels.APPARENT,
    COITypes.COMPET: COISeverityLevels.APPARENT,
    COITypes.COAUTH_OLD: COISeverityLevels.POTENTIAL,
    COITypes.INST_CONSORT: COISeverityLevels.POTENTIAL,
    COITypes.CONF_ATTEND: COISeverityLevels.POTENTIAL,
    COITypes.SOC_MEMBER: COISeverityLevels.POTENTIAL,
}


class COIDetectionMethods(models.TextChoices):
    AUTOMATED = "automated", "Automated detection"
    SELF_DISCLOSED = "self_disclosed", "Self-disclosed by reviewer"
    REPORTED = "reported", "Reported by third party"
    MANAGER_IDENTIFIED = "manager_identified", "Identified by call manager"


class COIStatuses(models.TextChoices):
    PENDING = "pending", "Pending review"
    DISMISSED = "dismissed", "Dismissed - not a conflict"
    WAIVED = "waived", "Waived with management plan"
    RECUSED = "recused", "Reviewer recused"


# What a call manager may settle a conflict as.
COI_RESOLUTION_CHOICES = (
    (COIStatuses.DISMISSED, "Dismiss - not a conflict"),
    (COIStatuses.WAIVED, "Waive with management plan"),
    (COIStatuses.RECUSED, "Recuse reviewer"),
)


# Reviewer Pool Enums


class ReviewerStandings(models.TextChoices):
    """A reviewer's standing on the platform, set by its operator.

    Only an active reviewer is selected for, invited to or offered new review
    work; work already accepted is left to the call's managers to reassign.
    Suspended is meant to be lifted, blocked is not; both are reversible and
    neither deletes anything.
    """

    ACTIVE = "active", "Active"
    SUSPENDED = "suspended", "Suspended"
    BLOCKED = "blocked", "Blocked"


class ReviewerPoolInvitationStatuses(models.TextChoices):
    PENDING = "pending", "Invitation pending"
    ACCEPTED = "accepted", "Accepted"
    DECLINED = "declined", "Declined"
    EXPIRED = "expired", "Invitation expired"


class ReviewerInvitationOutcomes(models.TextChoices):
    """What inviting a suggested reviewer to the call's pool came to."""

    # A new pool invitation was sent.
    INVITED = "invited", "Invited"
    # Their expired invitation was sent again.
    RESENT = "resent", "Invitation sent again"
    # Linked to the pool entry they already had.
    LINKED = "linked", "Linked to their pool entry"
    # Not invited; the detail says why.
    REFUSED = "refused", "Not invited"


class ProposalReviewerSuggestionStatuses(models.TextChoices):
    """Where a reviewer suggested for a proposal stands.

    ``pending`` until the call's managers act on it; then the pool invitation
    it became decides: ``invited`` while unanswered, ``accepted``,
    ``declined`` or ``expired``. ``discarded`` when not taken up.
    """

    PENDING = "pending", "Pending"
    INVITED = "invited", "Invited"
    ACCEPTED = "accepted", "Accepted"
    DECLINED = "declined", "Declined"
    EXPIRED = "expired", "Invitation expired"
    DISCARDED = "discarded", "Discarded"


# COI Disclosure Enums


class FinancialInterestEntityTypes(models.TextChoices):
    COMPANY = "company", "Company"
    STARTUP = "startup", "Startup"
    NONPROFIT = "nonprofit", "Non-profit organization"
    GOVERNMENT = "government", "Government entity"
    OTHER = "other", "Other"


class FinancialInterestRelationshipTypes(models.TextChoices):
    EMPLOYMENT = "employment", "Employment"
    CONSULTING = "consulting", "Consulting"
    EQUITY = "equity", "Equity/stock ownership"
    BOARD = "board", "Board membership"
    ROYALTIES = "royalties", "Royalties/licensing"
    GIFTS = "gifts", "Gifts/honoraria"
    OTHER = "other", "Other"


class FinancialInterestAmountRanges(models.TextChoices):
    NONE = "none", "None"
    UNDER_5K = "under_5k", "Under $5,000"
    RANGE_5K_10K = "5k_10k", "$5,000 - $10,000"
    RANGE_10K_50K = "10k_50k", "$10,000 - $50,000"
    OVER_50K = "over_50k", "Over $50,000"


# Matching Enums


class MatchingAffinityMethods(models.TextChoices):
    KEYWORD = "keyword", "Keyword matching only"
    TFIDF = "tfidf", "TF-IDF text similarity"
    COMBINED = "combined", "Combined keyword + text"


class MatchingAlgorithms(models.TextChoices):
    MINMAX = "minmax", "MinMax (balanced load)"
    FAIRFLOW = "fairflow", "FairFlow (quality threshold)"
    HUNGARIAN = "hungarian", "Hungarian (global optimum)"


class COIDetectionJobTypes(models.TextChoices):
    FULL_CALL = "full_call", "Full call detection"
    INCREMENTAL = "incremental", "Incremental detection"
    SINGLE_PAIR = "single_pair", "Single pair detection"


class BulkStepDecisionStates(models.TextChoices):
    """Where a run deciding one step for many proposals stands."""

    PENDING = "pending", "Pending"
    RUNNING = "running", "Running"
    DONE = "done", "Done"
    FAILED = "failed", "Failed"


class BulkStepDecisionResults(models.TextChoices):
    """What a run deciding one step for many proposals did with each."""

    DECIDED = "decided", "Decided"
    REFUSED = "refused", "Refused"


class COIDetectionJobStates(models.TextChoices):
    PENDING = "pending", "Pending"
    RUNNING = "running", "Running"
    COMPLETED = "completed", "Completed"
    FAILED = "failed", "Failed"
    CANCELLED = "cancelled", "Cancelled"


class ReviewerBidChoices(models.TextChoices):
    """Choices for reviewer bids on proposals."""

    EAGER = "eager", "Eager to review"
    WILLING = "willing", "Willing to review"
    NOT_WILLING = "not_willing", "Not willing to review"
    CONFLICT = "conflict", "Has conflict of interest"


# Weights for matching algorithm (higher = better match preference)
REVIEWER_BID_WEIGHTS: dict[str, float] = {
    ReviewerBidChoices.EAGER: 1.0,
    ReviewerBidChoices.WILLING: 0.5,
    ReviewerBidChoices.NOT_WILLING: -0.5,
    ReviewerBidChoices.CONFLICT: -1.0,
}


class ReviewerSuggestionStatuses(models.TextChoices):
    """Statuses for algorithm-generated reviewer suggestions."""

    PENDING = "pending", "Awaiting manager review"
    CONFIRMED = "confirmed", "Manager approved"
    REJECTED = "rejected", "Manager rejected"
    INVITED = "invited", "Invitation sent"


class ProposalDisclosureLevels(models.TextChoices):
    """Level of proposal information disclosed in reviewer invitations."""

    TITLES_ONLY = "titles_only", "Titles only"
    TITLES_AND_SUMMARIES = "titles_and_summaries", "Titles and summaries"
    FULL_DETAILS = "full_details", "Full proposal details"


class AffinityMatrixScopes(models.TextChoices):
    """Scope filters for affinity matrix retrieval."""

    POOL = "pool", "Pool members only"
    SUGGESTIONS = "suggestions", "Suggested reviewers only"
    ALL = "all", "All reviewers"


class AffinityMatrixSources(models.TextChoices):
    """Source indicators for affinity matrix entries."""

    POOL = "pool", "Pool member"
    SUGGESTION = "suggestion", "Suggested reviewer"


# =============================================================================
# Assignment Batch Enums (Stage 2 - Proposal Assignment Workflow)
# =============================================================================


class AssignmentBatchStatuses(models.TextChoices):
    """Status for assignment batches sent to reviewers."""

    DRAFT = "draft", "Draft - pending approval"
    SENT = "sent", "Sent to reviewer"
    RESPONDED = "responded", "Reviewer responded"
    EXPIRED = "expired", "Invitation expired"
    CANCELLED = "cancelled", "Cancelled by manager"


# Batches the reviewer has actually received. A draft is still the call
# manager's work in progress and a cancelled batch was withdrawn, so
# neither is shown to the reviewer.
SENT_TO_REVIEWER_BATCH_STATUSES = frozenset(
    {
        AssignmentBatchStatuses.SENT,
        AssignmentBatchStatuses.RESPONDED,
        AssignmentBatchStatuses.EXPIRED,
    }
)


class AssignmentItemStatuses(models.TextChoices):
    """Status for individual proposal assignments within a batch."""

    PENDING = "pending", "Awaiting response"
    ACCEPTED = "accepted", "Accepted"
    DECLINED = "declined", "Declined"
    COI_BLOCKED = "coi_blocked", "Blocked due to COI"
    EXPIRED = "expired", "Expired without response"
    REASSIGNED = "reassigned", "Reassigned to another reviewer"


class AssignmentSources(models.TextChoices):
    """Source of assignment creation."""

    ALGORITHM = "algorithm", "Algorithm-generated"
    MANUAL = "manual", "Manually assigned"


class SuggestionSourceTypes(models.TextChoices):
    """Source types for reviewer suggestion generation."""

    CALL_DESCRIPTION = "call_description", "Call description"
    ALL_PROPOSALS = "all_proposals", "All proposals"
    SELECTED_PROPOSALS = "selected_proposals", "Selected proposals"
    CUSTOM_KEYWORDS = "custom_keywords", "Custom keywords"


class KeywordSearchModes(models.TextChoices):
    """Search modes for custom keyword matching."""

    EXPERTISE_ONLY = "expertise_only", "Match against reviewer expertise keywords"
    FULL_TEXT = "full_text", "Search all reviewer content"


class BulkRoundCadence(models.TextChoices):
    """Cadence options for the rounds_bulk_set action.

    The choices are fed to the request serializer's ``ChoiceField`` and
    therefore propagate to the OpenAPI schema as ``CadenceEnum``.
    """

    MONTHLY = "monthly", "Monthly"
    QUARTERLY = "quarterly", "Quarterly"
    BIANNUAL = "biannual", "Biannual"
    YEARLY = "yearly", "Yearly"
    CUSTOM = "custom", "Custom interval"


# Months between successive rounds. CUSTOM is left out: its interval is the
# ``custom_interval_months`` of the request.
BULK_ROUND_INTERVAL_MONTHS: dict[str, int] = {
    BulkRoundCadence.MONTHLY: 1,
    BulkRoundCadence.QUARTERLY: 3,
    BulkRoundCadence.BIANNUAL: 6,
    BulkRoundCadence.YEARLY: 12,
}


class ProposalFieldStates(models.TextChoices):
    """How a call treats one Project details field on the submission form.

    Ordered by how much the call demands of the applicant: ``HIDDEN`` is not
    asked at all, ``OPTIONAL`` is asked, ``REQUIRED`` blocks submission while
    empty.
    """

    HIDDEN = "hidden", "Hidden"
    OPTIONAL = "optional", "Optional"
    REQUIRED = "required", "Required"


class ProposalFieldUsages(models.TextChoices):
    """Where a Project details field is consumed once it is collected.

    Surfaced per field on the call configuration API so a call manager can see
    what switching a field off costs before switching it off. The keys are
    stable; the human-readable labels live in the frontend, next to the rest of
    the translated UI copy.
    """

    APPLICANT_FORM = "applicant_form", "Applicant form"
    REVIEWER_COMMENT = "reviewer_comment", "Reviewer field comments"
    REVIEWER_MATCHING = "reviewer_matching", "Automatic reviewer matching"
    MANAGER_LISTS = "manager_lists", "Call manager lists"
    AI_ASSISTANT = "ai_assistant", "AI assistant context"
    EXPORT_IMPORT = "export_import", "Export and import"
    APPLICANT_MAIL_COPIES = (
        "applicant_mail_copies",
        "Copies of the mail to the applicant",
    )


class ProposalConfigurableFields(models.TextChoices):
    PROJECT_SUMMARY = "project_summary", "Summary"
    DESCRIPTION = "description", "Description"
    SCIENCE_FIELDS = "science_fields", "Science fields"
    SUPPORTING_DOCUMENTATION = "supporting_documentation", "Supporting documentation"
    CONTACT_EMAILS = "contact_emails", "Contact emails"


# Every configurable Project details field, with the consumers traced in
# waldur/waldur-mastermind#291. `name` is not here: it is always required, and
# `allocate_proposal` builds the granted project's name from it, by the call's
# `project_name_template` (see allocation_names). The project length is not a form field either: it
# is derived at allocation from the requested resources'
# `attributes.prepaid_duration_months`, else from `call.fixed_duration_in_days`.
PROPOSAL_CONFIGURABLE_FIELDS = {
    ProposalConfigurableFields.PROJECT_SUMMARY.value: (
        ProposalFieldUsages.APPLICANT_FORM,
        ProposalFieldUsages.REVIEWER_COMMENT,
        ProposalFieldUsages.REVIEWER_MATCHING,
        ProposalFieldUsages.MANAGER_LISTS,
        ProposalFieldUsages.AI_ASSISTANT,
        ProposalFieldUsages.EXPORT_IMPORT,
    ),
    ProposalConfigurableFields.DESCRIPTION.value: (
        ProposalFieldUsages.APPLICANT_FORM,
        ProposalFieldUsages.REVIEWER_COMMENT,
        ProposalFieldUsages.REVIEWER_MATCHING,
        ProposalFieldUsages.EXPORT_IMPORT,
    ),
    ProposalConfigurableFields.SCIENCE_FIELDS.value: (
        ProposalFieldUsages.APPLICANT_FORM,
        ProposalFieldUsages.MANAGER_LISTS,
        ProposalFieldUsages.EXPORT_IMPORT,
    ),
    ProposalConfigurableFields.SUPPORTING_DOCUMENTATION.value: (
        ProposalFieldUsages.APPLICANT_FORM,
        ProposalFieldUsages.REVIEWER_COMMENT,
    ),
    # Addresses copied on every mail to the applicant about the proposal.
    # Hidden unless the call asks for them (CallProposalFieldConfig), and
    # read by the applicant team and the call team only.
    ProposalConfigurableFields.CONTACT_EMAILS.value: (
        ProposalFieldUsages.APPLICANT_FORM,
        ProposalFieldUsages.APPLICANT_MAIL_COPIES,
    ),
}

# What a call may give its own label: each Project details field, and the
# panel evaluating the proposal.
PROPOSAL_LABELLED_FIELDS = ("name", *PROPOSAL_CONFIGURABLE_FIELDS, "panel")
PROPOSAL_LABEL_MAX_LENGTH = 60

# Former names of configurable fields, still read where a name may come from
# outside the database: an exported call document or a structure dump written
# before the rename.
# What the shares of a submitted proposal's science fields total.
SCIENCE_FIELDS_FULL_SHARE = 100

PROPOSAL_FIELD_LEGACY_NAMES = {
    # waldur/waldur-mastermind#1449: one sub-domain became a list of science
    # fields with shares.
    "science_sub_domain": "science_fields",
}


def canonical_proposal_field(name):
    return PROPOSAL_FIELD_LEGACY_NAMES.get(name, name)


# Placeholder -> what it stands for, for the API's help text and errors.
PROJECT_NAME_PLACEHOLDERS = {
    "proposal_name": "the proposal's name",
    "proposal_slug": "the proposal's slug",
    "call_prefix": "the call's reference code, or its slug when it has none",
    "call_slug": "the call's slug",
    "call_name": "the call's name",
    "round_start": "the round's start date, YYYY-MM-DD",
    "round_slug": "the round's slug",
    "org_slug": "the slug of the organization managing the call",
    "year": "the year the proposal is allocated",
}

DEFAULT_PROJECT_NAME_TEMPLATE = "{call_prefix} - {round_start} - {proposal_name}"

PROJECT_NAME_TEMPLATE_HELP = (
    "Name given to the project an accepted proposal creates. Placeholders: "
    + ", ".join("{%s}" % name for name in PROJECT_NAME_PLACEHOLDERS)
    + ". Empty means "
    + DEFAULT_PROJECT_NAME_TEMPLATE
    + "."
)

# The description may also carry the proposal's own text, which a name could
# not hold.
PROJECT_DESCRIPTION_PLACEHOLDERS = {
    **PROJECT_NAME_PLACEHOLDERS,
    "proposal_summary": "the proposal's project summary",
    "proposal_description": "the proposal's description",
}

PROJECT_DESCRIPTION_TEMPLATE_HELP = (
    "Description given to the project an accepted proposal creates. "
    "Placeholders: "
    + ", ".join("{%s}" % name for name in PROJECT_DESCRIPTION_PLACEHOLDERS)
    + ". Empty means no description. The project description is not as "
    "private as the proposal: project members, organization owners and the "
    "service providers of the project's resources see it, and it is shared "
    "with external portals the project is connected to. "
    "{proposal_description} copies the full proposal text there; use "
    "{proposal_summary} unless that is intended."
)


class ContractStates(models.TextChoices):
    """Where an expert's contract for a round stands."""

    NOT_REQUIRED = "not_required", "The call requires no contract"
    NONE = "none", "No contract recorded"
    SENT = "sent", "Recorded, not yet signed"
    SIGNED = "signed", "Signed"


class ReportStates(models.TextChoices):
    """Where a rapporteur's report on a proposal stands."""

    DUE = "due", "Due"
    SUBMITTED = "submitted", "Submitted"


class WorkflowChangeKinds(models.TextChoices):
    """Whether a change between two versions of a workflow alters its behaviour."""

    BEHAVIOUR = "behaviour", "Behaviour"
    COSMETIC = "cosmetic", "Cosmetic"


class WorkflowChangeTypes(models.TextChoices):
    """What happened to a part of a workflow between two of its versions."""

    ADDED = "added", "Added"
    REMOVED = "removed", "Removed"
    CHANGED = "changed", "Changed"
    MOVED = "moved", "Moved"


class ScenarioStatuses(models.TextChoices):
    """How a run of a call template's scenario ended."""

    PASSED = "passed", "Passed"
    FAILED = "failed", "Failed"
    ERROR = "error", "Error"


class WorkflowVersionReasons(models.TextChoices):
    """What made a version of a call's or a call template's workflow."""

    CREATED = "created", "Created"
    CREATED_FROM_TEMPLATE = "created_from_template", "Created from a template"
    APPLIED_TEMPLATE = "applied_template", "Applied a template"
    IMPORTED = "imported", "Imported"
    DUPLICATED = "duplicated", "Duplicated"
    EDITED = "edited", "Edited"
    ACTIVATED = "activated", "Activated"


class PresetCategories(models.TextChoices):
    """What kind of process a preset template models."""

    GENERIC = "generic"
    PROGRAMME = "programme"


class StatusLabelAudiences(models.TextChoices):
    """Who a workflow step's status label is written for."""

    APPLICANT = "applicant"
    EVALUATORS = "evaluators"
    CALL_TEAM = "call_team"
    OFFERING_TEAM = "offering_team"


class ApplicationFormSources(models.TextChoices):
    """What a new application form of a call starts from."""

    TEMPLATE = "template", _("Template")
    CALL = "call", _("Another call")
    BLANK = "blank", _("Nothing")


class StepFormSources(models.TextChoices):
    """What a new form of a workflow step starts from."""

    TEMPLATE = "template", _("Template")
    STEP = "step", _("Another workflow step")
    BLANK = "blank", _("Nothing")


class WorkflowActors(models.TextChoices):
    """Who acts in a call's workflow: the columns of its description's matrices,
    in this order. A proposal role is an actor too, named by a prefixed key."""

    APPLICANT = "applicant", "Applicant"
    CALL_MANAGER = "call_manager", "Call manager"
    PANEL_CHAIR = "panel_chair", "Panel chair or vice-chair"
    PANEL_MEMBER = "panel_member", "Panel member"
    REVIEWER = "reviewer", "Assigned reviewer"
    OFFERING_TEAM = "offering_team", "Offering team"
    SYSTEM = "system", "System"


class ApplicantStepLabelKinds(models.TextChoices):
    """Where the label an applicant's step list shows for a step comes from. For
    the last three the label is the text itself."""

    STEP_NAME = "step_name", "Name of the step"
    CONFIGURED = "configured", "Label set for the step"
    AWAITING_RESPONSE = "awaiting_response", "Awaiting your response"
    DECISION = "decision", "Decision"
    INTERNAL_CHECK = "internal_check", "Internal check"
