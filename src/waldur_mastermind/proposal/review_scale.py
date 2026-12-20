"""The scale a call's reviews are scored on.

A call sets its lowest score, its highest score and the step between two
scores: whole points from 1 to 5 unless it says otherwise, or 0 to 5 in half
points, say. Every score of a review -- its summary score and the score of
each criterion of its step -- is a point of that scale.

Scores of one call compare as they are. Figures over several calls, whose
scales may differ, compare a score's place on its scale instead: 0% for the
lowest score, 100% for the highest.
"""

import copy
import math
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from django.db.models import (
    CharField,
    DecimalField,
    ExpressionWrapper,
    F,
    Q,
    Value,
)
from django.db.models.functions import Cast, Concat
from django.utils.translation import gettext as _

from waldur_core.checklist.enums import ChecklistTypes, QuestionTypes
from waldur_mastermind.proposal import enums

FIELDS = ("review_score_min", "review_score_max", "review_score_step")
# The fields with which a checklist question sets a range of its own.
QUESTION_FIELDS = ("min_value", "max_value", "step_value")
# The ``ReviewScale`` attribute each field sets.
ATTRIBUTES = dict(zip(FIELDS, ("min", "max", "step")))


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
            enums.REVIEW_SCORE_MIN, enums.REVIEW_SCORE_MAX, enums.REVIEW_SCORE_STEP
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

    def percent(self, value) -> float:
        """Where ``value`` lies on the scale: 0 at the lowest score, 100 at
        the highest."""
        return float((_decimal(value) - self.min) * 100 / self.range)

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


def percent_expression(score="summary_score", call="proposal__round__call"):
    """``score``'s place on its call's scale, in SQL: 0 to 100."""
    low = F(f"{call}__review_score_min")
    return ExpressionWrapper(
        (F(score) - low) * 100 / (F(f"{call}__review_score_max") - low),
        output_field=DecimalField(),
    )


def key_expression(call="proposal__round__call"):
    """A text naming the call's scale, in SQL: equal for equal scales."""
    parts = []
    for field in FIELDS:
        if parts:
            parts.append(Value("/"))
        parts.append(Cast(f"{call}__{field}", output_field=CharField()))
    return Concat(*parts, output_field=CharField())
