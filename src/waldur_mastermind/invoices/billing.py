import datetime
import logging
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from waldur_core.core import utils as core_utils
from waldur_core.structure.models import Customer
from waldur_mastermind.invoices import billing_discount
from waldur_mastermind.invoices import models as invoice_models
from waldur_mastermind.invoices.billing_limit import LimitPeriodProcessor
from waldur_mastermind.marketplace import billing_mode
from waldur_mastermind.marketplace import hooks as marketplace_hooks
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.billing_utils import (
    get_component_details,
    get_component_name,
    get_invoice_item_name,
)
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    OrderStates,
    OrderTypes,
    RenewalTerms,
    ResourceStates,
)

logger = logging.getLogger(__name__)


def _renewal_line_volume(line, quantity, months) -> float:
    """The allocation an extension line of a renewal order bills: its new limit,
    or, on a line recorded without one, its quantity spread over the months."""
    try:
        return float(Decimal(str(line["new_limit"])))
    except (KeyError, ArithmeticError):
        return float(quantity / months)


class MarketplaceBillingService:
    """
    Orchestrates billing for resource lifecycle events (creation, update, termination).

    This service acts as the central entry point for billing actions triggered by
    changes to a `marketplace.Resource` instance. It handles the billing logic for
    simple component types directly and delegates more complex scenarios to
    specialized processors:

    - Directly handles:
      - `FIXED`: Monthly recurring charges.
      - `ONE_TIME`: Single charge on resource creation.
      - `ON_PLAN_SWITCH`: Single charge when a resource's plan is changed.

    - Delegates to:
      - `LimitPeriodProcessor`: For `LIMIT` type components, which have complex
        period-based logic (e.g., monthly, quarterly, total).
      - `BillingUsageProcessor`: `USAGE` type components are handled entirely by
        this processor, triggered by usage reports, not by this service.
    """

    @classmethod
    def handle_resource_creation(cls, resource: marketplace_models.Resource):
        """Initializes billing when a resource is successfully provisioned."""
        cls._register(resource, order_type=OrderTypes.CREATE)

    @classmethod
    def handle_resource_termination(cls, resource: marketplace_models.Resource):
        """Finalizes billing when a resource is terminated."""
        cls._terminate(resource)

    @classmethod
    def handle_plan_change(cls, resource: marketplace_models.Resource):
        """Handles billing adjustments when a resource's plan is changed."""
        cls._terminate(resource)
        cls._register(resource, order_type=OrderTypes.UPDATE)

    @classmethod
    def handle_limits_change(cls, resource: marketplace_models.Resource):
        """Handles billing adjustments for limit changes."""
        today = timezone.now()
        invoice, _ = MarketplaceBillingService.get_or_create_invoice(
            resource.project.customer, core_utils.month_start(today)
        )

        # The limits this save replaces are the baseline, not an order's
        # old_limits: limits also change without an order (set_limits, backend
        # sync), so an order may describe an earlier change and bill the same
        # increase again. The caller runs only when limits have changed.
        old_limits = resource.tracker.previous("limits") or {}
        # Still needed to tell a renewal save apart below.
        last_update_order = (
            marketplace_models.Order.objects.filter(
                resource=resource,
                type=OrderTypes.UPDATE,
            )
            .order_by("-created")
            .first()
        )

        resolved = billing_mode.resolve_for_resource(resource)

        # LIMIT components: delegate to LimitPeriodProcessor
        limit_types = resolved.limit_types
        for component_type, new_quantity in resource.limits.items():
            if component_type not in limit_types:
                continue
            LimitPeriodProcessor.process_update(
                resource,
                invoice,
                component_type,
                new_quantity,
                old_limit=old_limits.get(component_type),
            )

        # Prepaid ONE_TIME components: supplementary charge for remaining period
        prepaid_types = {
            c.type: c.component
            for c in resolved.components.values()
            if c.billing_type == BillingTypes.ONE_TIME and c.is_prepaid
        }
        # A renewal moves the end date in the same save as its limits. handle_renewal
        # bills it as quoted -- a raise for the rest of the current term and the
        # extension at the new limits -- so no supplementary item is added here. A
        # limit change without a new end date (set_limits, a later update order) is
        # not that renewal.
        is_renewal_save = (
            resource.tracker.has_changed("end_date")
            and last_update_order
            and last_update_order.attributes.get("action") == "renew"
            and last_update_order.attributes.get("new_end_date")
            == str(resource.end_date)
        )
        quote = None
        if prepaid_types and resource.end_date and not is_renewal_save:
            quote = cls._handle_prepaid_limits_change(
                resource, invoice, prepaid_types, old_limits, today
            )
        quoted_order = cls._quoted_limit_change_order(resource)
        if quoted_order and not is_renewal_save:
            cls._record_billed_quote(resource, quoted_order, quote)

    @classmethod
    def handle_renewal(cls, resource: marketplace_models.Resource, order):
        """Bills a prepaid renewal as quoted. An order records the lines it was
        quoted with (Resource.get_renewal_quote): the extension at the new limits
        and, for a raised limit, the rest of the current term; each line becomes
        one invoice item. Orders placed before the lines were recorded are billed
        each prepaid one-time component at its limit for the extension months, at
        the unit price recorded on the order."""
        try:
            months = int(order.attributes.get("extension_months") or 0)
        except (TypeError, ValueError):
            months = 0
        if months <= 0 or not resource.plan or not resource.offering.billable:
            return
        if invoice_models.InvoiceItem.objects.filter(
            resource=resource, details__renewal_order_uuid=order.uuid.hex
        ).exists():
            return

        now = timezone.now()
        invoice, _ = cls.get_or_create_invoice(
            resource.project.customer, core_utils.month_start(now)
        )
        # Present but empty when nothing prepaid was quoted: bill nothing then,
        # as quoted, rather than fall back to the legacy path.
        if "cost_lines" in order.attributes:
            cls._bill_renewal_lines(resource, order, invoice, months, now)
            return
        # Orders placed before the lines were recorded on them are billed as they
        # were quoted then: each component at its limit for the extension.
        factors = resource.offering.component_factors
        # Orders created before the prices were recorded fall back to the plan price.
        quoted_prices = order.attributes.get("unit_prices") or {}
        for c in billing_mode.resolve_for_resource(resource).components.values():
            if not (c.billing_type == BillingTypes.ONE_TIME and c.is_prepaid):
                continue
            limit = (resource.limits or {}).get(c.type, 0)
            plan_component = resource.plan.components.filter(
                component=c.component
            ).first()
            if not limit or not plan_component:
                continue
            unit_price = (
                Decimal(str(quoted_prices[c.type]))
                if c.type in quoted_prices
                else plan_component.price
            )
            converted_limit = Decimal(str(limit)) / Decimal(str(factors.get(c.type, 1)))
            details = get_component_details(resource, plan_component)
            details.update(
                {
                    "renewal_order_uuid": order.uuid.hex,
                    "extension_months": months,
                    "old_end_date": order.attributes.get("old_end_date"),
                    "new_end_date": order.attributes.get("new_end_date"),
                }
            )
            invoice_models.InvoiceItem.objects.create(
                name=f"{get_invoice_item_name(resource)} / {get_component_name(plan_component)} (renewal)",
                resource=resource,
                plan_component=plan_component,
                project=resource.project,
                unit_price=unit_price,
                unit=invoice_models.Units.QUANTITY,
                quantity=converted_limit * months,
                article_code=c.component.article_code or resource.plan.article_code,
                invoice=invoice,
                start=now,
                end=core_utils.month_end(now),
                details=details,
                measured_unit=billing_mode.resolve_component(
                    c.component, plan_component.plan
                ).measured_unit,
            )

    @classmethod
    def _bill_renewal_lines(cls, resource, order, invoice, months, now):
        """One invoice item per line the renewal order was quoted with, so the
        items add up to its cost: the rest of the current term for a raised
        limit, and the extension at the new limits."""
        plan_components = {
            pc.component.type: pc
            for pc in resource.plan.components.select_related("component")
            if pc.component is not None
        }
        for line in order.attributes["cost_lines"]:
            plan_component = plan_components.get(line.get("component_type"))
            if not plan_component:
                logger.warning(
                    "Renewal order %s quoted component %s, which its plan no "
                    "longer has; the line is not invoiced.",
                    order.uuid.hex,
                    line.get("component_type"),
                )
                continue
            try:
                quantity = Decimal(str(line["quantity"]))
                unit_price = Decimal(str(line["unit_price"]))
            except (KeyError, ArithmeticError):
                logger.warning(
                    "Skipping a malformed cost line of renewal order %s: %s",
                    order.uuid.hex,
                    line,
                )
                continue
            if not quantity:
                continue
            is_current_term = line.get("term") == RenewalTerms.CURRENT
            details = get_component_details(resource, plan_component)
            details.update(
                {
                    "renewal_order_uuid": order.uuid.hex,
                    "renewal_term": line.get("term"),
                    "extension_months": months,
                    "old_end_date": order.attributes.get("old_end_date"),
                    "new_end_date": order.attributes.get("new_end_date"),
                    "term_start": line.get("start"),
                    "term_end": line.get("end"),
                }
            )
            if "discount_total" in line:
                # Quoted with its volume discount: the invoice gives the same one.
                # The volume is the allocation, as for the first charge -- the
                # extension carries the new limit, never the month-multiplied
                # quantity; the rest of the current term adds none of its own and
                # takes the percent of the extension billed with it. A line quoted
                # before discounts were is billed as quoted, without one.
                details[billing_discount.DISCOUNT_USAGE_KEY] = (
                    0.0
                    if is_current_term
                    else _renewal_line_volume(line, quantity, months)
                )
                details[billing_discount.ALLOCATION_KEY] = True
            suffix = "rest of current term" if is_current_term else "renewal"
            invoice_models.InvoiceItem.objects.create(
                name=f"{get_invoice_item_name(resource)} / {get_component_name(plan_component)} ({suffix})",
                resource=resource,
                plan_component=plan_component,
                project=resource.project,
                unit_price=unit_price,
                unit=invoice_models.Units.QUANTITY,
                quantity=quantity,
                article_code=plan_component.component.article_code
                or resource.plan.article_code,
                invoice=invoice,
                start=now,
                end=core_utils.month_end(now),
                details=details,
                measured_unit=billing_mode.resolve_component(
                    plan_component.component, plan_component.plan
                ).measured_unit,
            )

    @classmethod
    def _handle_prepaid_limits_change(
        cls, resource, invoice, prepaid_components, old_limits, now
    ):
        """Bills a prepaid limit change outside a renewal as
        ``Resource.get_limit_change_quote`` quotes it: one supplementary item
        per changed component, a credit negative, and -- when staff chose to --
        a later end date instead of a credit.

        ``prepaid_components`` only gates the call; the quote resolves the
        components itself, so that the two cannot disagree about which are
        prepaid or what a limit left out of the save means (unchanged).
        """
        quote = resource.price_limit_change(
            resource._prepaid_quote_components(
                resource.limits, current_limits=old_limits
            ),
            timezone.localdate(),
        )
        # A stretch only ever moves the end date out.
        if quote["new_end_date"] and quote["new_end_date"] > resource.end_date:
            cls._move_end_date(resource, quote["new_end_date"])

        for line in quote["lines"]:
            cls._create_limit_change_item(
                resource,
                invoice,
                line["plan_component"],
                unit_price=line["unit_price"],
                quantity=line["quantity"],
                new_limit=line["new_limit"],
                discount_percent=line["discount_percent"],
                now=now,
            )
        return quote

    @classmethod
    def _quoted_limit_change_order(cls, resource):
        """The limit-change order this save applies, if it recorded a quote:
        the resource's executing update order, whose limits are those of the
        save. A newer order that is pending, rejected or canceled is not the
        one applied. A limit change with no order behind it (set_limits,
        backend sync), or one placed before quotes were recorded, has none to
        update."""
        order = (
            marketplace_models.Order.objects.filter(
                resource=resource,
                type=OrderTypes.UPDATE,
                state=OrderStates.EXECUTING,
            )
            .order_by("-created")
            .first()
        )
        if not order or not order.is_quoted_limit_change:
            return None
        if order.limits != resource.limits:
            return None
        return order

    @staticmethod
    def _record_billed_quote(resource, order, quote):
        """Make the order describe what was billed for it.

        The change is priced when it is applied, from the limits the save
        replaced and the months left on that day, which can differ from the
        quote taken when the order was placed: a month boundary passed, the
        end date or the limits changed meanwhile. The order's lines, end date
        and cost follow what was billed, the components that are not prepaid
        keeping their estimate. With nothing prepaid billed, the order keeps
        no lines and no end date.
        """
        recorded = Decimal("0")
        for line in order.attributes.get("cost_lines") or []:
            try:
                recorded += Decimal(str(line["total"])) - Decimal(
                    str(line.get("discount_total") or 0)
                )
            except (KeyError, ArithmeticError):
                continue
        billed = quote["total"] if quote else Decimal("0")
        # Empty when nothing prepaid was billed: the order still reads as a
        # quoted change, its cost the estimate of the other components.
        order.attributes["cost_lines"] = (
            marketplace_models.serialize_limit_change_lines(quote["lines"])
            if quote
            else []
        )
        moved_to = quote["new_end_date"] if quote else None
        if moved_to and resource.end_date and moved_to > resource.end_date:
            order.attributes["new_end_date"] = moved_to.isoformat()
        else:
            order.attributes.pop("new_end_date", None)
        order.cost = (order.cost or 0) - recorded + billed
        order.save(update_fields=["attributes", "cost"])

    @classmethod
    def _create_limit_change_item(
        cls,
        resource,
        invoice,
        plan_component,
        unit_price,
        quantity,
        new_limit,
        discount_percent,
        now,
        details=None,
    ):
        """One supplementary item of a prepaid limit change; a negative
        quantity is a credit."""
        offering_component = plan_component.component
        credit = quantity < 0
        item_details = get_component_details(resource, plan_component)
        item_details["is_supplementary"] = True
        # Discounted on the allocation, never on the month-multiplied
        # quantity. A raise adds the new limit to the month's tier volume;
        # a credit adds none, and is discounted at the percent its capacity
        # was charged at (billing_discount.CREDIT_PERCENT_KEY).
        item_details[billing_discount.DISCOUNT_USAGE_KEY] = float(new_limit)
        item_details[billing_discount.ALLOCATION_KEY] = True
        if credit:
            item_details[billing_discount.CREDIT_PERCENT_KEY] = str(discount_percent)
        item_details.update(details or {})

        invoice_models.InvoiceItem.objects.create(
            name=f"{get_invoice_item_name(resource)} / {get_component_name(plan_component)}",
            resource=resource,
            plan_component=plan_component,
            project=resource.project,
            unit_price=-unit_price if credit else unit_price,
            unit=invoice_models.Units.QUANTITY,
            quantity=abs(quantity),
            article_code=offering_component.article_code or resource.plan.article_code,
            invoice=invoice,
            start=now,
            end=core_utils.month_end(now),
            details=item_details,
            measured_unit=billing_mode.resolve_component(
                offering_component, plan_component.plan
            ).measured_unit,
        )

    @classmethod
    def _move_end_date(cls, resource, new_end_date):
        """Moves the end date to where lowered prepaid limits stretch the paid-up
        term, as an end-date change of its own once the limit change commits:
        saving inside the save that changed the limits would bill them twice,
        while a later save of a fresh instance stamps end_date_updated_at and
        lets the end-date handlers (remote sync, pauses) see the change."""
        logger.info(
            "Lowered prepaid limits of resource %s (UUID: %s) move its end date "
            "from %s to %s.",
            resource.name,
            resource.uuid.hex,
            resource.end_date,
            new_end_date,
        )
        # Not set on the caller's instance: its tracker would take the new date
        # as saved, and the save below would then find nothing to change.
        pk = resource.pk

        def save_end_date():
            fresh = marketplace_models.Resource.objects.get(pk=pk)
            if fresh.end_date != new_end_date:
                fresh.end_date = new_end_date
                fresh.save(update_fields=["end_date"])

        transaction.on_commit(save_end_date)

    @classmethod
    def get_or_create_invoice(cls, customer: Customer, date: datetime.date, **kwargs):
        """
        Retrieves or creates an invoice for a customer for a specific month and year.

        If the invoice is newly created, it triggers billing processing for all
        of the customer's active resources for that month.
        """
        invoice, created = invoice_models.Invoice.objects.get_or_create(
            customer=customer,
            month=date.month,
            year=date.year,
        )

        if created:
            resources = (
                marketplace_models.Resource.objects.filter(project__customer=customer)
                .exclude(state__in=[ResourceStates.CREATING, ResourceStates.TERMINATED])
                .filter(offering__billable=True)
                .distinct()
            )
            # `date` may be a `datetime.date` (e.g. `ComponentUsage.billing_period`).
            # Downstream period arithmetic subtracts `start` from `end`, so both
            # must be datetimes — otherwise `(end - start)` raises TypeError.
            start = (
                date
                if isinstance(date, datetime.datetime)
                else core_utils.month_start(date)
            )
            end = core_utils.month_end(date)
            for resource in resources:
                cls._process_resource(
                    resource, invoice=invoice, start=start, end=end, **kwargs
                )

        return invoice, created

    @classmethod
    def bill_resource(cls, resource, invoice, start, end, **kwargs):
        """Bill ``resource`` into ``invoice`` for ``start``..``end``, the way a
        monthly invoice bills it. Used by the billing simulation."""
        cls._process_resource(resource, invoice=invoice, start=start, end=end, **kwargs)

    @classmethod
    def bill_component(cls, resource, plan_component, invoice, start, end, order_type):
        """Bill one fixed, one-time or plan-switch component as an order of
        ``order_type`` would. Used by the billing simulation."""
        cls._process_simple_billing_component(
            resource, plan_component, invoice, start, end, order_type
        )

    @classmethod
    def _register(cls, resource: marketplace_models.Resource, now=None, **kwargs):
        """
        Initializes billing for a resource, creating invoice items for the current billing period.

        If an invoice for the current month does not exist, a new one is created.
        If it already exists, new invoice items for this resource are added to it.
        """
        if now is None:
            now = timezone.now()

        with transaction.atomic():
            invoice, created = cls.get_or_create_invoice(
                resource.project.customer, now, **kwargs
            )
            if not created:
                end = core_utils.month_end(now)
                cls._process_resource(
                    resource, invoice=invoice, start=now, end=end, **kwargs
                )

    @classmethod
    def _terminate(cls, resource: marketplace_models.Resource, now=None):
        """
        Ends the billing for all components of a resource, prorating the cost to the termination time.

        It finds all pending invoice items for the resource in the current month and
        updates their end time to `now`.
        """
        if now is None:
            now = timezone.now()

        with transaction.atomic():
            cls.get_or_create_invoice(resource.project.customer, now)
            items = invoice_models.InvoiceItem.objects.filter(
                resource=resource,
                invoice__customer=resource.project.customer,
                invoice__state__in=invoice_models.Invoice.States.MUTABLE_STATES,
                invoice__year=now.year,
                invoice__month=now.month,
                end=core_utils.month_end(now),
            )
            for item in items:
                item.terminate(end=now)

    @classmethod
    def _process_resource(
        cls,
        resource: marketplace_models.Resource,
        invoice: invoice_models.Invoice,
        start,
        end,
        **kwargs,
    ):
        """
        Creates invoice items for a resource by dispatching to the appropriate handler.

        This method iterates through the resource's plan components and acts as a
        dispatcher based on the offering component's billing type:

        - FIXED, ONE_TIME, ON_PLAN_SWITCH: Handled directly by `_process_simple_billing_component`.
        - LIMIT: Delegated to `LimitPeriodProcessor` for complex period-based logic.
        - USAGE: Ignored here. Usage-based billing is handled separately by
          `BillingUsageProcessor` when usage is reported.
        """
        plan = resource.plan

        if not plan:
            logger.warning(
                "Skipping an invoice creation because "
                "billing is not enabled for resource. "
                "Resource ID: %s",
                resource.id,
            )
            return

        if not resource.offering.billable:
            logger.debug(
                "Skipping invoice creation for resource %s because "
                "offering %s is not billable.",
                resource.id,
                resource.offering.uuid,
            )
            return

        order_type = kwargs.get("order_type")

        for plan_component in plan.components.all():
            offering_component = plan_component.component
            if not offering_component:
                logger.warning(
                    "Skipping an invoice item creation for resource %s because "
                    "offering component is not set.",
                    resource,
                )
                continue

            effective = billing_mode.resolve_component(offering_component, plan)

            if effective.billing_type == BillingTypes.LIMIT:
                LimitPeriodProcessor.process_creation(
                    resource, plan_component, invoice, start, end, order_type
                )
                continue
            else:
                cls._process_simple_billing_component(
                    resource, plan_component, invoice, start, end, order_type
                )

    @classmethod
    def _process_simple_billing_component(
        cls,
        resource: marketplace_models.Resource,
        plan_component: marketplace_models.PlanComponent,
        invoice: invoice_models.Invoice,
        start,
        end,
        order_type,
    ):
        """
        Creates an invoice item for simple, non-recurring, or fixed-recurring components.

        This handles the following billing types:
        - FIXED: Creates a recurring monthly item, prorated for the period.
        - ONE_TIME: Creates a single item if the order type is CREATE.
        - ON_PLAN_SWITCH: Creates a single item if the order type is UPDATE.
        """
        offering_component = plan_component.component
        effective = billing_mode.resolve_component(
            offering_component, plan_component.plan
        )

        is_fixed = effective.billing_type == BillingTypes.FIXED
        is_one = effective.billing_type == BillingTypes.ONE_TIME
        is_switch = effective.billing_type == BillingTypes.ON_PLAN_SWITCH
        if (
            is_fixed
            or (is_one and order_type == OrderTypes.CREATE)
            or (is_switch and order_type == OrderTypes.UPDATE)
        ):
            unit_price = plan_component.price
            unit = resource.plan.unit
            quantity = 0
            discount_volume = None

            if is_fixed:
                unit_price *= plan_component.amount
                quantity = invoice_models.get_quantity(unit, start, end)
            elif is_one and effective.is_prepaid:
                # Prepaid ONE_TIME: charge limit × duration_months upfront
                unit = invoice_models.Units.QUANTITY
                component_type = offering_component.type
                limit = resource.limits.get(component_type, 0)
                factor = resource.offering.component_factors.get(component_type, 1)
                quantity = limit / factor if factor != 1 else limit
                # The volume discount is thresholded on the raw volume; capture
                # it before the upfront duration multiplication below.
                discount_volume = quantity
                if resource.end_date:
                    start_date = start.date() if hasattr(start, "date") else start
                    quantity *= core_utils.calculate_duration_months(
                        start_date, resource.end_date
                    )
                else:
                    # A prepaid component with no period is charged for a single
                    # month. That is occasionally right — an open-ended grant —
                    # but it is also what a lost end date looks like, and the
                    # difference is a whole subscription's worth of invoice, so
                    # say which one happened rather than let it pass in silence.
                    logger.warning(
                        "Prepaid component %s of resource %s (UUID: %s) is being "
                        "charged for a single period: the resource carries no end "
                        "date, so there is no duration to multiply by.",
                        component_type,
                        resource.name,
                        resource.uuid.hex,
                    )
            elif is_one or is_switch:
                # The plan's amount, as every estimate reads it. Charging one
                # regardless quoted a plan one figure and billed another in
                # whichever direction the amount fell: a component sold in
                # quantity (40 GPU hours at 15) was quoted 600 and billed 15,
                # while one left at the default zero was quoted nothing and
                # billed in full.
                unit = invoice_models.Units.QUANTITY
                quantity = plan_component.amount

            marketplace_hooks.create_discounted_resource_on_activation(resource)

            # find campaigns
            (
                campaign,
                discounted_unit_price,
            ) = marketplace_hooks.get_discount_for_resource(
                resource=resource,
                year=invoice.year,
                month=invoice.month,
                unit_price=unit_price,
            )
            name = f"{get_invoice_item_name(resource)} / {get_component_name(plan_component)}"
            details = get_component_details(resource, plan_component)

            if campaign:
                name += " Discount."
                details["campaign_uuid"] = campaign.uuid.hex
                details["unit_price"] = float(unit_price)

            # Record the volume that feeds the org-aggregated volume discount:
            # FIXED scales on the configured amount, prepaid ONE_TIME on the
            # raw limit (never the duration-multiplied upfront quantity, so a
            # long prepaid period cannot push a small volume over a tier
            # threshold), other one-time and plan-switch charges on their
            # billed quantity. The discount lines themselves are built by
            # billing_discount.
            if is_fixed:
                discount_volume = plan_component.amount
            elif discount_volume is None:
                discount_volume = quantity
            details[billing_discount.DISCOUNT_USAGE_KEY] = float(discount_volume)
            if is_one and effective.is_prepaid:
                details[billing_discount.ALLOCATION_KEY] = True

            invoice_models.InvoiceItem.objects.create(
                name=name,
                details=details,
                resource=resource,
                plan_component=plan_component,
                project=resource.project,
                invoice=invoice,
                start=start,
                end=end,
                unit_price=discounted_unit_price,
                unit=unit,
                quantity=quantity,
                measured_unit=billing_mode.resolve_component(
                    offering_component, plan_component.plan
                ).measured_unit,
                article_code=offering_component.article_code
                or resource.plan.article_code,
            )
