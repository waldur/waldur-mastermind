"""Questions whose answer is the sum of other questions of their checklist.

A NUMBER question of a call's form with ``sum_of`` set holds the sum of the
answers to those of them that are shown. It is worked out whenever an answer
of the form is saved or cleared, and stored as an ordinary answer, so
everything that reads answers reads it too.
Answers created in bulk (imports, copies) send no signals and keep the sum
they carry.
"""

import contextvars
import decimal

from django.db.models import Q

from . import enums, models, utils

SUM_TYPES = (enums.QuestionTypes.NUMBER,)
INPUT_TYPES = (
    enums.QuestionTypes.NUMBER,
    enums.QuestionTypes.RATING,
    enums.QuestionTypes.SINGLE_SELECT,
)

# The sum questions being worked out in this call stack, so that a cycle
# configured past validation (an import, the admin) cannot recurse forever.
_in_progress: contextvars.ContextVar[frozenset] = contextvars.ContextVar(
    "checklist_sums_in_progress", default=frozenset()
)


def option_number(label) -> decimal.Decimal | None:
    """The number an option's label stands for: "4.5" is 4.5. None when the
    label is not a finite number."""
    try:
        value = decimal.Decimal(str(label).strip())
    except (decimal.InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


def answer_number(question, answer_data) -> decimal.Decimal | None:
    """What an answer to ``question``, one of the inputs of a sum, adds to it.
    None when it adds nothing: no answer, or one that is not a number."""
    if answer_data is None or isinstance(answer_data, bool):
        return None
    if question.question_type == enums.QuestionTypes.SINGLE_SELECT:
        chosen = answer_data[0] if isinstance(answer_data, list) else answer_data
        if not chosen:
            return None
        for option in question.question_options.all():
            if option.uuid.hex == str(chosen).replace("-", ""):
                return option_number(option.label)
        return None
    if isinstance(answer_data, int | float | str):
        return option_number(answer_data)
    return None


def as_answer(value: decimal.Decimal):
    """A sum as an answer stores it: a JSON number, whole when it is whole."""
    if value == value.to_integral_value():
        return int(value)
    return float(value)


def sum_answer(sum_question, answers) -> decimal.Decimal | None:
    """The sum of ``sum_question``'s inputs for ``answers`` (question id to
    answer). Unanswered inputs count as 0; None while no input is answered."""
    numbers = [
        answer_number(question, answers[question.id].answer_data)
        for question in sum_question.sum_of.all()
        if question.id in answers
    ]
    numbers = [number for number in numbers if number is not None]
    if not numbers:
        return None
    return sum(numbers, decimal.Decimal(0))


def recalculate(completion, question_id, user, saved=True):
    """Work out again, in ``completion``, the sums of its checklist after the
    answer to the question ``question_id`` was saved or cleared by ``user``.

    Every sum is worked out, not only those that add the question up: the
    answer may show or hide an input, and a sum adds up only the inputs
    shown. A sum whose total is unchanged is left as stored, so a sum that is
    the input of another passes on only a real change.

    When ``question_id`` is itself a sum whose answer was saved some other
    way, such as a form sending back the value it was shown, it is worked
    out again too: its answer always follows its inputs. Not when it was
    deleted (``saved`` false): a sum is cleared with its inputs."""
    in_progress = _in_progress.get()
    # Only an input, a sum, or a question that shows or hides others (an
    # input, or the section it is in, perhaps through other conditions)
    # can change a sum. Most answers are none of these.
    if not (
        models.QuestionSumInput.objects.filter(
            Q(input_question_id=question_id) | Q(sum_question_id=question_id)
        ).exists()
        or models.QuestionDependency.objects.filter(
            depends_on_question_id=question_id
        ).exists()
    ):
        return
    sums = (
        models.Question.objects.filter(
            checklist_id=completion.checklist_id, sum_of__isnull=False
        )
        .exclude(id__in=in_progress)
        .distinct()
        .prefetch_related("sum_of__question_options")
    )
    if not saved:
        sums = sums.exclude(pk=question_id)
    sums = list(sums)
    if not sums:
        return
    questions = list(completion.checklist.get_visibility_questions())
    answers = visible_ids = None
    for sum_question in sums:
        # Read again only after a sum was written: it may be an input of
        # this one.
        if answers is None:
            answers = completion.get_latest_answers()
            visible_ids = utils.visible_question_ids(
                questions, answers, completion.outside_condition_met
            )
        token = _in_progress.set(in_progress | {sum_question.id})
        try:
            if _store(completion, sum_question, user, answers, visible_ids):
                answers = None
        finally:
            _in_progress.reset(token)


def _store(completion, sum_question, user, answers, visible_ids) -> bool:
    """Store the total of ``sum_question``'s inputs that are shown. Whether
    the stored answer changed."""
    shown = {
        question_id: answer
        for question_id, answer in answers.items()
        if question_id in visible_ids
    }
    value = sum_answer(sum_question, shown)
    stored = answers.get(sum_question.id)
    if value is None:
        if stored is None:
            return False
        models.Answer.objects.filter(
            completion=completion, question=sum_question
        ).delete()
        return True
    if stored is not None and stored.answer_data == as_answer(value):
        return False
    models.Answer.objects.update_or_create(
        completion=completion,
        question=sum_question,
        user=user,
        defaults={"answer_data": as_answer(value)},
    )
    return True
