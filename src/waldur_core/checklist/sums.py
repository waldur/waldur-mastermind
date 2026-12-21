"""Questions whose answer is the sum of other questions of their checklist.

A NUMBER question with ``sum_of`` set holds the sum of the answers to those
questions. It is worked out whenever one of them is saved or cleared, and
stored as an ordinary answer, so everything that reads answers reads it too.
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
    """Work out again, in ``completion``, each sum that takes the question
    ``question_id`` as an input, after its answer was saved or cleared by
    ``user``. A sum that is the input of another passes the change on, as
    saving its answer does.

    When ``question_id`` is itself a sum whose answer was saved some other
    way, such as a form sending back the value it was shown, that sum is
    worked out again too: its answer always follows its inputs. Not when
    it was deleted (``saved`` false): a sum is cleared with its inputs."""
    in_progress = _in_progress.get()
    targets = Q(sum_of=question_id)
    if saved:
        targets |= Q(pk=question_id, sum_of__isnull=False)
    sums = (
        models.Question.objects.filter(targets)
        .exclude(id__in=in_progress)
        .distinct()
        .prefetch_related("sum_of__question_options")
    )
    for sum_question in sums:
        token = _in_progress.set(in_progress | {sum_question.id})
        try:
            _store(completion, sum_question, user)
        finally:
            _in_progress.reset(token)


def _store(completion, sum_question, user):
    inputs = [question.id for question in sum_question.sum_of.all()]
    answers = utils.latest_answers_by_question(
        completion.answers.filter(question_id__in=inputs)
    )
    value = sum_answer(sum_question, answers)
    if value is None:
        models.Answer.objects.filter(
            completion=completion, question=sum_question
        ).delete()
        return
    models.Answer.objects.update_or_create(
        completion=completion,
        question=sum_question,
        user=user,
        defaults={"answer_data": as_answer(value)},
    )
