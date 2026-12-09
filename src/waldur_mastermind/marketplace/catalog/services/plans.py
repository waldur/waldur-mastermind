"""Plan commands: create, update, price, archive and delete a plan."""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

import reversion
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers

from waldur_core.core.models import User
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_mastermind.common.utils import prices_are_equal
from waldur_mastermind.marketplace import billing_mode, dependents, plugins
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import offering_resources
from waldur_mastermind.marketplace.catalog.handlers import get_plan_scopes
from waldur_mastermind.marketplace.enums import BillingTypes

logger = logging.getLogger(__name__)


def validate_plan_billing_mode(offering, mode, plan=None) -> None:
    """A plan mode other than inherit needs builtin components to act on,
    and it is frozen while resources use the plan."""
    error = billing_mode.check_plan_billing_mode(offering, mode, plan)
    if error:
        raise rf_exceptions.ValidationError({"billing_mode": _(error)})


def create_plan(
    offering: catalog_models.Offering, plan_data: dict[str, Any]
) -> catalog_models.Plan:
    """Add a plan to ``offering``, with a price row for each component."""
    validate_plan_billing_mode(offering, plan_data.get("billing_mode"))
    with transaction.atomic():
        plan = catalog_models.Plan.objects.create(offering=offering, **plan_data)
        for component in offering.components.all():
            catalog_models.PlanComponent.objects.create(plan=plan, component=component)
    return plan


# The plan fields update_plan writes, less those the offering type fixes.
PLAN_FIELDS = frozenset(
    {"name", "description", "unit", "max_amount", "article_code", "billing_mode"}
)


def _lock_plan(plan: catalog_models.Plan) -> catalog_models.Plan:
    return catalog_models.Plan.objects.select_for_update(of=("self",)).get(pk=plan.pk)


def validate_plan_unit_in_use(plan, changes, user=None) -> None:
    """Refuse a new unit for a plan that resources use.

    Resources on the plan are billed by its unit, so it stays as it is while
    they exist; validate_plan_billing_mode holds the billing mode the same way.
    Name, description, article code and max amount do not touch billing. A unit
    sent with its current value, as the edit dialog does, is no change, and a
    unit the offering type does not let anyone edit is ignored anyway.
    """
    if "unit" in plugins.manager.get_plan_fields_that_cannot_be_edited(
        plan.offering.type
    ):
        return
    if "unit" not in changes or changes["unit"] == plan.unit:
        return
    refusing = dependents.refusals(dependents.Changes.PLAN_UNIT_CHANGED, plan, user)
    if refusing:
        raise rf_exceptions.ValidationError({"unit": [dependents.summary(refusing)]})


def update_plan(
    *, plan: catalog_models.Plan, changes: dict[str, Any], user: User | None = None
) -> catalog_models.Plan:
    """Set ``changes`` on ``plan``; returns the plan as saved.

    Fields the offering type does not let anyone edit are left alone. A new
    unit passes ``dependents.Changes.PLAN_UNIT_CHANGED``, and a billing mode is
    held while resources use the plan.
    """
    with transaction.atomic():
        plan = _lock_plan(plan)
        validate_plan_unit_in_use(plan, changes, user)
        if "billing_mode" in changes:
            validate_plan_billing_mode(
                plan.offering, changes["billing_mode"], plan=plan
            )
        editable = PLAN_FIELDS.difference(
            plugins.manager.get_plan_fields_that_cannot_be_edited(plan.offering.type)
        )
        for key in editable:
            if key in changes:
                setattr(plan, key, changes[key])
        plan.save()
    return plan


def archive_plan(*, plan: catalog_models.Plan, user: User) -> catalog_models.Plan:
    """Stop ``plan`` from being ordered; resources on it keep being billed by it.

    Passes ``dependents.Changes.PLAN_ARCHIVED``; a plan already archived is
    refused.
    """
    with transaction.atomic():
        plan = _lock_plan(plan)
        if plan.archived:
            raise rf_exceptions.ValidationError(_("Plan is already archived."))
        dependents.guard(dependents.Changes.PLAN_ARCHIVED, plan, user)
        with reversion.create_revision():
            plan.archived = True
            plan.save(update_fields=["archived"])
            reversion.set_user(user)
            reversion.set_comment("Plan has been archived.")
    return plan


def delete_plan(*, plan: catalog_models.Plan, user: User) -> None:
    """Delete ``plan`` and log it against the offering's scopes.

    Passes ``dependents.Changes.PLAN_DELETED`` first.
    """
    with transaction.atomic():
        plan = _lock_plan(plan)
        dependents.guard(dependents.Changes.PLAN_DELETED, plan, user)
        logger.info(
            f"Plan {plan.name} from {plan.offering.name} deleted by user {user}."
        )
        event_logger.emit(
            f"Plan {event_logger.literal(plan.name)} from "
            f"{event_logger.literal(plan.offering.name)} deleted by user "
            f"{event_logger.literal(user)}.",
            event_type=EventType.MARKETPLACE_PLAN_DELETED,
            event_context={
                "plan": plan,
            },
            scopes=get_plan_scopes(plan),
        )
        plan.delete()


def _price_rows(
    plan: catalog_models.Plan, types: set[str], valid_types: set[str]
) -> dict[str, catalog_models.PlanComponent]:
    """The plan's price rows by component type, adding a row for each of
    ``types`` the plan lacks; a type outside ``valid_types`` is refused."""
    invalid_components = ", ".join(sorted(types - valid_types))
    if invalid_components:
        raise serializers.ValidationError(
            _("Invalid components %s.") % invalid_components
        )

    old_keys = set(plan.components.values_list("component__type", flat=True))
    for key in types - old_keys:
        component = plan.offering.components.get(type=key)
        catalog_models.PlanComponent.objects.create(plan=plan, component=component)

    # A row whose component is gone prices nothing, so it is left out.
    return {
        row.component.type: row
        for row in plan.components.all()
        if row.component is not None
    }


def update_plan_prices(
    *, plan: catalog_models.Plan, prices: dict[str, Decimal]
) -> catalog_models.Plan:
    """Set the price of each component in ``prices``; a component left out
    is priced at zero.

    While resources use the plan the new price is its ``future_price``,
    applied from the next billing period; otherwise it is the price itself.
    """
    with transaction.atomic():
        plan = _lock_plan(plan)
        valid_types = {component.type for component in plan.offering.components.all()}
        component_map = _price_rows(plan, set(prices), valid_types)
        if offering_resources.get().plan_has_resources(plan):
            price_field = "future_price"
        else:
            price_field = "price"
        for key, old_component in component_map.items():
            new_price = prices.get(key, 0)
            old_price = getattr(old_component, price_field)
            if old_price is None:
                # A missing future price means the current price carries over,
                # so that is the value the new one has to be compared against.
                old_price = old_component.price
            if not prices_are_equal(old_price, new_price):
                setattr(old_component, price_field, new_price)
                old_component.save(update_fields=[price_field])
    return plan


def update_plan_quotas(
    *, plan: catalog_models.Plan, quotas: dict[str, int]
) -> catalog_models.Plan:
    """Set the amount of each component named in ``quotas``; the others keep
    theirs."""
    with transaction.atomic():
        plan = _lock_plan(plan)
        # Every billing type whose charge is the plan's amount times its price:
        # a fixed component billed per period, a setup fee, a plan-switch fee.
        # A prepaid one-time component is excluded because its quantity comes
        # from the limit the customer requests and the length of the
        # subscription, so an amount here would be settable and then ignored.
        #
        # Restricted to FIXED alone, this endpoint rejected the whole request
        # whenever the form offered a one-time component beside a fixed one —
        # which is every offering that charges a setup fee — so no amount could
        # be saved at all and every one of them sat at the field's default.
        resolved = billing_mode.resolve_plan(plan)
        valid_types = {
            effective.type
            for effective in resolved.components.values()
            if effective.billing_type
            in (
                BillingTypes.FIXED,
                BillingTypes.ONE_TIME,
                BillingTypes.ON_PLAN_SWITCH,
            )
            and not effective.is_prepaid
        }
        component_map = _price_rows(plan, set(quotas), valid_types)
        for key, old_component in component_map.items():
            if key not in quotas:
                # Only what the caller named. Defaulting the rest to zero would
                # wipe the amount of any component the form did not show.
                continue
            new_amount = quotas[key]
            if old_component.amount != new_amount:
                old_component.amount = new_amount
                old_component.save(update_fields=["amount"])
    return plan


def update_plan_discounts(
    *, plan: catalog_models.Plan, discounts: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Set the volume discount of each component in ``discounts``; returns
    the components whose discount changed.

    An empty formula removes the discount. A component the plan has no price
    row for is skipped.
    """
    updated_components = []
    with transaction.atomic():
        plan = _lock_plan(plan)
        for component_type, discount_data in discounts.items():
            try:
                plan_component = plan.components.get(component__type=component_type)
            except catalog_models.PlanComponent.DoesNotExist:
                logger.warning(
                    f"PlanComponent with type '{component_type}' not found in plan '{plan.uuid}'. "
                    "Skipping discount update for this component."
                )
                continue

            # Empty formula clears the discount.
            new_formula = (discount_data.get("discount_formula") or "").strip()
            new_aggregation = discount_data.get(
                "discount_aggregation", plan_component.discount_aggregation
            )

            changed_fields = []
            if plan_component.discount_formula != new_formula:
                plan_component.discount_formula = new_formula
                changed_fields.append("discount_formula")
            if plan_component.discount_aggregation != new_aggregation:
                plan_component.discount_aggregation = new_aggregation
                changed_fields.append("discount_aggregation")

            if changed_fields:
                plan_component.save(update_fields=changed_fields)
                updated_components.append(
                    {
                        "component_type": component_type,
                        "discount_formula": new_formula,
                        "discount_aggregation": new_aggregation,
                    }
                )

                logger.info(
                    f"Updated discount for plan component '{component_type}' in plan '{plan.uuid}'. "
                    f"Formula: {new_formula!r}, scope: {new_aggregation!r}"
                )
    return updated_components


def set_plan_organization_groups(
    *, plan: catalog_models.Plan, organization_groups
) -> None:
    """Make ``plan`` available to these organization groups only; none makes
    it available to all."""
    with transaction.atomic():
        plan = _lock_plan(plan)
        plan.organization_groups.clear()
        if organization_groups:
            plan.organization_groups.add(*organization_groups)
