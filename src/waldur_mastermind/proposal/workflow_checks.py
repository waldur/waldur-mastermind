"""Checking a call's workflow before it runs.

A registry of small rules over the workflow description
(``workflow_description.describe``). Each rule returns findings::

    {code, title, severity, step, step_name, field, message, because}

``title`` names the rule in a few words, for a list of findings; ``message``
says in full what is wrong on this call.

``step`` is the key of the step the finding is about, or None for the call;
``field`` is the setting that fixes it -- a step field, or a call-level
section (``rounds``, ``offerings``, ``panel_chair``, ...) -- so the UI can
open it. A finding about a form also names the form and its question
(``form``, ``form_uuid``, ``question``, ``question_uuid``); the uuids are
known on a call only. Severities: ``error`` (the call cannot run as
configured: it is not activated), ``warning`` (it runs, likely not as
intended) and ``info``.

Structural rules read the document only and also run on templates; live
rules read the call (its rounds, offerings, budgets, people as counts) and
run on calls only.
"""

import dataclasses
import datetime
from collections.abc import Callable
from decimal import Decimal

from django.db.models import Count
from django.utils import formats
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from waldur_core.checklist.enums import (
    DISPLAY_ONLY_TYPES,
    ChecklistTypes,
    QuestionTypes,
)
from waldur_core.core.enums import FindingSeverities
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import OfferingStates
from waldur_mastermind.matrix_chat import matrix_client
from waldur_mastermind.proposal import (
    call_team,
    call_transfer,
    earlier_answers,
    evaluation_tracks,
    models,
    permissions,
    provider_calls,
    review_scale,
    round_schedule,
    serializers,
    utils,
    workflow_diff,
    workflow_versions,
)
from waldur_mastermind.proposal import panels as call_panels
from waldur_mastermind.proposal import workflow_description as wd
from waldur_mastermind.proposal.enums import (
    AWARD_RESPONSE_KEY,
    ApplicantVisibilityTimings,
    AutomaticDecisionGuards,
    BudgetEnforcement,
    ContributorSources,
    DelegationTargets,
    EvaluationStart,
    OnNegativeOutcomes,
    OutcomeSets,
    ProposalRoleEligibility,
    RequestedOfferingStates,
    ResponsibleRoles,
    ScheduleSources,
    StepKinds,
    TransitionModes,
    WorkflowActors,
    WorkflowPhases,
    WorkflowStepOutcomes,
    contribution_outcomes_for_step,
    parse_delegation_target,
)
from waldur_mastermind.proposal.working_calendar import WorkingCalendar

ERROR = FindingSeverities.ERROR
WARNING = FindingSeverities.WARNING
INFO = FindingSeverities.INFO
SEVERITIES = tuple(FindingSeverities)

# Call-level fields a finding can point at, besides the call's own settings.
CALL_ROUNDS = "rounds"
CALL_OFFERINGS = "offerings"
CALL_WORKFLOW_STEPS = "workflow_steps"
CALL_PROPOSAL_ROLES = "proposal_roles"
CALL_PANELS = "panels"
CALL_BUDGETS = "budgets"
CALL_REVIEWER_POOL = "reviewer_pool"

# Evaluator role eligibility -> the description actor holding the call role.
ELIGIBILITY_ACTORS = {
    ProposalRoleEligibility.CALL_MANAGER: WorkflowActors.CALL_MANAGER,
    ProposalRoleEligibility.CALL_REVIEWER: WorkflowActors.REVIEWER,
    ProposalRoleEligibility.CALL_PANEL_MEMBER: WorkflowActors.PANEL_MEMBER,
}
ELIGIBILITY_HOLDERS = {
    WorkflowActors.CALL_MANAGER: "call managers",
    WorkflowActors.REVIEWER: "reviewers",
    WorkflowActors.PANEL_MEMBER: "panel members",
}
PANEL_CHAIR_ELIGIBILITY = "panel:chair"
PANEL_MEMBER_ELIGIBILITY = "panel:member"
PANEL_ELIGIBILITIES = (PANEL_CHAIR_ELIGIBILITY, PANEL_MEMBER_ELIGIBILITY)


@dataclasses.dataclass
class Rule:
    code: str
    severity: str
    title: str
    function: Callable
    live: bool = False
    # Reads the forms people fill in; never an error.
    form: bool = False


RULES: list[Rule] = []


def rule(code, severity, title, live=False, form=False):
    """Register ``function(context)`` returning findings for ``code``, named
    ``title`` in a list of findings."""

    def register(function):
        RULES.append(Rule(code, severity, title, function, live, form))
        return function

    return register


def title(code) -> str:
    """The short name of the rule ``code``."""
    for registered in RULES:
        if registered.code == code:
            return str(registered.title)
    return str(FLAG_TITLES[code])


@dataclasses.dataclass
class FormQuestion:
    """A question of a form as the form rules read it: from a document, where
    ``key``, ``parent`` and ``section`` are positions in the form's questions
    and ``uuid`` is None, or from the database, where they are ids."""

    key: int
    uuid: str | None
    text: str
    question_type: str
    required: bool
    accepts_any_file: bool
    options: list[str]
    parent: int | None
    section: int | None
    # Shown only when an earlier answer asks for it, or in a section or
    # group that is.
    conditional: bool
    # Its answers are kept from the applicant, by itself or by its section.
    hidden_from_applicant: bool = False

    @property
    def answered(self):
        return self.question_type not in DISPLAY_ONLY_TYPES


@dataclasses.dataclass
class Form:
    name: str
    uuid: str | None
    questions: list[FormQuestion]
    # Keys of the steps that use the form, in step order.
    steps: list[str]


def _document_forms(document, steps) -> list[Form]:
    """The step forms a document carries. A document names the application
    form only: it is a form of the portal, not the template's own."""
    forms = {}
    for entry in document.get("checklists") or []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        questions = [
            FormQuestion(
                key=position,
                uuid=None,
                text=str(question.get("description") or ""),
                question_type=question.get("question_type") or "",
                required=bool(question.get("required")),
                accepts_any_file=not question.get("allowed_file_types")
                and not question.get("allowed_mime_types"),
                options=[
                    str(option.get("label") or "")
                    for option in question.get("options") or []
                    if isinstance(option, dict)
                ],
                parent=question.get("parent"),
                section=question.get("section"),
                conditional=bool(question.get("dependencies")),
                hidden_from_applicant=bool(question.get("hidden_from_applicant")),
            )
            for position, question in enumerate(entry.get("questions") or [])
            if isinstance(question, dict)
        ]
        _inherit_conditions(questions)
        forms.setdefault(entry["name"], Form(entry["name"], None, questions, []))
    for step in steps:
        form = forms.get(step["checklist"]["name"]) if step["checklist"] else None
        if form is not None:
            form.steps.append(step["key"])
    return list(forms.values())


def _inherit_conditions(questions):
    """A question in a conditional section, or a column of a conditional
    group, is shown only on that condition too; a question in a section kept
    from the applicant is kept from them too."""
    conditional = {q.key for q in questions if q.conditional}
    for attribute in ("section", "parent"):
        for question in questions:
            if getattr(question, attribute) in conditional:
                question.conditional = True
                conditional.add(question.key)
    hidden = {q.key for q in questions if q.hidden_from_applicant}
    for question in questions:
        if question.section in hidden:
            question.hidden_from_applicant = True


def _form_questions(checklist) -> list[FormQuestion]:
    questions = [
        FormQuestion(
            key=question.pk,
            uuid=question.uuid.hex,
            text=question.description,
            question_type=question.question_type,
            required=question.required,
            accepts_any_file=not question.allowed_file_types
            and not question.allowed_mime_types,
            options=[option.label for option in question.question_options.all()],
            parent=question.parent_id,
            section=question.section_id,
            conditional=bool(question.dependencies.all()),
            hidden_from_applicant=question.hidden_from_applicant,
        )
        for question in checklist.questions.order_by("order", "id").prefetch_related(
            "question_options", "dependencies"
        )
    ]
    _inherit_conditions(questions)
    return questions


def _call_forms(call) -> list[Form]:
    """The call's application form and step forms that its managers can fix:
    those the call owns and no other call uses (``is_shared_form``). A shared
    form would be reported on every call that uses it."""
    own = set(permissions.unshared_own_form_ids([call]))
    used = [(call.compliance_checklist, None)]
    used += [
        (step.checklist, step.key)
        for step in call.workflow_steps.select_related("checklist").order_by(
            "order", "id"
        )
    ]
    forms = {}
    for checklist, step_key in used:
        if checklist is None or checklist.pk not in own:
            continue
        if checklist.pk not in forms:
            forms[checklist.pk] = Form(
                checklist.name, checklist.uuid.hex, _form_questions(checklist), []
            )
        if step_key is not None:
            forms[checklist.pk].steps.append(step_key)
    return list(forms.values())


class Context:
    """What the rules read: the document, its description, and on a call the
    call itself."""

    def __init__(self, document, call=None):
        self.document = document if isinstance(document, dict) else {}
        self.call = call
        self.live = wd.live_context(call) if call is not None else None
        self.describer = wd._Describer(self.document, self.live)
        self.description = self.describer.describe()
        self.steps = self.description["steps"]
        self.by_key = {s["key"]: s for s in self.steps}
        self.raw = self.describer.by_key
        self.roles = self.describer.role_by_key
        self.enabled = [s for s in self.steps if s["enabled"]]
        self.code: str | None = None
        self.severity: str | None = None
        self._forms: list[Form] | None = None

    @property
    def forms(self) -> list["Form"]:
        """The forms people fill in that the rules check, each once."""
        if self._forms is None:
            if self.call is not None:
                self._forms = _call_forms(self.call)
            else:
                self._forms = _document_forms(self.document, self.steps)
        return self._forms

    # what the rules produce ----------------------------------------------

    def finding(
        self,
        step,
        field,
        message,
        because=(),
        severity=None,
        code=None,
        form=None,
        question=None,
    ):
        name = None
        if step is not None:
            described = self.by_key.get(step)
            name = described["name"] if described else step
        code = code or self.code
        return {
            "code": code,
            "title": title(code),
            "severity": severity or self.severity,
            "step": step,
            "step_name": name,
            "field": field,
            "message": str(message),
            "because": list(because),
            "form": form.name if form else None,
            "form_uuid": form.uuid if form else None,
            "question": question.text if question else None,
            "question_uuid": question.uuid if question else None,
        }

    # reading the workflow ------------------------------------------------

    def role(self, key):
        return self.roles.get(key) if key else None

    def earlier(self, step):
        """Enabled steps of stages before ``step``'s."""
        return [s for s in self.enabled if s["stage"] < step["stage"]]

    def ends_negatively(self, step):
        """Whether a negative outcome of ``step`` ends the proposal's
        workflow (``CallWorkflowStep.can_end_negatively``)."""
        return (
            step["kind"] in (StepKinds.ASSESSMENT, StepKinds.DECISION)
            and step["on_negative"] != OnNegativeOutcomes.CONTINUE
            and any(o["polarity"] == "negative" for o in step["outcomes"])
        )

    def condition_outcomes(self, step):
        """Outcomes a run condition may name on ``step``
        (``CallWorkflowStep.condition_outcomes``)."""
        outcomes = [o["value"] for o in step["outcomes"]]
        outcomes += list(
            contribution_outcomes_for_step(
                step["outcome_set"], step.get("allows_conditional_acceptance", True)
            )
        )
        outcomes.append(WorkflowStepOutcomes.EXPIRED)
        return list(dict.fromkeys(outcomes))

    def assigning_steps(self, role_key):
        return [s for s in self.enabled if role_key in s["assigns_roles"]]

    def holders(self, actor):
        if self.live is None:
            return None
        return self.live.holders.get(actor)


def _ref(source, field, step=None, detail=None):
    return wd.ref(source, field, step, detail)


def _sort_key(context):
    order = {s["key"]: index for index, s in enumerate(context.steps)}

    def key(finding):
        return (
            SEVERITIES.index(finding["severity"]),
            finding["step"] is not None,
            order.get(finding["step"], -1),
            finding["code"],
        )

    return key


def check(document, call=None, forms=True) -> list[dict]:
    """Findings over the workflow ``document`` configures; with ``call``, the
    live rules too. ``forms=False`` leaves out the rules on the forms people
    fill in, which never find an error."""
    context = Context(document, call)
    findings = []
    for registered in RULES:
        if registered.live and call is None:
            continue
        if registered.form and not forms:
            continue
        context.code, context.severity = registered.code, registered.severity
        findings.extend(registered.function(context) or [])
    findings.sort(key=_sort_key(context))
    return findings


def call_document(call) -> dict:
    """The call's document as the checker reads it: settings, workflow and
    rounds."""
    document, _warnings = call_transfer.export_call(
        call, {"documents": False, "offerings": False}
    )
    return document


def check_call(call, forms=True) -> list[dict]:
    return check(call_document(call), call, forms)


def errors(findings) -> list[dict]:
    return [f for f in findings if f["severity"] == ERROR]


def summary(findings) -> dict:
    return {
        severity: sum(1 for f in findings if f["severity"] == severity)
        for severity in SEVERITIES
    }


# -- what activation always refused --------------------------------------------


@rule("no_round", ERROR, gettext_lazy("No round"), live=True)
def no_round(context):
    if not context.call.round_set.exists():
        return [
            context.finding(
                None, CALL_ROUNDS, _("Call must have a round to be activated.")
            )
        ]


@rule("no_enabled_step", ERROR, gettext_lazy("No enabled step"))
def no_enabled_step(context):
    if not context.enabled:
        return [
            context.finding(
                None,
                CALL_WORKFLOW_STEPS,
                _("Call must have at least one enabled workflow step."),
            )
        ]


def _decisions(context):
    return [
        s
        for s in context.enabled
        if s["is_allocation_decision"] and s["kind"] == StepKinds.DECISION
    ]


@rule("decision_missing", ERROR, gettext_lazy("No allocation decision"))
def decision_missing(context):
    if not context.enabled or _decisions(context):
        return []
    # Said apart: a decision step that is there but switched off is turned
    # back on; one that is not there at all is added.
    disabled = [
        s
        for s in context.steps
        if not s["enabled"]
        and s["is_allocation_decision"]
        and s["kind"] == StepKinds.DECISION
    ]
    if disabled:
        return [
            context.finding(
                disabled[0]["key"],
                CALL_WORKFLOW_STEPS,
                _(
                    "The allocation decision step is disabled. Every call "
                    "needs one: enable it."
                ),
            )
        ]
    return [
        context.finding(
            None,
            CALL_WORKFLOW_STEPS,
            _(
                "The call has no allocation decision step. Every call needs "
                "one: add it."
            ),
        )
    ]


@rule("decision_multiple", ERROR, gettext_lazy("Several allocation decisions"))
def decision_multiple(context):
    decisions = _decisions(context)
    if len(decisions) > 1:
        message = _(
            "Call must have exactly one enabled allocation decision "
            "step; it has %(count)s."
        ) % {"count": len(decisions)}
        return [
            context.finding(
                s["key"],
                "is_allocation_decision",
                message,
                [_ref("step", "is_allocation_decision", s["key"])],
            )
            for s in decisions
        ]


@rule(
    "award_before_decision", ERROR, gettext_lazy("Award response before the decision")
)
def award_before_decision(context):
    decisions = [
        s["order"] or 0 for s in context.enabled if s["is_allocation_decision"]
    ]
    responses = [s for s in context.enabled if s["key"] == AWARD_RESPONSE_KEY]
    if decisions and responses and (responses[0]["order"] or 0) < min(decisions):
        return [
            context.finding(
                AWARD_RESPONSE_KEY,
                "order",
                serializers.AWARD_BEFORE_DECISION,
                [_ref("step", "order", AWARD_RESPONSE_KEY)],
            )
        ]


@rule(
    "automatic_decision_unguarded", ERROR, gettext_lazy("Unguarded automatic decision")
)
def automatic_decision_unguarded(context):
    for step in context.enabled:
        if step["is_allocation_decision"] and step["decides_automatically"]:
            if _relies_on_provider_fulfilment(step):
                # Checked on the call's offerings: automatic_decision_unattended.
                return []
            return [
                context.finding(
                    step["key"],
                    "decides_automatically",
                    serializers.UNGUARDED_AUTOMATIC_DECISION,
                    [_ref("step", "decides_automatically", step["key"])],
                )
            ]
        if context.ends_negatively(step):
            return []


def _relies_on_provider_fulfilment(step):
    return (
        step["decides_automatically"]
        and step["automatic_decision_guard"]
        == AutomaticDecisionGuards.PROVIDER_FULFILMENT
    )


@rule(
    "automatic_decision_unattended",
    ERROR,
    gettext_lazy("Orders fulfilled unattended"),
    live=True,
)
def automatic_decision_unattended(context):
    """An automatic decision relying on the provider fulfilling each order,
    on a call with an accepted offering whose orders go through with nobody
    at the provider acting on them: an award there would be provisioned
    unchecked."""
    for step in context.enabled:
        if not (
            step["is_allocation_decision"] and _relies_on_provider_fulfilment(step)
        ):
            continue
        unattended = utils.offerings_fulfilled_unattended(context.call)
        if not unattended:
            return []
        return [
            context.finding(
                step["key"],
                "automatic_decision_guard",
                str(utils.OFFERINGS_FULFILLED_UNATTENDED)
                % {"offerings": ", ".join(o.name for o in unattended)},
                [
                    _ref("step", "automatic_decision_guard", step["key"]),
                    _ref("call", CALL_OFFERINGS),
                ],
            )
        ]
    return []


@rule(
    "applicant_step_without_form", ERROR, gettext_lazy("Applicant step without a form")
)
def applicant_step_without_form(context):
    # An applicant step that ends in a submission is answered through its
    # form: without one the applicant has nothing to respond with.
    return [
        context.finding(
            s["key"],
            "checklist",
            _(
                "These applicant steps have no form, so the applicant would "
                "have nothing to submit: %s. Attach a form to each."
            )
            % s["name"],
            [_ref("step", "checklist", s["key"])],
        )
        for s in context.enabled
        if s["kind"] == StepKinds.APPLICANT_ACTION
        and s["outcome_set"] == OutcomeSets.SUBMITTED
        and s["checklist"] is None
    ]


@rule("no_accepted_offering", ERROR, gettext_lazy("No accepted offering"), live=True)
def no_accepted_offering(context):
    accepted = context.call.requestedoffering_set.filter(
        state=RequestedOfferingStates.ACCEPTED
    )
    if not accepted.exists():
        return [
            context.finding(
                None,
                CALL_OFFERINGS,
                _("Call must have at least one accepted offering to be activated."),
            )
        ]


@rule(
    "offering_without_plan", ERROR, gettext_lazy("Offering without a plan"), live=True
)
def offering_without_plan(context):
    # Applicants request only offerings with a plan; a plan can only be set
    # while the offering is still requested, so this is the last point it is
    # still fixable.
    planless = list(
        context.call.requestedoffering_set.filter(
            state=RequestedOfferingStates.ACCEPTED, plan__isnull=True
        ).values_list("offering__name", flat=True)
    )
    if planless:
        return [
            context.finding(
                None,
                CALL_OFFERINGS,
                _("These offerings have no plan and could not be requested: %s.")
                % ", ".join(planless),
            )
        ]


@rule(
    "offering_not_orderable",
    ERROR,
    gettext_lazy("Offering no longer orderable"),
    live=True,
)
def offering_not_orderable(context):
    """An accepted offering its provider has since archived, sent back to
    draft or made unavailable: allocation can order nothing on it."""
    stopped = [
        f"{offering.name} ({offering.get_state_display().lower()})"
        for offering in catalog_models.Offering.objects.filter(
            requestedoffering__call=context.call,
            requestedoffering__state=RequestedOfferingStates.ACCEPTED,
        )
        .exclude(state__in=(OfferingStates.ACTIVE, OfferingStates.PAUSED))
        .distinct()
        .order_by("name")
    ]
    if stopped:
        return [
            context.finding(
                None,
                CALL_OFFERINGS,
                _(
                    "These offerings no longer take orders, so awards on them "
                    "cannot be provisioned: %s. Ask their providers, or remove "
                    "them from the call."
                )
                % ", ".join(stopped),
            )
        ]


@rule("plan_archived", ERROR, gettext_lazy("Plan archived"), live=True)
def plan_archived(context):
    """An accepted offering whose plan the provider archived: awards on it
    cannot be ordered until the call takes another plan."""
    archived = list(
        context.call.requestedoffering_set.filter(
            state=RequestedOfferingStates.ACCEPTED, plan__archived=True
        )
        .order_by("offering__name")
        .values_list("offering__name", "plan__name")
    )
    if archived:
        return [
            context.finding(
                None,
                CALL_OFFERINGS,
                _(
                    "These offerings' plans have been archived, so awards on "
                    "them cannot be provisioned: %s. Choose another plan."
                )
                % ", ".join(f"{offering} ({plan})" for offering, plan in archived),
            )
        ]


@rule(
    "component_rule_orphaned",
    ERROR,
    gettext_lazy("Component gone from offering"),
    live=True,
)
def component_rule_orphaned(context):
    """A component rule or pool of the call whose component the offering no
    longer has: it bounds nothing, and requests in it cannot be ordered."""
    orphaned = []
    for rule_ in models.CallOfferingComponent.objects.filter(
        requested_offering__call=context.call
    ).select_related("requested_offering__offering"):
        offering = rule_.requested_offering.offering
        if not offering.components.filter(type=rule_.component_type).exists():
            orphaned.append(f"{offering.name}: {rule_.component_type}")
    if orphaned:
        return [
            context.finding(
                None,
                CALL_OFFERINGS,
                _(
                    "These components are gone from their offerings, so the "
                    "call's limits and pools on them bound nothing: %s."
                )
                % ", ".join(sorted(orphaned)),
            )
        ]


# -- who can do the work ---------------------------------------------------------


def _offering_team_steps(context):
    """Enabled steps the offering managers complete or each requested
    offering's team contributes to."""
    return [
        s
        for s in context.enabled
        if s["completer"] == ResponsibleRoles.OFFERING_MANAGER
        or s["contributors"]["source"] == ContributorSources.REQUESTED_OFFERING_TEAM
    ]


def _provider_contact(customer):
    if customer is None:
        return ""
    if customer.email:
        return f"{customer.name} ({customer.email})"
    return customer.name


@rule(
    "offering_without_managers",
    WARNING,
    gettext_lazy("Offering without managers"),
    live=True,
)
def offering_without_managers(context):
    """An offering in the call whose team the workflow hands work to, with
    nobody on that team. The call's managers cannot invite them: the
    offering's provider adds offering managers in the marketplace, so the
    finding names the provider to ask."""
    steps = _offering_team_steps(context)
    if not steps:
        return []
    requested = list(
        context.call.requestedoffering_set.exclude(
            state=RequestedOfferingStates.CANCELED
        )
        .select_related("offering__customer")
        .order_by("offering__name", "id")
    )
    counts = provider_calls.offering_manager_counts({r.offering_id for r in requested})
    step_names = ", ".join(s["name"] for s in steps)
    findings = []
    seen = set()
    for requested_offering in requested:
        offering = requested_offering.offering
        if counts.get(offering.pk) or offering.pk in seen:
            continue
        seen.add(offering.pk)
        findings.append(
            context.finding(
                None,
                CALL_OFFERINGS,
                _(
                    "Nobody can do the offering team's part for '%(offering)s': "
                    "it has no offering manager, and the team acts in these "
                    "steps: %(steps)s. The call cannot invite them; ask its "
                    "provider, %(provider)s, to add offering managers on the "
                    "offering's Team tab."
                )
                % {
                    "offering": offering.name,
                    "steps": step_names,
                    "provider": _provider_contact(offering.customer),
                },
                [
                    _ref("call", "requested_offerings", detail=offering.uuid.hex),
                    *(
                        _ref("step", "completer", s["key"])
                        if s["completer"] == ResponsibleRoles.OFFERING_MANAGER
                        else _ref("step", "contributor_source", s["key"])
                        for s in steps
                    ),
                ],
            )
        )
    return findings


def _holdable(context, role_key, step):
    """Why nobody can hold the evaluator role ``role_key`` when ``step`` runs,
    as ``(severity, message, because)``; None when someone can."""
    role = context.role(role_key)
    if role is None:
        return (
            ERROR,
            _("The evaluator role '%s' is not one of the call's.") % role_key,
            [_ref("call", CALL_PROPOSAL_ROLES)],
        )
    name = role.get("name") or role_key
    eligible = role.get("eligible_from")
    if eligible == ProposalRoleEligibility.PROPOSAL_REVIEWERS and not any(
        s["contributors"]["source"] == ContributorSources.ASSIGNED_REVIEWERS
        for s in context.earlier(step)
    ):
        return (
            ERROR,
            _(
                "The evaluator role '%s' is held by reviewers who reviewed the "
                "proposal, and no earlier step has the assigned reviewers "
                "review it."
            )
            % name,
            [_ref("call", "eligible_from", detail=role_key)],
        )
    if eligible in PANEL_ELIGIBILITIES and not _panels(context):
        # The domain-panel rules report it, once per role.
        return None
    assigning = context.assigning_steps(role_key)
    late = [s for s in assigning if s["stage"] >= step["stage"]]
    if (
        assigning
        and len(late) == len(assigning)
        and step["kind"] != StepKinds.ASSIGNMENT
    ):
        return (
            ERROR,
            _(
                "The evaluator role '%(role)s' is assigned by step "
                "'%(assignment)s' only after this step runs."
            )
            % {"role": name, "assignment": late[0]["name"]},
            [_ref("step", "assigns_roles", late[0]["key"])],
        )
    actor = ELIGIBILITY_ACTORS.get(eligible)
    if actor is not None and context.holders(actor) == 0:
        return (
            WARNING,
            _(
                "The evaluator role '%(role)s' is held by the call's %(who)s, and "
                "the call has none yet."
            )
            % {"role": name, "who": ELIGIBILITY_HOLDERS[actor]},
            [_ref("call", "eligible_from", detail=role_key)],
        )
    return None


@rule("completer_unholdable", ERROR, gettext_lazy("Nobody can complete the step"))
def completer_unholdable(context):
    findings = []
    for step in context.enabled:
        key = step["key"]
        completer = step["completer"]
        if (
            completer == ResponsibleRoles.PANEL_CHAIR
            and context.live is not None
            and not context.holders(WorkflowActors.PANEL_CHAIR)
        ):
            findings.append(
                context.finding(
                    key,
                    "completer",
                    _(
                        "The step is completed by the panel chair, and the call "
                        "has no chair or vice-chair."
                    ),
                    [_ref("step", "completer", key), _ref("call", "panel_chair")],
                )
            )
        if completer != ResponsibleRoles.PROPOSAL_ROLE:
            continue
        role_key = step["completer_proposal_role"]
        if step["completion_lead_only"] and not (context.role(role_key) or {}).get(
            "allows_lead"
        ):
            findings.append(
                context.finding(
                    key,
                    "contributors_lead_only",
                    _(
                        "The step is completed by the lead of '%s', a role "
                        "without a lead."
                    )
                    % role_key,
                    [_ref("step", "contributors_lead_only", key)],
                )
            )
        problem = _holdable(context, role_key, step)
        if problem is not None:
            severity, message, because = problem
            findings.append(
                context.finding(
                    key,
                    "completer_proposal_role",
                    message,
                    [_ref("step", "completer_proposal_role", key), *because],
                    severity=severity,
                )
            )
    return findings


@rule("contributors_unholdable", ERROR, gettext_lazy("Too few possible contributors"))
def contributors_unholdable(context):
    findings = []
    for step in context.enabled:
        key = step["key"]
        contributors = step["contributors"]
        if contributors["source"] != ContributorSources.PROPOSAL_ROLE:
            continue
        role_key = contributors["parameter"]
        role = context.role(role_key)
        if (
            role is not None
            and contributors["lead_only"]
            and not role.get("allows_lead")
        ):
            findings.append(
                context.finding(
                    key,
                    "contributors_lead_only",
                    _("Only the lead of '%s' contributes, and the role has no lead.")
                    % (role.get("name") or role_key),
                    [_ref("step", "contributors_lead_only", key)],
                )
            )
        maximum = (role or {}).get("max_holders")
        if (
            role is not None
            and maximum
            and not contributors["per_requested_offering"]
            and contributors["min"]
            and contributors["min"] > maximum
        ):
            findings.append(
                context.finding(
                    key,
                    "min_contributions",
                    _(
                        "The step needs %(min)s contributions, and at most %(max)s "
                        "people hold '%(role)s'."
                    )
                    % {
                        "min": contributors["min"],
                        "max": maximum,
                        "role": role.get("name") or role_key,
                    },
                    [
                        _ref("step", "min_contributions", key),
                        _ref("call", "max_holders", detail=role_key),
                    ],
                )
            )
        if step["completer"] == ResponsibleRoles.PROPOSAL_ROLE and (
            step["completer_proposal_role"] == role_key
        ):
            # Reported once, for the completer.
            continue
        problem = _holdable(context, role_key, step)
        if problem is not None:
            severity, message, because = problem
            findings.append(
                context.finding(
                    key,
                    "contributor_source",
                    message,
                    [_ref("step", "contributor_source", key), *because],
                    severity=severity,
                )
            )
    return findings


@rule("role_assigned_by_hand", INFO, gettext_lazy("Role assigned by hand"))
def role_assigned_by_hand(context):
    """An evaluator role no step assigns: the call managers assign it on
    each proposal, by hand."""
    findings = []
    seen = set()
    for step in context.enabled:
        keys = []
        if step["completer"] == ResponsibleRoles.PROPOSAL_ROLE:
            keys.append(("completer_proposal_role", step["completer_proposal_role"]))
        if step["contributors"]["source"] == ContributorSources.PROPOSAL_ROLE:
            keys.append(("contributor_source", step["contributors"]["parameter"]))
        for field, role_key in keys:
            role = context.role(role_key)
            if (
                role is None
                or role_key in seen
                or role.get("eligible_from") in PANEL_ELIGIBILITIES
                or context.assigning_steps(role_key)
            ):
                continue
            seen.add(role_key)
            findings.append(
                context.finding(
                    step["key"],
                    field,
                    _(
                        "No step assigns '%s': the call managers assign its "
                        "holders on each proposal before this step can be done."
                    )
                    % (role.get("name") or role_key),
                    [_ref("step", field, step["key"])],
                )
            )
    return findings


@rule("delegation_unholdable", ERROR, gettext_lazy("Delegation does not fit the step"))
def delegation_unholdable(context):
    findings = []
    for step in context.enabled:
        key = step["key"]
        try:
            target, parameter = parse_delegation_target(
                context.raw[key].get("delegable_to")
            )
        except ValueError:
            continue
        per_offering = step["contributors"]["per_requested_offering"]
        if target == DelegationTargets.OFFERING_TEAM and not per_offering:
            findings.append(
                context.finding(
                    key,
                    "delegable_to",
                    _(
                        "Slots are handed to the offering's team only on a step "
                        "with a contribution per requested offering."
                    ),
                    [_ref("step", "delegable_to", key)],
                )
            )
        elif target == DelegationTargets.PROPOSAL_ROLE:
            role_key = wd._role_key(f"{wd.ROLE_PREFIX}{parameter}")
            if per_offering:
                findings.append(
                    context.finding(
                        key,
                        "delegable_to",
                        _(
                            "A per-offering step hands its slots to the offering's "
                            "team, not to an evaluator role."
                        ),
                        [_ref("step", "delegable_to", key)],
                    )
                )
                continue
            problem = _holdable(context, role_key, step)
            if problem is not None and problem[0] == ERROR:
                findings.append(
                    context.finding(
                        key,
                        "delegable_to",
                        problem[1],
                        [_ref("step", "delegable_to", key), *problem[2]],
                    )
                )
    return findings


# -- the order steps run in ---------------------------------------------------------


@rule("condition_bad_reference", ERROR, gettext_lazy("Invalid run condition"))
def condition_bad_reference(context):
    findings = []
    for step in context.steps:
        condition = step["run_condition"]
        if not condition or not step["enabled"]:
            continue
        key = step["key"]
        because = [_ref("step", "run_condition", key)]
        if step["is_allocation_decision"]:
            findings.append(
                context.finding(
                    key,
                    "run_condition",
                    _(
                        "The allocation decision runs on every proposal; it "
                        "cannot have a run condition."
                    ),
                    because,
                )
            )
            continue
        source = context.by_key.get(condition["step"])
        if source is None:
            findings.append(
                context.finding(
                    key,
                    "run_condition",
                    _(
                        "Step '%(step)s' runs on the outcome of step '%(source)s', "
                        "which the call does not have."
                    )
                    % {"step": step["name"], "source": condition["step"]},
                    because,
                )
            )
            continue
        if source["stage"] >= step["stage"]:
            findings.append(
                context.finding(
                    key,
                    "run_condition",
                    _(
                        "Step '%(step)s' runs on the outcome of step '%(source)s', "
                        "which does not end before it."
                    )
                    % {"step": step["name"], "source": source["name"]},
                    because,
                )
            )
            continue
        if condition.get("score_spread_above") is not None:
            if source["contributors"]["source"] == ContributorSources.NONE:
                findings.append(
                    context.finding(
                        key,
                        "run_condition",
                        _(
                            "Step '%(step)s' runs on how far apart the scores "
                            "of step '%(source)s' lie, which has no "
                            "contributors to score the proposal."
                        )
                        % {"step": step["name"], "source": source["name"]},
                        [*because, _ref("step", "contributor_source", source["key"])],
                    )
                )
            continue
        if condition.get("tracks"):
            tracks = evaluation_tracks.names(source["evaluation_tracks"])
            unknown = [t for t in condition["tracks"] if t not in tracks]
            if unknown:
                findings.append(
                    context.finding(
                        key,
                        "run_condition",
                        _(
                            "Step '%(step)s' runs on the evaluation tracks "
                            "%(tracks)s, which step '%(source)s' does not assign."
                        )
                        % {
                            "step": step["name"],
                            "tracks": ", ".join(unknown),
                            "source": source["name"],
                        },
                        [*because, _ref("step", "evaluation_tracks", source["key"])],
                    )
                )
            continue
        known = context.condition_outcomes(source)
        unknown = [o for o in condition["outcomes"] if o not in known]
        if unknown:
            findings.append(
                context.finding(
                    key,
                    "run_condition",
                    _(
                        "Step '%(source)s' cannot end with %(unknown)s; use one "
                        "of %(known)s."
                    )
                    % {
                        "source": source["name"],
                        "unknown": ", ".join(unknown),
                        "known": ", ".join(known),
                    },
                    because,
                )
            )
    return findings


@rule(
    "condition_scores_cannot_diverge",
    WARNING,
    gettext_lazy("Score condition never met"),
)
def condition_scores_cannot_diverge(context):
    """A step running on how far apart an earlier step's scores lie needs
    that step to collect two scores at least: with one, it never runs."""
    findings = []
    for step in context.enabled:
        condition = step["run_condition"] or {}
        if condition.get("score_spread_above") is None:
            continue
        source = context.by_key.get(condition.get("step"))
        if source is None:
            continue
        contributors = source["contributors"]
        if contributors["source"] == ContributorSources.NONE:
            continue
        if contributors["max"] is not None and contributors["max"] < 2:
            findings.append(
                context.finding(
                    step["key"],
                    "run_condition",
                    _(
                        "Step '%(step)s' runs only when the scores of step "
                        "'%(source)s' lie more than %(points)s points apart, "
                        "and that step takes at most one contribution: it "
                        "never runs."
                    )
                    % {
                        "step": step["name"],
                        "source": source["name"],
                        "points": condition["score_spread_above"],
                    },
                    [
                        _ref("step", "run_condition", step["key"]),
                        _ref("step", "max_contributions", source["key"]),
                    ],
                )
            )
    return findings


@rule(
    "evaluation_track_unused",
    WARNING,
    gettext_lazy("Evaluation tracks change nothing"),
)
def evaluation_track_unused(context):
    """Tracks no step runs on send every proposal down the same path. They
    still matter when their priorities differ: those order the proposals."""
    findings = []
    for step in context.enabled:
        if not step["evaluation_tracks"]:
            continue
        if evaluation_tracks.priorities_differ(step["evaluation_tracks"]):
            continue
        if any(
            (later["run_condition"] or {}).get("step") == step["key"]
            and later["run_condition"].get("tracks")
            for later in context.enabled
        ):
            continue
        findings.append(
            context.finding(
                step["key"],
                "evaluation_tracks",
                _(
                    "Step '%(step)s' assigns evaluation tracks, and no later "
                    "step runs on some of them only: every proposal takes the "
                    "same path."
                )
                % {"step": step["name"]},
                [_ref("step", "evaluation_tracks", step["key"])],
            )
        )
    return findings


@rule("condition_unreachable", ERROR, gettext_lazy("Conditional step never runs"))
def condition_unreachable(context):
    findings = []
    for step in context.enabled:
        condition = step["run_condition"]
        source = context.by_key.get((condition or {}).get("step"))
        if not condition or source is None or source["stage"] >= step["stage"]:
            continue
        key = step["key"]
        tracks = condition.get("tracks")
        if tracks and not source["enabled"]:
            # Nobody picks a track then: every proposal is on the default.
            default = evaluation_tracks.default_key(source["evaluation_tracks"])
            if default and default not in tracks:
                findings.append(
                    context.finding(
                        key,
                        "run_condition",
                        _(
                            "Step '%(step)s' does not run on the default "
                            "evaluation track, and step '%(source)s', which "
                            "assigns the others, is disabled: it never runs."
                        )
                        % {"step": step["name"], "source": source["name"]},
                        [_ref("step", "run_condition", key)],
                    )
                )
            continue
        outcomes = set(condition["outcomes"])
        if not outcomes:
            continue
        because = [
            _ref("step", "run_condition", key),
            _ref("step", "on_negative", source["key"]),
        ]
        if not source["enabled"]:
            findings.append(
                context.finding(
                    key,
                    "run_condition",
                    _(
                        "Step '%(step)s' runs on the outcome of step '%(source)s', "
                        "which is disabled: it never runs."
                    )
                    % {"step": step["name"], "source": source["name"]},
                    [_ref("step", "run_condition", key)],
                )
            )
            continue
        negative = {
            o["value"] for o in source["outcomes"] if o["polarity"] == "negative"
        }
        contribution = set(
            contribution_outcomes_for_step(
                source["outcome_set"],
                source.get("allows_conditional_acceptance", True),
            )
        )
        if (
            context.ends_negatively(source)
            and outcomes <= negative
            and not outcomes & contribution
        ):
            findings.append(
                context.finding(
                    key,
                    "run_condition",
                    _(
                        "Step '%(step)s' runs only when step '%(source)s' ends "
                        "with %(outcomes)s, which ends the proposal there: it "
                        "never runs."
                    )
                    % {
                        "step": step["name"],
                        "source": source["name"],
                        "outcomes": ", ".join(sorted(outcomes)),
                    },
                    because,
                )
            )
    return findings


@rule("input_not_earlier", ERROR, gettext_lazy("Input is not an earlier step"))
def input_not_earlier(context):
    findings = []
    for step in context.enabled:
        key = step["key"]
        for input_key in step["input_steps"]:
            source = context.by_key.get(input_key)
            if source is None:
                message = _(
                    "Step '%(step)s' reads step '%(input)s', which the call does not have."
                )
            elif source["stage"] == step["stage"]:
                message = _(
                    "Step '%(step)s' reads step '%(input)s', which runs alongside "
                    "it; a step reads only earlier stages."
                )
            elif source["stage"] > step["stage"]:
                message = _(
                    "Step '%(step)s' reads step '%(input)s', which comes after "
                    "it; only earlier steps can be read."
                )
            else:
                continue
            findings.append(
                context.finding(
                    key,
                    "input_steps",
                    message
                    % {
                        "step": step["name"],
                        "input": source["name"] if source else input_key,
                    },
                    [_ref("step", "input_steps", key, detail=input_key)],
                )
            )
    return findings


@rule(
    "approving_step_off",
    ERROR,
    gettext_lazy("Contribution approved by a step that does not run"),
)
def approving_step_off(context):
    """A step whose contribution the contributors of another step approve,
    which the call does not have, does not read, or has switched off: nobody
    would be asked."""
    findings = []
    for step in context.enabled:
        approving_key = step["approved_by_step"]
        if not approving_key:
            continue
        source = context.by_key.get(approving_key)
        if (
            source is not None
            and source["enabled"]
            and (approving_key in step["input_steps"])
        ):
            continue
        findings.append(
            context.finding(
                step["key"],
                "approved_by_step",
                _(
                    "The contribution of step '%(step)s' is to be approved by "
                    "the contributors of step '%(approving)s', which is off, or "
                    "is not among the steps it reads: nobody would be asked."
                )
                % {
                    "step": step["name"],
                    "approving": source["name"] if source else approving_key,
                },
                [_ref("step", "approved_by_step", step["key"], detail=approving_key)],
            )
        )
    return findings


@rule(
    "applicant_input_at_results",
    WARNING,
    gettext_lazy("Applicant reads a step shown at results publication"),
)
def applicant_input_at_results(context):
    """An applicant step reading a step whose outcome the applicant learns
    only at results publication (``applicant_visibility_timing``): the
    timing holds for its outputs too, so the applicant reads that input as
    still under evaluation when they act on it."""
    findings = []
    for step in context.enabled:
        if (
            step["kind"] != StepKinds.APPLICANT_ACTION
            and step["completer"] != ResponsibleRoles.APPLICANT
        ):
            continue
        for input_key in step["input_steps"]:
            source = context.by_key.get(input_key)
            if (
                source is None
                or source["applicant"]["visibility_timing"]
                != ApplicantVisibilityTimings.AT_RESULTS_PUBLICATION
            ):
                continue
            findings.append(
                context.finding(
                    step["key"],
                    "input_steps",
                    _(
                        "Applicant step '%(step)s' reads step '%(input)s', which "
                        "is shown to the applicant at results publication: the "
                        "applicant won't read it until the results are "
                        "published. Show '%(input)s' on completion if the "
                        "applicant is to answer it."
                    )
                    % {"step": step["name"], "input": source["name"]},
                    [
                        _ref("step", "input_steps", step["key"], detail=input_key),
                        _ref("step", "applicant_visibility_timing", input_key),
                    ],
                )
            )
    return findings


@rule("stage_forbidden_member", ERROR, gettext_lazy("Step must run alone"))
def stage_forbidden_member(context):
    stages = {}
    for step in context.enabled:
        stages.setdefault(step["stage"], []).append(step)
    findings = []
    for members in stages.values():
        if len(members) < 2:
            continue
        for step in members:
            if step["is_allocation_decision"]:
                message = _(
                    "The allocation decision '%s' runs alone, not alongside "
                    "another step."
                )
            elif step["kind"] == StepKinds.APPLICANT_ACTION:
                message = _(
                    "The applicant step '%s' runs alone, not alongside another step."
                )
            else:
                continue
            findings.append(
                context.finding(
                    step["key"],
                    "parallel_with_previous",
                    message % step["name"],
                    [_ref("step", "parallel_with_previous", step["key"])],
                )
            )
    return findings


# -- notifications ---------------------------------------------------------------

# Notification flags of the description as findings: the rule codes, and the
# flags that mean a rule can never reach anyone.
FLAG_CODES = {
    "missing": "notification_missing",
    "duplicate": "notification_duplicate",
    "leak_risk": "notification_leak_risk",
    "unreachable": "notification_resolves_to_nobody",
}
# The flag codes no rule registers, by name.
FLAG_TITLES = {
    "notification_missing": gettext_lazy("Nobody is told"),
    "notification_duplicate": gettext_lazy("Told twice"),
    "notification_leak_risk": gettext_lazy("May tell the applicant too much"),
}
NEVER_REACHED_FLAGS = frozenset({"role_without_lead"})


@rule("notification_resolves_to_nobody", ERROR, gettext_lazy("Reaches nobody"))
def notification_flags(context):
    findings = []
    for flag in context.description["notifications"]["flags"]:
        step = context.by_key.get(flag["step"])
        if step is not None and not step["enabled"]:
            continue
        severity = flag["severity"]
        if flag["code"] in NEVER_REACHED_FLAGS:
            severity = ERROR
        findings.append(
            context.finding(
                flag["step"],
                "notification_rules",
                flag["message"],
                [
                    *flag["because"],
                    _ref("rule", "flag", flag["step"], detail=flag["code"]),
                    # Two rules of one step can raise the same flag; the
                    # event each reacts to tells their findings apart.
                    *(
                        [_ref("rule", "trigger", flag["step"], detail=flag["trigger"])]
                        if flag.get("trigger")
                        else []
                    ),
                ],
                severity=severity,
                code=FLAG_CODES.get(flag["kind"], "notification_missing"),
            )
        )
    for step in context.enabled:
        for notification in step["notifications"]:
            role_key = notification["proposal_role"]
            if notification["enabled"] and role_key and context.role(role_key) is None:
                findings.append(
                    context.finding(
                        step["key"],
                        "notification_rules",
                        _(
                            "A notification rule tells the holders of '%s', which "
                            "is not one of the call's evaluator roles."
                        )
                        % role_key,
                        [_ref("rule", "proposal_role", step["key"])],
                    )
                )
    return findings


# -- the schedule ---------------------------------------------------------------


@rule(
    "durations_exceed_decision_date",
    WARNING,
    gettext_lazy("Steps outlast the decision date"),
)
def durations_exceed_decision_date(context):
    """The longest path from evaluation to the decision -- a stage counts as
    its longest step, a conditional step as taken -- against the time to
    decision: on a call each round's own schedule, elsewhere the durations
    as calendar days."""
    decision = next((s for s in context.enabled if s["is_allocation_decision"]), None)
    if decision is None:
        return []
    if context.call is not None and context.description["call"]["rounds"]:
        return _rounds_past_decision_date(context, decision)
    return _durations_past_target(context, decision)


def _rounds_past_decision_date(context, decision):
    """The call's rounds whose schedule (``round_schedule``) has the decision
    due after the round's decision date."""
    call = context.call
    calendar = WorkingCalendar.for_call(call)
    steps = round_schedule.evaluation_steps(call)
    described = {r["uuid"]: r for r in context.description["call"]["rounds"]}
    findings = []
    # Numbered in the order the description lists them.
    rounds = call.round_set.order_by("start_time", "id").prefetch_related("steps")
    for number, call_round in enumerate(rounds, start=1):
        schedule = round_schedule.schedule(
            call_round, calendar=calendar, steps=steps, details=False
        )
        limit, source = schedule["decision_date"], schedule["decision_date_source"]
        if limit is None:
            # The schedule knows no decision date for a round with only a
            # review duration, or an open-ended one with only a target.
            entry = described[call_round.uuid.hex]
            days = entry["time_to_decision_days"]
            if days is None:
                continue
            counted_from = call_round.cutoff_time or schedule["anchor"]
            limit = counted_from + datetime.timedelta(days=days)
            source = entry["time_to_decision_source"]
        planned = next(
            (p for p in schedule["steps"] if p["call_step"].key == decision["key"]),
            None,
        )
        if planned is None:
            continue
        # A decision without a duration is due when the steps before it end.
        due = planned["due_at"] or next(
            s["end"] for s in schedule["stages"] if s["stage"] == planned["stage"]
        )
        if due <= limit:
            continue
        path = _path_to_decision(schedule, planned)
        due_text, limit_text = _two_dates(calendar, due, limit)
        message = (
            _(
                "In round %(round)s the decision is due %(due)s, after the "
                "round's decision date, %(limit)s: %(path)s."
            )
            if path
            else _(
                "In round %(round)s the decision is due %(due)s, after the "
                "round's decision date, %(limit)s."
            )
        )
        findings.append(
            context.finding(
                decision["key"],
                "duration_in_days",
                message
                % {
                    "round": number,
                    "due": due_text,
                    "limit": limit_text,
                    "path": " → ".join(_planned_length(calendar, p) for p in path),
                },
                [_ref("call", source)]
                + [
                    _ref("step", "duration_in_days", p["call_step"].key)
                    for p in path
                    if p["source"] != ScheduleSources.FIXED
                ],
            )
        )
    return findings


def _path_to_decision(schedule, decision):
    """The steps of a round's schedule that set when ``decision`` is due:
    the longest of each stage before it and itself, from the last fixed date
    on, since nothing before a fixed date moves it."""
    path, clock = [], schedule["anchor"]
    for planned in schedule["steps"]:
        if planned is not decision and not (
            planned["critical"] and planned["stage"] < decision["stage"]
        ):
            continue
        due = planned["due_at"]
        # A step fixed before the stages ahead of it end holds nothing up.
        if due is None or (planned is not decision and due < clock):
            continue
        if planned["source"] == ScheduleSources.FIXED:
            path = []
        path.append(planned)
        clock = due
    return path


def _two_dates(calendar, first, second):
    """Both moments as dates of the calendar's timezone, with the time when
    they fall on the same day."""
    same_day = calendar.local_date(first) == calendar.local_date(second)
    pattern = "j F Y, H:i" if same_day else "j F Y"
    return tuple(
        formats.date_format(moment.astimezone(calendar.tz), pattern)
        for moment in (first, second)
    )


def _planned_length(calendar, planned):
    """A step of a round's schedule with what sets its due date."""
    name = planned["call_step"].name
    if planned["source"] == ScheduleSources.FIXED:
        date = formats.date_format(calendar.local_date(planned["due_at"]), "j F Y")
        return _("%(step)s (fixed: %(date)s)") % {"step": name, "date": date}
    days = planned["duration_in_days"]
    text = (
        ngettext(
            "%(step)s (%(days)s working day)", "%(step)s (%(days)s working days)", days
        )
        if calendar.enabled
        else ngettext("%(step)s (%(days)s day)", "%(step)s (%(days)s days)", days)
    )
    return text % {"step": name, "days": days}


def _durations_past_target(context, decision):
    """The durations as calendar days against the time to decision, for a
    document or a call without rounds, which have no schedule to read."""
    stages = context.description["schedule"]["stages"]
    path, days = [], 0
    for stage in stages:
        if stage["stage"] > decision["stage"]:
            break
        days = stage["end_day"]
        longest = max(
            (context.by_key[k] for k in stage["steps"]),
            key=lambda s: s["duration_in_days"] or 0,
        )
        if longest["duration_in_days"]:
            path.append(f"{longest['name']} ({longest['duration_in_days']})")
    rounds = context.description["call"]["rounds"]
    targets = [
        (index, r["time_to_decision_days"], r["time_to_decision_source"])
        for index, r in enumerate(rounds)
        if r["time_to_decision_days"] is not None
    ]
    target = context.description["call"]["target_decision_days"]
    if not rounds and target is not None:
        targets = [(None, target, "target_decision_days")]
    findings = []
    for index, limit, source in targets:
        if days <= limit:
            continue
        where = _("round %s") % (index + 1) if index is not None else _("the call")
        findings.append(
            context.finding(
                decision["key"],
                "duration_in_days",
                _(
                    "The steps up to the decision take %(days)s calendar days, and "
                    "%(where)s allows %(limit)s from cut-off to decision: %(path)s."
                )
                % {
                    "days": days,
                    "where": where,
                    "limit": limit,
                    "path": " → ".join(path),
                },
                [_ref("call", source)]
                + [
                    _ref("step", "duration_in_days", k)
                    for k in _path_keys(context, decision)
                ],
            )
        )
    return findings


def _path_keys(context, decision):
    keys = []
    for stage in context.description["schedule"]["stages"]:
        if stage["stage"] > decision["stage"]:
            break
        longest = max(
            (context.by_key[k] for k in stage["steps"]),
            key=lambda s: s["duration_in_days"] or 0,
        )
        if longest["duration_in_days"]:
            keys.append(longest["key"])
    return keys


@rule("step_without_duration", WARNING, gettext_lazy("No duration"))
def step_without_duration(context):
    return [
        context.finding(
            s["key"],
            "duration_in_days",
            _("The step has no duration: it has no deadline and never lapses."),
            [_ref("step", "duration_in_days", s["key"])],
        )
        for s in context.enabled
        if s["kind"] != StepKinds.APPLICANT_ACTION
        and not s["decides_automatically"]
        and not s["duration_in_days"]
    ]


@rule("open_round_without_target", INFO, gettext_lazy("Open round without a target"))
def open_round_without_target(context):
    call = context.description["call"]
    if call["target_decision_days"] is not None:
        return []
    if any(r["open_ended"] for r in call["rounds"]):
        return [
            context.finding(
                None,
                "target_decision_days",
                _(
                    "A round has no cut-off, so its time to decision is unknown: "
                    "set the call's target days to decision to check the steps' "
                    "durations against it."
                ),
                [_ref("call", "target_decision_days")],
            )
        ]


# -- outcomes and what reads them ------------------------------------------------


@rule(
    "automatic_decision_without_inputs",
    WARNING,
    gettext_lazy("Automatic decision without inputs"),
)
def automatic_decision_without_inputs(context):
    """The automatic decision is taken on a proposal that passed a step that
    could have rejected it. When every such step runs only on some proposals,
    the others reach the decision with nothing to pass it on, and it is left
    to the call managers."""
    for step in context.enabled:
        if not (step["is_allocation_decision"] and step["decides_automatically"]):
            continue
        if _relies_on_provider_fulfilment(step):
            # Taken without an earlier step: the provider fulfils each order.
            continue
        gates = [
            s
            for s in context.enabled
            if (s["order"] or 0) < (step["order"] or 0) and context.ends_negatively(s)
        ]
        if gates and all(g["run_condition"] for g in gates):
            return [
                context.finding(
                    step["key"],
                    "decides_automatically",
                    _(
                        "Every step before the automatic decision that could "
                        "reject a proposal runs only on some proposals; for the "
                        "others the decision is left to the call managers."
                    ),
                    [_ref("step", "decides_automatically", step["key"])]
                    + [_ref("step", "run_condition", g["key"]) for g in gates],
                )
            ]
    return []


@rule(
    "negative_continues_on_gate",
    WARNING,
    gettext_lazy("Negative outcome changes nothing"),
)
def negative_continues_on_gate(context):
    findings = []
    for step in context.enabled:
        if step["on_negative"] != OnNegativeOutcomes.CONTINUE:
            continue
        key = step["key"]
        read = any(
            key in later["input_steps"]
            or (later["run_condition"] or {}).get("step") == key
            for later in context.enabled
            if later["stage"] > step["stage"]
        )
        if step["min_score_threshold"] is not None:
            message = _(
                "The step has a score threshold, and a proposal below it goes on "
                "to the next step anyway."
            )
        elif not read:
            message = _(
                "A negative outcome lets the proposal go on, and no later step "
                "reads this step or runs on its outcome: the outcome changes "
                "nothing."
            )
        else:
            continue
        findings.append(
            context.finding(
                key, "on_negative", message, [_ref("step", "on_negative", key)]
            )
        )
    return findings


@rule(
    "blind_review_identity_exposed",
    WARNING,
    gettext_lazy("Blind review exposes reviewers"),
)
def blind_review_identity_exposed(context):
    if not context.description["call"]["settings"].get(
        "reviewer_identity_visible_to_submitters"
    ):
        return []
    return [
        context.finding(
            s["key"],
            "blind_review",
            _(
                "The review is blind, and its report is released to the "
                "applicant while the call shows applicants who reviewed them."
            ),
            [
                _ref("step", "blind_review", s["key"]),
                _ref("step", "release_to_applicant", s["key"]),
                _ref("call", "reviewer_identity_visible_to_submitters"),
            ],
        )
        for s in context.enabled
        if s["blind_review"] and s["release_to_applicant"]
    ]


# -- step discussions ------------------------------------------------------------

DISCUSSION = "has_discussion"


def _discussed(context):
    return [s for s in context.enabled if context.raw[s["key"]].get(DISCUSSION)]


@rule(
    "discussion_not_allowed",
    ERROR,
    gettext_lazy("Discussion not allowed on the step"),
)
def discussion_not_allowed(context):
    findings = []
    for step in _discussed(context):
        key = step["key"]
        because = [_ref("step", DISCUSSION, key)]
        if step["kind"] == StepKinds.APPLICANT_ACTION:
            findings.append(
                context.finding(
                    key,
                    DISCUSSION,
                    _(
                        "An applicant step has no discussion: discussions are "
                        "for the people evaluating the proposal."
                    ),
                    [*because, _ref("step", "kind", key)],
                )
            )
        elif step["blind_review"]:
            findings.append(
                context.finding(
                    key,
                    DISCUSSION,
                    _(
                        "The step is blind, and its discussion would show its "
                        "evaluators who the others are."
                    ),
                    [*because, _ref("step", "blind_review", key)],
                )
            )
        elif offering_team := _offering_team_field(context.raw[key]):
            findings.append(
                context.finding(
                    key,
                    DISCUSSION,
                    _(
                        "The step is done by the teams of the requested "
                        "offerings, and its discussion would put the teams of "
                        "every offering a proposal requests in one room."
                    ),
                    [*because, _ref("step", offering_team, key)],
                )
            )
    return findings


def _offering_team_field(raw):
    """The field that has a step done by the requested offerings' teams
    (``CallWorkflowStep.draws_on_offering_teams``), or None."""
    if raw.get("per_requested_offering"):
        return "per_requested_offering"
    if raw.get("contributor_source") == ContributorSources.REQUESTED_OFFERING_TEAM:
        return "contributor_source"
    if raw.get("completer") == ResponsibleRoles.OFFERING_MANAGER:
        return "completer"
    return None


@rule(
    "discussion_without_matrix",
    WARNING,
    gettext_lazy("Discussion without Matrix chat"),
)
def discussion_without_matrix(context):
    discussed = _discussed(context)
    # Read the portal's settings only for a workflow that needs them.
    if not discussed or matrix_client.is_enabled():
        return []
    return [
        context.finding(
            step["key"],
            DISCUSSION,
            _(
                "Matrix chat is disabled on this portal, so the step's "
                "discussion does not open."
            ),
            [_ref("step", DISCUSSION, step["key"])],
        )
        for step in discussed
    ]


@rule("empty_reviewer_pool", WARNING, gettext_lazy("No reviewers"), live=True)
def empty_reviewer_pool(context):
    uses = [
        s
        for s in context.enabled
        if s["contributors"]["source"] == ContributorSources.ASSIGNED_REVIEWERS
    ]
    if not uses or context.holders(WorkflowActors.REVIEWER):
        return []
    if models.CallReviewerPool.objects.filter(call=context.call).exists():
        return []
    return [
        context.finding(
            s["key"],
            "contributor_source",
            _(
                "The step's contributors are the assigned reviewers, and the "
                "call has no reviewers and an empty reviewer pool."
            ),
            [
                _ref("step", "contributor_source", s["key"]),
                _ref("call", CALL_REVIEWER_POOL),
            ],
        )
        for s in uses
    ]


# -- minimums a proposal cannot meet ----------------------------------------------


def _reads_proposal_reviews(step):
    """Whether the step's gates count the proposal's reviews rather than
    work of its own (``contributions.gate_work``)."""
    return step["contributors"]["source"] == ContributorSources.NONE


def _review_steps_before(context, step):
    """Earlier enabled steps whose assigned reviewers write the proposal's
    reviews: the only work a step without contributors counts."""
    return [
        s
        for s in context.earlier(step)
        if s["contributors"]["source"] == ContributorSources.ASSIGNED_REVIEWERS
    ]


@rule(
    "applicant_completes_evaluation",
    ERROR,
    gettext_lazy("Applicant evaluates own proposal"),
)
def applicant_completes_evaluation(context):
    return [
        context.finding(
            step["key"],
            "completer",
            _(
                "The applicant completes this step, and it is not an applicant "
                "action: they would assess or decide on their own proposal."
            ),
            [_ref("step", "completer", step["key"])],
        )
        for step in context.enabled
        if step["completer"] == ResponsibleRoles.APPLICANT
        and step["kind"] != StepKinds.APPLICANT_ACTION
    ]


@rule("minimum_without_reviews", WARNING, gettext_lazy("Not enough reviews collected"))
def minimum_without_reviews(context):
    """A step without contributors that needs reviews counts the
    proposal's: with no review step before it, only reviews a call manager
    adds by hand can ever complete it."""
    findings = []
    for step in context.enabled:
        minimum = step["contributors"]["min"]
        if not minimum or not _reads_proposal_reviews(step):
            continue
        review_steps = _review_steps_before(context, step)
        if not review_steps:
            findings.append(
                context.finding(
                    step["key"],
                    "min_contributions",
                    _(
                        "The step needs %(min)s reviews of the proposal, and no "
                        "earlier step collects reviews from assigned reviewers: "
                        "it completes only once a call manager adds them by hand."
                    )
                    % {"min": minimum},
                    [_ref("step", "min_contributions", step["key"])],
                )
            )
            continue
        minimums = [s["contributors"]["min"] for s in review_steps]
        if all(minimums) and minimum > sum(minimums):
            findings.append(
                context.finding(
                    step["key"],
                    "min_contributions",
                    _(
                        "The step needs %(min)s reviews of the proposal, and the "
                        "review steps before it ask for %(asked)s: a proposal "
                        "with only those waits for more reviewers."
                    )
                    % {"min": minimum, "asked": sum(minimums)},
                    [
                        _ref("step", "min_contributions", step["key"]),
                        *(
                            _ref("step", "min_contributions", s["key"])
                            for s in review_steps
                        ),
                    ],
                )
            )
    return findings


@rule("per_offering_minimum", WARNING, gettext_lazy("Per-offering minimum unreachable"))
def per_offering_minimum(context):
    """A step assessed per requested offering has one slot per offering a
    proposal requests: a minimum above that number is never met."""
    findings = []
    for step in context.enabled:
        contributors = step["contributors"]
        minimum = contributors["min"]
        if not contributors["per_requested_offering"] or not minimum or minimum < 2:
            continue
        because = [_ref("step", "min_contributions", step["key"])]
        offerings = context.live.requested_offerings if context.live else None
        if offerings is not None and minimum > offerings:
            findings.append(
                context.finding(
                    step["key"],
                    "min_contributions",
                    _(
                        "The step needs %(min)s contributions, one per requested "
                        "offering, and the call offers %(offerings)s: no "
                        "proposal can complete it."
                    )
                    % {"min": minimum, "offerings": offerings},
                    [*because, _ref("call", CALL_OFFERINGS)],
                    severity=ERROR,
                )
            )
            continue
        findings.append(
            context.finding(
                step["key"],
                "min_contributions",
                _(
                    "The step needs %(min)s contributions, one per requested "
                    "offering: a proposal requesting fewer offerings cannot "
                    "complete it."
                )
                % {"min": minimum},
                because,
            )
        )
    return findings


@rule(
    "score_gate_without_scores", ERROR, gettext_lazy("Score threshold with no scores")
)
def score_gate_without_scores(context):
    """A score threshold on a step without contributors reads its input
    steps' scores or the proposal's reviews (``contributions.gate_score``):
    with neither, every proposal scores nothing and stops there."""
    findings = []
    for step in context.enabled:
        if step["min_score_threshold"] is None or not _reads_proposal_reviews(step):
            continue
        scored_inputs = [
            key
            for key in step["input_steps"]
            if (source := context.by_key.get(key))
            and source["enabled"]
            and source["contributors"]["source"] != ContributorSources.NONE
        ]
        if scored_inputs or _review_steps_before(context, step):
            continue
        findings.append(
            context.finding(
                step["key"],
                "min_score_threshold",
                _(
                    "The step needs a score of %(threshold)s, and nothing before "
                    "it scores the proposal: no enabled input step has "
                    "contributors, and no earlier step collects reviews. Every "
                    "proposal would stop here."
                )
                % {"threshold": step["min_score_threshold"]},
                [
                    _ref("step", "min_score_threshold", step["key"]),
                    _ref("step", "input_steps", step["key"]),
                ],
            )
        )
    return findings


def _review_scale(context):
    return review_scale.ReviewScale.from_values(context.description["call"]["settings"])


def _step_form_questions(context, step):
    """The questions of the form ``step``'s contributors answer, as the
    document gives them; None when it does not carry the form. Without
    contributors or a form, none."""
    if step["contributors"]["source"] == ContributorSources.NONE:
        return []
    if step["checklist"] is None:
        return []
    for form in context.document.get("checklists") or []:
        if isinstance(form, dict) and form.get("name") == step["checklist"]["name"]:
            return [q for q in form.get("questions") or [] if isinstance(q, dict)]
    return None


def _is_scoring_rating(question):
    """Whether a rating ``question`` of a form scores the proposal: one of a
    repeating group does not."""
    return (
        question.get("question_type") == QuestionTypes.RATING
        and question.get("parent") is None
    )


def _form_takes_call_scale(context, step):
    """Whether the rating questions of ``step``'s form that set no range of
    their own take the call's scale (``review_scale.takes_call_scale``)."""
    # The document names the form's type on the step as it was written.
    ref = context.raw[step["key"]].get("checklist")
    return (
        isinstance(ref, dict)
        and ref.get("checklist_type") == ChecklistTypes.WORKFLOW_STEP
    )


def _own_scale_ratings(context, step):
    """The rating questions of ``step``'s form that score the proposal on a
    range other than the call's scale (``contributions.step_score``), by
    description; None when the document does not carry the form, which may
    have some.

    A rating question of a workflow step's form that sets no range of its
    own takes the call's scale; one that sets the call's scale is on it too."""
    questions = _step_form_questions(context, step)
    if questions is None:
        return None
    scale = _review_scale(context)
    takes_call_scale = _form_takes_call_scale(context, step)
    return [
        question.get("description") or ""
        for question in questions
        if _is_scoring_rating(question)
        and not _on_scale(question, scale, takes_call_scale)
    ]


def _takes_reviews(step):
    return step["contributors"]["source"] == ContributorSources.ASSIGNED_REVIEWERS


def _highest_step_score(context, step):
    """The highest score ``step``'s own work can give, a ``Decimal``: of its
    reviews, else of the rating questions of its form
    (``contributions.step_max_score``). None when the document does not say,
    zero when nothing scores."""
    scale = _review_scale(context)
    if _takes_reviews(step):
        return scale.total_max(step["criteria"])
    questions = _step_form_questions(context, step)
    if questions is None:
        return None
    takes_call_scale = _form_takes_call_scale(context, step)
    highest = []
    for question in filter(_is_scoring_rating, questions):
        own = [question.get(field) for field in review_scale.QUESTION_FIELDS]
        value = scale.max if takes_call_scale and own == [None] * 3 else own[1]
        if value is None:
            return None
        highest.append(Decimal(str(value)))
    if not highest:
        return Decimal(0)
    return sum(highest) if scale.sums else max(highest)


def _summed_criteria(context, steps):
    """The most criteria a review given in one of ``steps`` has."""
    return max((step["criteria"] for step in steps), default=0)


def _on_scale(question, scale, takes_call_scale):
    """Whether the answers to a rating ``question`` of a call's document
    are points of the call's ``scale``."""
    own = [question.get(field) for field in review_scale.QUESTION_FIELDS]
    if all(value is None for value in own):
        return takes_call_scale
    low, high, step = own
    if low is None or high is None:
        return False
    try:
        # A rating without a step takes whole points.
        return review_scale.ReviewScale(low, high, step or Decimal(1)).same_points(
            scale
        )
    except ArithmeticError:
        return False


def _may_score_by_ratings(context, step):
    """Whether ``step``'s contributions may score the proposal with rating
    questions of its form beyond what a review scores: on a range other than
    the call's scale or, where the call adds them up, any."""
    if _review_scale(context).sums:
        questions = _step_form_questions(context, step)
        return questions is None or any(map(_is_scoring_rating, questions))
    return _own_scale_ratings(context, step) != []


def _gate_may_read_ratings(context, step):
    """Whether ``step``'s score threshold may be checked against rating
    answers: a step without work of its own reads its input steps' scores
    first (``contributions.gate_score``)."""
    return _reads_proposal_reviews(step) and any(
        (source := context.by_key.get(key))
        and source["enabled"]
        and _may_score_by_ratings(context, source)
        for key in step["input_steps"]
    )


@rule(
    "score_threshold_above_scale",
    ERROR,
    gettext_lazy("Score threshold above the scale"),
)
def score_threshold_above_scale(context):
    """A score threshold above the highest score of the call's scale is
    never reached: every proposal stops at the step. On a call that sums its
    criteria, the highest score is that of the review with the most."""
    scale = _review_scale(context)

    def highest(step):
        reviews = (
            _review_steps_before(context, step)
            if _reads_proposal_reviews(step)
            else [step]
        )
        return scale.total_max(_summed_criteria(context, reviews))

    return [
        context.finding(
            step["key"],
            "min_score_threshold",
            _(
                "The step needs a score of %(threshold)s, and the call's scores "
                "go up to %(max)s. Every proposal would stop here."
            )
            % {
                "threshold": review_scale.display(step["min_score_threshold"]),
                "max": review_scale.display(highest(step)),
            },
            [
                _ref("step", "min_score_threshold", step["key"]),
                _ref("call", "review_score_max"),
            ],
        )
        for step in context.enabled
        if step["min_score_threshold"] is not None
        and Decimal(str(step["min_score_threshold"])) > highest(step)
        and not _gate_may_read_ratings(context, step)
    ]


@rule(
    "score_spread_beyond_scale",
    WARNING,
    gettext_lazy("Score condition beyond the scale"),
)
def score_spread_beyond_scale(context):
    """Two scores of the call's scale lie at most its range apart: a step
    running only on a wider spread never runs."""
    scale = _review_scale(context)
    findings = []
    for step in context.enabled:
        condition = step["run_condition"] or {}
        spread = condition.get("score_spread_above")
        source = context.by_key.get(condition.get("step"))
        widest = scale.total_range(source["criteria"] if source else 0)
        if spread is None or Decimal(str(spread)) < widest:
            continue
        # A contribution without a review is scored by its form's ratings
        # (``contributions.contribution_scores``), whose range may be wider.
        if source is not None and _may_score_by_ratings(context, source):
            continue
        findings.append(
            context.finding(
                step["key"],
                "run_condition",
                _(
                    "Step '%(step)s' runs only when scores lie more than "
                    "%(points)s points apart, and the call's scores lie at most "
                    "%(range)s points apart: it never runs."
                )
                % {
                    "step": step["name"],
                    "points": review_scale.display(spread),
                    "range": review_scale.display(widest),
                },
                [
                    _ref("step", "run_condition", step["key"]),
                    _ref("call", "review_score_min"),
                    _ref("call", "review_score_max"),
                ],
            )
        )
    return findings


@rule(
    "passing_line_out_of_reach",
    WARNING,
    gettext_lazy("Passing line out of reach"),
)
def passing_line_out_of_reach(context):
    """A passing line above the highest score the step can give marks every
    proposal; one on a step that scores nothing marks none."""
    scale = _review_scale(context)
    findings = []
    for step in context.enabled:
        lines = {
            field: Decimal(str(step[field]))
            for field in ("passing_score_total", "passing_score_per_criterion")
            if step[field] is not None
        }
        if not lines:
            continue
        highest = _highest_step_score(context, step)
        if highest == 0:
            field = next(iter(lines))
            findings.append(
                context.finding(
                    step["key"],
                    field,
                    _(
                        "The step has a passing line, and nothing in it scores "
                        "the proposal: it takes no reviews, and its form has no "
                        "rating question. No proposal would be marked."
                    ),
                    [_ref("step", field, step["key"])],
                )
            )
            continue
        limits = {
            "passing_score_total": highest,
            "passing_score_per_criterion": (
                scale.max if _takes_reviews(step) else highest
            ),
        }
        for field, line in lines.items():
            if limits[field] is None or line <= limits[field]:
                continue
            findings.append(
                context.finding(
                    step["key"],
                    field,
                    _(
                        "The step's passing line is %(line)s, and its scores go "
                        "up to %(max)s. Every proposal would be marked as below "
                        "it."
                    )
                    % {
                        "line": review_scale.display(line),
                        "max": review_scale.display(limits[field]),
                    },
                    [
                        _ref("step", field, step["key"]),
                        _ref("call", "review_score_max"),
                    ],
                )
            )
    return findings


@rule(
    "sum_question_on_mean_call",
    WARNING,
    gettext_lazy("Sum question beside averaged scores"),
)
def sum_question_on_mean_call(context):
    """A sum question adding up rating questions shows a total no score of a
    call that averages its criteria agrees with: the step's score, its
    threshold and the reports read the mean of the ratings."""
    if _review_scale(context).sums:
        return []
    findings = []
    for step in context.enabled:
        questions = _step_form_questions(context, step) or []
        sums = [
            question.get("description") or ""
            for question in questions
            if any(
                isinstance(position, int)
                and 0 <= position < len(questions)
                and _is_scoring_rating(questions[position])
                for position in question.get("sum_of") or []
            )
        ]
        if not sums:
            continue
        findings.append(
            context.finding(
                step["key"],
                "checklist",
                _(
                    "The form of step '%(step)s' adds rating questions up in "
                    "%(questions)s, and the call averages them: the total on "
                    "the form is not the score the ranking, thresholds and "
                    "reports use. Set the call to sum its criteria, or remove "
                    "the sum."
                )
                % {
                    "step": step["name"],
                    "questions": ", ".join(f"'{q}'" for q in sums),
                },
                [
                    _ref("step", "checklist", step["key"]),
                    _ref("call", "review_score_aggregation"),
                ],
            )
        )
    return findings


@rule(
    "ratings_off_call_scale",
    WARNING,
    gettext_lazy("Rating questions off the call's scale"),
)
def ratings_off_call_scale(context):
    """A score threshold or score spread read from the rating questions of a
    step's form compares scores of two scales when those questions set a
    range of their own other than the call's: the reviews and the gate are
    on the call's, the ratings on theirs."""
    scale = _review_scale(context)
    findings = []

    def warn(step, field, source, reads):
        questions = _own_scale_ratings(context, source)
        if not questions:
            return
        findings.append(
            context.finding(
                step["key"],
                field,
                _(
                    "Step '%(step)s' checks %(reads)s against the rating "
                    "questions of step '%(source)s', and %(questions)s set a range other "
                    "than the call's scale (%(scale)s): the scores compared are "
                    "on two scales. Clear the questions' range so that they "
                    "take the call's scale, or set it to the call's."
                )
                % {
                    "step": step["name"],
                    "reads": reads,
                    "source": source["name"],
                    "questions": ", ".join(f"'{q}'" for q in questions),
                    "scale": scale,
                },
                [
                    _ref("step", field, step["key"]),
                    _ref("step", "checklist", source["key"]),
                    _ref("call", "review_score_min"),
                ],
            )
        )

    for step in context.enabled:
        if step["min_score_threshold"] is not None and _reads_proposal_reviews(step):
            for key in step["input_steps"]:
                source = context.by_key.get(key)
                if source and source["enabled"]:
                    warn(step, "min_score_threshold", source, _("its score threshold"))
        condition = step["run_condition"] or {}
        if condition.get("score_spread_above") is not None:
            source = context.by_key.get(condition.get("step"))
            if source is not None:
                warn(step, "run_condition", source, _("the spread of scores"))
    return findings


# -- steps run once per round -------------------------------------------------------

ROUND_SCOPED = "round_scoped"


def _round_scoped(context, step):
    return bool(context.raw[step["key"]].get(ROUND_SCOPED))


@rule("per_round_on_open_round", ERROR, gettext_lazy("Round step on an open round"))
def per_round_on_open_round(context):
    rounds = context.description["call"]["rounds"]
    if not any(r["open_ended"] for r in rounds):
        return []
    return [
        context.finding(
            s["key"],
            ROUND_SCOPED,
            _(
                "The step runs once per round, after its cut-off, and a round "
                "of the call has no cut-off."
            ),
            [_ref("step", ROUND_SCOPED, s["key"]), _ref("call", CALL_ROUNDS)],
        )
        for s in context.enabled
        if _round_scoped(context, s)
    ]


# Info, not a warning: a step run once per round after per-proposal steps is
# how a panel meets on a whole round's reviews, and a call with such a step
# already starts every proposal at the cut-off (round_step_not_at_cutoff).
# Waiting for the slowest proposal is the design; it is said, not flagged.
@rule(
    "per_round_after_per_proposal",
    INFO,
    gettext_lazy("Round waits for its slowest proposal"),
)
def per_round_after_per_proposal(context):
    findings = []
    seen_per_proposal = None
    for step in context.enabled:
        if _round_scoped(context, step):
            if seen_per_proposal is not None:
                findings.append(
                    context.finding(
                        step["key"],
                        ROUND_SCOPED,
                        _(
                            "The step runs once per round, after step '%s', which "
                            "runs per proposal: the round waits for its slowest "
                            "proposal."
                        )
                        % seen_per_proposal["name"],
                        [_ref("step", ROUND_SCOPED, step["key"])],
                    )
                )
        elif step["kind"] != StepKinds.APPLICANT_ACTION:
            seen_per_proposal = step
    return findings


@rule(
    "round_step_not_at_cutoff", ERROR, gettext_lazy("Evaluation not started at cut-off")
)
def round_step_not_at_cutoff(context):
    start = context.description["call"]["settings"].get("evaluation_start")
    if start == EvaluationStart.AT_CUTOFF:
        return []
    return [
        context.finding(
            s["key"],
            ROUND_SCOPED,
            _(
                "The step runs once per round, and the call starts each "
                "proposal's evaluation on submission, not at the round's "
                "cut-off: set the call to evaluate at the cut-off."
            ),
            [_ref("step", ROUND_SCOPED, s["key"]), _ref("call", "evaluation_start")],
        )
        for s in context.enabled
        if _round_scoped(context, s)
    ]


# What a step run once per round cannot be: its work is one report per
# contributor for the whole round, and it completes for the round.
ROUND_STEP_FORBIDDEN = (
    ("is_allocation_decision", "the allocation decision"),
    ("per_requested_offering", "per requested offering"),
    ("min_contributions", "a minimum of contributions"),
    ("max_contributions", "a maximum of contributions"),
    ("min_score_threshold", "a score threshold"),
    ("passing_score_total", "a passing line"),
    ("passing_score_per_criterion", "a passing line"),
    ("delegable_to", "delegation"),
    ("collects_reviewer_suggestions", "reviewer suggestions"),
    ("allows_change_requests", "requests for changes"),
)


# Who may write a round step's reports: nobody, the holders of an evaluator
# role, or of a call role.
ROUND_STEP_SOURCES = (
    ContributorSources.NONE,
    ContributorSources.PROPOSAL_ROLE,
    ContributorSources.CALL_ROLE,
)


@rule(
    "round_step_forbidden_setting",
    ERROR,
    gettext_lazy("Setting not allowed on a round step"),
)
def round_step_forbidden_setting(context):
    findings = []
    for step in context.enabled:
        if not _round_scoped(context, step):
            continue
        key = step["key"]
        because = [_ref("step", ROUND_SCOPED, key)]
        if step["kind"] not in (StepKinds.ASSESSMENT, StepKinds.DECISION):
            findings.append(
                context.finding(
                    key,
                    ROUND_SCOPED,
                    _("Only an assessment or a decision step runs once per round."),
                    [*because, _ref("step", "kind", key)],
                )
            )
        if step["contributors"]["source"] not in (None, *ROUND_STEP_SOURCES):
            findings.append(
                context.finding(
                    key,
                    "contributor_source",
                    _(
                        "A round step's reports are written by the holders of an "
                        "evaluator role or of a call role, or by nobody."
                    ),
                    [*because, _ref("step", "contributor_source", key)],
                )
            )
        if step["phase"] != WorkflowPhases.EVALUATION:
            findings.append(
                context.finding(
                    key,
                    ROUND_SCOPED,
                    _(
                        "A step after the award runs on one accepted proposal, "
                        "never once per round."
                    ),
                    [*because, _ref("step", "phase", key)],
                )
            )
        raw = context.raw[step["key"]]
        for field, what in ROUND_STEP_FORBIDDEN:
            if raw.get(field) not in (None, False, "", 0):
                findings.append(
                    context.finding(
                        step["key"],
                        field,
                        _("A step run once per round cannot have %s.") % what,
                        [
                            _ref("step", ROUND_SCOPED, step["key"]),
                            _ref("step", field, step["key"]),
                        ],
                    )
                )
    return findings


@rule(
    "round_assessment_without_contributors",
    WARNING,
    gettext_lazy("Round assessment without contributors"),
)
def round_assessment_without_contributors(context):
    return [
        context.finding(
            s["key"],
            "contributor_source",
            _(
                "The round assessment has no contributors to write round "
                "reports: it is completed only through the round's action."
            ),
            [_ref("step", "contributor_source", s["key"])],
        )
        for s in context.enabled
        if _round_scoped(context, s)
        and s["kind"] == StepKinds.ASSESSMENT
        and s["contributors"]["source"] in (None, ContributorSources.NONE)
    ]


@rule("round_advance_missing", INFO, gettext_lazy("No round-wide advance"))
def round_advance_missing(context):
    findings = []
    for step in context.enabled:
        if (
            step["kind"] != StepKinds.ASSESSMENT
            or step["outcome_set"]
            not in (OutcomeSets.FEASIBILITY, OutcomeSets.PER_OFFERING)
            or step["transition_mode"] != TransitionModes.MANUAL
            or _round_scoped(context, step)
        ):
            continue
        if any(
            _round_scoped(context, later)
            for later in context.enabled
            if later["stage"] > step["stage"]
        ):
            continue
        findings.append(
            context.finding(
                step["key"],
                "transition_mode",
                _(
                    "The technical assessment waits for a manual advance on each "
                    "proposal, and no later step runs per round to advance a "
                    "round's proposals together."
                ),
                [_ref("step", "transition_mode", step["key"])],
            )
        )
    return findings


# -- domain panels ----------------------------------------------------------------


def _panels(context):
    return [p for p in (context.document.get("panels") or []) if isinstance(p, dict)]


def _panel_roles(context, eligibility=PANEL_ELIGIBILITIES):
    if isinstance(eligibility, str):
        eligibility = (eligibility,)
    return [r for r in context.describer.roles if r.get("eligible_from") in eligibility]


def _live_panels(context):
    """The call's panels with their chair, and member counts by key."""
    if context.call is None:
        return None
    panels = models.CallPanel.objects.filter(call=context.call)
    rows = list(panels.values("pk", "key", "name", "chair_id"))
    # A call whose team is per round names its panels' chairs round by
    # round: a panel has its chair when every open round names one.
    seated = (
        call_panels.chair_seated_panel_ids(context.call)
        if call_team.is_per_round(context.call)
        else {row["pk"] for row in rows if row["chair_id"] is not None}
    )
    for row in rows:
        row["has_chair"] = row["pk"] in seated
    return rows, {
        row["key"]: row["count"]
        for row in panels.values("key").annotate(count=Count("members"))
    }


@rule("panel_role_without_panels", WARNING, gettext_lazy("Panel role without panels"))
def panel_role_without_panels(context):
    if _panels(context):
        return []
    return [
        context.finding(
            None,
            CALL_PANELS,
            _(
                "The evaluator role '%s' is held through the proposal's panel, "
                "and the call has no panels."
            )
            % (role.get("name") or role.get("key")),
            [_ref("call", "eligible_from", detail=role.get("key"))],
        )
        for role in _panel_roles(context)
    ]


@rule(
    "panel_chair_role_many_holders",
    WARNING,
    gettext_lazy("Panel chair role needs more holders"),
)
def panel_chair_role_many_holders(context):
    return [
        context.finding(
            None,
            CALL_PROPOSAL_ROLES,
            _(
                "The evaluator role '%s' is held by the chair of the proposal's "
                "panel, one person, and needs more holders."
            )
            % (role.get("name") or role.get("key")),
            [_ref("call", "min_holders", detail=role.get("key"))],
        )
        for role in _panel_roles(context, PANEL_CHAIR_ELIGIBILITY)
        if (role.get("min_holders") or 0) > 1
    ]


@rule("panel_without_chair", WARNING, gettext_lazy("Panel without a chair"), live=True)
def panel_without_chair(context):
    if not _panel_roles(context, PANEL_CHAIR_ELIGIBILITY):
        return []
    live = _live_panels(context)
    if live is None:
        return []
    panels, _counts = live
    return [
        context.finding(
            None,
            CALL_PANELS,
            _(
                "The panel '%s' has no chair, and an evaluator role is held by "
                "the chair of the proposal's panel."
            )
            % panel["name"],
            [_ref("call", "panels", detail=panel["key"])],
        )
        for panel in panels
        if not panel["has_chair"]
    ]


@rule("panel_too_small", WARNING, gettext_lazy("Panel too small"), live=True)
def panel_too_small(context):
    roles = _panel_roles(context, PANEL_MEMBER_ELIGIBILITY)
    if not roles:
        return []
    live = _live_panels(context)
    if live is None:
        return []
    panels, counts = live
    needed = max((r.get("min_holders") or 0) for r in roles)
    return [
        context.finding(
            None,
            CALL_PANELS,
            _(
                "The panel '%(panel)s' has %(count)s members, and an evaluator "
                "role held by its members needs %(needed)s."
            )
            % {
                "panel": panel["name"],
                "count": counts.get(panel["key"], 0),
                "needed": needed,
            },
            [_ref("call", "panels", detail=panel["key"])],
        )
        for panel in panels
        if counts.get(panel["key"], 0) < needed
    ]


def _domain_refs(panels, field):
    """What the panels' ``field`` names, as ``code -> names``.

    An entry is ``{"code", "name"}``, or a bare code as older documents
    wrote it, which names no domain in particular (``None``).
    """
    refs = {}
    for panel in panels:
        for entry in panel.get(field) or []:
            if isinstance(entry, dict):
                code, name = entry.get("code"), entry.get("name")
            else:
                code, name = entry, None
            if code is None:
                continue
            refs.setdefault(str(code), set()).add(
                name.strip().casefold() if isinstance(name, str) and name else None
            )
    return refs


def _covers(refs, domain):
    """Whether ``refs`` reach ``domain``: by its code and, if given, its name.

    Import skips an entry whose name is not the one this portal gives the
    code, so such an entry routes nothing here.
    """
    names = refs.get(str(domain.code), set())
    return None in names or domain.name.strip().casefold() in names


# Info, not a warning: a call takes every domain, and one whose panels cover a
# few (a sub-panel committee, say) moves the others to a panel by hand by
# design. The note names those domains, once, for the call managers.
@rule("domain_without_panel", INFO, gettext_lazy("Science domain without a panel"))
def domain_without_panel(context):
    panels = _panels(context)
    if not panels:
        return []
    covered = _domain_refs(panels, "science_domains")
    sub_covered = _domain_refs(panels, "science_sub_domains")
    uncovered = []
    for domain in structure_models.ScienceDomain.objects.prefetch_related(
        "subdomains"
    ).order_by("code"):
        if _covers(covered, domain):
            continue
        subs = list(domain.subdomains.all())
        if subs and all(_covers(sub_covered, sub) for sub in subs):
            continue
        uncovered.append(domain)
    if not uncovered:
        return []
    return [
        context.finding(
            None,
            CALL_PANELS,
            _(
                "No panel covers these science domains, so their proposals are "
                "moved to a panel by hand: %s."
            )
            % ", ".join(domain.name for domain in uncovered),
            [_ref("call", "panels", detail=str(domain.code)) for domain in uncovered],
        )
    ]


# -- after the award: extensions and the final report -------------------------------


def _phase_steps(context, phase):
    return [s for s in context.enabled if s["phase"] == phase]


def _phase_structure(context, phase, label, needs_decision):
    """What keeps ``phase`` from running. An extension, if it has enabled
    steps, opens with the applicant's request and ends with a decision that
    approves or declines it. A closing opens with the applicant's final report
    and ends with it or with a decision that approves it."""
    steps = _phase_steps(context, phase)
    if not steps:
        return []
    findings = []
    first, last = steps[0], steps[-1]
    if not (
        first["kind"] == StepKinds.APPLICANT_ACTION
        and first["outcome_set"] == OutcomeSets.SUBMITTED
    ):
        findings.append(
            context.finding(
                first["key"],
                "kind",
                _(
                    "The %(phase)s opens with an applicant step whose outcome is "
                    "a submission; '%(step)s' is not one."
                )
                % {"phase": label, "step": first["name"]},
                [_ref("step", "phase", first["key"])],
            )
        )
    if (needs_decision or len(steps) > 1) and not (
        last["kind"] == StepKinds.DECISION
        and last["outcome_set"] == OutcomeSets.APPROVAL
    ):
        findings.append(
            context.finding(
                last["key"],
                "outcome_set",
                _(
                    "The %(phase)s ends with a decision that approves or declines "
                    "it; '%(step)s' is not one."
                )
                % {"phase": label, "step": last["name"]},
                [_ref("step", "phase", last["key"])],
            )
        )
    for step in steps[1:]:
        if step["kind"] == StepKinds.APPLICANT_ACTION:
            findings.append(
                context.finding(
                    step["key"],
                    "kind",
                    _(
                        "The %(phase)s has one applicant step, its first; "
                        "'%(step)s' is another."
                    )
                    % {"phase": label, "step": step["name"]},
                    [_ref("step", "phase", step["key"])],
                )
            )
    return findings


@rule("extension_structure", ERROR, gettext_lazy("Invalid extension phase"))
def extension_structure(context):
    return _phase_structure(context, WorkflowPhases.EXTENSION, _("extension"), True)


@rule("closing_structure", ERROR, gettext_lazy("Invalid closing phase"))
def closing_structure(context):
    return _phase_structure(context, WorkflowPhases.CLOSING, _("closing"), False)


# What a step after the award cannot do: it runs on an accepted proposal,
# whose award is settled and which a run never cancels.
POST_AWARD_FORBIDDEN = (
    ("is_allocation_decision", "settle the award"),
    ("include_award_response", "ask for the award's acceptance"),
    ("decides_automatically", "decide automatically"),
)


@rule(
    "post_award_forbidden_setting",
    ERROR,
    gettext_lazy("Setting not allowed after the award"),
)
def post_award_forbidden_setting(context):
    findings = []
    for step in context.enabled:
        if step["phase"] == WorkflowPhases.EVALUATION:
            continue
        key = step["key"]
        because = [_ref("step", "phase", key)]
        for field, what in POST_AWARD_FORBIDDEN:
            if step[field]:
                findings.append(
                    context.finding(
                        key,
                        field,
                        _("A step after the award cannot %s.") % what,
                        [*because, _ref("step", field, key)],
                    )
                )
        if step["run_condition"] is not None:
            findings.append(
                context.finding(
                    key,
                    "run_condition",
                    _(
                        "A step after the award runs on every run of its phase; "
                        "it has no run condition."
                    ),
                    [*because, _ref("step", "run_condition", key)],
                )
            )
        if step["on_negative"] == OnNegativeOutcomes.CANCEL:
            findings.append(
                context.finding(
                    key,
                    "on_negative",
                    _(
                        "A negative outcome after the award closes the run, never "
                        "the accepted proposal: it cannot cancel."
                    ),
                    [*because, _ref("step", "on_negative", key)],
                )
            )
    return findings


@rule("input_from_other_phase", ERROR, gettext_lazy("Reads a step of another phase"))
def input_from_other_phase(context):
    findings = []
    for step in context.enabled:
        for input_key in step["input_steps"]:
            source = context.by_key.get(input_key)
            if source is None or source["phase"] in (
                WorkflowPhases.EVALUATION,
                step["phase"],
            ):
                continue
            findings.append(
                context.finding(
                    step["key"],
                    "input_steps",
                    _(
                        "Step '%(step)s' reads step '%(input)s' of the %(phase)s; "
                        "a step reads the evaluation and its own phase."
                    )
                    % {
                        "step": step["name"],
                        "input": source["name"],
                        "phase": source["phase"],
                    },
                    [_ref("step", "input_steps", step["key"], detail=input_key)],
                )
            )
    return findings


@rule("stage_spans_phases", ERROR, gettext_lazy("Stage spans phases"))
def stage_spans_phases(context):
    findings = []
    previous = None
    for step in context.steps:
        if (
            previous is not None
            and step["enabled"]
            and step["parallel_with_previous"]
            and step["phase"] != previous["phase"]
        ):
            findings.append(
                context.finding(
                    step["key"],
                    "parallel_with_previous",
                    _(
                        "Step '%(step)s' runs alongside '%(previous)s' of another "
                        "phase; a stage never spans phases."
                    )
                    % {"step": step["name"], "previous": previous["name"]},
                    [_ref("step", "parallel_with_previous", step["key"])],
                )
            )
        previous = step
    return findings


@rule("no_final_report", INFO, gettext_lazy("No final report"))
def no_final_report(context):
    if _phase_steps(context, WorkflowPhases.CLOSING):
        return []
    return [
        context.finding(
            None,
            CALL_WORKFLOW_STEPS,
            _(
                "The call has no closing steps: no final report is asked of "
                "accepted proposals."
            ),
        )
    ]


@rule(
    "extension_without_offset",
    INFO,
    gettext_lazy("Extensions open until the project ends"),
)
def extension_without_offset(context):
    steps = _phase_steps(context, WorkflowPhases.EXTENSION)
    if not steps or steps[0]["project_end_offset_days"] is not None:
        return []
    return [
        context.finding(
            steps[0]["key"],
            "project_end_offset_days",
            _(
                "An extension can be asked for until the project's end date: "
                "no days before it are set."
            ),
            [_ref("step", "project_end_offset_days", steps[0]["key"])],
        )
    ]


# -- resource budgets ------------------------------------------------------------


def _hard_budget(context):
    return (
        context.description["call"]["settings"].get("budget_enforcement")
        == BudgetEnforcement.HARD
    )


@rule(
    "automatic_decision_defers_on_budget",
    INFO,
    gettext_lazy("Over-budget awards left to managers"),
)
def automatic_decision_defers_on_budget(context):
    if not _hard_budget(context):
        return []
    return [
        context.finding(
            s["key"],
            "decides_automatically",
            _(
                "The call holds awards to its budgets: an award that no longer "
                "fits is left to the call managers instead of being decided "
                "automatically."
            ),
            [
                _ref("call", "budget_enforcement"),
                _ref("step", "decides_automatically", s["key"]),
            ],
        )
        for s in context.enabled
        if s["decides_automatically"]
    ]


@rule(
    "budget_round_uncovered", WARNING, gettext_lazy("Round without a pool"), live=True
)
def budget_round_uncovered(context):
    if not _hard_budget(context):
        return []
    pools = context.live.budgets
    if any(row["round"] is None for row in pools):
        return []
    covered = {row["round"] for row in pools}
    return [
        context.finding(
            None,
            CALL_BUDGETS,
            _(
                "The call allocates first come, first served until its resource "
                "pools run out, and no pool covers the round '%s'."
            )
            % (round_["name"] or index + 1),
            [_ref("call", CALL_BUDGETS), _ref("call", CALL_ROUNDS)],
        )
        for index, round_ in enumerate(context.live.rounds)
        if index not in covered
    ]


def _least_request(rule):
    """The least a proposal may request under ``rule``, or None."""
    if rule["is_fixed"]:
        return rule["default_amount"]
    return rule["min_per_proposal"]


@rule(
    "budget_pool_below_request",
    WARNING,
    gettext_lazy("Pool below the smallest request"),
    live=True,
)
def budget_pool_below_request(context):
    """A pool smaller than the least a proposal may request of it fits no
    award at all."""
    rules = context.live.component_rules
    findings = []
    for pool in context.live.budgets:
        least = _least_request(rules[pool["rule"]])
        if least is None or pool["offered_total"] >= least:
            continue
        scope = (
            _("the whole call")
            if pool["round"] is None
            else (context.live.rounds[pool["round"]]["name"] or pool["round"] + 1)
        )
        findings.append(
            context.finding(
                None,
                CALL_BUDGETS,
                _(
                    "The %(component)s pool for %(scope)s offers less than the "
                    "least a proposal may request of it: no award fits."
                )
                % {"component": pool["component_type"], "scope": scope},
                [_ref("call", CALL_BUDGETS, detail=pool["component_type"])],
            )
        )
    return findings


def _amount(value):
    """A pool's total as people write it: grouped, without a ``.00``."""
    if value == value.to_integral_value():
        return f"{value:,.0f}"
    return f"{value:,}"


@rule(
    "budget_round_above_call",
    WARNING,
    gettext_lazy("Round pool exceeds the call pool"),
    live=True,
)
def budget_round_above_call(context):
    """An award draws on its round's pool and on the call-wide one and must fit
    both, so a round can never award more than the whole call's pool of the
    component: the rest of a larger round pool is never reached. Round pools
    that together exceed the call's are the usual overbooking, not this."""
    whole_call = {
        pool["rule"]: pool["offered_total"]
        for pool in context.live.budgets
        if pool["round"] is None
    }
    findings = []
    for pool in context.live.budgets:
        cap = whole_call.get(pool["rule"])
        if pool["round"] is None or cap is None or pool["offered_total"] <= cap:
            continue
        findings.append(
            context.finding(
                None,
                CALL_BUDGETS,
                _(
                    "The %(component)s pool for round '%(round)s' offers "
                    "%(round_total)s, more than the whole call's %(call_total)s: "
                    "at most %(call_total)s of it can be awarded."
                )
                % {
                    "component": pool["component_type"],
                    "round": context.live.rounds[pool["round"]]["name"]
                    or pool["round"] + 1,
                    "round_total": _amount(pool["offered_total"]),
                    "call_total": _amount(cap),
                },
                [_ref("call", CALL_BUDGETS, detail=pool["component_type"])],
            )
        )
    return findings


# -- the forms ------------------------------------------------------------------
#
# Mistakes in a form that only show once people fill it in. None is an error:
# the call still runs, with a form that asks less well than intended.

FILE_QUESTION_TYPES = (QuestionTypes.FILE, QuestionTypes.MULTIPLE_FILES)


def _normalized(text):
    return " ".join(str(text).split()).casefold()


@rule(
    "form_file_any_type",
    WARNING,
    gettext_lazy("File question accepts any file"),
    form=True,
)
def form_file_any_type(context):
    return [
        context.finding(
            None,
            None,
            _(
                "The question '%(question)s' of the form '%(form)s' accepts "
                "any file type. Set the file types it accepts."
            )
            % {"question": question.text, "form": form.name},
            form=form,
            question=question,
        )
        for form in context.forms
        for question in form.questions
        if question.question_type in FILE_QUESTION_TYPES and question.accepts_any_file
    ]


@rule(
    "form_yes_no_multi_select",
    WARNING,
    gettext_lazy("Yes or No as a multi-select"),
    form=True,
)
def form_yes_no_multi_select(context):
    return [
        context.finding(
            None,
            None,
            _(
                "The question '%(question)s' of the form '%(form)s' offers only "
                "Yes and No, but lets people pick both. Make it a Yes/No "
                "question or a single selection."
            )
            % {"question": question.text, "form": form.name},
            form=form,
            question=question,
        )
        for form in context.forms
        for question in form.questions
        if question.question_type == QuestionTypes.MULTI_SELECT
        and len(question.options) == 2
        and {_normalized(o) for o in question.options} == {"yes", "no"}
    ]


@rule(
    "form_duplicate_question", WARNING, gettext_lazy("Question asked twice"), form=True
)
def form_duplicate_question(context):
    findings = []
    for form in context.forms:
        # The questions of a repeating group are asked once per row: the
        # same text in another group, or outside it, is another question.
        # A question shown on a condition ("Please explain") is often asked
        # again on another condition.
        seen = {}
        for question in form.questions:
            text = _normalized(question.text)
            if not question.answered or not text or question.conditional:
                continue
            seen.setdefault((question.parent, text), []).append(question)
        for repeated in seen.values():
            if len(repeated) < 2:
                continue
            findings.append(
                context.finding(
                    None,
                    None,
                    _(
                        "The form '%(form)s' asks '%(question)s' %(count)s "
                        "times. Remove or reword the repeats."
                    )
                    % {
                        "form": form.name,
                        "question": repeated[0].text,
                        "count": len(repeated),
                    },
                    form=form,
                    question=repeated[1],
                )
            )
    return findings


@rule("form_empty", WARNING, gettext_lazy("Empty form or section"), form=True)
def form_empty(context):
    findings = []
    for form in context.forms:
        if not any(q.answered for q in form.questions):
            findings.append(
                context.finding(
                    None,
                    None,
                    _("The form '%s' has no questions to answer.") % form.name,
                    form=form,
                )
            )
            continue
        # A title or instructions in a section ask nothing.
        filled = {
            q.section for q in form.questions if q.answered and q.section is not None
        }
        findings += [
            context.finding(
                None,
                None,
                _("The section '%(section)s' of the form '%(form)s' has no questions.")
                % {"section": section.text, "form": form.name},
                form=form,
                question=section,
            )
            for section in form.questions
            if section.question_type == QuestionTypes.SECTION
            and section.key not in filled
        ]
    return findings


def _always_required(question, form):
    """Whether every filled-in form answers ``question``: it is required,
    shown on no condition, and a column of a required group if any. An
    optional group may have no rows."""
    if not question.required or question.conditional:
        return False
    if question.parent is None:
        return True
    group = next((q for q in form.questions if q.key == question.parent), None)
    return group is not None and group.required and not group.conditional


@rule(
    "form_required_without_required_question",
    INFO,
    gettext_lazy("Required form without a required question"),
    form=True,
)
def form_required_without_required_question(context):
    findings = []
    for form in context.forms:
        answered = [q for q in form.questions if q.answered]
        if not answered or any(_always_required(q, form) for q in answered):
            continue
        steps = [context.by_key[key] for key in form.steps if key in context.by_key]
        requiring = [
            s
            for s in steps
            if s["enabled"] and s["checklist"] and s["checklist"]["required"]
        ]
        if not requiring:
            continue
        findings.append(
            context.finding(
                requiring[0]["key"],
                "checklist_required",
                _(
                    "These steps require their form '%(form)s' to be filled "
                    "in, but no question in it is required, so it can be left "
                    "empty: %(steps)s. Make the questions that must be "
                    "answered required."
                )
                % {
                    "form": form.name,
                    "steps": ", ".join(s["name"] for s in requiring),
                },
                form=form,
            )
        )
    return findings


@rule(
    "form_questions_outside_sections",
    INFO,
    gettext_lazy("Questions outside the sections"),
    form=True,
)
def form_questions_outside_sections(context):
    findings = []
    for form in context.forms:
        if not any(q.question_type == QuestionTypes.SECTION for q in form.questions):
            continue
        outside = [
            q
            for q in form.questions
            if q.answered and q.parent is None and q.section is None
        ]
        if outside:
            findings.append(
                context.finding(
                    None,
                    None,
                    _(
                        "The form '%(form)s' has sections, but %(count)s of its "
                        "questions are in none of them. Move them into a "
                        "section."
                    )
                    % {"form": form.name, "count": len(outside)},
                    form=form,
                    question=outside[0],
                )
            )
    return findings


@rule(
    "form_hidden_question_on_applicant_step",
    WARNING,
    gettext_lazy("Hidden question in an applicant's form"),
    form=True,
)
def form_hidden_question_on_applicant_step(context):
    # The applicant team reads its own answers on an applicant step, so a
    # question kept from the applicant hides nothing there.
    findings = []
    for form in context.forms:
        hidden = [
            q
            for q in form.questions
            # A title or instructions in a hidden section take no answer.
            if q.hidden_from_applicant and q.answered
        ]
        if not hidden:
            continue
        steps = [context.by_key[key] for key in form.steps if key in context.by_key]
        applicant_steps = [
            s for s in steps if s["enabled"] and s["kind"] == StepKinds.APPLICANT_ACTION
        ]
        if not applicant_steps:
            continue
        findings.append(
            context.finding(
                applicant_steps[0]["key"],
                "checklist",
                _(
                    "The applicant fills in the form '%(form)s' on these steps "
                    "and reads its answers, so its questions hidden from the "
                    "applicant are not hidden there: %(steps)s. Use another "
                    "form, or clear the setting."
                )
                % {
                    "form": form.name,
                    "steps": ", ".join(s["name"] for s in applicant_steps),
                },
                form=form,
                question=hidden[0],
            )
        )
    return findings


# -- answers read from earlier steps ------------------------------------------


@rule(
    "form_reads_unreadable_answer",
    ERROR,
    gettext_lazy("Question reads an answer it cannot have"),
    live=True,
)
def form_reads_unreadable_answer(context):
    findings = []
    for read in earlier_answers.outside_reads(context.call):
        if read.error is None:
            continue
        message = (
            _(
                "The question '%(question)s' of step '%(step)s' cannot be "
                "pre-filled: %(reason)s"
            )
            if read.for_prefill
            else _(
                "The question '%(question)s' of step '%(step)s' is shown on a "
                "condition that is never met: %(reason)s"
            )
        )
        findings.append(
            context.finding(
                read.step.key,
                "checklist",
                message
                % {
                    "question": read.question.description,
                    "step": read.step.name,
                    "reason": read.error,
                },
                [_ref("step", "checklist", read.step.key)],
            )
        )
    return findings


@rule(
    "applicant_question_shows_evaluation",
    WARNING,
    gettext_lazy("Applicant's form follows an evaluation answer"),
    live=True,
)
def applicant_question_shows_evaluation(context):
    """An applicant step's question shown on, or started from, what an
    evaluator answered: the applicant learns the answer from it."""
    findings = []
    application_form_id = context.call.compliance_checklist_id
    evaluated = {
        step.checklist_id: step
        for step in earlier_answers.enabled_steps(context.call)
        if step.kind != StepKinds.APPLICANT_ACTION
    }
    for read in earlier_answers.outside_reads(context.call):
        source_step = evaluated.get(read.source.checklist_id)
        if (
            read.error is not None
            or read.step.kind != StepKinds.APPLICANT_ACTION
            or read.source.checklist_id == application_form_id
            or source_step is None
        ):
            continue
        findings.append(
            context.finding(
                read.step.key,
                "checklist",
                _(
                    "Applicant step '%(step)s' uses the answer to '%(source)s' "
                    "of step '%(source_step)s' for its question "
                    "'%(question)s', so the applicant can tell what was "
                    "answered. Keep it only if they may know."
                )
                % {
                    "step": read.step.name,
                    "source": read.source.description,
                    "source_step": source_step.name,
                    "question": read.question.description,
                },
                [_ref("step", "checklist", read.step.key)],
            )
        )
    return findings


# -- the template the call came from -------------------------------------------


def _deviation_message(step):
    if step["change"] == workflow_diff.ADDED:
        return _("The step was added to the template's workflow.")
    if step["change"] == workflow_diff.REMOVED:
        return _("The template's step '%s' was removed.") % step["name"]
    fields = [
        f["field"] for f in step["fields"] if f["kind"] == workflow_diff.BEHAVIOUR
    ]
    if fields:
        return _("The step differs from the template: %s.") % ", ".join(fields)
    return _("The step moved from its place in the template.")


@rule(
    "deviates_from_template", INFO, gettext_lazy("Differs from the template"), live=True
)
def deviates_from_template(context):
    call = context.call
    if call.template_id is None:
        return []
    baseline = workflow_versions.resolve(call, "template")
    if baseline is None:
        return []
    changes = workflow_diff.diff(baseline, workflow_versions.call_document(call))
    return [
        context.finding(
            s["key"] if s["key"] in context.by_key else None,
            None,
            _deviation_message(s),
            [_ref("step", f["field"], s["key"]) for f in s["fields"]],
        )
        for s in changes["steps"]
        if s["kind"] == workflow_diff.BEHAVIOUR
    ]
