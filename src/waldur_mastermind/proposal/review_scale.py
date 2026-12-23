"""The scale a call's reviews are scored on.

A call sets its lowest score, its highest score and the step between two
scores: whole points from 1 to 5 unless it says otherwise, or 0 to 5 in half
points, say. Every score of a review -- its summary score and the score of
each criterion of its step -- is a point of that scale.

A call may add the criteria up instead of averaging them
(``Call.review_score_aggregation``). Each criterion is then still a point of
the scale, and a review's summary score is their sum: with n criteria it runs
from n times the lowest score to n times the highest. Weights shift what each
criterion adds, never that maximum: the sum is n times the weighted average.
A review of a step without criteria has its summary score as its only
criterion, so n is 1 and that score is a point of the scale.

Scores of one call compare as they are. Figures over several calls, whose
scales may differ, compare a score's place on its scale instead: 0% for the
lowest score, 100% for the highest. A sum is placed between the lowest and
the highest sum its criteria allow.
"""

import copy
import math
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from fractions import Fraction

from django.db.models import (
    Case,
    CharField,
    DecimalField,
    ExpressionWrapper,
    F,
    Func,
    IntegerField,
    Q,
    Value,
    When,
)
from django.db.models.functions import Cast, Concat, Greatest
from django.utils.translation import gettext as _

from waldur_core.checklist.enums import ChecklistTypes, QuestionTypes
from waldur_mastermind.proposal import enums

FIELDS = (
    "review_score_min",
    "review_score_max",
    "review_score_step",
    "review_score_aggregation",
)
# The fields with which a checklist question sets a range of its own.
QUESTION_FIELDS = ("min_value", "max_value", "step_value")
# The ``ReviewScale`` attribute each field sets.
ATTRIBUTES = dict(zip(FIELDS, ("min", "max", "step", "aggregation")))
# A total is kept to this precision.
TOTAL_PRECISION = Decimal("0.01")


def _decimal(value) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def display(value) -> str:
    """``value`` without trailing zeros: 4, 4.5."""
    return format(_decimal(value).normalize(), "f")


def number(value):
    """A score as JSON carries it: an int when whole, else a float."""
    if value is None:
        return None
    value = _decimal(value)
    return int(value) if value == value.to_integral_value() else float(value)


def cell(value):
    """A score for a spreadsheet cell: blank while unrated."""
    return "" if value is None else number(value)


@dataclass(frozen=True)
class ReviewScale:
    min: Decimal
    max: Decimal
    step: Decimal
    aggregation: str = enums.ReviewScoreAggregations.MEAN

    def __post_init__(self):
        for name in ("min", "max", "step"):
            object.__setattr__(self, name, _decimal(getattr(self, name)))

    @classmethod
    def of(cls, call) -> "ReviewScale":
        """The scale ``call`` -- or anything with its fields -- sets."""
        return cls(*(getattr(call, field) for field in FIELDS))

    @classmethod
    def default(cls) -> "ReviewScale":
        return cls(
            Decimal(enums.REVIEW_SCORE_MIN),
            Decimal(enums.REVIEW_SCORE_MAX),
            Decimal(enums.REVIEW_SCORE_STEP),
        )

    @classmethod
    def from_values(cls, values: dict, fallback=None) -> "ReviewScale":
        """The scale ``values`` give by field name; what they leave out is
        ``fallback``'s, the default scale's without one."""
        fallback = fallback or cls.default()
        return cls(
            *(
                values[field]
                if values.get(field) is not None
                else getattr(fallback, ATTRIBUTES[field])
                for field in FIELDS
            )
        )

    def __str__(self) -> str:
        span = f"{display(self.min)}-{display(self.max)}"
        return span if self.step == 1 else f"{span} in steps of {display(self.step)}"

    @property
    def range(self) -> Decimal:
        return self.max - self.min

    @property
    def sums(self) -> bool:
        """Whether a review's score is the sum of its criteria."""
        return self.aggregation == enums.ReviewScoreAggregations.SUM

    def _summed(self, criteria) -> int:
        """How many criteria a review's score adds up: 1 where the call
        averages them, and for a review without criteria."""
        return max(criteria, 1) if self.sums else 1

    def total_min(self, criteria=0) -> Decimal:
        """The lowest score of a review of ``criteria`` criteria."""
        return self.min * self._summed(criteria)

    def total_max(self, criteria=0) -> Decimal:
        """The highest score of a review of ``criteria`` criteria."""
        return self.max * self._summed(criteria)

    def total_range(self, criteria=0) -> Decimal:
        return self.range * self._summed(criteria)

    def same_points(self, other) -> bool:
        """Whether ``other`` has the same scores, however they are added up."""
        return (self.min, self.max, self.step) == (other.min, other.max, other.step)

    def total(self, value, criteria=0) -> Decimal | None:
        """``value`` as the score of a review of ``criteria`` criteria; None
        when it is not one. A sum lies between the lowest and the highest sum;
        weights may put it off the scale's steps."""
        if self._summed(criteria) == 1:
            return self.score(value)
        try:
            value = _decimal(value)
        except (InvalidOperation, ValueError):
            return None
        low, high = self.total_min(criteria), self.total_max(criteria)
        return value if value.is_finite() and low <= value <= high else None

    def aggregate(self, average, criteria) -> Decimal:
        """The score of a review whose ``criteria`` criteria have the weighted
        ``average``: the nearest score of the scale, or their sum."""
        if not self.sums:
            return self.nearest(average)
        total = Fraction(average) * self._summed(criteria)
        return (Decimal(total.numerator) / Decimal(total.denominator)).quantize(
            TOTAL_PRECISION, rounding=ROUND_HALF_UP
        )

    def score(self, value) -> Decimal | None:
        """``value`` as a score of the scale; None when it is not one."""
        if value is None or isinstance(value, bool):
            return None
        try:
            value = _decimal(value)
        except (InvalidOperation, ValueError):
            return None
        if not value.is_finite() or not self.min <= value <= self.max:
            return None
        if (value - self.min) % self.step:
            return None
        return value

    def nearest(self, value) -> Decimal:
        """The score of the scale nearest ``value``, a half step rounded up."""
        # Exact fractions, so that a value half way between two scores rounds
        # up whatever the step.
        steps = (Fraction(value) - Fraction(self.min)) / Fraction(self.step)
        last = int(self.range / self.step)
        return self.min + min(max(math.floor(steps + Fraction(1, 2)), 0), last) * (
            self.step
        )

    def percent(self, value, criteria=0) -> float:
        """Where ``value``, the score of a review of ``criteria`` criteria,
        lies on the scale: 0 at the lowest score, 100 at the highest."""
        return float(
            (_decimal(value) - self.total_min(criteria))
            * 100
            / self.total_range(criteria)
        )

    def describe(self) -> str:
        """The scale in words, saying so when scores are summed."""
        if not self.sums:
            return str(self)
        return f"{self} per criterion, summed over the criteria"

    def total_message(self, criteria=0) -> str:
        """What a review's score is, for a refused one."""
        if self._summed(criteria) == 1:
            return self.message()
        return _(
            "The score is the sum of %(count)s criteria: a number from "
            "%(min)s to %(max)s."
        ) % {
            "count": criteria,
            "min": display(self.total_min(criteria)),
            "max": display(self.total_max(criteria)),
        }

    def message(self) -> str:
        """What a score of the scale is, for a refused one."""
        if self.step == 1 and self.min == self.min.to_integral_value():
            return _("A score is a whole number from %(min)s to %(max)s.") % {
                "min": display(self.min),
                "max": display(self.max),
            }
        return _(
            "A score is a number from %(min)s to %(max)s in steps of %(step)s."
        ) % {
            "min": display(self.min),
            "max": display(self.max),
            "step": display(self.step),
        }

    def as_dict(self) -> dict:
        return {
            "min": number(self.min),
            "max": number(self.max),
            "step": number(self.step),
        }


def call_scale_questions(prefix="") -> Q:
    """The questions ``takes_call_scale`` names, as a filter on a query that
    reaches them through ``prefix`` (``question__``, say); their checklist's
    type is the caller's to filter."""
    return Q(
        **{
            f"{prefix}question_type": QuestionTypes.RATING,
            f"{prefix}parent__isnull": True,
            **{f"{prefix}{field}__isnull": True for field in QUESTION_FIELDS},
        }
    )


def form_takes_call_scale(checklist) -> bool:
    """Whether a question of ``checklist`` is scored on its call's scale."""
    return (
        checklist is not None
        and checklist.checklist_type == ChecklistTypes.WORKFLOW_STEP
        and checklist.questions.filter(call_scale_questions()).exists()
    )


def takes_call_scale(question, checklist=None) -> bool:
    """Whether ``question`` is scored on its call's review scale: a rating
    question of a workflow step's form, not in a repeating group, that sets
    no min_value, max_value or step_value of its own. A question that sets
    one keeps its own range. ``checklist`` is the question's, where the
    caller has it loaded."""
    if question.question_type != QuestionTypes.RATING or question.parent_id:
        return False
    if any(getattr(question, field) is not None for field in QUESTION_FIELDS):
        return False
    checklist = checklist or question.checklist
    return checklist.checklist_type == ChecklistTypes.WORKFLOW_STEP


def effective_scale(question, call, checklist=None) -> tuple:
    """The (min_value, max_value, step_value) the answers to ``question``, a
    question of one of ``call``'s forms, are held to: the call's review scale
    where the question takes it (``takes_call_scale``), else the question's
    own, each None where it sets none."""
    if takes_call_scale(question, checklist):
        scale = ReviewScale.of(call)
        return scale.min, scale.max, scale.step
    return tuple(getattr(question, field) for field in QUESTION_FIELDS)


def scaled_question(question, call, checklist=None):
    """``question`` as its answers are checked and its form is shown: a copy
    with the range ``effective_scale`` gives where it takes the call's scale,
    else the question itself. The copy is never saved."""
    if not takes_call_scale(question, checklist):
        return question
    scaled = copy.copy(question)
    for field, value in zip(
        QUESTION_FIELDS, effective_scale(question, call, checklist)
    ):
        setattr(scaled, field, value)
    return scaled


def errors(scale: ReviewScale) -> dict:
    """Why ``scale`` cannot be a call's, by field; empty when it can.

    The bounds of each value are the model fields' own validators."""
    if scale.min >= scale.max:
        return {
            "review_score_max": _("The highest score must be above the lowest score.")
        }
    if scale.range % scale.step:
        return {
            "review_score_step": _(
                "The step must divide the range from the lowest to the highest "
                "score: %(range)s is not a multiple of %(step)s."
            )
            % {"range": display(scale.range), "step": display(scale.step)}
        }
    return {}


def _summed_expression(call, criteria_scores):
    """``ReviewScale._summed`` of a review, in SQL: a submitted review scores
    every criterion of its step."""
    keys = Func(
        F(criteria_scores),
        template=(
            "jsonb_array_length(jsonb_path_query_array("
            "%(expressions)s, '$.keyvalue()'))"
        ),
        output_field=IntegerField(),
    )
    return Case(
        When(
            **{f"{call}__review_score_aggregation": enums.ReviewScoreAggregations.SUM},
            then=Greatest(keys, Value(1)),
        ),
        default=Value(1),
        output_field=IntegerField(),
    )


def percent_expression(
    score="summary_score",
    call="proposal__round__call",
    criteria_scores="criteria_scores",
):
    """``score``'s place on its call's scale, in SQL: 0 to 100."""
    low = F(f"{call}__review_score_min")
    summed = _summed_expression(call, criteria_scores)
    return ExpressionWrapper(
        (F(score) - low * summed)
        * 100
        / ((F(f"{call}__review_score_max") - low) * summed),
        output_field=DecimalField(),
    )


def max_expression(call="proposal__round__call", criteria_scores="criteria_scores"):
    """The highest score the review could have, in SQL."""
    return ExpressionWrapper(
        F(f"{call}__review_score_max") * _summed_expression(call, criteria_scores),
        output_field=DecimalField(),
    )


def key_expression(call="proposal__round__call", criteria_scores="criteria_scores"):
    """A text naming the scale a review's score is on, in SQL: equal for equal
    scales. Sums of different numbers of criteria are on different scales."""
    parts = []
    for field in FIELDS:
        parts += [Cast(f"{call}__{field}", output_field=CharField()), Value("/")]
    summed = _summed_expression(call, criteria_scores)
    return Concat(
        *parts, Cast(summed, output_field=CharField()), output_field=CharField()
    )
