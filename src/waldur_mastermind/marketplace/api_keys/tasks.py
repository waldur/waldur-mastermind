import logging

from celery import shared_task
from django.apps import apps

from waldur_mastermind.marketplace.usage import spending_limits

from . import key_spending_limits, service

logger = logging.getLogger(__name__)


@shared_task(name="waldur_mastermind.marketplace.resume_api_keys_under_limit")
def resume_api_keys_under_limit():
    """Resume the API keys Waldur paused for a limit once they are under it again.

    The per-key counterpart of ``re_evaluate_usage_limit_restrictions``: a usage
    report resumes such a key on its own, but a period may reset without one.
    """
    service.resume_keys_under_limit()


@shared_task(name="waldur_mastermind.marketplace.resume_api_keys_after_limit_reset")
def resume_api_keys_after_limit_reset():
    """Resume the API keys whose limits have reset since Waldur paused them.

    The per-key counterpart of ``lift_reset_spending_limit_restrictions``: runs
    every few minutes, so a key paused by a daily limit comes back close to
    midnight UTC rather than on the hourly check.
    """
    service.resume_keys_under_limit(reset_only=True)


@shared_task(name="waldur_mastermind.marketplace.retry_failed_api_key_limit_pauses")
def retry_failed_api_key_limit_pauses():
    """Issue again the limit pauses of API keys that the site agent failed to apply.

    The key stays usable at the backend until its pause succeeds.
    """
    service.retry_failed_limit_pauses()


@shared_task(name="waldur_mastermind.marketplace.prune_api_key_daily_usage")
def prune_api_key_daily_usage():
    """Delete API keys' daily usage rows from before the previous year.

    No limit reads them and no report can be dated in them any more, and an
    agent that reports every day of the month adds a row a day per key and
    component.
    """
    deleted = key_spending_limits.prune_daily_usage(spending_limits.utc_today())
    if deleted:
        logger.info("Pruned %s daily usage rows of API keys.", deleted)


@shared_task(name="waldur_mastermind.marketplace.rotate_due_api_keys")
def rotate_due_api_keys():
    """Rotate settled API keys whose deleted assignee still holds their value."""
    service.rotate_due_keys()


@shared_task(name="waldur_mastermind.marketplace.send_outdated_api_key_models")
def send_outdated_api_key_models():
    """Send settled API keys the models their resource changed meanwhile."""
    service.send_outdated_keys_models()


@shared_task(
    name="waldur_mastermind.marketplace.send_offering_api_key_models",
    # Safe to run twice: it recomputes from the offering as it is when it runs,
    # so a redelivery after a worker restart only repeats work.
    acks_late=True,
)
def send_offering_api_key_models(
    offering_uuid: str, plugin_options: dict | None, resource_options: dict | None
):
    """Update each of the offering's API keys to the models it may still use
    under the offering's saved settings.

    Scheduled once the offering's save commits, with its settings from before
    the save; it compares them with the offering as it is when the task runs.
    """
    Offering = apps.get_model("marketplace", "Offering")
    offering = Offering.objects.filter(uuid=offering_uuid).first()
    if offering is None:
        return
    service.offering_models_changed(offering, plugin_options, resource_options)
