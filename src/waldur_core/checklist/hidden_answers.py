"""Answers kept from the applicant (``Question.hidden_from_applicant``) stay
kept: no question the applicant reads is shown, hidden or required on such an
answer, which would tell them what it was."""

from django.db.models import Q
from rest_framework import exceptions

from . import models


def condition_error(question, depends_on_question) -> str | None:
    if (
        depends_on_question.answers_hidden_from_applicant()
        and not question.answers_hidden_from_applicant()
    ):
        return (
            f'Question "{question.description}" cannot depend on question '
            f'"{depends_on_question.description}", whose answers are hidden from '
            "the applicant: whether it is shown would tell them the answer. "
            "Hide it from the applicant too, or drop the condition."
        )
    return None


def required_when_error(question, required_when_question) -> str | None:
    if (
        required_when_question.answers_hidden_from_applicant()
        and not question.answers_hidden_from_applicant()
    ):
        return (
            f'Question "{question.description}" cannot be required by the answer '
            f'to question "{required_when_question.description}", which is hidden '
            "from the applicant: whether it is required would tell them the "
            "answer. Hide it from the applicant too, or drop the condition."
        )
    return None


def check_conditions(checklist):
    """Refuses the layout ``checklist`` was saved with when a question the
    applicant reads depends on, or is required by, one hidden from them."""
    dependency = (
        models.QuestionDependency.objects.filter(
            # Staff may make a question depend on one of another form.
            Q(question__checklist=checklist)
            | Q(depends_on_question__checklist=checklist)
        )
        .filter(models.hidden_from_applicant_q("depends_on_question__"))
        .exclude(models.hidden_from_applicant_q("question__"))
        .select_related(
            "question__section",
            "question__parent__section",
            "depends_on_question__section",
            "depends_on_question__parent__section",
        )
        .order_by("question__order", "question_id")
        .first()
    )
    if dependency is not None:
        raise exceptions.ValidationError(
            condition_error(dependency.question, dependency.depends_on_question)
        )
    # Such a condition stays within one form.
    question = (
        models.Question.objects.filter(checklist=checklist)
        .filter(models.hidden_from_applicant_q("required_when_question__"))
        .exclude(models.hidden_from_applicant_q())
        .select_related(
            "section",
            "parent__section",
            "required_when_question__section",
            "required_when_question__parent__section",
        )
        .order_by("order", "id")
        .first()
    )
    if question is not None:
        raise exceptions.ValidationError(
            required_when_error(question, question.required_when_question)
        )
