import datetime
import decimal
import logging
import threading

from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from waldur_core.core import middleware
from waldur_core.core import utils as core_utils
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.logging.middleware import get_event_context
from waldur_core.media.validators import parse_email_list
from waldur_core.structure import events as structure_events
from waldur_core.structure.models import Project
from waldur_mastermind.invoices import (
    billing_discount,
    ledger,
    lots,
    models,
    simulation,
    tasks,
    vat,
)
from waldur_mastermind.invoices import utils as invoice_utils
from waldur_mastermind.invoices.audit import credit_audit_skipped, skip_credit_audit
from waldur_mastermind.invoices.billing import (
    NOT_BILLED_BY_A_NEW_INVOICE,
    MarketplaceBillingService,
)
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    CARRIED_OVER_USAGE_POLICIES,
    MissingUsagePolicies,
    ResourceStates,
)
from waldur_mastermind.marketplace.resources import events as resource_events
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.usage import models as usage_models

from .models import CustomerCredit, Invoice, InvoiceItem, ProjectCredit

logger = logging.getLogger(__name__)

# Re-export so existing call sites can `from waldur_mastermind.invoices.handlers
# import skip_credit_audit` if they prefer the shorter import path.
__all__ = ["skip_credit_audit"]


def log_invoice_state_transition(
    sender, instance: models.Invoice, created=False, **kwargs
):
    if created:
        return

    state = instance.state
    if state == instance.tracker.previous("state"):
        return

    if state == models.Invoice.States.PENDING:
        return

    if state == models.Invoice.States.PENDING_FINALIZATION:
        return

    if state == models.Invoice.States.CREATED:
        event_logger.emit(
            "Invoice for customer {customer_name} has been created.",
            event_type=EventType.INVOICE_CREATED,
            event_context={
                "month": instance.month,
                "year": instance.year,
                "customer": instance.customer,
                "invoice": instance,
            },
            scopes=[instance, instance.customer],
        )
    elif state == models.Invoice.States.PAID:
        event_logger.emit(
            "Invoice for customer {customer_name} has been paid.",
            event_type=EventType.INVOICE_PAID,
            event_context={
                "month": instance.month,
                "year": instance.year,
                "customer": instance.customer,
                "invoice": instance,
            },
            scopes=[instance, instance.customer],
        )
    elif state == models.Invoice.States.CANCELED:
        event_logger.emit(
            "Invoice for customer {customer_name} has been canceled.",
            event_type=EventType.INVOICE_CANCELED,
            event_context={
                "month": instance.month,
                "year": instance.year,
                "customer": instance.customer,
                "invoice": instance,
            },
            scopes=[instance, instance.customer],
        )


def set_tax_percent_on_invoice_creation(sender, instance: Invoice, **kwargs):
    if instance.pk is not None:
        return

    if vat.is_enabled():
        try:
            vat.apply_vat(instance)
            return
        except vat.VATError:
            # Finalization recalculates it and refuses to proceed without a rate.
            logger.exception("Unable to calculate VAT for %s.", instance.customer)

    if not instance.tax_percent:
        instance.tax_percent = instance.customer.default_tax_percent


def refresh_vat_rates_when_enabled(sender, key, old_value, new_value, **kwargs):
    """Without rates, pending invoices cannot get VAT until the next month."""
    if key == "VAT_TAXATION_ENABLED" and new_value and not old_value:
        from waldur_mastermind.invoices import tasks

        tasks.refresh_vat_rates.delay()


def set_project_name_on_invoice_item_creation(
    sender, instance: InvoiceItem, created=False, **kwargs
):
    if created and instance.project:
        # Use ``QuerySet.update`` instead of ``instance.save`` to avoid
        # firing a second ``post_save`` for the same row — the recursive
        # signal would re-trigger every InvoiceItem handler (policy
        # triggers in particular) for what is essentially a denormalised
        # field write. Keep the in-memory instance in sync with the DB.
        project_name = instance.project.name
        project_uuid = instance.project.uuid.hex
        type(instance).objects.filter(pk=instance.pk).update(
            project_name=project_name,
            project_uuid=project_uuid,
        )
        instance.project_name = project_name
        instance.project_uuid = project_uuid


def update_invoice_item_on_project_name_update(sender, instance: Project, **kwargs):
    project = instance

    if not project.tracker.has_changed("name"):
        return

    query = Q(project=project, invoice__state__in=models.Invoice.States.MUTABLE_STATES)
    for item in models.InvoiceItem.objects.filter(query).only("pk"):
        item.project_name = project.name
        item.save(update_fields=["project_name"])


def notify_owners_about_invoice_emails_change(
    sender, instance, created=False, **kwargs
):
    """Owners stop getting invoices once invoice emails are set, so tell them."""
    if created or middleware.get_skip_side_effects():
        return
    if not instance.tracker.has_changed("invoice_emails"):
        return
    old_value = instance.tracker.previous("invoice_emails") or ""
    if parse_email_list(old_value) == parse_email_list(instance.invoice_emails):
        return

    # The event context is filled for every authenticated API request,
    # whichever way the user authenticated.
    context = get_event_context() or {}
    changed_by = context.get("user_full_name") or context.get("user_username")
    transaction.on_commit(
        lambda: tasks.send_invoice_emails_changed_notification.delay(
            instance.uuid.hex, old_value, changed_by
        )
    )


def accrue_affiliate_fees_when_invoice_is_finalized(
    sender, instance: Invoice, created=False, **kwargs
):
    """Accrue affiliate fees when an invoice's state changes to CREATED."""
    if created:
        return

    state = instance.state
    if state != models.Invoice.States.CREATED or state == instance.tracker.previous(
        "state"
    ):
        return

    process_affiliate_fees(instance)


_pending_cache_updates = threading.local()


def _update_invoice_cache_on_commit(invoice_item: InvoiceItem):
    """Recalculate the cached totals of the item's invoice after the commit.

    Every item saved registers a callback, but they all run once everything is
    committed, so the first one for an invoice already sees the final items.
    The others only read the totals it stored, for the sake of the invoice
    instance they hold: recalculating loads every item of the invoice.
    """
    # Shared by the callbacks of one transaction. A rollback runs none of them
    # and leaves the set empty, so the next transaction can go on using it.
    recalculated = getattr(_pending_cache_updates, "recalculated", None)
    if recalculated is None:
        recalculated = _pending_cache_updates.recalculated = set()

    def update_invoice():
        if getattr(_pending_cache_updates, "recalculated", None) is recalculated:
            # What is saved from now on is not covered by this transaction.
            _pending_cache_updates.recalculated = None
        try:
            invoice = invoice_item.invoice
            invoice.refresh_from_db(fields=["total_cost", "total_price"])
        except ObjectDoesNotExist:
            # It is okay to skip cache invalidation if invoice has been already removed
            return
        if invoice.pk not in recalculated:
            recalculated.add(invoice.pk)
            invoice.update_cache()

    transaction.on_commit(update_invoice)


def update_cache_when_invoice_item_is_updated(
    sender, instance: InvoiceItem, created=False, **kwargs
):
    invoice_item = instance
    if created or set(invoice_item.tracker.changed()) & {
        "start",
        "end",
        "quantity",
        "unit_price",
    }:
        _update_invoice_cache_on_commit(invoice_item)


def update_cache_when_invoice_item_is_deleted(sender, instance: InvoiceItem, **kwargs):
    _update_invoice_cache_on_commit(instance)


def projects_customer_has_been_changed(event: structure_events.ProjectMoved):
    project = event.project
    old_customer, new_customer = event.old_customer, event.new_customer
    try:
        today = timezone.now()
        date = core_utils.month_start(today)

        invoice = models.Invoice.objects.get(
            customer=old_customer,
            state__in=models.Invoice.States.MUTABLE_STATES,
            month=date.month,
            year=date.year,
        )
    except models.Invoice.DoesNotExist:
        return

    new_invoice, create = MarketplaceBillingService.get_or_create_invoice(
        new_customer, date
    )

    if create:
        invoice.items.filter(project=project).delete()
    else:
        invoice.items.filter(project=project).update(invoice=new_invoice)

    # The project's estimated discount lines went with it, at the old
    # customer's rate, and both customers' volumes changed.
    billing_discount.refresh_open_invoices(
        models.Invoice.objects.filter(pk__in=(invoice.pk, new_invoice.pk))
    )


def create_carried_over_usage_if_invoice_has_been_created(
    sender, instance: Invoice, created=False, **kwargs
):
    """Materialize usage for the new billing period from the previous one.

    Rows whose ``missing_usage_policy`` is REUSE repeat their last reported
    value; rows set to ZERO get an explicit zero, so that a period the provider
    stays silent about is recorded as "no usage" rather than left unreported.
    The policy is copied onto the new row so the behaviour survives beyond a
    single month.
    """
    # A simulated invoice is rolled back, and usage is not part of what it
    # estimates: carrying usage over for it would only write rows to discard.
    if not created or simulation.is_active():
        return

    invoice = instance

    now = timezone.now()
    prev_month = (now.replace(day=1) - datetime.timedelta(days=1)).date()
    prev_month_start = prev_month.replace(day=1)
    # Source rows come from the previous month only. Matching the current month
    # too would make a row that is both a source and a target of this loop, so
    # the value written would depend on unordered row iteration.
    usages = usage_models.ComponentUsage.objects.filter(
        resource__project__customer=invoice.customer,
        missing_usage_policy__in=CARRIED_OVER_USAGE_POLICIES,
        billing_period=prev_month_start,
    ).exclude(resource__state=ResourceStates.TERMINATED)

    if not usages:
        return

    billing_period = core_utils.month_start(now)

    for usage in usages:
        # Both policies only fill a gap. A row already present for the new
        # period means the provider has since reported for it, and that report
        # — its value, its own policy and the plan period it was measured
        # against — is the more current statement of intent.
        #
        # A usage row is identified by (resource, component, billing_period);
        # plan_period is a mutable attribute, not part of the identity. Keying
        # the check on it too would miss a row reported under a newer plan
        # period and create the (resource, component, billing_period)
        # duplicates that migration 0212 had to clean up.
        if usage_models.ComponentUsage.objects.filter(
            resource=usage.resource,
            component=usage.component,
            billing_period=billing_period,
        ).exists():
            continue

        usage_models.ComponentUsage.objects.create(
            resource=usage.resource,
            component=usage.component,
            plan_period=resources_utils.get_plan_period_for_billing(usage.resource, now)
            or usage.plan_period,
            billing_period=billing_period,
            usage=0
            if usage.missing_usage_policy == MissingUsagePolicies.ZERO
            else usage.usage,
            date=now,
            description=usage.description,
            missing_usage_policy=usage.missing_usage_policy,
            modified_by=usage.modified_by,
        )


def log_credit(sender, instance: CustomerCredit, created=False, **kwargs):
    # Programmatic flows that emit their own specialized credit-mutation event
    # opt out via the skip_credit_audit() context manager to avoid duplicate
    # entries. Any other save (manual UI, REST API, shell, integrations) is
    # audited unconditionally — even when the caller passes update_fields.
    if credit_audit_skipped():
        return

    if kwargs.get("update_fields") and "value" not in kwargs["update_fields"]:
        # Save targeted fields other than `value` (e.g. expected_consumption only)
        # — nothing to audit here.
        return

    credit = instance

    if created:
        event_logger.emit(
            "{customer_name} credit has been created. Value: {new_value}",
            event_type=EventType.CREATE_OF_CREDIT_BY_STAFF,
            event_context={
                "new_value": int(credit.value),
                "customer": credit.customer,
            },
            scopes=[credit.customer],
        )
    elif credit.tracker.has_changed("value"):
        event_logger.emit(
            "{customer_name} credit has been updated from {old_value} to {new_value}. ",
            event_type=EventType.UPDATE_OF_CREDIT_BY_STAFF,
            event_context={
                "new_value": int(credit.value),
                "old_value": int(credit.tracker.previous("value")),
                "customer": credit.customer,
            },
            scopes=[credit.customer],
        )


def delete_project_credits_with_customer_credit(
    sender, instance: CustomerCredit, **kwargs
):
    """Remove the project credits funded by an organization credit with it.

    A project credit is an allocation *out of* the organization credit — it is
    created only when one exists (ProjectCredit.save validates that) and can
    draw nothing without it. Leaving them behind produced orphans that no
    longer meant anything and that every reader had to defend against.

    Implemented as a signal rather than a foreign key because the two are
    related through the project's customer, and a project can be moved between
    customers; a FK would have to be rewritten on every move to stay true,
    whereas resolving by customer at delete time is always correct.
    """
    project_credits = ProjectCredit.objects.filter(project__customer=instance.customer)
    names = list(project_credits.values_list("project__name", flat=True))
    if not names:
        return
    logger.info(
        "Deleting %s project credit(s) with the organization credit of %s: %s",
        len(names),
        instance.customer,
        ", ".join(names),
    )
    project_credits.delete()


def _earlier_invoices_months(credit: ProjectCredit) -> str:
    # str() and not strftime: a value assigned directly may still be a string.
    start = str(credit.earlier_invoices_from or "")[:7]
    end = str(credit.earlier_invoices_until or "")[:7]
    if start and end:
        return f" from {start} until {end}"
    if start:
        return f" from {start}"
    if end:
        return f" until {end}"
    return ""


def _log_earlier_invoices_settings(credit: ProjectCredit, created, scopes):
    """Record a change to whether and how the credit pays earlier invoices.

    Only staff may make one, and it changes what the organization was billed,
    so it is audited like the value. The payments it leads to are recorded
    separately, by whoever's save made them.
    """
    if created:
        if not credit.pay_earlier_invoices:
            return
        changed = list(ProjectCredit.EARLIER_INVOICES_FIELDS)
    else:
        changed = [
            field
            for field in ProjectCredit.EARLIER_INVOICES_FIELDS
            if credit.tracker.has_changed(field)
        ]
        if not changed:
            return

    if credit.pay_earlier_invoices:
        where = (
            "the invoice of the month the cost was incurred"
            if credit.earlier_invoices_compensate_in
            == ProjectCredit.CompensateIn.INCURRED_MONTH
            else "the invoice of the current month"
        )
        message = (
            "{project_name} project credit pays earlier invoices"
            f"{event_logger.literal(_earlier_invoices_months(credit))}, "
            f"written on {where}."
        )
    elif not created and credit.tracker.previous("pay_earlier_invoices"):
        message = "{project_name} project credit no longer pays earlier invoices."
    else:
        message = (
            "{project_name} project credit settings for paying earlier invoices "
            "have changed; paying them is off."
        )

    def shown(value):
        return value.isoformat() if isinstance(value, datetime.date) else value

    event_logger.emit(
        message,
        event_type=EventType.UPDATE_OF_PROJECT_CREDIT_BY_STAFF,
        event_context={
            "customer": credit.project.customer,
            "project": credit.project,
            "earlier_invoices_changes": {
                field: {
                    "old": None if created else shown(credit.tracker.previous(field)),
                    "new": shown(getattr(credit, field)),
                }
                for field in changed
            },
        },
        scopes=scopes,
    )


def log_project_credit(sender, instance: ProjectCredit, created=False, **kwargs):
    # See log_credit() for the rationale behind opt-in suppression.
    if credit_audit_skipped():
        return

    credit = instance
    # The project too, so the project's audit log (events filtered by scope)
    # shows changes to its own credit, as it does the compensation draws on it.
    scopes = [credit.project.customer, credit.project]
    _log_earlier_invoices_settings(credit, created, scopes)

    if kwargs.get("update_fields") and "value" not in kwargs["update_fields"]:
        # Save targeted fields other than `value` — nothing more to audit here.
        return

    if created:
        event_logger.emit(
            "{project_name} project credit has been created. Value: {new_value}",
            event_type=EventType.CREATE_OF_PROJECT_CREDIT_BY_STAFF,
            event_context={
                "new_value": int(credit.value),
                "customer": credit.project.customer,
                "project": credit.project,
            },
            scopes=scopes,
        )
    elif credit.tracker.has_changed("value"):
        event_logger.emit(
            "{project_name} project credit has been updated from {old_value} to {new_value}.",
            event_type=EventType.UPDATE_OF_PROJECT_CREDIT_BY_STAFF,
            event_context={
                "new_value": int(credit.value),
                "old_value": int(credit.tracker.previous("value")),
                "customer": credit.project.customer,
                "project": credit.project,
            },
            scopes=scopes,
        )


def log_invoice_item_save(
    sender, instance: models.InvoiceItem, created=False, **kwargs
):
    if created:
        event_logger.emit(
            f"Invoice item {event_logger.literal(instance.name)} has been created.",
            event_type=EventType.INVOICE_ITEM_CREATED,
            event_context={
                "invoice_item": instance,
            },
            scopes=[instance.invoice, instance.invoice.customer],
        )
    else:

        def values_different(old, new):
            # Handle None values
            if old is None or new is None:
                return old is not new

            # Convert both to same type if one is string and other is numeric
            try:
                if isinstance(old, str) and isinstance(new, (float | decimal.Decimal)):
                    old = float(old)
                elif isinstance(new, str) and isinstance(
                    old, (float | decimal.Decimal)
                ):
                    new = float(new)
            except (ValueError, TypeError):
                # If conversion fails, fall back to string comparison
                return str(old).strip() != str(new).strip()

            # Handle numeric comparisons with tolerance
            if isinstance(old, (float | decimal.Decimal)) and isinstance(
                new, (float | decimal.Decimal)
            ):
                return abs(float(old) - float(new)) > 1e-10

            # Handle string comparisons
            if isinstance(old, str) and isinstance(new, str):
                return old.strip() != new.strip()

            # Default comparison for other types
            return old != new

        changes = [
            f"{field}: {instance.tracker.previous(field)} -> {getattr(instance, field, None)}"
            for field in instance.tracker.changed()
            if field != "details"
            and values_different(
                instance.tracker.previous(field), getattr(instance, field, None)
            )
        ]
        if changes:
            diff = ", ".join(changes)
            event_logger.emit(
                f"Invoice item {event_logger.literal(instance.name)} has been "
                f"updated. Details: {event_logger.literal(diff)}.",
                event_type=EventType.INVOICE_ITEM_UPDATED,
                event_context={
                    "invoice_item": instance,
                },
                scopes=[instance.invoice, instance.invoice.customer],
            )


def log_invoice_item_delete(sender, instance: models.InvoiceItem, **kwargs):
    event_logger.emit(
        f"Invoice item {event_logger.literal(instance.name)} has been deleted.",
        event_type=EventType.INVOICE_ITEM_DELETED,
        event_context={
            "invoice_item": instance,
        },
        scopes=[instance.invoice, instance.invoice.customer],
    )


def refund_project_credit_on_project_removal(sender, instance: Project, **kwargs):
    project = instance

    project_credit = models.ProjectCredit.objects.filter(project=project).first()

    if not project_credit:
        return

    customer_credit = models.CustomerCredit.objects.filter(
        customer=project.customer
    ).first()

    if not customer_credit:
        return

    if project_credit.value <= 0:
        return

    with (
        skip_credit_audit(),
        ledger.credit_transaction_type(
            models.CreditTransaction.Types.ADJUSTMENT, reference=project_credit
        ),
    ):
        if project_credit.mark_unused_credit_as_spent_on_project_termination:
            # Only granted credit is lost unspent, as at its end date:
            # prepayments are the customer's money and earnings the
            # organization's, so they stay when an allocation is given up.
            forfeited = min(
                project_credit.value,
                customer_credit.granted_balance,
                customer_credit.value,
            )
            if forfeited > 0:
                old_org_value = int(customer_credit.value or 0)
                customer_credit.value -= forfeited
                customer_credit.save(update_fields=["value"])
                event_logger.emit(
                    "Organization credit has been decreased due to project removal.",
                    event_type=EventType.AUTOMATIC_CREDIT_ADJUSTMENT,
                    event_context={
                        "new_value": int(customer_credit.value or 0),
                        "old_value": old_org_value,
                        "customer": customer_credit.customer,
                    },
                    scopes=[customer_credit.customer],
                )

        if project_credit.value != 0:
            old_value = int(project_credit.value)
            project_credit.value = 0
            project_credit.save(update_fields=["value"])
            event_logger.emit(
                "Project credit has been set to 0 on project removal.",
                event_type=EventType.AUTOMATIC_CREDIT_ADJUSTMENT,
                event_context={
                    "new_value": 0,
                    "old_value": old_value,
                    "customer": project.customer,
                    "project": project,
                },
                # The project's own credit history ends here; see
                # log_project_credit for why the project is a scope.
                scopes=[project.customer, project],
            )


def record_credit_transaction(sender, instance, created=False, **kwargs):
    """Write ledger rows for every credit value change, organization or project.

    The semantic type comes from the innermost ``ledger.credit_transaction_type``
    block; untyped mutations (staff UI, REST API, shell) are recorded as staff
    grants. A writer that applies two different kinds of movement in one save —
    compensation against usage, plus the top-up to the minimal-consumption floor
    — declares the breakdown with ``ledger.credit_transaction_parts`` and gets
    one row per part instead; a breakdown that does not add up to the delta is
    refused, and the movement falls back to one row of the enclosing type.

    Unlike the audit events, ledger writes are never suppressed: the credit
    lots (and so the withdrawable balance) and the drawdown history are
    derived from them.
    """
    update_fields = kwargs.get("update_fields")
    if update_fields and "value" not in update_fields:
        return

    if created:
        delta = instance.value
    elif instance.tracker.has_changed("value"):
        previous = instance.tracker.previous("value") or decimal.Decimal("0")
        delta = instance.value - previous
    else:
        return

    if not delta:
        return

    is_project_credit = isinstance(instance, models.ProjectCredit)
    attribution = {}
    if is_project_credit:
        project = instance.project
        attribution = {
            "project_credit": instance,
            "project_uuid": project.uuid.hex,
            "project_name": project.name,
        }
    else:
        attribution = {"credit": instance}

    parts, parts_reference, parts_comment = ledger.current_credit_transaction_parts(
        instance
    )
    if parts:
        total = sum(part.amount for part in parts)
        if total == delta:
            for part in parts:
                if not part.amount:
                    continue
                row = models.CreditTransaction.objects.create(
                    amount=part.amount,
                    transaction_type=part.transaction_type,
                    reference=parts_reference,
                    comment=parts_comment or "",
                    billing_period=part.billing_period,
                    **attribution,
                )
                lots.apply_transaction(row)
            return
        # A breakdown that does not add up would misstate the balance it claims
        # to explain, so fall through to a single row rather than trust it. The
        # enclosing credit_transaction_type block then says what the movement
        # was; a writer that declares parts should declare that too, or the
        # refusal files the movement as an untyped staff grant.
        logger.warning(
            "Credit transaction parts for %s sum to %s but the value moved by %s; "
            "recording the movement as one row instead.",
            instance,
            total,
            delta,
        )

    (
        transaction_type,
        reference,
        comment,
        billing_period,
        channel,
        external_reference,
    ) = ledger.current_credit_transaction_type()
    row = models.CreditTransaction.objects.create(
        amount=delta,
        transaction_type=transaction_type or models.CreditTransaction.Types.STAFF_GRANT,
        reference=reference,
        comment=comment or "",
        billing_period=billing_period,
        channel=channel or models.CreditTransaction.Channels.MANUAL,
        external_reference=external_reference or "",
        **attribution,
    )
    lots.apply_transaction(row)


AFFILIATE_TERM_FIELDS = (
    "fee_percent",
    "is_active",
    "start_date",
    "end_date",
)


def log_affiliate(sender, instance: models.CustomerAffiliate, created=False, **kwargs):
    """Audit staff changes of affiliate terms. Scoped to the affiliate
    organization so affiliates can see the history of their own terms.
    """
    link = instance

    # Customer names and the diff are passed as context VALUES (not woven
    # into the template) so event_logger's .format() never tries to resolve
    # braces that happen to appear in user-controlled data.
    if created:
        event_logger.emit(
            "Affiliate terms of {customer_name} have been created: "
            "{fee_percent}% fee for invoices of {referred_customer_name}.",
            event_type=EventType.CREATE_OF_AFFILIATE_BY_STAFF,
            event_context={
                "customer": link.affiliate,
                "referred_customer_name": link.customer.name,
                "fee_percent": str(link.fee_percent),
            },
            scopes=[link.affiliate],
        )
        return

    changes = {
        field: (link.tracker.previous(field), getattr(link, field))
        for field in AFFILIATE_TERM_FIELDS
        if link.tracker.has_changed(field)
    }
    if not changes:
        return

    diff = ", ".join(
        f"{field}: {old} -> {new}" for field, (old, new) in changes.items()
    )
    event_logger.emit(
        "Affiliate terms of {customer_name} have been updated. Details: {details}.",
        event_type=EventType.UPDATE_OF_AFFILIATE_BY_STAFF,
        event_context={
            "customer": link.affiliate,
            "referred_customer_name": link.customer.name,
            "details": diff,
            "fee_percent": str(link.fee_percent),
        },
        scopes=[link.affiliate],
    )


def process_affiliate_fees(invoice: Invoice):
    """Accrue affiliate fees when an invoice is finalized.

    Runs after credit compensations (finalization compensates the invoice
    before its PENDING -> CREATED transition), so fees are computed on the
    post-compensation net price plus what paid credit compensated. Any per-link failure is logged and
    skipped: fee accrual must never block invoice finalization.
    """
    if not invoice_utils.affiliates_feature_enabled():
        return

    period = datetime.date(int(invoice.year), int(invoice.month), 1)
    links = models.CustomerAffiliate.objects.filter(
        customer=invoice.customer, is_active=True
    )
    for link in links:
        if not link.is_active_on(period):
            continue
        try:
            accrue_affiliate_fee(link, invoice)
        except Exception:
            logger.exception(
                "Failed to accrue affiliate fee for link %s and invoice %s.",
                link.uuid,
                invoice.uuid,
            )


def accrue_affiliate_fee(link: models.CustomerAffiliate, invoice: Invoice):
    # A prepayment is revenue like any other payment, so the part of the
    # invoice that paid credit compensated counts; a grant does not.
    amount = invoice.price + lots.paid_compensation(invoice)
    if amount <= 0:
        return

    fee = link.calculate_fee(amount)
    if fee <= 0:
        return

    with transaction.atomic():
        if models.AffiliateFeeAccrual.objects.filter(
            affiliate_link=link, invoice=invoice
        ).exists():
            # Finalization tasks may re-run (grace period, retries) —
            # the fee for this invoice has already been accrued.
            return

        credit, _ = models.CustomerCredit.objects.select_for_update().get_or_create(
            customer=link.affiliate
        )
        accrual = models.AffiliateFeeAccrual.objects.create(
            affiliate_link=link, invoice=invoice, amount=fee
        )
        # The accrual emits its own specialized event below; type the ledger
        # row so the fee counts towards the withdrawable balance.
        with (
            skip_credit_audit(),
            ledger.credit_transaction_type(
                models.CreditTransaction.Types.AFFILIATE_FEE, reference=accrual
            ),
        ):
            credit.value += fee
            credit.save(update_fields=["value"])

    event_logger.emit(
        "{customer_name} earned an affiliate fee of {amount} for period {period}.",
        event_type=EventType.INCREASE_OF_CUSTOMER_CREDIT_DUE_TO_AFFILIATE_FEE,
        event_context={
            # Privacy: period and amount only — never invoice details of the
            # referred customer.
            "customer": link.affiliate,
            "amount": float(fee),
            "period": f"{invoice.year}-{int(invoice.month):02d}",
            "credit_balance": int(credit.value),
        },
        scopes=[link.affiliate],
    )


def bill_resource_lifecycle_event(event: resource_events.ResourceLifecycleEvent):
    """Bill what happened to a resource, as ``resources.lifecycle`` decided it.

    Subscribed in the transaction of the resource's save: if billing fails, so
    does the change it bills. A resource still being created is not billed for
    a plan or limit change: it is billed from its activation, at what it has
    then. A plan or limit change on a terminated resource is not billed either,
    as a new invoice does not bill such a resource: a backend sync can still
    write limits after termination, which is logged at info level.
    """
    resource = event.resource
    if isinstance(event, resource_events.ResourceActivated):
        MarketplaceBillingService.handle_resource_creation(resource)
    elif isinstance(event, resource_events.ResourceTerminated):
        MarketplaceBillingService.handle_resource_termination(resource)
    elif resource.state in NOT_BILLED_BY_A_NEW_INVOICE:
        if resource.state == ResourceStates.TERMINATED:
            if isinstance(event, resource_events.ResourcePlanChanged):
                change = f"plan {event.old_plan_id} -> {resource.plan_id}"
            else:
                change = f"limits {event.old_limits} -> {resource.limits}"
            logger.info(
                "Terminated resource %s changed (%s); the change is not billed.",
                resource.uuid.hex,
                change,
            )
        return
    elif isinstance(event, resource_events.ResourcePlanChanged):
        MarketplaceBillingService.handle_plan_change(
            resource, old_plan_id=event.old_plan_id, old_limits=event.old_limits
        )
    elif isinstance(event, resource_events.ResourceLimitsChanged):
        MarketplaceBillingService.handle_limits_change(
            resource, old_limits=event.old_limits
        )
    queue_volume_discount_refresh(resource.project.customer_id)


def queue_volume_discount_refresh(customer_id):
    """Have the estimated volume discounts of the customer's open invoices
    rebuilt shortly.

    A new resource, a termination, a plan switch or a limit change moves the
    volume the formula sees for every resource in the group, so every line of
    it is off until rebuilt; after a lower limit a line even keeps its earlier
    amount and can exceed the item it discounts. Usage reports do not queue
    one: usage only grows the item, so its discount lags behind, never ahead,
    until the daily pass. Debounced per customer, and skipped on a deployment
    with no discount formula at all.
    """
    if not catalog_models.PlanComponent.objects.filter(
        discount_formula__gt=""
    ).exists():
        return

    def queue():
        # Claimed only once the change has committed: claimed earlier, a
        # rolled-back change would hold the key and drop the refresh of the
        # next real one for the whole window.
        key = billing_discount.refresh_debounce_key(customer_id)
        claimed = False
        try:
            claimed = cache.add(
                key, True, billing_discount.REFRESH_DEBOUNCE_SECONDS * 2
            )
            if claimed:
                tasks.refresh_volume_discounts.apply_async(
                    args=(customer_id,),
                    countdown=billing_discount.REFRESH_DEBOUNCE_SECONDS,
                )
        except Exception:
            # Runs after the commit: an error here would skip the callbacks
            # registered after this one and fail a request whose change is
            # saved. The daily pass catches up; release the key so that the
            # next change queues again.
            logger.exception(
                "Unable to queue a volume discount refresh for customer %s.",
                customer_id,
            )
            if claimed:
                try:
                    cache.delete(key)
                except Exception:
                    logger.exception("Unable to release %s.", key)

    transaction.on_commit(queue)
