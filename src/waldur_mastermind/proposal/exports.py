"""CSV and Excel exports of a call's proposals and reviews.

Panel meetings, funding-body reporting and archiving all work from a
spreadsheet of proposals. The table export in the frontend can only write the
columns a list happens to show, and the figures a panel actually needs — the
amount requested per offering component, the current workflow step, the review
scores — are not among them. Paging a large call through the API to collect
them is slow besides, so the call writes the file itself.

The column set is derived from the *call*, not from the proposals that happen
to match the filters, so every row of one call's export has the same shape and
two exports of the same call are comparable.

The Excel workbook is the same rows in another format: one row builder feeds
both writers, so the columns and what is left out cannot drift apart. openpyxl
is imported inside :func:`xlsx_response` only, so processes that never write a
workbook never load it — see "Lazy imports for heavy optional dependencies" in
CLAUDE.md.
"""

import csv
import itertools
import math
import re
import tempfile
from collections import Counter
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation

from django.db.models import Exists, OuterRef, Prefetch
from django.http import FileResponse, StreamingHttpResponse

from waldur_mastermind.marketplace.enums import BillingTypes
from waldur_mastermind.proposal import (
    contributions,
    models,
    request_checklists,
    review_scale,
    science_fields,
    step_scores,
    utils,
)
from waldur_mastermind.proposal.enums import (
    AwardedItemResponses,
    RequestedOfferingStates,
    WorkflowStepInstanceStatuses,
)


class Echo:
    """Write-only file-like object that hands each written row straight back.

    ``csv.writer`` needs something with ``write``; a streaming response needs
    an iterator of strings. This is the adapter between the two.
    """

    def write(self, value):
        return value


# Characters that make a spreadsheet read a cell as a formula.
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _is_number(value: str) -> bool:
    try:
        return Decimal(value).is_finite()
    except InvalidOperation:
        return False


def _safe_cell(value):
    """Neutralise text a spreadsheet would run as a formula.

    Proposal names, applicant profiles and review comments are written by
    applicants and reviewers, and the file is opened by call managers — a
    name like ``=HYPERLINK(...)`` would otherwise execute on their machine.
    A leading apostrophe makes Excel and LibreOffice show the text as typed.
    Numbers pass through, so a negative amount stays a number.
    """
    if (
        isinstance(value, str)
        and value.startswith(FORMULA_PREFIXES)
        and not _is_number(value)
    ):
        return f"'{value}"
    return value


def _text(value) -> str:
    return "" if value is None else str(value)


def _timestamp(value) -> str:
    return value.isoformat() if value else ""


def _active_steps_prefetch(prefix=""):
    """The proposals' active steps, for ``_step_label``."""
    return Prefetch(
        f"{prefix}workflow_step_instances",
        queryset=models.ProposalWorkflowStepInstance.objects.filter(
            status=WorkflowStepInstanceStatuses.ACTIVE
        )
        .select_related("call_step")
        .order_by("order", "id"),
        to_attr="active_step_instances",
    )


def _step_label(proposal) -> str:
    """Name of the call step the proposal stands in, blank outside the workflow;
    the names of all of them while several of a stage run at once."""
    if proposal.current_step_id is None:
        return ""
    active = getattr(proposal, "active_step_instances", None) or []
    if len(active) > 1:
        return " · ".join(i.call_step.name or i.step for i in active)
    return proposal.current_step.call_step.name


def _is_requestable(component) -> bool:
    """Components an applicant can name an amount for.

    The same set :meth:`Proposal.offerings_missing_requested_amounts` checks:
    a limit component, or a one-time component bought by the month.
    """
    if component.billing_type == BillingTypes.LIMIT:
        return True
    return component.billing_type == BillingTypes.ONE_TIME and component.is_prepaid


def criterion_columns(call: models.Call) -> list[tuple[str, str]]:
    """``(criterion key, header)`` for every criterion of the call's steps.

    A criterion is headed by its name, and by its step's name as well where
    another step of the call has a criterion of the same name.
    """
    criteria = list(
        models.WorkflowCriterion.objects.filter(workflow_step__call=call)
        .select_related("workflow_step")
        .order_by("workflow_step__order", "workflow_step__id", "order", "id")
    )
    repeated = {
        name
        for name, count in Counter(criterion.name for criterion in criteria).items()
        if count > 1
    }
    return [
        (
            contributions.criterion_key(criterion),
            f"{criterion.workflow_step.name}: {criterion.name}"
            if criterion.name in repeated
            else criterion.name,
        )
        for criterion in criteria
    ]


class CallExportSchema:
    """The columns one call's proposal export uses, resolved once per export.

    Walking the call's requested offerings here rather than per proposal keeps
    the export to a fixed number of queries no matter how many proposals it
    covers.
    """

    def __init__(self, call: models.Call):
        self.call = call
        # (offering_id, component_type, header). Keyed on the offering rather
        # than on the call's entry for it: a call may hold more than one entry
        # for the same offering (a superseded request beside the accepted one),
        # and a panel wants one column per thing asked for, not one per row of
        # the call's configuration.
        self.component_columns: list[tuple[int, str, str]] = []
        self.offering_of_requested_offering: dict[int, int] = {}
        # Requested offerings bought by the month, which is what the project's
        # length is derived from when the call does not fix one.
        self.prepaid_requested_offering_ids: set[int] = set()
        self.criterion_columns = criterion_columns(call)
        # Whether applicants may decline part of their award, which the
        # export then says per proposal. Other calls keep their shape.
        self.has_optional_offerings = call.requestedoffering_set.filter(
            optional_to_accept=True
        ).exists()

        # What the assessment steps scored, and which proposals are below a
        # step's passing line. Likewise only where the call has either.
        self.has_step_scores = step_scores.call_has_evaluated_steps(call)
        self.has_passing_line = step_scores.call_has_passing_line(call)

        # An offering gets columns once it can carry amounts: when it is
        # accepted, or when proposals already asked for it before it was
        # cancelled. A pending offering cannot be requested against yet, so it
        # would only add columns that are empty on every row. Read across the
        # whole call, not the filtered proposals, so the shape stays stable.
        used_requested_offering_ids = set(
            models.RequestedResource.objects.filter(proposal__round__call=call)
            .values_list("requested_offering_id", flat=True)
            .distinct()
        )
        requested_offerings = (
            call.requestedoffering_set.select_related("offering")
            .prefetch_related("offering__components")
            .order_by("offering__name", "id")
        )
        seen: set[tuple[int, str]] = set()
        for requested_offering in requested_offerings:
            offering = requested_offering.offering
            self.offering_of_requested_offering[requested_offering.id] = offering.id
            components = sorted(
                offering.components.all(), key=lambda c: (c.name, c.type)
            )
            if requested_offering.state == RequestedOfferingStates.ACCEPTED and any(
                component.is_prepaid for component in components
            ):
                self.prepaid_requested_offering_ids.add(requested_offering.id)
            if (
                requested_offering.state != RequestedOfferingStates.ACCEPTED
                and requested_offering.id not in used_requested_offering_ids
            ):
                continue
            for component in components:
                if not _is_requestable(component):
                    continue
                key = (offering.id, component.type)
                if key in seen:
                    continue
                seen.add(key)
                header = f"{offering.name} / {component.name}"
                if component.measured_unit:
                    header = f"{header} ({component.measured_unit})"
                self.component_columns.append((*key, header))

    def step_score_headers(self) -> list[str]:
        return [
            *([STEP_SCORES_HEADER] if self.has_step_scores else []),
            *([BELOW_LINE_HEADER] if self.has_passing_line else []),
        ]

    def step_score_cells(self, proposal, readable) -> list[str]:
        """The cells under ``step_score_headers``, blank for a reader who
        does not read the proposal's step scores."""
        if not self.has_step_scores:
            return []
        evaluations = (
            step_scores.of_proposals([proposal.pk]).get(proposal.pk, [])
            if readable
            else []
        )
        return [
            step_scores.scores_text(evaluations),
            *(
                [step_scores.failures_text(evaluations)]
                if self.has_passing_line
                else []
            ),
        ]

    def duration_label(self, proposal: models.Proposal) -> str:
        """The project length, unit included, as the call resolves it.

        Mirrors :func:`proposal.utils.requested_duration_label` minus its
        already-allocated branch, which needs a query per proposal. Months and
        days are never converted into each other — a day count is true only
        relative to the date it was measured from.
        """
        fixed_days = self.call.fixed_duration_in_days
        if fixed_days:
            return f"{fixed_days} days"

        if proposal.requested_duration_months:
            months = proposal.requested_duration_months
            return "1 month" if months == 1 else f"{months} months"

        lengths = [
            months
            for requested_resource in proposal.requestedresource_set.all()
            if requested_resource.requested_offering_id
            in self.prepaid_requested_offering_ids
            and (months := utils.requested_months(requested_resource)) is not None
        ]
        if not lengths:
            return ""
        months = max(lengths)
        return "1 month" if months == 1 else f"{months} months"


def primary_sub_domain_name(proposal):
    sub_domain = science_fields.primary_sub_domain(proposal)
    return sub_domain.name if sub_domain else ""


PROPOSAL_HEADERS = [
    "Proposal ID",
    "Name",
    "Round",
    "Applicant",
    "Applicant email",
    "Organisation",
    "State",
    "Workflow step",
    "Created",
    "Submitted",
    "Primary science sub-domain",
    # Every field with its share, e.g. "Astrophysics 60%; Plasma physics 40%".
    "Science fields",
    # What the proposal asks for. What was granted is not read back here — it
    # needs a query per proposal — so the header must not claim more.
    "Requested duration",
]

# The columns headed by the call's own label of the field, where it has one.
FIELD_HEADERS = {
    "Name": "name",
    "Proposal name": "name",
    "Science fields": "science_fields",
    "Panel": "panel",
}


def field_headers(call: models.Call, headers: list[str]) -> list[str]:
    """``headers`` with the fields' columns headed by the call's labels."""
    labels = models.CallProposalFieldConfig.labels_for_call(call)
    return [labels.get(FIELD_HEADERS.get(header, ""), header) for header in headers]


def unique_headers(headers) -> list[str]:
    """``headers`` told apart: a repeated one -- the same question twice in a
    form, two offerings of one name -- gets " (2)", " (3)" and so on."""
    seen: dict[str, int] = {}
    taken = set(headers)
    result = []
    for header in headers:
        count = seen.get(header, 0) + 1
        seen[header] = count
        if count == 1:
            result.append(header)
            continue
        candidate = f"{header} ({count})"
        while candidate in taken:
            count += 1
            candidate = f"{header} ({count})"
        seen[header] = count
        taken.add(candidate)
        result.append(candidate)
    return result


def labelled_headers(call: models.Call, headers: list[str], others) -> list[str]:
    """The header row: ``field_headers``, then ``others``. A label may repeat
    another column's header -- "Proposal ID" for the name, beside the
    proposal's ID -- so a call with labels has its headers told apart."""
    named = field_headers(call, headers)
    row = [*named, *others]
    return row if named == headers else unique_headers(row)


# The offerings whose award the applicant declined, on calls that let them.
DECLINED_HEADER = "Declined by applicant"

STEP_SCORES_HEADER = "Step scores"
BELOW_LINE_HEADER = "Below the passing line"

PROPOSAL_REVIEW_HEADERS = [
    "Reviews assigned",
    "Reviews submitted",
    "Average score",
    "Scores",
]

MAX_SCORE_HEADER = "Maximum score"

REVIEW_HEADERS = [
    "Proposal ID",
    "Proposal",
    "Round",
    "Proposal step",
    "Reviewer",
    "Reviewer email",
    "State",
    "Score",
    "Public comment",
    "Review due",
    "Created",
]


def proposal_queryset(
    call,
    round_uuid=None,
    states=None,
    applicant_uuid=None,
    name=None,
    proposal_uuids=None,
    panel=None,
    call_step=None,
):
    """The proposals the export covers.

    Mirrors the filters the proposal list offers, so a manager who filters the
    table and exports it gets the rows they were looking at. The list's
    organisation filter has no counterpart: every proposal of one call shares
    its managing organisation, so it cannot discriminate here. ``panel`` keeps
    the proposals routed to that panel, ``call_step`` those standing in that
    step of the call now -- one of their active steps, where several of a
    stage run at once.
    """
    queryset = models.Proposal.objects.filter(round__call=call)
    if round_uuid:
        queryset = queryset.filter(round__uuid=round_uuid)
    if panel is not None:
        queryset = queryset.filter(panel=panel)
    if call_step is not None:
        queryset = queryset.filter(
            Exists(
                models.ProposalWorkflowStepInstance.objects.filter(
                    proposal=OuterRef("pk"),
                    call_step=call_step,
                    status=WorkflowStepInstanceStatuses.ACTIVE,
                )
            )
        )
    if states:
        queryset = queryset.filter(state__in=states)
    if applicant_uuid:
        queryset = queryset.filter(created_by__uuid=applicant_uuid)
    if proposal_uuids:
        queryset = queryset.filter(uuid__in=proposal_uuids)
    if name:
        queryset = queryset.filter(name__icontains=name)
    return (
        queryset.select_related(
            "round",
            "created_by",
            "current_step__call_step",
        )
        .prefetch_related(
            "requestedresource_set",
            "review_set",
            _active_steps_prefetch(),
            science_fields.prefetch(),
        )
        .order_by("round__cutoff_time", "slug", "id")
    )


def review_queryset(
    call,
    round_uuid=None,
    states=None,
    reviewer_uuid=None,
    proposal_uuids=None,
    proposal_name=None,
    panel=None,
    call_step=None,
):
    """The reviews the export covers — the review list's filters, as above.
    ``panel`` keeps the reviews of the proposals routed to that panel,
    ``call_step`` the reviews given in that step (``reviews_in_step``)."""
    queryset = models.Review.objects.filter(proposal__round__call=call)
    if round_uuid:
        queryset = queryset.filter(proposal__round__uuid=round_uuid)
    if panel is not None:
        queryset = queryset.filter(proposal__panel=panel)
    if call_step is not None:
        queryset = queryset.filter(
            pk__in=contributions.reviews_in_step(call_step).values("pk")
        )
    if states:
        queryset = queryset.filter(state__in=states)
    if reviewer_uuid:
        queryset = queryset.filter(reviewer__uuid=reviewer_uuid)
    if proposal_uuids:
        queryset = queryset.filter(proposal__uuid__in=proposal_uuids)
    if proposal_name:
        queryset = queryset.filter(proposal__name__icontains=proposal_name)
    return (
        queryset.select_related(
            "proposal",
            "proposal__round",
            "proposal__current_step__call_step",
            "reviewer",
        )
        .prefetch_related(_active_steps_prefetch("proposal__"))
        .order_by("proposal__slug", "created", "id")
    )


def proposal_rows(
    schema: CallExportSchema, queryset, reads_step_scores=lambda proposal: False
) -> Iterator[list]:
    """One row per proposal; ``reads_step_scores`` says of which the reader
    reads the step scores."""
    yield labelled_headers(
        schema.call,
        PROPOSAL_HEADERS,
        [
            *(header for _, _, header in schema.component_columns),
            *([DECLINED_HEADER] if schema.has_optional_offerings else []),
            *PROPOSAL_REVIEW_HEADERS,
            *(f"Average {header}" for _, header in schema.criterion_columns),
            *schema.step_score_headers(),
        ],
    )
    if schema.has_optional_offerings:
        queryset = queryset.prefetch_related(
            Prefetch(
                "awarded_resources",
                queryset=models.AwardedResource.objects.filter(
                    applicant_response=AwardedItemResponses.DECLINED
                ).select_related("requested_offering__offering"),
                to_attr="declined_items",
            )
        )
    for proposal in queryset.iterator(chunk_size=100):
        # Amounts are summed: one proposal may hold several requests against
        # the same offering, and the panel reads the total it was asked for.
        amounts: dict[tuple[int | None, str], Decimal] = {}
        for requested_resource in proposal.requestedresource_set.all():
            offering_id = schema.offering_of_requested_offering.get(
                requested_resource.requested_offering_id
            )
            for component_type, amount in (requested_resource.limits or {}).items():
                if amount in (None, ""):
                    continue
                key = (offering_id, component_type)
                try:
                    amounts[key] = amounts.get(key, Decimal(0)) + Decimal(str(amount))
                except (TypeError, ValueError, InvalidOperation):
                    continue

        # Rejected reviews were declined, expired or dropped for a conflict
        # of interest; counting them would read as reviews still outstanding.
        reviews = [
            review
            for review in proposal.review_set.all()
            if review.state != models.Review.States.REJECTED
        ]
        submitted = [
            review
            for review in reviews
            if review.state == models.Review.States.SUBMITTED
        ]
        scores = [
            review_scale.number(review.summary_score)
            for review in submitted
            if review.summary_score is not None
        ]

        yield [
            proposal.slug,
            proposal.name,
            proposal.round.slug or proposal.round.name,
            _text(proposal.created_by and proposal.created_by.full_name),
            _text(proposal.created_by and proposal.created_by.email),
            _text(proposal.created_by and proposal.created_by.organization),
            proposal.get_state_display(),
            _step_label(proposal),
            _timestamp(proposal.created),
            # Empty for proposals submitted before the field existed — see its
            # help_text. Never guessed.
            _timestamp(proposal.submitted_at),
            _text(primary_sub_domain_name(proposal)),
            _text(science_fields.describe(proposal)),
            schema.duration_label(proposal),
            *(
                _format_amount(amounts.get((offering_id, component_type)))
                for offering_id, component_type, _header in schema.component_columns
            ),
            *([_declined_offerings(proposal)] if schema.has_optional_offerings else []),
            len(reviews),
            len(submitted),
            round(sum(scores) / len(scores), 2) if scores else "",
            # Sorted rather than in review order: the column is a distribution,
            # not a sequence, and nothing in the row says whose score is whose.
            ", ".join(str(score) for score in sorted(scores)),
            *(
                _average(
                    review.criteria_scores.get(key)
                    for review in submitted
                    if review.criteria_scores
                )
                for key, _header in schema.criterion_columns
            ),
            *schema.step_score_cells(proposal, reads_step_scores(proposal)),
        ]


def _declined_offerings(proposal) -> str:
    """The offerings whose award the applicant declined, by name."""
    return ", ".join(
        sorted(
            {item.requested_offering.offering.name for item in proposal.declined_items}
        )
    )


REQUEST_HEADERS = [
    "Proposal ID",
    "Proposal name",
    "Round",
    "Offering",
    "Plan",
    # Each requested amount, e.g. "CPU hours: 1000 h; Storage: 10 TB".
    "Limits",
]
REQUEST_SHEET_TITLE = "Resource requests"


def call_asks_request_questions(call: models.Call) -> bool:
    """Whether an offering of ``call`` asks questions of each resource
    request: the call's export then holds a sheet of the requests."""
    return call.requestedoffering_set.filter(request_checklist__isnull=False).exists()


def _limits_text(requested_resource) -> str:
    components = {
        component.type: component
        for component in requested_resource.requested_offering.offering.components.all()
    }
    parts = []
    for component_type, amount in sorted((requested_resource.limits or {}).items()):
        if amount in (None, ""):
            continue
        component = components.get(component_type)
        name = component.name if component else component_type
        unit = (
            f" {component.measured_unit}"
            if component and component.measured_unit
            else ""
        )
        try:
            amount = _format_amount(Decimal(str(amount)))
        except (TypeError, ValueError, InvalidOperation):
            pass
        parts.append(f"{name}: {amount}{unit}")
    return "; ".join(parts)


def request_rows(call: models.Call, proposals) -> Iterator[list]:
    """One row per resource request of the ``proposals`` export covers: the
    proposal, the offering, the requested amounts, and a column per question
    the call's offerings ask of each request (the form's name before it when
    the call uses more than one form). A fixed number of queries."""
    checklist_ids = set(
        call.requestedoffering_set.filter(request_checklist__isnull=False).values_list(
            "request_checklist_id", flat=True
        )
    )
    questions = list(request_checklists.request_questions(checklist_ids))
    several_forms = len(checklist_ids) > 1
    yield labelled_headers(
        call,
        REQUEST_HEADERS,
        [
            # The question's export alias, when set, heads its column.
            f"{question.checklist.name}: {question.export_alias or question.description}"
            if several_forms
            else question.export_alias or question.description
            for question in questions
        ],
    )
    requests = list(
        models.RequestedResource.objects.filter(
            proposal__in=proposals.order_by().values("pk")
        )
        .select_related(
            "proposal",
            "proposal__round",
            "requested_offering",
            "requested_offering__offering",
            "requested_offering__plan",
        )
        .prefetch_related("requested_offering__offering__components")
        .order_by("proposal__round__cutoff_time", "proposal__slug", "created", "id")
    )
    answers = request_checklists.answers_by_request(requests)
    for requested_resource in requests:
        proposal = requested_resource.proposal
        requested_offering = requested_resource.requested_offering
        given = {
            question.pk: text
            for question, text in answers.get(requested_resource.pk, [])
        }
        yield [
            proposal.slug,
            proposal.name,
            proposal.round.slug or proposal.round.name,
            requested_offering.offering.name,
            _text(requested_offering.plan and requested_offering.plan.name),
            _limits_text(requested_resource),
            *(given.get(question.pk, "") for question in questions),
        ]


def _average(values) -> float | str:
    present = [value for value in values if value is not None]
    return round(sum(present) / len(present), 2) if present else ""


def _format_amount(amount: Decimal | None) -> Decimal | str:
    """Whole numbers without a trailing ``.0``; limits are usually integers.

    Kept a number rather than text so the workbook writes it as one; the CSV
    writer turns it into the same text either way.
    """
    if amount is None:
        return ""
    return (
        amount.to_integral_value() if amount == amount.to_integral_value() else amount
    )


def review_max_score(review):
    """The highest score ``review`` could have, for a cell."""
    return review_scale.number(
        review.proposal.round.call.review_scale.total_max(
            len(review.criteria_scores or {})
        )
    )


def review_rows(
    criteria: list[tuple[str, str]], queryset, sums_scores=False
) -> Iterator[list[str]]:
    """One row per review; ``criteria`` are the call's ``criterion_columns``.
    With ``sums_scores``, on a call that adds the criteria up, a column gives
    the highest score each review could have."""
    score_at = REVIEW_HEADERS.index("Score") + 1
    yield [
        *REVIEW_HEADERS[:score_at],
        *([MAX_SCORE_HEADER] if sums_scores else []),
        *(header for _, header in criteria),
        *REVIEW_HEADERS[score_at:],
    ]
    for review in queryset.iterator(chunk_size=100):
        proposal = review.proposal
        submitted = review.state == models.Review.States.SUBMITTED
        row = [
            proposal.slug,
            proposal.name,
            proposal.round.slug or proposal.round.name,
            _step_label(proposal),
            _text(review.reviewer and review.reviewer.full_name),
            _text(review.reviewer and review.reviewer.email),
            review.get_state_display(),
            # A score is only meaningful once the review is in.
            review_scale.cell(review.summary_score) if submitted else "",
            review.summary_public_comment,
            _timestamp(review.review_end_date),
            _timestamp(review.created),
        ]
        # The scores of the criteria of the review's step; another step's
        # criteria stay empty on its row.
        row[score_at:score_at] = [
            *([review_max_score(review) if submitted else ""] if sums_scores else []),
            *(
                (review.criteria_scores or {}).get(key, "") if submitted else ""
                for key, _header in criteria
            ),
        ]
        yield row


def csv_response(rows: Iterator[list[str]], filename: str) -> StreamingHttpResponse:
    """Stream rows as a CSV attachment.

    Streamed rather than assembled: a call with thousands of proposals would
    otherwise hold the whole file in memory and send nothing until it was
    finished, which is what puts a request past a proxy's read timeout.
    """
    writer = csv.writer(Echo())
    response = StreamingHttpResponse(
        (writer.writerow([_safe_cell(cell) for cell in row]) for row in rows),
        content_type="text/csv; charset=utf-8",
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# Rows read to size the columns before the first one is written: a write-only
# sheet takes its column widths up front.
XLSX_WIDTH_SAMPLE = 100
XLSX_MIN_WIDTH = 8
XLSX_MAX_WIDTH = 60

# The most characters a cell holds; Excel cuts anything longer when it opens
# the file, without saying so.
XLSX_MAX_CELL_LENGTH = 32767
XLSX_TRUNCATION_MARKER = "\u2026"

# Everything that is not an XML 1.0 character: the C0 controls but tab,
# newline and carriage return, the surrogates, U+FFFE and U+FFFF. openpyxl's
# own ILLEGAL_CHARACTERS_RE covers only the controls, and lxml refuses to
# write the rest, which fails the whole export.
XLSX_ILLEGAL_CHARACTERS_RE = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]"
)


def _xlsx_number(value):
    """``value`` if a workbook should hold it as a number, else ``None``.

    Only what the row builders produce as a number counts — counts, scores,
    averages and amounts. Text that merely reads as one (a proposal called
    ``0042`` or ``1e3``) stays text, as typed.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, Decimal) and value.is_finite():
        return value
    return None


def _xlsx_text(value) -> str:
    """``value`` as text a cell can hold: no character XML refuses, and cut
    to the cell limit with a visible marker rather than silently by Excel."""
    text = XLSX_ILLEGAL_CHARACTERS_RE.sub("", _text(value))
    if len(text) > XLSX_MAX_CELL_LENGTH:
        text = (
            text[: XLSX_MAX_CELL_LENGTH - len(XLSX_TRUNCATION_MARKER)]
            + XLSX_TRUNCATION_MARKER
        )
    return text


def _xlsx_width(value) -> int:
    return max((len(line) for line in _text(value).splitlines()), default=0)


def xlsx_response(
    rows: Iterator[list], filename: str, sheet_title: str
) -> FileResponse:
    """The rows as a one-sheet Excel attachment; see ``xlsx_workbook_response``."""
    return xlsx_workbook_response([(sheet_title, rows)], filename)


# What Excel refuses in a sheet's name, and how long the name may be.
XLSX_SHEET_TITLE_RE = re.compile(r"[\\/*?:\[\]]")
XLSX_SHEET_TITLE_LENGTH = 31


def xlsx_sheet_titles(names) -> list[str]:
    """``names`` as titles a workbook accepts: without the characters Excel
    refuses, cut to its limit, and told apart by a number where two would
    otherwise read the same -- Excel compares them ignoring case. Nor does a
    title begin or end with an apostrophe, which Excel refuses too: the name
    is trimmed again wherever it is cut."""

    def cut(text, length):
        return text[:length].strip(" '") or "Sheet"

    titles: list[str] = []
    # Excel keeps a sheet of this name for itself and refuses one that takes it.
    taken: set[str] = {"history"}
    for name in names:
        base = XLSX_SHEET_TITLE_RE.sub(" ", _xlsx_text(name)).strip(" '") or "Sheet"
        title = cut(base, XLSX_SHEET_TITLE_LENGTH)
        number = 2
        while title.lower() in taken:
            suffix = f" ({number})"
            title = cut(base, XLSX_SHEET_TITLE_LENGTH - len(suffix)) + suffix
            number += 1
        taken.add(title.lower())
        titles.append(title)
    return titles


def xlsx_workbook_response(sheets, filename: str) -> FileResponse:
    """``sheets``, pairs of a title and its rows, as an Excel attachment with
    one sheet each, every header bold and frozen.

    Numbers are written as numbers, so they sum and sort, whatever the
    reader's locale. Every other cell is a string cell with its type set
    explicitly: openpyxl would otherwise store text starting with ``=`` as a
    formula and text such as ``#N/A`` as an error, and the text is written by
    applicants and reviewers. That is also why the CSV's protecting apostrophe
    is not needed here, and would show. Characters XML cannot hold are
    dropped, so a control character pasted into a summary cannot make the
    file unreadable, and text past the cell limit is cut with a marker.

    Write-only mode writes the rows to a temporary file instead of building
    the sheet in memory, and the finished workbook is written to another
    temporary file and sent from there. The rows arrive in chunks, so what
    the process holds does not grow with the size of the call. Unlike the
    CSV, nothing is sent until the workbook is complete.
    """
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import TYPE_STRING
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    workbook = Workbook(write_only=True)
    bold = Font(bold=True)
    sheets = list(sheets)
    titles = xlsx_sheet_titles(title for title, _rows in sheets)

    for title, rows in zip(titles, (rows for _title, rows in sheets)):
        sheet = workbook.create_sheet(title)

        def cell(value, font=None, sheet=sheet):
            number = _xlsx_number(value)
            if number is not None:
                result = WriteOnlyCell(sheet, value=number)
            else:
                text = _xlsx_text(value)
                if not text:
                    return None
                result = WriteOnlyCell(sheet, value=text)
                result.data_type = TYPE_STRING
            if font:
                result.font = font
            return result

        rows = iter(rows)
        header = next(rows, [])
        sample = list(itertools.islice(rows, XLSX_WIDTH_SAMPLE))
        for index in range(len(header)):
            width = max(_xlsx_width(row[index]) for row in [header, *sample])
            sheet.column_dimensions[get_column_letter(index + 1)].width = min(
                max(width + 2, XLSX_MIN_WIDTH), XLSX_MAX_WIDTH
            )
        sheet.freeze_panes = "A2"

        sheet.append([cell(heading, bold) for heading in header])
        for row in itertools.chain(sample, rows):
            sheet.append([cell(value) for value in row])

    # Closed, and so deleted, by the response once it has been sent.
    output = tempfile.TemporaryFile()  # noqa: SIM115
    try:
        workbook.save(output)
        output.seek(0)
    except BaseException:
        output.close()
        raise
    return FileResponse(
        output,
        as_attachment=True,
        filename=filename,
        content_type=XLSX_CONTENT_TYPE,
    )
