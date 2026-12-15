"""Celery tasks for checklist maintenance."""

import logging
import uuid

from celery import shared_task
from django.db.models import Q
from django.utils import timezone

from . import models

logger = logging.getLogger(__name__)


@shared_task(name="waldur_core.checklist.cleanup_orphaned_answers")
def cleanup_orphaned_answers():
    """
    Clean up Answer objects that have null completion field.

    This should not happen in normal operation as domain apps are expected
    to always set the completion field, but this task provides a safety net
    to clean up any orphaned answers that might exist.
    """
    orphaned_answers = models.Answer.objects.filter(completion__isnull=True)
    count = orphaned_answers.count()

    if count > 0:
        logger.warning(
            "Found %d orphaned Answer objects with null completion field, deleting them",
            count,
        )
        orphaned_answers.delete()
        logger.info("Successfully deleted %d orphaned Answer objects", count)
    else:
        logger.debug("No orphaned Answer objects found")

    return f"Cleaned up {count} orphaned Answer objects"


@shared_task(name="waldur_core.checklist.recompute_checklist_completions")
def recompute_checklist_completions(checklist_id):
    """Recompute completion of every completion of a checklist whose questions
    or dependencies changed.

    Only the two flags are written, and only where they change, so that other
    fields, such as a review saved meanwhile, and ``modified`` stay as they are.
    """
    checklist = models.Checklist.objects.filter(pk=checklist_id).first()
    if checklist is None:
        return
    questions = list(checklist.get_visibility_questions())
    for completion in models.ChecklistCompletion.objects.filter(
        checklist=checklist
    ).select_related("checklist"):
        status = completion.get_completion_status(questions)
        if status != (completion.is_completed, completion.requires_review):
            is_completed, requires_review = status
            models.ChecklistCompletion.objects.filter(pk=completion.pk).update(
                is_completed=is_completed, requires_review=requires_review
            )


@shared_task(name="waldur_core.checklist.cleanup_unclaimed_answer_files")
def cleanup_unclaimed_answer_files():
    """Delete the records of files uploaded with ``upload_answer_file`` once
    they are ``UPLOADED_ANSWER_FILE_RETENTION`` old, and each record's file
    with it unless an answer names the file."""
    cutoff = timezone.now() - models.UPLOADED_ANSWER_FILE_RETENTION
    expired = models.UploadedAnswerFile.objects.filter(created__lt=cutoff)
    records, unnamed = [], []
    for record_id, file_id, file_uuid in expired.values_list(
        "id", "file_id", "stored_file_id"
    ):
        records.append(record_id)
        if file_id is None:
            # Discarded for newer uploads: its file is already deleted.
            continue
        named = Q()
        # The id as it is stored (hex) or as a client may send it back
        # (hyphenated), in either answer shape.
        for form in {file_uuid.hex, str(uuid.UUID(file_uuid.hex))}:
            named |= Q(answer_data__contains={"stored_file_id": form})
            named |= Q(answer_data__contains=[{"stored_file_id": form}])
        if not models.Answer.objects.filter(named).exists():
            unnamed.append(file_id)
    models.UploadedAnswerFile.objects.filter(pk__in=records).delete()
    models.delete_files(unnamed)
    return f"Deleted {len(unnamed)} of {len(records)} expired uploaded answer files"
