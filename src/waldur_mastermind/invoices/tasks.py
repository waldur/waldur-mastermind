import datetime
import logging
from csv import DictWriter
from io import StringIO

from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone

from waldur_core.core import utils as core_utils
from waldur_core.core.settings_groups import SiteSettings
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.logging.middleware import set_current_user
from waldur_core.media.validators import parse_email_list
from waldur_core.structure import models as structure_models
from waldur_mastermind.invoices import billing_discount
from waldur_mastermind.invoices.billing import MarketplaceBillingService
from waldur_mastermind.invoices.enums import PaymentTypes
from waldur_mastermind.invoices.settings_groups import InvoiceSettings
from waldur_mastermind.invoices.utils import get_previous_month
from waldur_mastermind.marketplace.catalog.tasks import (
    copy_future_price_to_current_price,
)

from ..invoices import (
    compensations,
    ledger,
    models,
    serializers,
    settlement,
    utils,
    vat,
)
from ..invoices.audit import skip_credit_audit

logger = logging.getLogger(__name__)


@shared_task(name="invoices.create_monthly_invoices")
def create_monthly_invoices():
    """
    - For every customer change state of the invoices for previous months from "pending" to "billed"
      and freeze their items (or transition to "pending_finalization" if grace period is configured).
    - Create new invoice for every customer in current month if not created yet.
    """
    set_current_user(core_utils.get_system_robot())
    copy_future_price_to_current_price()

    grace_hours = settings.WALDUR_INVOICES.get(
        "INVOICE_FINALIZATION_GRACE_PERIOD_HOURS", 0
    )

    local_date = timezone.localtime(timezone.now())
    old_invoices = models.Invoice.objects.filter(
        Q(state=models.Invoice.States.PENDING, year__lt=local_date.year)
        | Q(
            state=models.Invoice.States.PENDING,
            year=local_date.year,
            month__lt=local_date.month,
        )
    )

    if vat.is_enabled():
        vat.prepare_finalization(
            old_invoices if grace_hours == 0 else old_invoices.none()
        )

    if grace_hours == 0:
        # Backward compatible: finalize immediately
        set_to_zero_overdue_credits(local_date.date())
        for invoice in old_invoices:
            try:
                with transaction.atomic():
                    # Credits are netted against VAT, so the rate must be final first.
                    if vat.is_enabled():
                        vat.update_invoice_tax_percent(invoice)
                    billing_discount.apply_aggregated_volume_discounts(invoice)
                    process_invoice_credits(invoice)
                    invoice.set_created()
            except Exception:
                logger.exception("Unable to process invoice %s", invoice)
                continue
    else:
        # Grace period: transition to PENDING_FINALIZATION
        for invoice in old_invoices:
            try:
                invoice.set_pending_finalization()
            except Exception:
                logger.exception(
                    "Unable to set pending_finalization for invoice %s", invoice
                )
                continue

    customers = structure_models.Customer.objects.exclude(archived=True)
    if settings.WALDUR_CORE["ENABLE_ACCOUNTING_START_DATE"]:
        customers = customers.filter(accounting_start_date__lt=timezone.now())

    for customer in customers:
        try:
            MarketplaceBillingService.get_or_create_invoice(
                customer, core_utils.month_start(local_date)
            )
        except Exception:
            # Continue processing even if some customers could not be processed
            logger.exception(
                "Unable to create monthly invoice for customer %s", customer
            )

    # Reports/notifications only if finalized immediately (grace_period=0)
    if grace_hours == 0:
        if settings.WALDUR_INVOICES["INVOICE_REPORTING"]["ENABLE"]:
            send_invoice_report.delay()
            send_monthly_invoicing_reports_about_customers.delay()

        if is_automatic_sending_enabled():
            send_new_invoices_notification.delay()


@shared_task(name="invoices.finalize_previous_invoices")
def finalize_previous_invoices():
    """
    Finalize invoices that are in PENDING_FINALIZATION state.

    Runs hourly on the 1st-3rd of each month. Checks whether the configured
    grace period has elapsed since midnight on the 1st before finalizing.
    No-op when there are no PENDING_FINALIZATION invoices or when the
    grace period has not yet elapsed.
    """
    set_current_user(core_utils.get_system_robot())
    pending_invoices = models.Invoice.objects.filter(
        state=models.Invoice.States.PENDING_FINALIZATION,
    )
    if not pending_invoices.exists():
        return

    grace_hours = settings.WALDUR_INVOICES.get(
        "INVOICE_FINALIZATION_GRACE_PERIOD_HOURS", 0
    )
    local_now = timezone.localtime(timezone.now())
    if grace_hours > 0:
        # Grace period is measured from midnight on the 1st of the current month
        month_start = local_now.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        hours_since_month_start = (local_now - month_start).total_seconds() / 3600
        if hours_since_month_start < grace_hours:
            logger.info(
                "Grace period not yet elapsed (%.1f / %d hours). "
                "Skipping invoice finalization.",
                hours_since_month_start,
                grace_hours,
            )
            return

    # Use the 1st of current month as effective date, not today.
    # When grace period delays finalization (e.g. to Feb 2), credits with
    # end_date on the 1st must not be zeroed before compensations are applied.
    effective_date = local_now.replace(day=1).date()
    if vat.is_enabled():
        vat.prepare_finalization(pending_invoices)
    set_to_zero_overdue_credits(effective_date)
    for invoice in pending_invoices:
        try:
            with transaction.atomic():
                # Credits are netted against VAT, so the rate must be final first.
                if vat.is_enabled():
                    vat.update_invoice_tax_percent(invoice)
                billing_discount.apply_aggregated_volume_discounts(invoice)
                process_invoice_credits(invoice)
                invoice.set_created()
        except Exception:
            logger.exception("Unable to finalize invoice %s", invoice)
            continue

    # Only send reports/notifications when all invoices have been finalized.
    # If some failed above, the next hourly run will finalize them and send them.
    remaining = models.Invoice.objects.filter(
        state=models.Invoice.States.PENDING_FINALIZATION,
    ).exists()

    if not remaining:
        if settings.WALDUR_INVOICES["INVOICE_REPORTING"]["ENABLE"]:
            send_invoice_report.delay()
            send_monthly_invoicing_reports_about_customers.delay()

        if is_automatic_sending_enabled():
            send_new_invoices_notification.delay()


@shared_task(name="invoices.refresh_vat_rates")
def refresh_vat_rates():
    if not vat.is_enabled():
        return
    try:
        vat.refresh_vat_rates()
    except Exception:
        logger.exception("Unable to refresh EU VAT rates.")


def _send_invoice_mail(invoice: models.Invoice, recipients) -> list:
    """Email the invoice to its recipients (addresses or users); returns the
    addresses the mail server accepted."""
    filename = "{}_{}_{}.pdf".format(
        SiteSettings.load().site_name.replace(" ", "_"),
        invoice.year,
        invoice.month,
    )
    # The email carries a link to the invoice too, so a PDF that fails to
    # render must not cost the owners the notification itself.
    try:
        attachment = utils.create_invoice_pdf(invoice)
    except Exception:
        logger.exception(f"Failed to render PDF for invoice {invoice}")
        filename = attachment = None

    context = {
        "month": invoice.month,
        "year": invoice.year,
        "customer": invoice.customer.name,
        "link": core_utils.format_homeport_link(
            "invoice/{uuid}", uuid=invoice.uuid.hex
        ),
        "attached": attachment is not None,
    }

    logger.info(
        f"About to send invoice {invoice} notification to "
        f"{[getattr(recipient, 'email', recipient) for recipient in recipients]}"
    )
    return core_utils.broadcast_mail(
        "invoices",
        "notification",
        context,
        recipients,
        filename=filename,
        attachment=attachment,
        content_type="application/pdf",
        scope=invoice,
    )


@shared_task(name="invoices.send_invoice_notification")
def send_invoice_notification(invoice_uuid, automatic=False):
    """Sends email notification with invoice link to the customer's invoice recipients.

    A manual send always goes out: staff use it to resend. An automatic send
    holds the invoice row while it mails, so two runs cannot both send it,
    and skips an invoice already sent. The send is recorded only when the
    mail server accepted it for at least one recipient, so a failed or
    disabled send is tried again by a later run.
    """
    if not automatic:
        invoice = models.Invoice.objects.get(uuid=invoice_uuid)
        sent = _send_invoice_mail(invoice, invoice.customer.get_invoice_recipients())
        if sent:
            models.Invoice.objects.filter(pk=invoice.pk).update(
                notification_sent_at=timezone.now()
            )
        return

    with transaction.atomic():
        invoice = (
            models.Invoice.objects.select_for_update(of=("self",), skip_locked=True)
            .filter(
                uuid=invoice_uuid,
                state=models.Invoice.States.CREATED,
                notification_sent_at__isnull=True,
            )
            .select_related("customer")
            .first()
        )
        if invoice is None:
            return
        recipients = invoice.customer.get_invoice_recipients()
        if not recipients:
            logger.warning(f"Invoice {invoice} has no recipients, not sending it.")
            return
        if _send_invoice_mail(invoice, recipients):
            invoice.notification_sent_at = timezone.now()
            invoice.save(update_fields=["notification_sent_at"])


@shared_task(name="invoices.send_invoice_report")
def send_invoice_report(
    year=None, month=None, emails=None, include_settings_email=True
):
    """Sends aggregate accounting data as CSV"""
    if year and month:
        date = datetime.date(year, month, 1)
    else:
        date = get_previous_month()

    subject = render_to_string(
        "invoices/report_subject.txt",
        {
            "month": date.month,
            "year": date.year,
        },
    ).strip()
    body = render_to_string(
        "invoices/report_body.txt",
        {
            "month": date.month,
            "year": date.year,
        },
    ).strip()
    filename = "3M%02d%dWaldur.txt" % (date.month, date.year)
    invoices = models.Invoice.objects.filter(
        year=date.year, month=date.month, customer__archived=False
    )

    # Report should include only organizations that had accounting running during the invoice period.
    if settings.WALDUR_CORE["ENABLE_ACCOUNTING_START_DATE"]:
        invoices = invoices.filter(
            customer__accounting_start_date__lte=core_utils.month_end(date)
        )

    # Report should not include customers with 0 invoice items.
    invoices = [invoice for invoice in invoices if invoice.items.count() > 0]
    text_message = format_invoice_csv(invoices)

    # Please note that email body could be empty if there are no valid invoices
    recipient_emails = []
    if include_settings_email:
        recipient_emails.append(settings.WALDUR_INVOICES["INVOICE_REPORTING"]["EMAIL"])
    if emails:
        recipient_emails += emails
    logger.info(f"About to send accounting report to {recipient_emails}")
    core_utils.send_mail(
        subject=subject,
        body=body,
        to=recipient_emails,
        attachment=text_message,
        filename=filename,
    )


def format_invoice_csv(invoices):
    if not isinstance(invoices, list):
        invoices = [invoices]

    csv_params = settings.WALDUR_INVOICES["INVOICE_REPORTING"]["CSV_PARAMS"]

    if settings.WALDUR_INVOICES["INVOICE_REPORTING"].get("USE_SAF"):
        fields = serializers.SAFReportSerializer.Meta.fields
        stream = StringIO()
        writer = DictWriter(stream, fieldnames=fields, **csv_params)
        writer.writeheader()

        for invoice in invoices:
            items = utils.filter_invoice_items(
                invoice.items.order_by("project_name", "name")
            )
            serializer = serializers.SAFReportSerializer(items, many=True)
            writer.writerows(serializer.data)
        return stream.getvalue()
    elif settings.WALDUR_INVOICES["INVOICE_REPORTING"].get("USE_SAP"):
        fields = serializers.SAPReportSerializer.Meta.fields
        stream = StringIO()
        writer = DictWriter(stream, fieldnames=fields, **csv_params)
        writer.writeheader()

        for invoice in invoices:
            items = utils.filter_invoice_items(
                invoice.items.order_by("project_name", "name")
            )
            serializer = serializers.SAPReportSerializer(items, many=True)
            writer.writerows(serializer.data)
        return stream.getvalue()

    fields = serializers.InvoiceItemReportSerializer.Meta.fields
    stream = StringIO()
    writer = DictWriter(stream, fieldnames=fields, **csv_params)
    writer.writeheader()

    for invoice in invoices:
        items = utils.filter_invoice_items(invoice.items.all())
        serializer = serializers.InvoiceItemReportSerializer(items, many=True)
        writer.writerows(serializer.data)

    return stream.getvalue()


@shared_task(name="invoices.update_invoices_total_cost")
def update_invoices_total_cost():
    """Refresh current month invoices: the estimated volume discounts of the
    open ones first, as they lower the total, then the cached total cost."""
    year = utils.get_current_year()
    month = utils.get_current_month()
    invoices = models.Invoice.objects.filter(year=year, month=month)

    billing_discount.refresh_open_invoices(invoices)

    for invoice in invoices:
        invoice.update_cache()


# How long after finalization an unsent invoice is still sent automatically.
# The hourly runs in the first days of the month retry a failed send within
# it; invoices finalized before it are never sent, so switching the setting
# on does not email the history of unsent invoices.
AUTOMATIC_SENDING_WINDOW_DAYS = 7


def is_automatic_sending_enabled() -> bool:
    """Staff enable it in the settings; the older deployment setting still works."""
    return bool(
        InvoiceSettings.load().send_invoices_on_finalization
        or settings.WALDUR_INVOICES.get("SEND_CUSTOMER_INVOICES")
    )


@shared_task(name="invoices.send_new_invoices_notification")
def send_new_invoices_notification():
    """Email the recently finalized invoices that have not been sent yet.

    It runs after month-end finalization and then hourly in the first days of
    the month, so an invoice whose send failed, or that was finalized late,
    is still sent.
    """
    if not is_automatic_sending_enabled():
        return
    # The run repeats hourly until each invoice is sent, so a switched-off
    # notification would otherwise be recorded for every owner on every run.
    if not core_utils.notification_enabled("invoices", "notification"):
        return

    earliest = timezone.localdate() - datetime.timedelta(
        days=AUTOMATIC_SENDING_WINDOW_DAYS
    )

    # invoice notifications are not sent if customer has a fixed price payment profile
    fixed_price_profiles = models.PaymentProfile.objects.filter(
        is_active=True, payment_type=PaymentTypes.FIXED_PRICE
    ).values_list("organization_id", flat=True)

    invoices = (
        models.Invoice.objects.filter(
            state=models.Invoice.States.CREATED,
            notification_sent_at__isnull=True,
            invoice_date__gte=earliest,
        )
        .exclude(customer_id__in=fixed_price_profiles)
        .exclude(customer__archived=True)
        .select_related("customer")
        .prefetch_related("items")
    )

    for invoice in invoices:
        if settings.WALDUR_CORE["ENABLE_ACCOUNTING_START_DATE"]:
            start = invoice.customer.accounting_start_date
            if start and start > core_utils.month_end(
                datetime.date(invoice.year, invoice.month, 1)
            ):
                continue
        if not invoice.total:
            continue
        send_invoice_notification.delay(invoice.uuid.hex, automatic=True)


@shared_task(name="invoices.send_notifications_about_upcoming_ends")
def send_notifications_about_upcoming_ends():
    """Send notifications about upcoming end dates of fixed payment profiles."""
    upcoming_ends = utils.get_upcoming_ends_of_fixed_payment_profiles()

    for profile in upcoming_ends:
        context = {
            "organization_name": profile.organization.name,
            "end": utils.get_end_date_for_profile(profile),
            "contract_number": profile.attributes.get("contract_number", ""),
        }
        core_utils.broadcast_mail(
            "invoices",
            "upcoming_ends_notification",
            context,
            profile.organization.get_invoice_recipients(),
            scope=profile.organization,
        )


@shared_task(name="invoices.send_invoice_emails_changed_notification")
def send_invoice_emails_changed_notification(
    customer_uuid, old_invoice_emails, changed_by=None
):
    """Tell the owners that invoices for their organization now go elsewhere."""
    customer = structure_models.Customer.objects.get(uuid=customer_uuid)
    context = {
        "organization_name": customer.name,
        "old_recipients": parse_email_list(old_invoice_emails),
        "new_recipients": parse_email_list(customer.invoice_emails),
        "changed_by": changed_by,
        "link": core_utils.format_homeport_link(
            "organizations/{uuid}/manage/", uuid=customer.uuid.hex
        ),
    }
    core_utils.broadcast_mail(
        "invoices",
        "invoice_emails_changed",
        context,
        list(customer.get_mailable_owners().order_by("email", "id")),
        scope=customer,
    )


@shared_task(name="invoices.send_monthly_invoicing_reports_about_customers")
def send_monthly_invoicing_reports_about_customers():
    """Send monthly invoicing reports via email to configured recipients."""
    if settings.WALDUR_INVOICES["INVOICE_REPORTING"]["ENABLE"]:
        report = utils.get_monthly_invoicing_reports()
        today = datetime.datetime.today()
        filename = "%02d_%04d_invoice_report.html" % (today.month, today.year)
        subject = "Financial report for %02d-%04d" % (
            today.month,
            today.year,
        )
        body = "Financial report for %02d-%04d is attached." % (
            today.month,
            today.year,
        )
        emails = [settings.WALDUR_INVOICES["INVOICE_REPORTING"]["EMAIL"]]
        logger.info(f"About to send monthly invoicing report to {emails}")
        core_utils.send_mail(
            subject=subject,
            body=body,
            to=emails,
            attachment=report,
            filename=filename,
            content_type="text/html",
        )


def set_to_zero_overdue_credits(effective_date=None):
    set_current_user(core_utils.get_system_robot())
    today = timezone.localtime(timezone.now()).date()
    if effective_date is None:
        effective_date = today
    # Reject future effective_date: filtering by end_date < effective_date with a
    # date in the future would zero out credits whose end_date has not actually
    # arrived yet. Manual invocations with an off-by-many date have caused this
    # in production.
    if effective_date > today:
        raise ValueError(
            f"set_to_zero_overdue_credits refuses to run with a future "
            f"effective_date={effective_date} (today={today}). "
            f"This would zero credits whose end_date has not arrived yet."
        )
    expire_overdue_credits(effective_date)


def expire_overdue_credits(effective_date, customer=None):
    """Expire the credits whose end date is before ``effective_date``, of
    ``customer`` only when given. Unlike set_to_zero_overdue_credits it takes
    a future date: the billing simulation closes a month that has not ended,
    inside a transaction it rolls back."""
    customer_credits = (
        models.CustomerCredit.objects.select_for_update()
        .filter(end_date__lt=effective_date)
        .order_by("pk")
    )
    project_credits = (
        models.ProjectCredit.objects.select_for_update()
        .filter(end_date__lt=effective_date)
        .order_by("pk")
    )
    if customer is not None:
        customer_credits = customer_credits.filter(customer=customer)
        project_credits = project_credits.filter(project__customer=customer)
    with (
        transaction.atomic(),
        skip_credit_audit(),
        ledger.credit_transaction_type(
            models.CreditTransaction.Types.EXPIRY,
            # The month the balance was forfeited in. Expiry answers to no
            # invoice, so unlike a compensation there is no billed month to
            # borrow — but leaving it open drops forfeiture out of any
            # per-month total, which is where "Lost" is read. The month the
            # movement happened is the honest answer, and the only one the
            # evidence supports.
            billing_period=effective_date.replace(day=1),
        ),
    ):
        for credit in customer_credits.exclude(value=0):
            # A savepoint per credit so that one broken row does not abort
            # zeroing of the remaining credits or the calling invoice task.
            try:
                with transaction.atomic():
                    # Only granted credit expires: a prepayment is the
                    # customer's money, and earnings are the organization's.
                    expiring = min(credit.granted_balance, credit.value)
                    if expiring <= 0:
                        continue
                    old_value = int(credit.value)
                    credit.value -= expiring
                    credit.save(update_fields=["value"])
                    event_logger.emit(
                        "Credit has been set to zero due as the end date {credit_end_date} has arrived."
                        if not credit.value
                        else "Granted credit has expired as the end date {credit_end_date} has arrived.",
                        event_type=(
                            EventType.SET_TO_ZERO_OVERDUE_CREDIT
                            if not credit.value
                            else EventType.GRANTED_CREDIT_EXPIRED
                        ),
                        event_context={
                            "customer": credit.customer,
                            "credit_end_date": credit.end_date,
                            "old_value": old_value,
                            "new_value": int(credit.value),
                        },
                    )
            except Exception:
                logger.exception(
                    "Unable to set overdue customer credit %s to zero", credit.uuid
                )
                continue
        for project_credit in project_credits.exclude(value=0):
            try:
                with transaction.atomic():
                    old_value = int(project_credit.value)
                    project_credit.value = 0
                    project_credit.save(update_fields=["value"])
                    event_logger.emit(
                        "Project credit has been set to zero as the end date {credit_end_date} has arrived.",
                        event_type=EventType.SET_TO_ZERO_OVERDUE_CREDIT,
                        event_context={
                            "customer": project_credit.project.customer,
                            "project": project_credit.project,
                            "credit_end_date": project_credit.end_date,
                            "old_value": old_value,
                            "new_value": 0,
                        },
                    )
            except Exception:
                logger.exception(
                    "Unable to set overdue project credit %s to zero",
                    project_credit.uuid,
                )
                continue


def process_invoice_credits(invoice: models.Invoice):
    """Process credits for a given invoice.

    Uses select_for_update() to lock credit rows before reading,
    preventing lost updates when concurrent workers process invoices
    for the same customer. See WAL-9806.
    """
    with transaction.atomic():
        # Lock the customer credit row to prevent concurrent modifications.
        # The MonthlyCompensation will re-read the credit, but the lock
        # ensures no other transaction can modify it until we commit.
        models.CustomerCredit.objects.select_for_update().filter(
            customer=invoice.customer
        ).exists()
        # Also lock project credits that might be consumed.
        models.ProjectCredit.objects.select_for_update().filter(
            project__customer=invoice.customer
        ).exists()

        monthly_compensation = compensations.MonthlyCompensation(
            invoice.customer, invoice=invoice
        )
        monthly_compensation.apply_compensations()
        monthly_compensation.update_linear_expected_consumption()
        # Only after the month's own compensation: an allocation set to pay
        # earlier invoices pays them from what the month left.
        settlement.pay_earlier_invoices_at_month_end(invoice)


@shared_task(name="waldur_mastermind.marketplace.refresh_volume_discounts")
def refresh_volume_discounts(customer_id):
    """Rebuild the estimated volume discounts of a customer's open invoices
    after a billing change; see ``handlers.queue_volume_discount_refresh``."""
    # Released first, so a change made while this runs queues the next pass.
    cache.delete(billing_discount.refresh_debounce_key(customer_id))
    billing_discount.refresh_open_invoices(
        models.Invoice.objects.filter(customer_id=customer_id)
    )
