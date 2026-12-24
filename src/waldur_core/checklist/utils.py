import datetime
import decimal
import re
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple

from django.utils.translation import gettext_lazy as _

from waldur_core.core import utils as core_utils
from waldur_mastermind.common.utils import parse_date

from . import enums

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from rest_framework.request import Request

    from waldur_core.core.models import User
    from waldur_core.structure.models import Customer

    # models imports this module.
    from .models import Checklist, Question

# Question types whose answers and conditions reference options by UUID.
SELECT_QUESTION_TYPES = frozenset(
    {
        enums.QuestionTypes.SINGLE_SELECT,
        enums.QuestionTypes.MULTI_SELECT,
    }
)

_FILE_FIELDS = (
    "allowed_file_types",
    "allowed_mime_types",
    "max_file_size_mb",
    "max_pdf_pages",
)

# Fields of a question that only its type uses. Every question row holds them
# with a default, which the type rules refuse on any other type.
TYPE_ONLY_FIELDS = {
    enums.QuestionTypes.NUMBER: (
        "min_value",
        "max_value",
        "step_value",
        "integer_only",
    ),
    enums.QuestionTypes.TEXT_INPUT: ("min_length", "max_length"),
    enums.QuestionTypes.TEXT_AREA: ("min_length", "max_length"),
    enums.QuestionTypes.YEAR: ("min_value", "max_value"),
    enums.QuestionTypes.RATING: ("min_value", "max_value", "step_value"),
    enums.QuestionTypes.LIKERT: (
        "likert_scale_length",
        "likert_low_label",
        "likert_high_label",
        "likert_allow_na",
    ),
    enums.QuestionTypes.RICH_TEXT: ("rich_text_char_limit", "rich_text_toolbar_level"),
    enums.QuestionTypes.FILE: _FILE_FIELDS,
    enums.QuestionTypes.MULTIPLE_FILES: (
        *_FILE_FIELDS,
        "max_files_count",
        "min_files_count",
    ),
    enums.QuestionTypes.MULTI_SELECT: ("min_selections", "max_selections"),
    enums.QuestionTypes.REPEATING_GROUP: (
        "min_items",
        "max_items",
        "column_totals",
        "unique_columns",
    ),
}

ALL_TYPE_ONLY_FIELDS = frozenset(
    name for names in TYPE_ONLY_FIELDS.values() for name in names
)


def plain_number(value) -> str:
    """A number as an answer limit shows it, without trailing zeros: 5, 0.5.
    Blank for None."""
    if value is None:
        return ""
    return format(decimal.Decimal(str(value)).normalize(), "f")


def unused_type_fields(question_type) -> frozenset[str]:
    """The type-only fields a question of ``question_type`` does not use."""
    return ALL_TYPE_ONLY_FIELDS - set(TYPE_ONLY_FIELDS.get(question_type, ()))


# Apps that own a checklist register a callable here that raises a
# ValidationError when its questions must not change; the checklist app cannot
# know those rules without importing the apps that use it.
CHECKLIST_EDIT_GUARDS: list[Callable[["Checklist"], None]] = []

# Apps that keep data of their own on questions register a callable here that
# copies it when a whole checklist is copied. It gets the copies by the pk of
# the question each was copied from.
CHECKLIST_COPY_HOOKS: list[Callable[[dict[int, "Question"]], None]] = []

# Apps that let someone other than staff edit checklists register a callable
# here: given the request, it returns the checklists that request may edit.
# The checklist administration lets non-staff change those and nothing else.
CHECKLIST_EDIT_GRANTS: list[Callable[["Request"], "QuerySet[Checklist]"]] = []

# Likewise, the checklists a request may read without editing them: the
# checklist administration shows non-staff these and the ones they may edit.
CHECKLIST_READ_GRANTS: list[Callable[["Request"], "QuerySet[Checklist]"]] = []


class ChecklistCreateGrant(NamedTuple):
    """Checklists of these types, of one of these organisations, may be made."""

    checklist_types: tuple[str, ...]
    organizations: "QuerySet[Customer]"


# Apps that let someone other than staff make checklists register a callable
# here: given the request, it returns what that request may make, new or as a
# copy. The checklist administration lets non-staff make those and no other.
CHECKLIST_CREATE_GRANTS: list[Callable[["Request"], ChecklistCreateGrant]] = []

# Likewise, the checklists a request may delete. Only those it may also edit
# are deleted.
CHECKLIST_DELETE_GRANTS: list[Callable[["Request"], "QuerySet[Checklist]"]] = []

# Apps that keep a profile field an autofill source names register a callable
# here under the source: given the user, it returns the value, or "" when the
# user has none. The fields of the user itself need none.
AUTOFILL_RESOLVERS: dict[str, Callable[["User"], str]] = {}

# Apps whose forms are filled in one after another, such as those of a
# workflow's steps, register a callable here under the label ("app.model") of
# the object a completion belongs to: given that object, it returns what tells
# whether a condition on a question of another form is met. Without one, such
# a condition never is.
OUTSIDE_CONDITIONS: dict[str, Callable[[Any], Callable[[Any], bool]]] = {}

# Such an app also says whether a question of a form may read the answer to a
# question of another one, for a condition or, with ``for_prefill``, to start
# from it. It returns why not, "" when it may, and None about a form it does
# not know.
OUTSIDE_SOURCE_CHECKS: list[Callable[["Checklist", "Question", bool], str | None]] = []


def outside_source_error(
    checklist, source, limited: bool, for_prefill: bool = False
) -> str | None:
    """Why a question of ``checklist`` cannot read the answer to ``source``, a
    question of another form, or None when it can. ``limited`` is for someone
    who is not staff: they need an app that knows the forms to allow it."""
    allowed = False
    for check in OUTSIDE_SOURCE_CHECKS:
        error = check(checklist, source, for_prefill)
        if error:
            return str(error)
        allowed = allowed or error is not None
    if limited and not allowed:
        return (
            "A question can only use a question of its own form, or of the form "
            "of an earlier step of the same call."
        )
    return None


def autofill_value(source: str, user) -> str:
    """The value ``source`` names for ``user``, "" when there is none."""
    if source in enums.AUTOFILL_USER_FIELDS:
        value = getattr(user, source, "")
    else:
        resolver = AUTOFILL_RESOLVERS.get(source)
        value = resolver(user) if resolver else ""
    return (value or "").strip()


# E.164: a plus sign, then a country code that does not start with zero and
# the rest of the number, 8 to 15 digits in all.
E164_PHONE_NUMBER = re.compile(r"\+[1-9][0-9]{7,14}")
PHONE_NUMBER_SEPARATORS = re.compile(r"[\s\-./()]")
PHONE_NUMBER_FORMAT_HINT = _(
    "Enter the phone number in international format: a plus sign, the country "
    "code and the number, for example +3725551234."
)


def normalize_phone_number(value: str) -> str:
    """``value`` without spaces, dashes, dots, slashes and brackets, with a
    leading international ``00`` written as ``+``."""
    compact = PHONE_NUMBER_SEPARATORS.sub("", value.strip())
    if compact.startswith("00"):
        compact = "+" + compact[2:]
    return compact


def is_valid_phone_number(value) -> bool:
    """Whether ``value`` is a phone number in E.164 form."""
    return isinstance(value, str) and bool(E164_PHONE_NUMBER.fullmatch(value))


def uuid_hex_or_none(value) -> str | None:
    """``value`` as a UUID in hex, or None when it is not one."""
    try:
        return uuid.UUID(str(value)).hex
    except (TypeError, ValueError, AttributeError):
        return None


def validate_checklist_editable(checklist: "Checklist") -> None:
    for guard in CHECKLIST_EDIT_GUARDS:
        guard(checklist)


def map_option_references(value, mapping: dict[str, str]):
    """``value`` -- one option reference or a list of them -- through ``mapping``.

    A reference ``mapping`` does not know raises ``KeyError``.
    """
    if value is None:
        return None
    if isinstance(value, list):
        return [mapping[str(item)] for item in value]
    return mapping[str(value)]


def is_valid_operator_for_question_type(question_type, operator):
    """Validates if a comparison operator is compatible with a specific question type."""
    valid_operators = {
        enums.ConditionOperators.EQUALS: [
            enums.QuestionTypes.NUMBER,
            enums.QuestionTypes.DATE,
            enums.QuestionTypes.BOOLEAN,
            enums.QuestionTypes.FILE,
            enums.QuestionTypes.YEAR,
            enums.QuestionTypes.PHONE_NUMBER,
            enums.QuestionTypes.EMAIL,
            enums.QuestionTypes.URL,
            enums.QuestionTypes.COUNTRY,
            enums.QuestionTypes.RATING,
            enums.QuestionTypes.DATETIME,
            enums.QuestionTypes.LIKERT,
            enums.QuestionTypes.CONFIRMATION,
        ],
        enums.ConditionOperators.NOT_EQUALS: [
            enums.QuestionTypes.NUMBER,
            enums.QuestionTypes.DATE,
            enums.QuestionTypes.BOOLEAN,
            enums.QuestionTypes.FILE,
            enums.QuestionTypes.YEAR,
            enums.QuestionTypes.PHONE_NUMBER,
            enums.QuestionTypes.EMAIL,
            enums.QuestionTypes.URL,
            enums.QuestionTypes.COUNTRY,
            enums.QuestionTypes.RATING,
            enums.QuestionTypes.DATETIME,
            enums.QuestionTypes.LIKERT,
        ],
        enums.ConditionOperators.CONTAINS: [
            enums.QuestionTypes.TEXT_INPUT,
            enums.QuestionTypes.TEXT_AREA,
            enums.QuestionTypes.FILE,
            enums.QuestionTypes.MULTIPLE_FILES,
            enums.QuestionTypes.PHONE_NUMBER,
            enums.QuestionTypes.EMAIL,
            enums.QuestionTypes.URL,
        ],
        enums.ConditionOperators.IN: [
            enums.QuestionTypes.MULTI_SELECT,
            enums.QuestionTypes.SINGLE_SELECT,
            enums.QuestionTypes.MULTIPLE_FILES,
            enums.QuestionTypes.COUNTRY,
        ],
        enums.ConditionOperators.NOT_IN: [
            enums.QuestionTypes.MULTI_SELECT,
            enums.QuestionTypes.SINGLE_SELECT,
            enums.QuestionTypes.MULTIPLE_FILES,
            enums.QuestionTypes.COUNTRY,
        ],
        # An unticked confirmation may be stored as False, which is no answer:
        # conditions on one ask whether it is ticked, with "equals".
        enums.ConditionOperators.NOT_EMPTY: [
            question_type
            for question_type in enums.QuestionTypes
            if question_type != enums.QuestionTypes.CONFIRMATION
        ],
    }
    if question_type in valid_operators.get(operator, ()):
        return True

    return False


def _is_valid_trigger_value(
    answer_data: dict | list | str | int | float | bool | datetime.date | None,
    question_type: str,
) -> bool:
    """Internal validator that checks if answer data matches expected format for the question type."""
    if (
        isinstance(answer_data, list)
        and len(answer_data) == 1
        and all(
            isinstance(item, str) and core_utils.is_uuid_like(item)
            for item in answer_data
        )
        and question_type
        in [
            enums.QuestionTypes.SINGLE_SELECT,
        ]
    ):
        return True

    if (
        isinstance(answer_data, list)
        and all(
            isinstance(item, str) and core_utils.is_uuid_like(item)
            for item in answer_data
        )
        and question_type
        in [
            enums.QuestionTypes.MULTI_SELECT,
        ]
    ):
        return True

    if isinstance(answer_data, datetime.date) and question_type in [
        enums.QuestionTypes.DATE,
    ]:
        return True

    # Allow both numeric types and string representations of numbers for NUMBER type
    if question_type == enums.QuestionTypes.NUMBER:
        if isinstance(answer_data, int | float):
            return True
        # Also accept string representations of numbers
        if isinstance(answer_data, str):
            try:
                float(answer_data)
                return True
            except (ValueError, TypeError):
                return False

    # YEAR and RATING are integer types
    if question_type in [enums.QuestionTypes.YEAR, enums.QuestionTypes.RATING]:
        if isinstance(answer_data, int):
            return True
        # Also accept string representations of integers
        if isinstance(answer_data, str):
            try:
                int(answer_data)
                return True
            except (ValueError, TypeError):
                return False

    if isinstance(answer_data, bool | type(None)) and question_type in [
        enums.QuestionTypes.BOOLEAN,
    ]:
        return True

    if question_type == enums.QuestionTypes.CONFIRMATION:
        return isinstance(answer_data, bool)

    # File types validation
    if isinstance(answer_data, dict) and question_type in [
        enums.QuestionTypes.FILE,
    ]:
        return True

    if isinstance(answer_data, list) and question_type in [
        enums.QuestionTypes.MULTIPLE_FILES,
    ]:
        return True

    # LIKERT answers are integers (scale position, 0-based) or the literal "na"
    if question_type == enums.QuestionTypes.LIKERT:
        if answer_data == "na":
            return True
        if isinstance(answer_data, bool):
            return False
        if isinstance(answer_data, int):
            return True
        if isinstance(answer_data, str):
            try:
                int(answer_data)
                return True
            except (ValueError, TypeError):
                return False

    # RICH_TEXT answers are arbitrary strings
    if question_type == enums.QuestionTypes.RICH_TEXT and isinstance(answer_data, str):
        return True

    return False


def is_valid_condition_value(
    answer_data: list[str] | str | int | float | bool | datetime.date,
    question_type: str,
    operator: str | None = None,
) -> bool:
    """Validates values used in question dependencies and conditions, allowing text lists for text inputs.

    An answer to a single-select question is one option, but the value of an
    ``in`` / ``not_in`` condition on it is the set of options to match, so it
    may name several.
    """
    # A box never touched has no answer to compare, so a condition for an
    # unticked one would hold only after it was ticked and unticked.
    if question_type == enums.QuestionTypes.CONFIRMATION:
        return answer_data is True

    if (
        operator in (enums.ConditionOperators.IN, enums.ConditionOperators.NOT_IN)
        and question_type == enums.QuestionTypes.SINGLE_SELECT
    ):
        return (
            isinstance(answer_data, list)
            and bool(answer_data)
            and all(
                isinstance(item, str) and core_utils.is_uuid_like(item)
                for item in answer_data
            )
        )

    if (
        isinstance(answer_data, list)
        and question_type
        in [
            enums.QuestionTypes.TEXT_INPUT,
            enums.QuestionTypes.TEXT_AREA,
            enums.QuestionTypes.PHONE_NUMBER,
            enums.QuestionTypes.EMAIL,
            enums.QuestionTypes.URL,
            enums.QuestionTypes.COUNTRY,  # Allow list of countries for 'in'/'not_in' operators
        ]
    ):
        return True

    # Handle date strings for DATE type questions
    if isinstance(answer_data, str) and question_type == enums.QuestionTypes.DATE:
        try:
            # Try to parse the date string using the utility function
            parse_date(answer_data)
            return True
        except (ValueError, TypeError):
            return False

    # Handle datetime strings for DATETIME type questions
    if isinstance(answer_data, str) and question_type == enums.QuestionTypes.DATETIME:
        try:
            datetime.datetime.fromisoformat(answer_data)
            return True
        except (ValueError, TypeError):
            return False

    # Handle string values for string-based types in conditions
    if isinstance(answer_data, str) and question_type in [
        enums.QuestionTypes.PHONE_NUMBER,
        enums.QuestionTypes.EMAIL,
        enums.QuestionTypes.URL,
        enums.QuestionTypes.COUNTRY,
    ]:
        return True

    # A rating may be answered in fractions of a point, as its answers are
    # (``is_valid_answer``); whether a value is on the question's step is
    # checked where the question is known.
    if question_type == enums.QuestionTypes.RATING:
        return _is_valid_trigger_value(answer_data, enums.QuestionTypes.NUMBER)

    return _is_valid_trigger_value(answer_data, question_type)


def is_valid_answer(
    answer_data: dict | list | str | int | float | bool | datetime.date | None,
    question_type: str,
) -> bool:
    """Validates user-submitted answers, ensuring strings for text inputs and proper formats for other types."""
    if question_type in enums.DISPLAY_ONLY_TYPES:
        return False

    if isinstance(answer_data, str) and question_type in [
        enums.QuestionTypes.TEXT_INPUT,
        enums.QuestionTypes.TEXT_AREA,
        enums.QuestionTypes.PHONE_NUMBER,
        enums.QuestionTypes.EMAIL,
        enums.QuestionTypes.URL,
        enums.QuestionTypes.COUNTRY,
    ]:
        return True

    # Handle date strings for DATE type questions
    if isinstance(answer_data, str) and question_type == enums.QuestionTypes.DATE:
        try:
            # Try to parse the date string using the utility function
            parse_date(answer_data)
            return True
        except (ValueError, TypeError):
            return False

    # Handle datetime strings for DATETIME type questions
    if isinstance(answer_data, str) and question_type == enums.QuestionTypes.DATETIME:
        try:
            # Try to parse the datetime string
            datetime.datetime.fromisoformat(answer_data)
            return True
        except (ValueError, TypeError):
            return False

    # Basic file type validation (detailed validation is done in Question.is_valid_file_answer)
    if question_type == enums.QuestionTypes.FILE:
        return isinstance(answer_data, dict)

    if question_type == enums.QuestionTypes.MULTIPLE_FILES:
        return isinstance(answer_data, list)

    # Rows of cells; Question.group_answer_errors checks the cells.
    if question_type == enums.QuestionTypes.REPEATING_GROUP:
        return isinstance(answer_data, list) and all(
            isinstance(row, dict) for row in answer_data
        )

    # A rating takes fractions of a point where its question sets a step;
    # Question.is_valid_answer holds one without a step to whole points.
    if question_type == enums.QuestionTypes.RATING:
        return _is_valid_trigger_value(answer_data, enums.QuestionTypes.NUMBER)

    return _is_valid_trigger_value(answer_data, question_type)


def _answers_equal(user_answer, required_value) -> bool:
    """Multi-select answers are lists whose order means nothing."""
    if isinstance(user_answer, list) and isinstance(required_value, list):
        try:
            return set(user_answer) == set(required_value)
        except TypeError:  # unhashable items, e.g. uploaded files
            pass
    return user_answer == required_value


def _answer_items(user_answer):
    """Values of an answer: a multi-select answer is a list, any other one value.

    A string is one value, not its characters."""
    return user_answer if isinstance(user_answer, list) else [user_answer]


def is_empty_answer(user_answer) -> bool:
    """A blank text, an empty selection or file list; ``False`` and ``0`` are answers."""
    if isinstance(user_answer, str):
        return not user_answer.strip()
    if isinstance(user_answer, list | dict):
        return not user_answer
    return user_answer is None


def apply_operator(user_answer: Any, required_value: Any, operator: str) -> bool:
    """Core comparison engine that applies operators between user answers and required values for dependency evaluation and review triggering."""
    if user_answer is None:
        return False

    if operator == enums.ConditionOperators.NOT_EMPTY:
        return not is_empty_answer(user_answer)

    # Handle date comparison - convert string dates to date objects for comparison
    if isinstance(required_value, str) and isinstance(user_answer, datetime.date):
        try:
            required_value = parse_date(required_value)
        except (ValueError, TypeError):
            return False
    elif isinstance(user_answer, str) and isinstance(required_value, datetime.date):
        try:
            user_answer = parse_date(user_answer)
        except (ValueError, TypeError):
            return False

    if operator == enums.ConditionOperators.EQUALS:
        return _answers_equal(user_answer, required_value)
    elif operator == enums.ConditionOperators.NOT_EQUALS:
        return not _answers_equal(user_answer, required_value)
    elif operator == enums.ConditionOperators.CONTAINS:
        # Not offered for questions about a date.
        answer: Any = user_answer
        substrings: Any = required_value
        return any(substr in answer for substr in substrings)
    elif operator == enums.ConditionOperators.IN:
        if isinstance(required_value, list):
            return any(a in required_value for a in _answer_items(user_answer))
        return user_answer == required_value
    elif operator == enums.ConditionOperators.NOT_IN:
        if isinstance(required_value, list):
            return not any(a in required_value for a in _answer_items(user_answer))
        return user_answer != required_value

    return False


def visible_question_ids(questions, answers, outside=None) -> set:
    """Ids of the ``questions`` shown for ``answers`` (question id to answer).

    A dependency is met when its answer satisfies the condition and the
    question it depends on is itself shown, so hiding a question also hides
    those that depend on it, whatever answer it kept. A section hidden by its
    own conditions hides the questions in it. Each question's
    ``dependencies`` should be prefetched.

    A dependency on a question not among ``questions`` is met when
    ``outside(dependency)`` says so; without ``outside``, never.
    """
    by_id = {question.id: question for question in questions}
    visible = {}

    def dependency_met(dependency):
        parent = by_id.get(dependency.depends_on_question_id)
        if parent is None:
            return outside is not None and outside(dependency)
        answer = answers.get(dependency.depends_on_question_id)
        return (
            answer is not None
            and apply_operator(
                answer.answer_data,
                dependency.required_answer_value,
                dependency.operator,
            )
            and is_visible(parent)
        )

    def is_visible(question):
        if question.id not in visible:
            visible[question.id] = False  # a dependency cycle hides its questions
            dependencies = question.dependencies.all()
            if not dependencies:
                shown = True
            elif (
                question.dependency_logic_operator == enums.DependencyLogicOperators.OR
            ):
                shown = any(map(dependency_met, dependencies))
            else:
                shown = all(map(dependency_met, dependencies))
            section = by_id.get(question.section_id)
            if shown and section is not None:
                shown = is_visible(section)
            # Recorded only now, so a loop through the section reads it hidden
            # whichever question is checked first.
            visible[question.id] = shown
        return visible[question.id]

    return {question.id for question in questions if is_visible(question)}


def latest_answers_by_question(answers) -> dict:
    """Map question id to its latest answer: newest ``modified``, then the higher id.

    Answers are per-user rows, so one question can have several; the latest one
    stands for the question. Accepts any iterable of answers, including an already
    prefetched ``completion.answers.all()``, so it adds no queries of its own.
    """
    latest = {}
    for answer in answers:
        current = latest.get(answer.question_id)
        if current is None or (answer.modified, answer.id) > (
            current.modified,
            current.id,
        ):
            latest[answer.question_id] = answer
    return latest


def group_hidden_cells(group, answers, visibility: dict, checklist=None, outside=None):
    """``group.hidden_cells`` for ``answers`` (question id to answer).

    ``visibility`` maps a checklist id to its ``get_visibility_questions()``
    and is shared by the calls for many answers, so that each checklist's
    top-level questions are read once, and only if a question of a group
    depends on one. ``checklist`` is the group's, when the caller has it, and
    ``outside`` is as for ``visible_question_ids``.
    """
    if group.checklist_id not in visibility:
        visibility[group.checklist_id] = (
            checklist or group.checklist
        ).get_visibility_questions()
    return group.hidden_cells(answers, visibility[group.checklist_id], outside)


def serialize_completion_answers(completion, visibility=None) -> list[dict]:
    """Render a checklist completion's answers as a list of read-only dicts.

    Each entry is ``{question_uuid, question, question_type, answer, modified}``,
    one per answered question and ordered by question order. Answers are per-user
    rows; the latest one stands for the question. ``answer`` is the human-readable
    value: for select-type questions the stored option UUIDs are resolved to labels
    via ``Question.get_answer_display``. ``modified`` is the answer's last save time.

    A repeating group's rows leave out the cells the completion's answers
    hide. ``visibility`` is as for ``group_hidden_cells``: share it between
    the calls for many completions.

    Pass a completion whose ``answers__question__question_options`` and
    ``answers__question__children__dependencies`` are prefetched to avoid N+1
    queries.
    """
    if visibility is None:
        visibility = {}
    latest = latest_answers_by_question(completion.answers.all())
    answers = sorted(
        latest.values(),
        key=lambda answer: (answer.question.order, answer.question_id),
    )

    def display(answer):
        question = answer.question
        if not question.is_repeating_group:
            return question.get_answer_display(answer.answer_data)
        hidden = group_hidden_cells(
            question, latest, visibility, outside=completion.outside_condition_met
        )
        return question.get_answer_display(answer.answer_data, hidden)

    return [
        {
            "question_uuid": answer.question.uuid.hex,
            "question": answer.question.description,
            "question_type": answer.question.question_type,
            "answer": display(answer),
            "min_value": answer.question.min_value,
            "max_value": answer.question.max_value,
            "likert_scale_length": answer.question.likert_scale_length,
            "likert_low_label": answer.question.likert_low_label,
            "likert_high_label": answer.question.likert_high_label,
            "modified": answer.modified,
        }
        for answer in answers
    ]
