from celery import shared_task

from . import utils


@shared_task(name="waldur_mastermind.feedback.expire_requests")
def expire_requests():
    utils.expire_requests()


@shared_task(name="waldur_mastermind.feedback.delete_old_screenshots")
def delete_old_screenshots():
    utils.delete_old_screenshots()


@shared_task(name="waldur_mastermind.feedback.notify_report_closed")
def notify_report_closed(report_uuid):
    utils.notify_report_closed(report_uuid)
