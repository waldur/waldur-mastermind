"""A call's own wording of the mail it sends.

A call manager may replace, for one call, the subject, text body and HTML
body of each mail the call sends (``CallNotificationOverride``). The mail
is resolved, as it is sent, in this order: the call's own wording, then the
portal's (a staff override of the template, ``NotificationTemplate``, read
by the template loader), then the template shipped with Waldur.

An override changes wording only. It is rendered with the very context the
recipient's mail is rendered with -- already masked for that recipient: the
applicant's mail carries no outcome, no reviewer and no evaluator -- and
only with the variables documented for its mail type. It is rendered in a
sandbox:

- a template engine of its own, with no loaders (no ``include``, no
  ``extends``, no template of the portal is reachable) and a library of
  allowed tags and filters only: no ``load``, ``url``, ``debug``,
  ``csrf_token``, ``autoescape``, ``safe``, nor anything able to read
  settings or make output of unbounded size;
- the context is reduced to plain values (text, numbers, dates, lists and
  mappings of them), so nothing it holds has a method or an attribute to
  reach; Django refuses names starting with an underscore already;
- the HTML body is autoescaped, the subject and text are not, as the
  shipped templates are rendered;
- sources, loop nesting and output are bounded in size.

Apart from its wording, a call may switch a mail off
(``CallNotificationSetting``): it is then recorded and not sent, as one
switched off for the whole site is. A mail switched off for the site stays
off on every call.

Saving validates an override by rendering it against an example context of
its mail type; a mail whose override fails to render at sending time is sent
with the portal's wording instead, and the failure is logged.
"""

import dataclasses
import datetime
import decimal
import logging
import typing
from typing import cast

from django.template import (
    Context,
    Engine,
    Library,
    Template,
    TemplateSyntaxError,
    defaultfilters,
    defaulttags,
)
from django.template.backends.django import Template as DjangoTemplate
from django.template.base import FilterExpression, Variable
from django.template.defaulttags import (
    FilterNode,
    ForNode,
    TemplateLiteral,
    WithNode,
)
from django.template.loader import get_template
from django.template.smartif import TokenBase
from django.utils import timezone

from waldur_core.core import utils as core_utils
from waldur_core.core.models import Notification, NotificationTemplate
from waldur_core.core.service_access import names_calls
from waldur_core.core.settings_groups import SiteSettings
from waldur_core.core.templatetags import waldur_dates
from waldur_core.structure.notifications import ProposalSection
from waldur_mastermind.proposal.models import (
    CallNotificationOverride,
    CallNotificationSetting,
)

logger = logging.getLogger(__name__)

APP = "proposal"

MAX_SUBJECT = 2_000
MAX_BODY_TEXT = 20_000
MAX_BODY_HTML = 50_000
MAX_RENDERED = 200_000
# A loop inside a loop at most: each list is bounded, so is the work.
MAX_LOOP_DEPTH = 2
MAX_LIST_ITEMS = 100
MAX_NESTING = 4

ALLOWED_TAGS = (
    "comment",
    "cycle",
    "filter",
    "firstof",
    "for",
    "if",
    "ifchanged",
    "now",
    "resetcycle",
    "spaceless",
    "templatetag",
    "verbatim",
    "with",
)
ALLOWED_FILTERS = (
    "add",
    "capfirst",
    "cut",
    "date",
    "default",
    "default_if_none",
    "divisibleby",
    "escape",
    "first",
    "force_escape",
    "join",
    "last",
    "length",
    "linebreaks",
    "linebreaksbr",
    "lower",
    "pluralize",
    "slice",
    "striptags",
    "time",
    "timesince",
    "timeuntil",
    "title",
    "truncatechars",
    "truncatewords",
    "upper",
    "urlencode",
    "urlize",
    "wordcount",
    "yesno",
)
# The portal's own filters its templates use, so that a wording started from
# the portal's renders here too.
ALLOWED_WALDUR_FILTERS = ("datetime_tz",)


def _library():
    library = Library()
    for name in ALLOWED_TAGS:
        library.tags[name] = defaulttags.register.tags[name]
    for name in ALLOWED_FILTERS:
        library.filters[name] = defaultfilters.register.filters[name]
    for name in ALLOWED_WALDUR_FILTERS:
        library.filters[name] = waldur_dates.register.filters[name]
    return library


_LIBRARY = _library()


class _SandboxEngine(Engine):
    """An engine that knows the allowed tags and filters only, and no
    template but the one handed to it."""

    default_builtins = []

    def __init__(self):
        super().__init__(
            dirs=[],
            app_dirs=False,
            loaders=[],
            libraries={},
            builtins=[],
            debug=False,
            string_if_invalid="",
        )
        self.template_builtins = [_LIBRARY]


_ENGINE = _SandboxEngine()


class OverrideError(Exception):
    """An override that cannot be rendered: ``errors`` by field."""

    def __init__(self, errors):
        super().__init__(errors)
        self.errors = errors


# =============================================================================
# The mail types a call sends
# =============================================================================


@dataclasses.dataclass(frozen=True)
class MailType:
    mail_type: str
    variant: str
    label: str
    audience: str
    # (name, description, example) of each variable the wording may use.
    variables: tuple

    @property
    def key(self):
        return mail_key(self.mail_type, self.variant)


def mail_key(mail_type, variant=""):
    return f"{mail_type}:{variant}" if variant else mail_type


def _now():
    return timezone.now()


_SITE = ("site_name", "The portal's name.", lambda: SiteSettings.load().site_name)
_PROPOSAL = ("proposal_name", "The proposal's name.", "Example proposal")
_CALL = ("call_name", "The call's name.", "Example call")
_ROUND = ("round_name", "The round's name.", "Example round")
_STEP = ("step_name", "The workflow step's name.", "Example step")
_PROPOSAL_URL = (
    "proposal_url",
    "Link to the proposal, as the recipient opens it.",
    "https://portal.example/proposals/0/",
)

_STEP_EVENT_COMMON = (
    _SITE,
    (
        "trigger",
        "The event: step_started, step_completed, step_rejected, step_expired, "
        "deadline_approaching, changes_requested, changes_submitted, "
        "changes_lapsed, contribution_reopened, contribution_submitted, "
        "contribution_declined, approval_requested, approval_due, "
        "contribution_approved or review_closed.",
        "step_started",
    ),
    _STEP,
    (
        "step_key",
        "The workflow step's key: unlike its name, it stays the same when "
        "the step is renamed. Empty when changes answering several steps are "
        "submitted at once.",
        "example_step",
    ),
    _PROPOSAL,
    _PROPOSAL_URL,
    (
        "names_calls",
        "Whether the mail may name the call and round; false where the "
        "portal hides calls from applicants.",
        True,
    ),
    ("call_name", "The call's name, when names_calls.", "Example call"),
    ("round_name", "The round's name, when names_calls.", "Example round"),
    ("deadline", "When the step is due.", _now),
    ("days_before", "Days left, for a deadline reminder.", 3),
    ("is_applicant", "Whether the mail goes to the applicant side.", False),
    ("message", "The message of a request for changes or a reopening.", ""),
    (
        "unlocked_parts",
        "What a request for changes lets the applicant edit (a list).",
        ["description"],
    ),
    ("due_at", "When requested changes are due.", _now),
)

STEP_EVENT_MAIL = "workflow_step_event"

STEP_EVENT_APPLICANT = MailType(
    "workflow_step_event",
    "applicant",
    "Workflow step event, to the applicant",
    "applicant",
    tuple(
        (name, description, example if name != "is_applicant" else True)
        for name, description, example in _STEP_EVENT_COMMON
    ),
)
STEP_EVENT_CALL_TEAM = MailType(
    "workflow_step_event",
    "call_team",
    "Workflow step event, to the call team and evaluators",
    "call_team",
    (
        *_STEP_EVENT_COMMON,
        (
            "outcome",
            "The step's outcome, as far as the recipient may read it.",
            "accepted",
        ),
        (
            "outcome_reason",
            "The reason given with the outcome, as far as the recipient may read it.",
            "Example reason.",
        ),
        (
            "counts",
            "How far the step's contributions are: counts.invited, "
            "counts.accepted, counts.declined, counts.submitted and "
            "counts.expected.",
            {
                "invited": 3,
                "accepted": 2,
                "declined": 1,
                "submitted": 1,
                "expected": 2,
                "reports_submitted": 1,
                "reports_expected": 2,
            },
        ),
        (
            "submitted_requests",
            "The requests answered by a submission of changes: each with "
            "step_name and unlocked_parts.",
            [{"step_name": "Example step", "unlocked_parts": ["description"]}],
        ),
        (
            "project_name",
            "The project granted, in mail to the offering teams.",
            "Example project",
        ),
        (
            "project_url",
            "Link to that project.",
            "https://portal.example/projects/0/",
        ),
    ),
)

_URL = "https://portal.example/"
# Examples of the variables of the mails below, by name; those a mail wants
# otherwise are given with it. One without an example here is its context's
# default, or its own name in words.
_EXAMPLES = {
    "site_name": lambda: SiteSettings.load().site_name,
    "proposal_name": "Example proposal",
    "call_name": "Example call",
    "round_name": "Example round",
    "previous_round_name": "Example earlier round",
    "offering_name": "Example offering",
    "provider_name": "Example provider",
    "call_managing_organisation": "Example organisation",
    "proposal_creator_name": "Example applicant",
    "withdrawn_by": "Example applicant",
    "reviewer_name": "Example reviewer",
    "invitee_name": "Example reviewer",
    "reported_by": "Example evaluator",
    "expert_name": "Example evaluator",
    "role_name": "Rapporteur",
    "recorded_by": "Example call manager",
    "requested_by": "Example call manager",
    "invited_by_name": "Example call manager",
    "changed_by": "Example organisation",
    "reason": "Example reason.",
    "decline_reason": "Example reason.",
    "description": "Example description.",
    "message": "Example message.",
    "manager_notes": "Example message.",
    "invitation_message": "Example message.",
    "coi_type": "Collaboration",
    "decision": "accepted",
    "error": "Example error.",
    "conditions": "Example condition.",
    "contact_emails": ["support@provider.example"],
    "team_steps": "Technical assessment",
    "assignments": ["Rapporteur: Example proposal"],
    "score": 4,
    "max_score": "5",
    "criterion_max_score": "5",
    "criteria": [{"name": "Excellence", "weight": 2, "score": 5}],
    "submitted_reviews": 2,
    "pending_reviews": 1,
    "rejected_reviews": 0,
    "time_remaining_days": 3,
    "time_remaining_hours": 4,
    "total_proposals": 3,
    "total_reviews": 6,
    "items_count": 2,
    "item_count": 1,
    "recipient_name": "Example recipient",
    "slots": [
        {
            "offering_name": "Example offering",
            "call_name": "Example call",
            "proposal_name": "Example proposal",
            "step_name": "Technical assessment",
            "holder": "for the offering's managers",
            "due_at": _now,
            "overdue": False,
            "proposal_url": _URL,
        }
    ],
    "new_count": 1,
    "overdue_count": 0,
    "subject": "Example subject",
    "body": "Example message.",
    "audience": "applicant",
    "proposals": [{"name": "Example proposal", "summary": "Example summary."}],
    "rules": [
        {
            "component_type": "node_hours",
            "min_per_proposal": 100,
            "max_per_proposal": 1000,
            "default_amount": 500,
        }
    ],
    "pools": [
        {
            "component_type": "node_hours",
            "round_name": "Example round",
            "offered_total": 10000,
        }
    ],
    "link": f"{_URL}my-assignments/",
    "invitation_link": f"{_URL}reviewer-invitation/0/",
    "create_review_link": f"{_URL}call-management/0/proposals/",
}


def _example_of(name, field):
    if name in _EXAMPLES:
        return _EXAMPLES[name]
    if name.endswith("_url"):
        return _URL
    if field.annotation is typing.Any:
        # The contexts leave dates untyped.
        return _now
    if field.annotation is bool:
        return bool(field.default) if not field.is_required() else False
    return "" if field.is_required() else field.default


def _of_context(event, label, audience):
    """The mail type of notification ``event``, its variables read from the
    context the notification documents."""
    context_model = getattr(ProposalSection, event).context_model
    return MailType(
        event,
        "",
        label,
        audience,
        tuple(
            (name, field.description or "", _example_of(name, field))
            for name, field in context_model.model_fields.items()
        ),
    )


MAIL_TYPES = (
    STEP_EVENT_APPLICANT,
    STEP_EVENT_CALL_TEAM,
    MailType(
        "proposal_state_changed",
        "",
        "Proposal state changed (decision)",
        "applicant",
        (
            _SITE,
            ("new_state", "The proposal's new state.", "accepted"),
            ("previous_state", "Its state before.", "in_review"),
            _PROPOSAL,
            _PROPOSAL_URL,
            ("project_name", "The project granted, once accepted.", None),
            ("project_url", "Link to that project.", None),
            (
                "proposal_creator_name",
                "The name of the proposal's creator.",
                "Example applicant",
            ),
            ("update_date", "When the state changed.", _now),
            ("allocation_date", "When the grant starts running.", None),
            (
                "rejection_feedback",
                "The feedback given with the decision.",
                "",
            ),
            (
                "released_reports",
                "The reports released to the applicant that they read now, "
                "such as the final feedback: each with step_name and text, "
                "the text they read on the proposal.",
                [],
            ),
            (
                "allocated_resources",
                "The resources granted: each with name, provider_name and plan_name.",
                [],
            ),
            ("call_name", "The call's name, where calls are named.", "Example call"),
            ("review_period", "The round's review period in days.", 30),
            ("duration", "The requested or granted duration.", None),
        ),
    ),
    MailType(
        "new_proposal_submitted",
        "",
        "Proposal submitted, to the call managers",
        "call_manager",
        (
            _SITE,
            _PROPOSAL_URL,
            _PROPOSAL,
            (
                "proposal_creator_name",
                "The name of the proposal's creator.",
                "Example applicant",
            ),
            _CALL,
            _ROUND,
            ("submission_date", "When it was submitted.", _now),
        ),
    ),
    MailType(
        "review_assigned",
        "",
        "Review assigned, to the reviewer",
        "reviewer",
        (
            _SITE,
            ("reviewer_name", "The reviewer's name.", "Example reviewer"),
            _CALL,
            _PROPOSAL,
            (
                "proposal_creator_name",
                "The applicant's name, where the reviewer may read it.",
                "Example applicant",
            ),
            ("submission_date", "When the proposal was submitted.", _now),
            ("review_deadline", "When the review is due.", _now),
            (
                "link_to_reviews_list",
                "Link to the reviewer's reviews.",
                "https://portal.example/reviews/",
            ),
        ),
    ),
    MailType(
        "reviews_complete",
        "",
        "All reviews in, to the call managers",
        "call_manager",
        (
            _SITE,
            _PROPOSAL,
            ("submitter_name", "The proposal's creator.", "Example applicant"),
            _CALL,
            ("reviews_count", "How many reviews were submitted.", 2),
            ("average_score", "Their average score; none when unrated.", 4.5),
            ("max_score", "The highest score a review can have.", "5"),
            (
                "criterion_max_score",
                "The highest score a criterion can have.",
                "5",
            ),
            (
                "reviews",
                "The reviews: each with reviewer_name, score (on the call's "
                "scale; none when unrated), max_score, "
                "submitted_at and criteria -- the score on each criterion of "
                "the review's step, as name, weight and score (empty when the "
                "step has no criteria).",
                [
                    {
                        "reviewer_name": "Example reviewer",
                        "score": 4,
                        "max_score": "5",
                        "criteria": [
                            {"name": "Excellence", "weight": 2, "score": 5},
                            {"name": "Impact", "weight": 1, "score": 3},
                        ],
                        "submitted_at": _now,
                    }
                ],
            ),
            _PROPOSAL_URL,
        ),
    ),
    MailType(
        "proposal_decision_for_reviewer",
        "",
        "Decision on a reviewed proposal, to its reviewers",
        "reviewer",
        (
            _SITE,
            ("proposal_state", "The proposal's state.", "accepted"),
            _PROPOSAL_URL,
            _PROPOSAL,
            _CALL,
            ("decision_date", "When it was decided.", _now),
            ("rejection_reason", "The reason of a rejection.", None),
            ("reviewer_name", "The reviewer's name.", "Example reviewer"),
        ),
    ),
    *(
        MailType(
            event,
            "",
            label,
            "proposal_role",
            (
                _SITE,
                ("holder_name", "The role holder's name.", "Example evaluator"),
                ("role_name", "The evaluator role's name.", "Rapporteur"),
                ("is_lead", "Whether they lead the role.", False),
                _PROPOSAL,
                _CALL,
                _PROPOSAL_URL,
                (
                    "coi_confirmation_required",
                    "Whether they must confirm having no conflict of interest.",
                    False,
                ),
            ),
        )
        for event, label in (
            ("proposal_role_assigned", "Evaluator role given"),
            ("proposal_role_revoked", "Evaluator role taken away"),
        )
    ),
    MailType(
        "proposal_manager_changed",
        "",
        "Proposal handed over",
        "applicant",
        (
            _SITE,
            ("recipient_name", "The recipient's name.", "Example applicant"),
            ("is_new_manager", "Whether the recipient took it over.", True),
            (
                "is_previous_applicant",
                "Whether the recipient was the applicant, but no manager any more.",
                False,
            ),
            ("is_on_team", "Whether the recipient is on the proposal's team.", True),
            ("manager_name", "The new manager's name.", "Example applicant"),
            (
                "previous_manager_name",
                "The previous manager's name, or the previous applicant's.",
                "Example applicant 2",
            ),
            _PROPOSAL,
            _CALL,
            _PROPOSAL_URL,
        ),
    ),
    MailType(
        "contribution_delegated",
        "",
        "Contribution handed on",
        "delegation",
        (
            _SITE,
            ("event", "delegated, accepted, declined or revoked.", "delegated"),
            ("recipient_name", "The recipient's name.", "Example evaluator"),
            ("actor_name", "Who handed it on or answered.", "Example evaluator 2"),
            _STEP,
            ("offering_name", "The offering of the contribution.", ""),
            _PROPOSAL,
            _CALL,
            ("due_at", "When the contribution is due.", _now),
            _PROPOSAL_URL,
        ),
    ),
    MailType(
        "round_report_requested",
        "",
        "Round report requested, to its author",
        "round_report_author",
        (
            _SITE,
            _CALL,
            _ROUND,
            _STEP,
            ("proposals_count", "How many proposals the report covers.", 3),
            ("due_at", "When the report is due.", _now),
            ("days_left", "Days left, for a reminder.", None),
            (
                "report_url",
                "Link to the report.",
                "https://portal.example/round-reports/0/",
            ),
        ),
    ),
    MailType(
        "round_step_opened",
        "",
        "Round step opened, to the call managers",
        "call_manager",
        (
            _SITE,
            _CALL,
            _ROUND,
            _STEP,
            ("opened_by", "Who opened it.", "Example call manager"),
            ("reports_count", "How many reports were asked for.", 2),
            ("proposals_count", "How many proposals it covers.", 3),
            ("due_at", "When it is due.", _now),
            (
                "round_url",
                "Link to the call's rounds.",
                "https://portal.example/call/0/edit/?tab=rounds",
            ),
        ),
    ),
    *(
        _of_context(event, label, audience)
        for event, label, audience in (
            ("award_conditions", "Conditions of an award", "applicant"),
            (
                "proposal_submission_deadline_approaching",
                "Submission deadline approaching",
                "applicant",
            ),
            (
                "proposal_draft_carried_over",
                "Draft moved to the next round",
                "applicant",
            ),
            ("proposal_cancelled", "Draft canceled", "applicant"),
            ("proposal_withdrawn", "Proposal withdrawn", "call_manager"),
            ("conflict_reported", "Conflict of interest reported", "call_manager"),
            ("new_review_submitted", "Review submitted", "call_manager"),
            ("review_rejected", "Review sent back", "call_manager"),
            ("round_closing_for_managers", "Round closed", "call_manager"),
            ("round_results_adopted", "Round results adopted", "call_manager"),
            (
                "requested_offering_decision",
                "Provider answered the request for its offering",
                "call_manager",
            ),
            (
                "assignment_batch_expired",
                "Review assignments expired",
                "call_manager",
            ),
            (
                "reviewer_pool_invitation_expired",
                "Reviewer invitation expired",
                "call_manager",
            ),
            (
                "award_provision_failed",
                "Awarded resource could not be ordered",
                "call_manager",
            ),
            (
                "award_items_declined",
                "Applicant declined part of the award",
                "call_manager",
            ),
            ("reviewer_invitation", "Invitation to review for the call", "reviewer"),
            (
                "reviewer_assignment_invitation",
                "Proposals offered for review",
                "reviewer",
            ),
            (
                "assignment_expiry_reminder",
                "Offered reviews about to expire",
                "reviewer",
            ),
            ("round_opening_for_reviewers", "Round opened", "reviewer"),
            ("review_deadline_approaching", "Review deadline approaching", "reviewer"),
            (
                "expert_assignments_activated",
                "Expert contract signed, work opened",
                "expert",
            ),
            ("requested_offering_created", "Offering requested", "offering_team"),
            ("offering_round_opened", "Round opened", "offering_team"),
            (
                "call_offering_terms_changed",
                "Call changed its limits on the offering",
                "offering_team",
            ),
        )
    ),
)

# Worded by the call, but not switched off as a whole.
NOT_SWITCHABLE = {
    STEP_EVENT_MAIL: "Each notification rule of a step has its own switch.",
}

# Switched off by the call, but always in the portal's wording.
NOT_WORDED = {
    "reviewer_invitation": (
        "Sent to any address a call manager names, so what it says is not theirs."
    ),
}

_BY_KEY = {(t.mail_type, t.variant): t for t in MAIL_TYPES}

# The mail types of each "always sent" mail of the workflow description.
ALWAYS_SENT_MAIL_TYPES = {
    "proposal_decided": [("proposal_state_changed", "")],
    "proposal_submitted": [("new_proposal_submitted", "")],
    "reviews_completed": [("reviews_complete", "")],
    "review_assigned": [("review_assigned", "")],
    "proposal_decided_for_reviewer": [("proposal_decision_for_reviewer", "")],
    "evaluator_role_changed": [
        ("proposal_role_assigned", ""),
        ("proposal_role_revoked", ""),
    ],
    "manager_changed": [("proposal_manager_changed", "")],
    "contribution_delegated": [("contribution_delegated", "")],
    "change_request": [
        ("workflow_step_event", "applicant"),
        ("workflow_step_event", "call_team"),
    ],
    "changes_submitted": [("workflow_step_event", "call_team")],
    "contribution_approval": [("workflow_step_event", "call_team")],
    "reviews_closed": [("workflow_step_event", "call_team")],
    "round_step_opened": [("round_step_opened", "")],
    "round_report_requested": [("round_report_requested", "")],
    "round_report_due": [("round_report_requested", "")],
    "award_conditions": [("award_conditions", "")],
    "proposal_cancelled": [("proposal_cancelled", "")],
    "draft_carried_over": [("proposal_draft_carried_over", "")],
    "submission_deadline_approaching": [
        ("proposal_submission_deadline_approaching", "")
    ],
    "proposal_withdrawn": [("proposal_withdrawn", "")],
    "conflict_reported": [("conflict_reported", "")],
    "review_submitted": [("new_review_submitted", "")],
    "review_declined": [("review_rejected", "")],
    "round_adopted": [("round_results_adopted", "")],
    "round_cutoff": [("round_closing_for_managers", "")],
    "offering_request_decided": [("requested_offering_decision", "")],
    "offering_requested": [("requested_offering_created", "")],
    "assignment_batch_expired": [("assignment_batch_expired", "")],
    "pool_invitation_expired": [("reviewer_pool_invitation_expired", "")],
    "review_deadline_approaching": [("review_deadline_approaching", "")],
    "round_started": [("round_opening_for_reviewers", "")],
    "pool_invitation": [("reviewer_invitation", "")],
    "assignment_batch_sent": [("reviewer_assignment_invitation", "")],
    "assignment_expiring": [("assignment_expiry_reminder", "")],
    "expert_assignments_activated": [("expert_assignments_activated", "")],
    "offering_round_opened": [("offering_round_opened", "")],
    "call_offering_terms_changed": [("call_offering_terms_changed", "")],
    "award_provision_failed": [("award_provision_failed", "")],
    "award_items_declined": [("award_items_declined", "")],
}


# The always-sent mails a call neither words nor switches off, by their event:
# they can only be previewed.
PREVIEW_ONLY = {
    # One digest covers the work of several calls.
    "offering_team_digest": _of_context(
        "offering_team_digest",
        "Daily digest of the offering team's work",
        "offering_team",
    ),
    # Written and sent by a call manager by hand.
    "call_manager_message": _of_context(
        "proposal_manager_message",
        "A call manager's own message to chosen proposals",
        "applicant",
    ),
}


def get_type(mail_type, variant=""):
    return _BY_KEY.get((mail_type, variant or ""))


def is_worded(mail_type_def):
    """Whether a call may word the mail type itself."""
    return mail_type_def is not None and mail_type_def.mail_type not in NOT_WORDED


def step_event_variant(is_applicant):
    return (
        STEP_EVENT_APPLICANT.variant if is_applicant else STEP_EVENT_CALL_TEAM.variant
    )


def type_of(mail):
    """The mail type of a built mail (``tasks.Mail``), or None for one a
    call cannot word."""
    if mail.app != APP:
        return None
    if mail.event_type == "workflow_step_event":
        return get_type(
            mail.event_type, step_event_variant(mail.audience == "applicant")
        )
    return get_type(mail.event_type, "")


# =============================================================================
# Switching a mail off on one call
# =============================================================================


def switchable_types():
    """The mail types a call may switch off, in the order they are listed.
    None has a variant: a mail is switched off for everyone it goes to."""
    return [t for t in MAIL_TYPES if t.mail_type not in NOT_SWITCHABLE]


def is_switchable(mail_type):
    return any(t.mail_type == mail_type for t in switchable_types())


def switched_off(call) -> set:
    """The mail types ``call`` switched off."""
    if getattr(call, "pk", None) is None:
        return set()
    return set(
        CallNotificationSetting.objects.filter(call=call, is_enabled=False).values_list(
            "mail_type", flat=True
        )
    )


def settings_of(call) -> list[dict]:
    """Every mail ``call`` may switch off, with whether it is on: by the
    call, and for the whole portal."""
    stored = {
        setting.mail_type: setting
        for setting in CallNotificationSetting.objects.filter(call=call).select_related(
            "updated_by"
        )
    }
    enabled_by_portal = set(
        Notification.objects.filter(
            key__startswith=f"{APP}.", enabled=True
        ).values_list("key", flat=True)
    )
    rows = []
    for definition in switchable_types():
        setting = stored.get(definition.mail_type)
        user = setting.updated_by if setting else None
        rows.append(
            {
                "mail_type": definition.mail_type,
                "label": definition.label,
                "audience": definition.audience,
                "is_enabled": setting.is_enabled if setting else True,
                "enabled_by_portal": f"{APP}.{definition.mail_type}"
                in enabled_by_portal,
                "updated_by_name": (user.full_name or user.username) if user else None,
                "modified": setting.modified if setting else None,
            }
        )
    return rows


def is_sent(mail) -> bool:
    """Whether ``mail`` would be sent: neither the portal nor its call
    switched it off."""
    return bool(
        core_utils.notification_enabled(mail.app, mail.event_type)
    ) and call_sends(mail)


def call_sends(mail) -> bool:
    """Whether the call of ``mail`` leaves it switched on; one about no call,
    or that no call may switch off, always is."""
    if mail.app != APP or not is_switchable(mail.event_type):
        return True
    return mail.event_type not in switched_off(mail.call)


def variable_names(mail_type_def):
    return [name for name, _description, _example in mail_type_def.variables]


def example_context(mail_type_def):
    context = {}
    for name, _description, example in mail_type_def.variables:
        context[name] = _example(example)
    return context


def _example(value):
    if callable(value):
        return value()
    if isinstance(value, dict):
        return {k: _example(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_example(v) for v in value]
    return value


# =============================================================================
# The sandbox
# =============================================================================


def _plain(value, depth=0):
    """``value`` as plain data: text, numbers, dates, and lists and mappings
    of them. Anything else is its text."""
    if depth > MAX_NESTING:
        return ""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        # A plain str: a value marked safe would bypass autoescaping.
        return str.__str__(value) if type(value) is not str else value
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value
    if isinstance(value, dict):
        return {
            str(k): _plain(v, depth + 1)
            for k, v in list(value.items())[:MAX_LIST_ITEMS]
            if not str(k).startswith("_")
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(v, depth + 1) for v in list(value)[:MAX_LIST_ITEMS]]
    return str.__str__(str(value))


def sandbox_context(context, mail_type_def):
    """The documented variables of ``mail_type_def`` from ``context``, as
    plain data: nothing else of the context reaches an override."""
    return {name: _plain(context.get(name)) for name in variable_names(mail_type_def)}


def _loop_depth(nodelist, depth=0):
    deepest = depth
    for node in nodelist:
        inner = depth + 1 if isinstance(node, ForNode) else depth
        deepest = max(deepest, inner)
        for attr in getattr(node, "child_nodelists", ()):
            child = getattr(node, attr, None)
            if child:
                deepest = max(deepest, _loop_depth(child, inner))
        # ``if`` keeps its branches in conditions_nodelists.
        for _condition, child in getattr(node, "conditions_nodelists", ()):
            deepest = max(deepest, _loop_depth(child, inner))
    return deepest


def compile_source(source, field):
    try:
        template = Template(source, engine=_ENGINE)
    except TemplateSyntaxError as error:
        raise OverrideError({field: [f"Template error: {error}"]})
    if _loop_depth(template.nodelist) > MAX_LOOP_DEPTH:
        raise OverrideError(
            {field: [f"Loops may be nested {MAX_LOOP_DEPTH} deep at most."]}
        )
    return template


# Names a template may use besides the variables: Django's literals, and
# the loop's own counter.
_BUILTIN_NAMES = frozenset({"True", "False", "None", "forloop"})


def _expressions(value):
    """The filter expressions held by a node attribute or an ``if``
    condition: in a list, a mapping, or an operator's operands."""
    if isinstance(value, FilterExpression):
        yield value
    elif isinstance(value, TemplateLiteral):
        yield value.value
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _expressions(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _expressions(item)
    elif isinstance(value, TokenBase):
        yield from _expressions(getattr(value, "first", None))
        yield from _expressions(getattr(value, "second", None))


def _lookups(expression, skip_subject=False):
    """The variable lookups of a filter expression -- its subject and the
    arguments of its filters -- each as its dotted parts."""
    subjects = [] if skip_subject else [expression.var]
    for _func, args in expression.filters:
        subjects.extend(arg for is_lookup, arg in args if is_lookup)
    for subject in subjects:
        if isinstance(subject, Variable) and subject.lookups:
            yield subject.lookups


# What a template may call on a mapping variable besides its keys.
_MAPPING_METHODS = frozenset({"items", "keys", "values"})

# A name the template binds itself, with no example to check it against.
_UNCHECKED = object()


def _loop_item(node, scope):
    """The example of one item of the sequence ``{% for %}`` walks: a
    mapping, when the sequence is a plain list variable of mappings and the
    loop binds one name; else unchecked."""
    sequence = node.sequence
    lookups = getattr(sequence.var, "lookups", None)
    if len(node.loopvars) != 1 or sequence.filters or not lookups:
        return _UNCHECKED
    example = scope.get(lookups[0], _UNCHECKED) if len(lookups) == 1 else None
    if isinstance(example, list) and example and isinstance(example[0], dict):
        return example[0]
    return _UNCHECKED


def _walk(nodelist, used, scope):
    """Collect into ``used``, as ``(lookups, scope)``, the lookups of every
    tag and variable of ``nodelist``, branches never taken included, each
    with the names it can see: the variables, and what the template binds
    itself -- loop and ``with`` names within their block, ``as`` names
    after their tag."""
    for node in nodelist:
        for attr, value in vars(node).items():
            if attr in ("nodelist", "token", "origin") or attr.startswith("nodelist"):
                continue
            if attr == "conditions_nodelists":
                for condition, _child in value:
                    for expression in _expressions(condition):
                        used.extend((parts, scope) for parts in _lookups(expression))
                continue
            for expression in _expressions(value):
                # ``{% filter %}`` filters its own output, held as ``var``.
                used.extend(
                    (parts, scope)
                    for parts in _lookups(
                        expression, skip_subject=isinstance(node, FilterNode)
                    )
                )
        inner = scope
        if isinstance(node, ForNode):
            item = _loop_item(node, scope)
            inner = {**scope, **{name: item for name in node.loopvars}}
        elif isinstance(node, WithNode):
            inner = {**scope, **{name: _UNCHECKED for name in node.extra_context}}
        for attr in getattr(node, "child_nodelists", ()):
            child = getattr(node, attr, None)
            if child:
                # An empty loop binds nothing.
                bound = scope if attr == "nodelist_empty" else inner
                _walk(child, used, bound)
        for _condition, child in getattr(node, "conditions_nodelists", ()):
            _walk(child, used, scope)
        for name in ("asvar", "variable_name"):
            if getattr(node, name, None):
                # A new scope: lookups recorded before the tag keep theirs.
                scope = {**scope, getattr(node, name): _UNCHECKED}


def known_variables(mail_type_def):
    """The variables a wording of ``mail_type_def`` may name, by name, with
    their example: its own, and those of the other audiences of the same
    mail, which reach it empty (the applicant's step mail names no
    outcome), so that the portal's one template for all of them is a valid
    start."""
    known = {}
    for definition in MAIL_TYPES:
        if definition.mail_type != mail_type_def.mail_type:
            continue
        for name, _description, example in definition.variables:
            known.setdefault(name, example)
    for name, _description, example in mail_type_def.variables:
        known[name] = example
    return known


def unknown_variables(template, mail_type_def):
    """Names ``template`` uses that are no variable of its mail type, in
    the order they appear: also in branches an example never takes, names
    bound by a loop or ``with`` used outside it, and keys a mapping
    variable or a loop's item does not have (``counts.submited``)."""
    known = {
        name: _example(example)
        for name, example in known_variables(mail_type_def).items()
    }
    used = []
    _walk(template.nodelist, used, known)
    unknown = []
    for parts, scope in used:
        name = parts[0]
        if name in _BUILTIN_NAMES:
            continue
        if name not in scope:
            label = name
        else:
            example = scope[name]
            if not (isinstance(example, dict) and example and len(parts) > 1):
                continue
            key = parts[1]
            if key in example or key in _MAPPING_METHODS or key.isdigit():
                continue
            label = f"{name}.{key}"
        if label not in unknown:
            unknown.append(label)
    return unknown


WORDING_FIELDS = ("subject", "body_text", "body_html")


def check_variables(mail_type_def, subject, body_text, body_html, fields=None):
    """Raise ``OverrideError`` naming, by field, what a wording uses that
    is no variable of its mail type: such a name would be sent empty. Only
    ``fields``, when given."""
    errors = {}
    for field, source in zip(WORDING_FIELDS, (subject, body_text, body_html)):
        if fields is not None and field not in fields:
            continue
        if not (source or "").strip():
            continue
        names = unknown_variables(compile_source(source, field), mail_type_def)
        if names:
            listed = ", ".join(names)
            errors[field] = [
                f"Not a variable of this mail: {listed}. See the variables "
                "this mail provides."
            ]
    if errors:
        raise OverrideError(errors)


def _check_sizes(subject, body_text, body_html):
    errors = {}
    for field, value, limit in (
        ("subject", subject, MAX_SUBJECT),
        ("body_text", body_text, MAX_BODY_TEXT),
        ("body_html", body_html, MAX_BODY_HTML),
    ):
        if value and len(value) > limit:
            errors[field] = [f"Ensure this field has no more than {limit} characters."]
    if errors:
        raise OverrideError(errors)


def sandbox_render(mail_type_def, subject, body_text, body_html, context):
    """``(subject, text, html)`` of an override rendered in the sandbox with
    ``context`` reduced to the documented variables. An empty HTML body is
    the text body, escaped, line breaks kept."""
    _check_sizes(subject, body_text, body_html)
    plain = sandbox_context(context, mail_type_def)
    rendered = {}
    errors = {}
    for field, source, autoescape in (
        ("subject", subject, False),
        ("body_text", body_text, False),
        ("body_html", body_html, True),
    ):
        if field == "body_html" and not (source or "").strip():
            continue
        try:
            template = compile_source(source or "", field)
            output = template.render(Context(plain, autoescape=autoescape))
        except OverrideError as error:
            errors.update(error.errors)
            continue
        except Exception as error:  # noqa: BLE001 -- told to the editor
            errors[field] = [f"The template cannot be rendered: {error}"]
            continue
        if len(output) > MAX_RENDERED:
            errors[field] = [
                f"The rendered mail is longer than {MAX_RENDERED} characters."
            ]
            continue
        rendered[field] = output
    if errors:
        raise OverrideError(errors)
    text = rendered["body_text"].strip()
    html = rendered.get("body_html")
    if html is None:
        html = defaultfilters.linebreaks_filter(text, autoescape=True)
    # A subject is one line.
    subject_line = " ".join(rendered["subject"].split())
    return subject_line, text, html


def changed_fields(stored, subject, body_text, body_html):
    """The fields of a wording that differ from the ``stored`` one: all of
    them, without one."""
    values = dict(zip(WORDING_FIELDS, (subject, body_text, body_html)))
    if stored is None:
        return set(values)
    return {
        field
        for field, value in values.items()
        if (value or "") != (getattr(stored, field) or "")
    }


def stored_override(call, mail_type_def, call_step=None):
    """The wording saved for ``mail_type_def`` on ``call`` -- the step's
    own with ``call_step``, else the call's -- switched off or not."""
    if call is None or mail_type_def is None:
        return None
    return CallNotificationOverride.objects.filter(
        call=call,
        mail_type=mail_type_def.mail_type,
        variant=mail_type_def.variant,
        workflow_step=call_step,
    ).first()


def validate(
    mail_type_def, subject, body_text, body_html, check_names=True, stored=None
):
    """Raise ``OverrideError`` unless the wording renders against an example
    context of its mail type and, with ``check_names``, names only its
    variables: in the fields that differ from the ``stored`` wording, when
    given, so that a wording saved before the check (or imported, which
    leaves names unchecked to keep what a call sends today) can still be
    switched off and previewed as it is."""
    errors = {}
    if not (subject or "").strip():
        errors["subject"] = ["This field may not be blank."]
    if not (body_text or "").strip():
        errors["body_text"] = ["This field may not be blank."]
    if errors:
        raise OverrideError(errors)
    sandbox_render(
        mail_type_def, subject, body_text, body_html, example_context(mail_type_def)
    )
    if check_names:
        check_variables(
            mail_type_def,
            subject,
            body_text,
            body_html,
            fields=changed_fields(stored, subject, body_text, body_html),
        )


# =============================================================================
# Resolving a mail's wording
# =============================================================================


def steps_may_word(mail_type_def):
    """Whether a step may word ``mail_type_def`` for itself: the step mail
    only, every other mail is about the call or a person, not a step."""
    return mail_type_def is not None and mail_type_def.mail_type == STEP_EVENT_MAIL


def active_override(call_id, mail_type_def, call_step_id=None):
    """The wording ``mail_type_def`` is sent in on the call: the step's own,
    when the mail is about a step that words it, else the call's. A wording
    switched off is passed over."""
    if call_id is None or not is_worded(mail_type_def):
        return None
    overrides = CallNotificationOverride.objects.filter(
        call_id=call_id,
        mail_type=mail_type_def.mail_type,
        variant=mail_type_def.variant,
        enabled=True,
    )
    if call_step_id is not None and steps_may_word(mail_type_def):
        own = overrides.filter(workflow_step_id=call_step_id).first()
        if own is not None:
            return own
    return overrides.filter(workflow_step__isnull=True).first()


def call_override_render(mail):
    """``(subject, text, html)`` of ``mail`` in its call's own wording, or
    None when the call has none for it, or it fails to render."""
    rendered, _override = _render_call_override(mail)
    return rendered


def _render_call_override(mail):
    """``((subject, text, html), override)`` of ``mail`` in its call's own
    wording, or ``(None, None)``."""
    call = getattr(mail, "call", None)
    mail_type_def = type_of(mail)
    call_step = getattr(mail, "call_step", None)
    override = active_override(
        getattr(call, "pk", None), mail_type_def, getattr(call_step, "pk", None)
    )
    if override is None:
        return None, None
    try:
        rendered = sandbox_render(
            mail_type_def,
            override.subject,
            override.body_text,
            override.body_html,
            mail.context,
        )
    except OverrideError as error:
        logger.warning(
            "The wording of %s on call %s cannot be rendered (%s); the "
            "portal's is sent instead.",
            mail_type_def.key,
            getattr(call, "uuid", None),
            error.errors,
        )
        return None, None
    return rendered, override


SOURCE_CALL = "call"
SOURCE_STEP = "step"
SOURCE_PORTAL = "portal"
SOURCE_DEFAULT = "default"


def _paths(mail_type, template_variant=None):
    return {
        suffix: core_utils.find_template_from_registry(
            APP, mail_type, suffix, template_variant
        )
        for suffix in ("subject.txt", "message.txt", "message.html")
    }


def portal_overridden(mail_type, template_variant=None):
    """Whether staff reworded the mail for the whole portal."""
    paths = [p for p in _paths(mail_type, template_variant).values() if p]
    return (
        NotificationTemplate.objects.filter(path__in=paths).exclude(content="").exists()
    )


def render(mail):
    """``(subject, text, html, source)`` of ``mail`` as it is sent:
    ``source`` says whose wording it is."""
    rendered, override = _render_call_override(mail)
    if rendered is not None and override is not None:
        source = SOURCE_STEP if override.workflow_step_id else SOURCE_CALL
        return (*rendered, source)
    subject, text, html = core_utils.render_mail(
        mail.app, mail.event_type, mail.context, mail.template_variant
    )
    source = (
        SOURCE_PORTAL
        if portal_overridden(mail.event_type, mail.template_variant)
        else SOURCE_DEFAULT
    )
    return subject, text, html, source


# The applicant's mails with templates named access_request_*
# (``tasks._applicant_variant``).
_ACCESS_REQUEST_WORDED = frozenset(
    {
        "proposal_state_changed",
        "proposal_cancelled",
        "proposal_draft_carried_over",
        "proposal_submission_deadline_approaching",
    }
)


def portal_template_variant(mail_type_def):
    """The template set the portal words the mail with: a portal hiding
    calls from its applicants words their proposals as access requests."""
    if mail_type_def.mail_type in _ACCESS_REQUEST_WORDED and not names_calls():
        return mail_type_def.mail_type.replace("proposal_", "access_request_", 1)
    return None


def portal_sources(mail_type_def):
    """The portal's wording of a mail type as template sources: where an
    override starts from."""
    paths = _paths(mail_type_def.mail_type, portal_template_variant(mail_type_def))
    sources = {}
    for field, suffix in (
        ("subject", "subject.txt"),
        ("body_text", "message.txt"),
        ("body_html", "message.html"),
    ):
        try:
            template = cast(DjangoTemplate, get_template(paths[suffix]))
            sources[field] = template.template.source.strip()
        except Exception:  # noqa: BLE001 -- a mail type without a template
            sources[field] = ""
    return sources


# =============================================================================
# Export and import
# =============================================================================

EXPORTED_FIELDS = (
    "mail_type",
    "variant",
    "subject",
    "body_text",
    "body_html",
    "enabled",
)


def _dump_one(override):
    entry = {field: getattr(override, field) for field in EXPORTED_FIELDS}
    # A step's wording names its step by key; the call's names none, so a
    # call without step wording exports as before.
    if override.workflow_step_id:
        entry["step"] = override.workflow_step.key
    return entry


def dump(call):
    return [
        _dump_one(override)
        for override in call.notification_overrides.select_related(
            "workflow_step"
        ).order_by("mail_type", "variant", "workflow_step__order", "id")
    ]


def dump_settings(call):
    """The mails the call switched off. One switched on again exports as one
    never switched off."""
    return [
        {"mail_type": mail_type, "is_enabled": False}
        for mail_type in sorted(switched_off(call))
    ]


def describe_override(entry):
    key = mail_key(entry.get("mail_type") or "", entry.get("variant") or "")
    step = entry.get("step")
    return f"{key}@{step}" if step else key
