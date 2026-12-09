"""Plan commands: create, update and archive a plan."""

from __future__ import annotations

import logging
from typing import Any

import reversion
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions

from waldur_core.core.models import User
from waldur_mastermind.marketplace import billing_mode, dependents, plugins
from waldur_mastermind.marketplace.catalog import models as catalog_models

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
