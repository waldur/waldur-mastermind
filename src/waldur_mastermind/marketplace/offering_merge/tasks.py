import logging

from celery import shared_task

from waldur_mastermind.marketplace.task_names import task_name

from . import engine, log, models

logger = logging.getLogger(__name__)


def _log_verification(merge: models.OfferingMerge):
    if merge.verification and not merge.verification.get("passed", True):
        log.log_offering_merge_verification_failed(merge)


@shared_task(name=task_name("execute_offering_merge"))
def execute_offering_merge(merge_uuid: str):
    """Run a queued offering merge and record the outcome in the event log.

    A refused merge (``OfferingMergeError``) ends as ``failed`` with the reason
    in ``error_message``; it is an expected outcome, so the task succeeds.
    Any other error fails the task after the record is marked ``failed``.
    """
    merge = models.OfferingMerge.objects.get(uuid=merge_uuid)
    try:
        merge = engine.execute(merge)
    except Exception as error:
        merge.refresh_from_db()
        if merge.state == models.OfferingMerge.States.FAILED:
            log.log_offering_merge_failed(merge, "execution")
        if isinstance(error, engine.OfferingMergeError):
            logger.warning("Offering merge %s was refused: %s", merge_uuid, error)
            return
        raise
    log.log_offering_merge_executed(merge)
    _log_verification(merge)


@shared_task(name=task_name("undo_offering_merge"))
def undo_offering_merge(merge_uuid: str):
    """Undo a merge the API moved to ``undoing``.

    If the engine refuses (something changed since the API checked), the merge
    returns to ``done`` with the reason in ``error_message``: it is still in
    effect, so ``failed``, which allows a fresh preview and execution, would
    be wrong.
    """
    merge = models.OfferingMerge.objects.get(uuid=merge_uuid)
    try:
        merge = engine.undo(merge)
    except Exception as error:
        merge.refresh_from_db()
        if merge.error_message:
            log.log_offering_merge_failed(merge, "undo")
        if isinstance(error, engine.OfferingMergeError):
            logger.warning(
                "Undo of offering merge %s was refused: %s", merge_uuid, error
            )
            return
        raise
    log.log_offering_merge_undone(merge)
