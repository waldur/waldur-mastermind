"""What a contributor submitted, kept when their contribution is reopened.

Saved before anything of the contribution changes (``save``), whether its
step is still active or the proposal has moved on. Showing the versions, and
what changed between them, is not done here.
"""

from uuid import UUID

from django.db.models import Q

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist import serializers as checklist_serializers
from waldur_core.core.models import User
from waldur_mastermind.proposal import (
    activity,
    change_requests,
    contributions,
    models,
)
from waldur_mastermind.proposal.enums import (
    ChangeRequestResolutions,
    StepContributionStatuses,
)

# What is copied as it is, and put back by ``restore``.
FIELDS = ("outcome", "conditions", "recommended_limits", "comment", "submitted_at")


def _completion(contribution):
    checklist = contribution.proposal_step.call_step.checklist
    return contribution.get_checklist_completion(checklist)


def _keep_files(answers):
    """Take the files ``answers`` name off the list of uploads that are
    deleted once no answer names them (``cleanup_unclaimed_answer_files``,
    and newer uploads to the question): from now on the version does."""
    file_ids = set()
    for answer in answers:
        file_ids |= checklist_serializers.stored_file_ids(None, answer["answer_data"])
    if file_ids:
        checklist_models.UploadedAnswerFile.objects.filter(
            stored_file_id__in=[UUID(file_id) for file_id in file_ids]
        ).delete()


def _step_score(instance):
    score = contributions.step_score(instance)
    return None if score is None else float(score)


def step_score_before(instance):
    """The score ``instance`` had before any contribution to it now being
    revised was reopened: the one the revisions are compared with."""
    earlier = (
        models.StepContributionVersion.objects.filter(
            contribution__in=contributions.revisions(instance.proposal).filter(
                proposal_step=instance
            ),
            change_request__closed_at__isnull=True,
        )
        .order_by("id")
        .first()
    )
    return _step_score(instance) if earlier is None else earlier.step_score


def save(contribution, change_request, step_score):
    """Keep ``contribution`` as it was submitted, for the reopening
    ``change_request`` records. The caller holds the contribution's row lock
    and has not changed its answers yet."""
    completion = _completion(contribution)
    answers = [
        {
            "question_uuid": answer.question.uuid.hex,
            "question": answer.question.description,
            "user_uuid": answer.user.uuid.hex if answer.user_id else None,
            "answer_data": answer.answer_data,
        }
        for answer in (
            completion.answers.select_related("question", "user").order_by("id")
            if completion is not None
            else ()
        )
    ]
    _keep_files(answers)
    return models.StepContributionVersion.objects.create(
        contribution=contribution,
        change_request=change_request,
        answers=answers,
        submitted_by=contribution.contributor,
        step_score=step_score,
        **{field: getattr(contribution, field) for field in FIELDS},
    )


def of_reopening(change_request):
    """What ``change_request`` reopened, or None: an imported one carries no
    version."""
    return models.StepContributionVersion.objects.filter(
        change_request=change_request
    ).first()


def restore(contribution, version):
    """Make ``contribution`` what it was when submitted, its answers too: its
    revision was not handed in. The caller holds its row lock."""
    contribution.status = StepContributionStatuses.SUBMITTED
    for field in FIELDS:
        setattr(contribution, field, getattr(version, field))
    contribution.save(update_fields=["status", *FIELDS, "modified"])
    completion = _completion(contribution)
    if completion is None:
        return
    questions = {
        question.uuid.hex: question for question in completion.checklist.questions.all()
    }
    users = {
        user.uuid.hex: user
        for user in User.all_objects.filter(
            uuid__in=[row["user_uuid"] for row in version.answers if row["user_uuid"]]
        )
    }
    kept = Q(pk__in=[])
    for row in version.answers:
        question = questions.get(row["question_uuid"])
        user = users.get(row["user_uuid"])
        if question is None or user is None:
            # The question, or the person, is gone since.
            continue
        answer, _created = checklist_models.Answer.objects.update_or_create(
            completion=completion,
            question=question,
            user=user,
            defaults={"answer_data": row["answer_data"]},
        )
        kept |= Q(pk=answer.pk)
    completion.answers.exclude(kept).delete()
    completion.update_completion_status()


def settle(instance, version):
    """Bring a completed step up to date once every contribution to it that
    was being revised is in again, ``version`` being what one of them was
    reopened with, or None when that was not kept.

    The outcome its contributions add up to is recorded in place of the
    earlier one, and a change of it or of the step's score is logged. Nothing
    else follows: the proposal goes on where it stands, whatever the new
    outcome, and no later step is reopened. The caller holds the proposal's
    and the step's row locks inside a transaction.
    """
    if (
        contributions.revisions(instance.proposal)
        .filter(proposal_step=instance)
        .exists()
    ):
        return
    previous = instance.outcome
    if instance.call_step.derives_outcome:
        outcome = contributions.derive_step_outcome(instance)
        if outcome is not None and outcome != previous:
            instance.outcome = outcome
            instance.save(update_fields=["outcome"])
    score_changed = version is not None and _step_score(instance) != version.step_score
    if instance.outcome != previous or score_changed:
        activity.log_step_revised(instance, previous, score_changed)


def end_revisions(proposal, resolution=ChangeRequestResolutions.CANCELLED):
    """Let what was submitted stand where a contribution to a completed step
    is still being revised, once the proposal is decided: the decision is
    made on it. The reopenings are closed as ``resolution``. The caller holds
    the proposal's row lock inside a transaction."""
    # Read before they are locked: the filter joins and asks for requests.
    ids = list(contributions.revisions(proposal).values_list("pk", flat=True))
    if not ids:
        return
    revised = list(
        models.StepContribution.objects.select_for_update(of=("self",))
        .select_related("proposal_step__call_step__checklist")
        .filter(pk__in=ids)
        .order_by("pk")
    )
    settled = {}
    for contribution in revised:
        version = models.StepContributionVersion.objects.filter(
            contribution=contribution, change_request__closed_at__isnull=True
        ).last()
        if version is not None:
            restore(contribution, version)
            settled[contribution.proposal_step_id] = (
                contribution.proposal_step,
                version,
            )
    change_requests.close_open_of_contributions(revised, resolution)
    for instance, version in settled.values():
        instance.proposal = proposal
        settle(instance, version)
