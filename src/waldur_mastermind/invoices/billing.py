import copy
import datetime
import logging
from decimal import Decimal
from typing import cast

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date

from waldur_core.core import utils as core_utils
from waldur_core.structure.models import Customer
from waldur_mastermind.common import mixins as common_mixins
from waldur_mastermind.invoices import billing_discount
from waldur_mastermind.invoices import hooks as invoices_hooks
from waldur_mastermind.invoices import models as invoice_models
from waldur_mastermind.invoices.billing_limit import LimitPeriodProcessor
from waldur_mastermind.marketplace import billing_mode
from waldur_mastermind.marketplace.billing_utils import (
    get_component_details,
    get_component_name,
    get_invoice_item_name,
)
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    OrderStates,
    OrderTypes,
    RenewalTerms,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.pricing import periods as pricing_periods
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import utils as resources_utils

logger = logging.getLogger(__name__)

# Resources a newly created invoice does not bill.
NOT_BILLED_BY_A_NEW_INVOICE = (ResourceStates.CREATING, ResourceStates.TERMINATED)


def _renewal_line_volume(line, quantity, months) -> float:
    """The allocation an extension line of a renewal order bills: its new limit,
    or, on a line recorded without one, its quantity spread over the months."""
    try:
        return float(Decimal(str(line["new_limit"])))
    except (KeyError, ArithmeticError):
        return float(quantity / months)


# Marks a plain prepaid limit change billed while a renewal ran, with the
# renewal order's UUID: the renewal order then shows that charge.
RUNNING_RENEWAL_KEY = "billed_during_renewal_order_uuid"
# Marks a renewal order's rest-of-term line recorded from such a change.
PLAIN_LINE_KEY = "billed_as_limit_change"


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
    def handle_resource_creation(cls, resource: resources_models.Resource):
        """Initializes billing when a resource is successfully provisioned.

        Once: a resource that already has items running to the end of this
        month is being billed -- one imported in service, which the monthly
        invoice bills, then erred and recovered -- and is not billed again.
        """
        now = timezone.now()
        if cls._running_items(resource, now).exists():
            return
        cls._register(resource, now=now, order_type=OrderTypes.CREATE)
        cls._record_billed_purchase(resource, timezone.localtime(now).date())

    @staticmethod
    def _record_billed_purchase(resource, activation_date):
        """Make the creation order of a prepaid resource cost what its purchase
        was billed: the term is charged from activation, which can come days
        after the order was placed and priced."""
        if not resource.plan or not resource.offering.billable:
            return
        if not any(
            c.billing_type == BillingTypes.ONE_TIME and c.is_prepaid
            for c in billing_mode.resolve_for_resource(resource).components.values()
        ):
            return
        order = (
            orders_models.Order.objects.filter(
                resource=resource, type=OrderTypes.CREATE
            )
            .order_by("-created")
            .first()
        )
        if not order or order.plan_id != resource.plan_id:
            return
        cost = resource.plan.get_estimate(
            resource.limits,
            activation_date,
            resource.end_date,
            resource._prepaid_duration_months(),
        ) + Decimal(str(resource.plan.non_prepaid_init_price))
        if order.cost != cost:
            if order.cost is not None and cost > order.cost:
                # Not validated again: the purchase is billed as activated.
                logger.warning(
                    "Prepaid purchase of resource %s (UUID: %s) is billed %s, "
                    "more than the %s its order %s was quoted and approved at.",
                    resource.name,
                    resource.uuid.hex,
                    cost,
                    order.cost,
                    order.uuid.hex,
                )
            order.cost = cost
            order.save(update_fields=["cost"])

    @classmethod
    def handle_resource_termination(cls, resource: resources_models.Resource):
        """Finalizes billing when a resource is terminated."""
        cls._terminate(resource)

    @classmethod
    @transaction.atomic
    def handle_plan_change(
        cls,
        resource: resources_models.Resource,
        *,
        old_plan_id: int | None,
        old_limits: dict,
    ):
        """Handles billing adjustments when a resource's plan is changed.

        ``old_plan_id`` and ``old_limits`` are what the resource had before
        the save that switched the plan (``ResourcePlanChanged``).
        """
        now = timezone.now()
        month_start = core_utils.month_start(now)
        invoice, created = cls.get_or_create_invoice(
            resource.project.customer, month_start, billed_by_caller=resource
        )
        if (
            created
            and old_plan_id is not None
            and resource.state not in NOT_BILLED_BY_A_NEW_INVOICE
        ):
            # The switch below ends the old plan now.
            cls._bill_as_before(
                resource,
                invoice,
                now,
                limits=old_limits,
                plan=catalog_models.Plan.objects.get(pk=old_plan_id),
            )
        cls._terminate(resource, now)
        cls._register(resource, now, order_type=OrderTypes.UPDATE)

    @classmethod
    def _bill_as_before(cls, resource, invoice, now, *, limits, plan=None):
        """Bill ``resource`` into the month's ``invoice`` it has just created,
        as the monthly invoice would have billed it: from the 1st, on the plan
        and limits the save replaces. Billed as it now stands, the month before
        the change would be charged at the new plan and limits too."""
        # A read-only stand-in: nothing saves it.
        baseline = copy.copy(resource)
        if plan is not None:
            baseline.plan = plan
        baseline.limits = dict(limits or {})
        cls._process_resource(
            baseline,
            invoice=invoice,
            start=core_utils.month_start(now),
            end=core_utils.month_end(now),
        )

    @classmethod
    @transaction.atomic
    def handle_limits_change(
        cls, resource: resources_models.Resource, *, old_limits: dict
    ):
        """Handles billing adjustments for limit changes.

        ``old_limits`` are the limits the change replaced
        (``ResourceLimitsChanged``), not an order's old_limits: limits also
        change without an order (set_limits, backend sync), so an order may
        describe an earlier change and bill the same increase again.
        """
        today = timezone.now()
        old_limits = old_limits or {}

        month_start = core_utils.month_start(today)
        invoice, created = MarketplaceBillingService.get_or_create_invoice(
            resource.project.customer, month_start, billed_by_caller=resource
        )
        if created and resource.state not in NOT_BILLED_BY_A_NEW_INVOICE:
            # The change itself is billed below, from now.
            cls._bill_as_before(resource, invoice, today, limits=old_limits)
        # Still needed to tell a renewal save apart below.
        last_update_order = (
            orders_models.Order.objects.filter(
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
        # The save that brings an executing renewal's limits applies its raise,
        # whenever it comes: with the new end date, before it (a backend that
        # writes the limits first) or after it. The rest of the current term is
        # charged here, once, from the limits this save replaces; the extension
        # when the renewal completes (handle_renewal). A limit change without
        # the renewal's limits (set_limits, another order) is not the renewal.
        renewal = cls._renewal_applied_by_save(
            resource, last_update_order, old_limits, prepaid_types
        )
        is_renewal_save = renewal is not None
        if renewal is not None and prepaid_types:
            cls._bill_renewal_current_term(
                resource, renewal, old_limits, invoice, today
            )
        quote = None
        if prepaid_types and resource.end_date and not is_renewal_save:
            # A plain change made while a renewal runs is marked with it, so
            # that the renewal order shows what was billed meanwhile.
            running = (
                orders_models.Order.objects.filter(
                    resource=resource,
                    type=OrderTypes.UPDATE,
                    state=OrderStates.EXECUTING,
                    attributes__action="renew",
                )
                .order_by("-created")
                .first()
            )
            # Once the running renewal has written its end date, the months
            # beyond the old one are its extension, charged at its limits: a
            # plain change is priced only to the old end date.
            term_end = None
            if running and running.attributes.get("new_end_date") == str(
                resource.end_date
            ):
                term_end = parse_date(running.attributes.get("old_end_date") or "")
            quote = cls._handle_prepaid_limits_change(
                resource,
                invoice,
                prepaid_types,
                old_limits,
                today,
                details={RUNNING_RENEWAL_KEY: running.uuid.hex} if running else None,
                term_end=term_end,
            )
        quoted_order = cls._quoted_limit_change_order(resource)
        if quoted_order and not is_renewal_save:
            cls._record_billed_quote(resource, quoted_order, quote)

    @classmethod
    def handle_renewal(cls, resource: resources_models.Resource, order):
        """Bills a completed prepaid renewal's extension as quoted. An order
        records the lines it was quoted with (Resource.get_renewal_quote): the
        extension at the new limits, one invoice item each, and for a raised
        limit the rest of the current term, which the save that applied the
        limits has already billed (handle_limits_change). Orders placed before
        the lines were recorded are billed each prepaid one-time component at
        its limit for the extension months, at the unit price recorded on the
        order."""
        if order.pk:
            # The save that applied the limits may have recorded what it billed.
            order.refresh_from_db(fields=["attributes", "cost"])
        try:
            months = int(order.attributes.get("extension_months") or 0)
        except (TypeError, ValueError):
            months = 0
        if months <= 0 or not resource.plan or not resource.offering.billable:
            return
        if (
            invoice_models.InvoiceItem.objects.filter(
                resource=resource, details__renewal_order_uuid=order.uuid.hex
            )
            # Items without a term are those of renewals billed before terms
            # were recorded: an extension too.
            .filter(
                ~Q(details__renewal_term=RenewalTerms.CURRENT)
                | ~Q(details__has_key="renewal_term")
            )
            .exists()
        ):
            return

        now = timezone.now()
        invoice, _ = cls.get_or_create_invoice(
            resource.project.customer, core_utils.month_start(now)
        )
        # Present but empty when nothing prepaid was quoted: bill nothing then,
        # as quoted, rather than fall back to the legacy path.
        if "cost_lines" in order.attributes:
            cls._drop_unapplied_current_term(resource, order)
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
                unit=invoice_models.InvoiceItem.Units.QUANTITY,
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
        """One invoice item per extension line the renewal order was quoted
        with, at its quote."""
        plan_components = cls._plan_components(resource)
        for line in order.attributes["cost_lines"]:
            if line.get("term") == RenewalTerms.CURRENT:
                continue
            cls._create_renewal_item(
                resource, order, invoice, plan_components, line, months, now
            )

    @staticmethod
    def _plan_components(resource):
        return {
            pc.component.type: pc
            for pc in resource.plan.components.select_related("component")
            if pc.component is not None
        }

    @staticmethod
    def _create_renewal_item(
        resource, order, invoice, plan_components, line, months, now
    ):
        """The invoice item of one line of a renewal order."""
        plan_component = plan_components.get(line.get("component_type"))
        if not plan_component:
            logger.warning(
                "Renewal order %s quoted component %s, which its plan no "
                "longer has; the line is not invoiced.",
                order.uuid.hex,
                line.get("component_type"),
            )
            return
        try:
            quantity = Decimal(str(line["quantity"]))
            unit_price = Decimal(str(line["unit_price"]))
        except (KeyError, ArithmeticError):
            logger.warning(
                "Skipping a malformed cost line of renewal order %s: %s",
                order.uuid.hex,
                line,
            )
            return
        if not quantity:
            return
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
            # The volume is the allocation, as for the first charge: the new
            # limit, never the month-multiplied quantity. Both the rest of the
            # current term and the extension carry it, and an allocation is
            # counted once per resource in a month, so the two add nothing to
            # each other and each still gets its tier when they fall in
            # different months. A line quoted before discounts were is billed
            # as quoted, without one.
            details[billing_discount.DISCOUNT_USAGE_KEY] = _renewal_line_volume(
                line, quantity, months
            )
            details[billing_discount.ALLOCATION_KEY] = True
        suffix = "rest of current term" if is_current_term else "renewal"
        invoice_models.InvoiceItem.objects.create(
            name=f"{get_invoice_item_name(resource)} / {get_component_name(plan_component)} ({suffix})",
            resource=resource,
            plan_component=plan_component,
            project=resource.project,
            unit_price=unit_price,
            unit=invoice_models.InvoiceItem.Units.QUANTITY,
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

    @staticmethod
    def _renewal_applied_by_save(
        resource, last_update_order, old_limits, prepaid_types
    ):
        """The renewal whose raise this save applies: an executing renewal
        order that raises a prepaid limit over its old limits, with the
        resource's new limits, whose rest of the term has not been billed yet,
        reached by a save that changes each prepaid limit, if at all, in the
        direction the renewal does. Any other save -- a renewal that only extends, limits that a
        backend lowers and raises again once the raise was billed, or comes
        down to after an overshoot -- is priced as a plain limit change, so a
        drop is credited and a credit charged back. A
        renewal processed before orders stayed executing through the save is
        recognised as before, by the end date it moves in the same save."""
        renewal = (
            orders_models.Order.objects.filter(
                resource=resource,
                type=OrderTypes.UPDATE,
                state=OrderStates.EXECUTING,
                attributes__action="renew",
            )
            .order_by("-created")
            .first()
        )

        def moves_as_the_renewal(order):
            # The save changes each prepaid limit, if at all, in the direction
            # the renewal changes it from its own old limits, and changes at
            # least one: a save that comes down to the limits of a renewal
            # that raises them (a backend settling after an overshoot), or that
            # lowers one limit while the renewal raises another, is a plain
            # change, and its drop is credited.
            renewal_old = order.attributes.get("old_limits") or {}
            moved = False
            for key in prepaid_types:
                saved = Decimal(str((resource.limits or {}).get(key) or 0)) - Decimal(
                    str((old_limits or {}).get(key) or 0)
                )
                if not saved:
                    continue
                moved = True
                ordered = Decimal(str((order.limits or {}).get(key) or 0)) - Decimal(
                    str(renewal_old.get(key) or 0)
                )
                if (saved > 0) != (ordered > 0) or not ordered:
                    return False
            return moved

        def rest_of_term_billed(order):
            return invoice_models.InvoiceItem.objects.filter(
                resource=resource,
                details__renewal_order_uuid=order.uuid.hex,
                details__renewal_term=RenewalTerms.CURRENT,
            ).exists()

        if (
            renewal
            and renewal.limits == resource.limits
            and (old_limits or {}) != renewal.limits
            and "cost_lines" in renewal.attributes
            and any(
                Decimal(str((renewal.limits or {}).get(key) or 0))
                > Decimal(
                    str((renewal.attributes.get("old_limits") or {}).get(key) or 0)
                )
                for key in prepaid_types
            )
            and moves_as_the_renewal(renewal)
            and not rest_of_term_billed(renewal)
        ):
            return renewal
        renewal_old = (renewal.attributes.get("old_limits") or {}) if renewal else {}
        if (
            renewal
            and renewal.limits == resource.limits
            and "cost_lines" in renewal.attributes
            # A renewal that only lowers: its save comes down from the limits
            # it was quoted over to its own, and is not credited (the renewal
            # gives no credit for the current term, or stretches it instead).
            and not any(
                Decimal(str((renewal.limits or {}).get(key) or 0))
                > Decimal(str(renewal_old.get(key) or 0))
                for key in prepaid_types
            )
            and all(
                Decimal(str((old_limits or {}).get(key) or 0))
                == Decimal(str(renewal_old.get(key) or 0))
                for key in prepaid_types
            )
            and moves_as_the_renewal(renewal)
        ):
            return renewal
        if (
            last_update_order
            and last_update_order.attributes.get("action") == "renew"
            and resource.tracker.has_changed("end_date")
            and last_update_order.attributes.get("new_end_date")
            == str(resource.end_date)
            and moves_as_the_renewal(last_update_order)
            and not rest_of_term_billed(last_update_order)
        ):
            return last_update_order
        return None

    @staticmethod
    def _quoted_unit_prices(attributes):
        """The unit prices a renewal was quoted at, by component type: those of
        its lines, a rest-of-term line first, then the prices recorded on the
        order. Never today's plan price."""
        lines = attributes.get("cost_lines") or []
        unit_prices = dict(attributes.get("unit_prices") or {})
        for line in sorted(
            lines, key=lambda line: line.get("term") == RenewalTerms.CURRENT
        ):
            if line.get("component_type") and line.get("unit_price") is not None:
                unit_prices[line["component_type"]] = line["unit_price"]
        return unit_prices

    @staticmethod
    def _net(lines):
        total = Decimal("0")
        for line in lines:
            try:
                total += Decimal(str(line["total"])) - Decimal(
                    str(line.get("discount_total") or 0)
                )
            except (KeyError, ArithmeticError):
                continue
        return total

    @classmethod
    def _record_current_term(cls, order, current):
        """Make a renewal order show the rest-of-term lines billed for it,
        unless they price the same as quoted; its cost follows."""
        lines = order.attributes.get("cost_lines") or []
        quoted = [line for line in lines if line.get("term") == RenewalTerms.CURRENT]

        def pricing(term_lines):
            return [
                tuple(
                    str(line.get(key))
                    for key in (
                        "component_type",
                        "quantity",
                        "unit_price",
                        "total",
                        "discount_percent",
                        "discount_total",
                    )
                )
                for line in term_lines
            ]

        if pricing(current) == pricing(quoted):
            return
        order.attributes["cost_lines"] = current + [
            line for line in lines if line.get("term") != RenewalTerms.CURRENT
        ]
        order.cost = (order.cost or 0) - cls._net(quoted) + cls._net(current)
        order.save(update_fields=["attributes", "cost"])

    @classmethod
    def _bill_renewal_current_term(cls, resource, order, old_limits, invoice, now):
        """Bill a renewal's raise for the rest of the current term, at the save
        that applies it: from the limits that save replaces to the renewal's,
        for the calendar months from today to the end date the renewal
        extends, at the prices it was quoted at. A limit changed between the
        quote and this save -- a lowering already credited, a raise already
        charged -- is then neither left uncharged nor charged twice."""
        attributes = order.attributes
        if "cost_lines" not in attributes or not resource.plan:
            return
        if invoice_models.InvoiceItem.objects.filter(
            resource=resource,
            details__renewal_order_uuid=order.uuid.hex,
            details__renewal_term=RenewalTerms.CURRENT,
        ).exists():
            return
        # Where the term the renewal extends ends, as quoted: a backend may
        # already have written the new end date, and the paid-up end a lowering
        # renewal stretches to is value already paid, not term to raise over.
        quoted_ends = [
            line.get("end")
            for line in attributes.get("cost_lines") or []
            if line.get("term") == RenewalTerms.CURRENT and line.get("end")
        ]
        term_end = parse_date(
            attributes.get("old_end_date")
            or (quoted_ends[0] if quoted_ends else None)
            or attributes.get("paid_up_end_date")
            or ""
        )
        current = resources_utils.serialize_renewal_lines(
            resource.price_current_term(
                old_limits,
                term_end,
                timezone.localdate(),
                unit_prices=cls._quoted_unit_prices(attributes),
            )
        )
        quoted = [
            line
            for line in attributes.get("cost_lines") or []
            if line.get("term") == RenewalTerms.CURRENT
        ]
        if any("discount_total" not in line for line in quoted):
            # Quoted before discounts were: billed without one, as before.
            for line in current:
                for key in ("discount_percent", "discount_total", "discount_deferred"):
                    line.pop(key, None)
        try:
            months = int(attributes.get("extension_months") or 0)
        except (TypeError, ValueError):
            months = 0
        plan_components = cls._plan_components(resource)
        for line in current:
            cls._create_renewal_item(
                resource, order, invoice, plan_components, line, months, now
            )
        cls._record_current_term(order, current)

    @classmethod
    def _drop_unapplied_current_term(cls, resource, order):
        """Make a completing renewal show every charge made for its rest of the
        term: the lines its own save billed, if one did, and the limit changes
        priced as plain ones while it ran (marked with it); none when its
        limits were reached, and billed, before it."""
        lines = order.attributes.get("cost_lines") or []
        billed_as_renewal = invoice_models.InvoiceItem.objects.filter(
            resource=resource,
            details__renewal_order_uuid=order.uuid.hex,
            details__renewal_term=RenewalTerms.CURRENT,
        ).exists()
        current = (
            [
                line
                for line in lines
                if line.get("term") == RenewalTerms.CURRENT
                and not line.get(PLAIN_LINE_KEY)
            ]
            if billed_as_renewal
            else []
        )
        plain = invoice_models.InvoiceItem.objects.filter(
            resource=resource,
            **{f"details__{RUNNING_RENEWAL_KEY}": order.uuid.hex},
        ).order_by("start", "id")
        current += [
            {
                "component_type": item.details.get("offering_component_type"),
                "term": RenewalTerms.CURRENT,
                "start": item.start.date().isoformat(),
                "end": item.details.get("term_end")
                or order.attributes.get("old_end_date"),
                "current_limit": item.details.get("current_limit"),
                "new_limit": item.details.get("new_limit"),
                "quantity": str(
                    item.quantity if item.unit_price >= 0 else -item.quantity
                ),
                "unit_price": str(abs(item.unit_price)),
                "total": str(item.price),
                "discount_percent": item.details.get("quoted_discount_percent", "0"),
                "discount_total": item.details.get("quoted_discount_total", "0"),
                "discount_deferred": False,
                PLAIN_LINE_KEY: True,
            }
            for item in plain
        ]
        cls._record_current_term(order, current)

    @classmethod
    def _handle_prepaid_limits_change(
        cls,
        resource,
        invoice,
        prepaid_components,
        old_limits,
        now,
        details=None,
        term_end=None,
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
            end_date=term_end,
            # The end date a running renewal has written is its own; a lowering
            # priced to the term before it is credited rather than stretched,
            # or its value would be lost.
            stretch=term_end is None,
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
                details={
                    **details,
                    # The change, for the renewal order that records it.
                    "current_limit": str(line["current_limit"]),
                    "new_limit": str(line["new_limit"]),
                    "term_end": line["period_end"].isoformat(),
                    "quoted_discount_percent": str(line["discount_percent"]),
                    "quoted_discount_total": str(line["discount_total"]),
                }
                if details
                else None,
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
            orders_models.Order.objects.filter(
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
        replaced and the calendar months left on that day
        (``core_utils.calendar_months``), which can differ from the quote taken
        when the order was placed: days passed, the end date or the limits
        changed meanwhile. The order's lines, end date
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
            orders_models.serialize_limit_change_lines(quote["lines"]) if quote else []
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
            unit=invoice_models.InvoiceItem.Units.QUANTITY,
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
            fresh = resources_models.Resource.objects.get(pk=pk)
            if fresh.end_date != new_end_date:
                fresh.end_date = new_end_date
                fresh.save(update_fields=["end_date"])

        transaction.on_commit(save_end_date)

    @classmethod
    def get_or_create_invoice(
        cls,
        customer: Customer,
        date: datetime.date,
        billed_by_caller: resources_models.Resource | None = None,
    ):
        """
        Retrieves or creates an invoice for a customer for a specific month and year.

        If the invoice is newly created, it bills all of the customer's active
        resources for that month, as the monthly invoice does: with no order
        type, so no one-time or plan-switch component is charged for them.
        ``billed_by_caller`` is left out: the caller bills it itself, with its
        order, or as it stood before the change that created the invoice.
        """
        invoice, created = invoice_models.Invoice.objects.get_or_create(
            customer=customer,
            month=date.month,
            year=date.year,
        )

        if created:
            resources = (
                resources_models.Resource.objects.filter(project__customer=customer)
                .exclude(state__in=NOT_BILLED_BY_A_NEW_INVOICE)
                .filter(offering__billable=True)
                .distinct()
            )
            # From the 1st, as the monthly invoice bills them, even when an
            # event later in the month is what creates the invoice. Both are
            # datetimes: `date` may be a `datetime.date` (e.g.
            # `ComponentUsage.billing_period`), and downstream period
            # arithmetic subtracts `start` from `end`.
            start = core_utils.month_start(date)
            end = core_utils.month_end(date)
            if billed_by_caller is not None:
                resources = resources.exclude(pk=billed_by_caller.pk)
            for resource in resources:
                cls._process_resource(resource, invoice=invoice, start=start, end=end)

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
    def _register(cls, resource: resources_models.Resource, now=None, **kwargs):
        """
        Initializes billing for a resource, creating invoice items for the current billing period.

        If an invoice for the current month does not exist, a new one is created.
        If it already exists, new invoice items for this resource are added to it.
        """
        if now is None:
            now = timezone.now()

        with transaction.atomic():
            # The order is this resource's alone: the customer's other resources
            # are billed as the monthly invoice bills them if this creates it.
            invoice, _ = cls.get_or_create_invoice(
                resource.project.customer, now, billed_by_caller=resource
            )
            cls._process_resource(
                resource,
                invoice=invoice,
                start=now,
                end=core_utils.month_end(now),
                **kwargs,
            )

    @classmethod
    def _terminate(cls, resource: resources_models.Resource, now=None):
        """
        Ends the billing for all components of a resource, prorating the cost to the termination time.

        It finds all pending invoice items for the resource in the current month and
        updates their end time to `now`.
        """
        if now is None:
            now = timezone.now()

        with transaction.atomic():
            cls.get_or_create_invoice(resource.project.customer, now)
            for item in cls._running_items(resource, now):
                item.terminate(end=now)

    @staticmethod
    def _running_items(resource: resources_models.Resource, now):
        """The resource's items on this month's open invoice that run to the
        end of the month: what bills it now."""
        return invoice_models.InvoiceItem.objects.filter(
            resource=resource,
            invoice__customer=resource.project.customer,
            invoice__state__in=invoice_models.Invoice.States.MUTABLE_STATES,
            invoice__year=now.year,
            invoice__month=now.month,
            end=core_utils.month_end(now),
        )

    @classmethod
    def _process_resource(
        cls,
        resource: resources_models.Resource,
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
        resource: resources_models.Resource,
        plan_component: catalog_models.PlanComponent,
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
        # The callers bill resources on a plan, and skip the components of the
        # plan without an offering component.
        offering_component = cast(
            catalog_models.OfferingComponent, plan_component.component
        )
        plan = cast(catalog_models.Plan, resource.plan)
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
            unit = plan.unit
            quantity = 0
            discount_volume = None

            if is_fixed:
                unit_price *= plan_component.amount
                quantity = pricing_periods.get_quantity(unit, start, end)
            elif is_one and effective.is_prepaid:
                # Prepaid ONE_TIME: charge limit × the term's months upfront
                unit = invoice_models.InvoiceItem.Units.QUANTITY
                component_type = offering_component.type
                limit = resource.limits.get(component_type, 0)
                factor = resource.offering.component_factors.get(component_type, 1)
                # As the estimate divides it.
                quantity = Decimal(str(limit)) / Decimal(str(factor))
                # The volume discount is thresholded on the raw volume; capture
                # it before the upfront duration multiplication below.
                discount_volume = quantity
                # Counted from the local date, as quotes and credits are.
                if isinstance(start, datetime.datetime):
                    start_date = (
                        timezone.localtime(start).date()
                        if timezone.is_aware(start)
                        else start.date()
                    )
                else:
                    start_date = start
                # The calendar months to the end date, as the order's
                # estimate counts them.
                months = pricing_periods.prepaid_term_months(
                    start_date,
                    resource.end_date,
                    resource._prepaid_duration_months(),
                )
                if months is not None:
                    quantity = (Decimal(str(quantity)) * months).quantize(
                        Decimal(1).scaleb(-common_mixins.PRICE_DECIMAL_PLACES)
                    )
                    if not months:
                        # Activated on or after its end date: there is no term
                        # left to charge, which almost always means a wrong
                        # end date rather than a free resource.
                        logger.warning(
                            "Prepaid component %s of resource %s (UUID: %s) is "
                            "charged nothing: it was activated on %s, on or "
                            "after its end date %s.",
                            component_type,
                            resource.name,
                            resource.uuid.hex,
                            start_date,
                            resource.end_date,
                        )
                else:
                    # A prepaid component with neither an end date nor a stated
                    # length (prepaid_duration_months, which is charged in full
                    # when there is no end date) is charged for a single month.
                    # That is occasionally right — an open-ended grant — but it
                    # is also what a lost end date looks like, and the
                    # difference is a whole subscription's worth of invoice, so
                    # say which one happened rather than let it pass in silence.
                    logger.warning(
                        "Prepaid component %s of resource %s (UUID: %s) is being "
                        "charged for a single period: the resource carries neither "
                        "an end date nor a stated length to multiply by.",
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
                unit = invoice_models.InvoiceItem.Units.QUANTITY
                quantity = plan_component.amount

            invoices_hooks.create_discounted_resource_on_activation(resource)

            # find campaigns
            (
                campaign,
                discounted_unit_price,
            ) = invoices_hooks.get_discount_for_resource(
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
                article_code=offering_component.article_code or plan.article_code,
            )
