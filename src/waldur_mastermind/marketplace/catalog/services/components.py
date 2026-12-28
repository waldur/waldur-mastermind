"""Offering component commands: custom components, the billing mode switch and article codes."""

from __future__ import annotations

import copy
import logging
from collections.abc import Collection
from typing import Any

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers

from waldur_core.core.models import User
from waldur_mastermind.marketplace import billing_mode, dependents, plugins
from waldur_mastermind.marketplace.catalog import limits as catalog_limits
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog.options import (
    derived_limits,
    display_limits,
)
from waldur_mastermind.marketplace.catalog.services._common import (
    _lock_offering,
)
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_TENANT_OFFERING,
    PLAN_MODE_BY_SWITCH_MODE,
    BillingModes,
    BillingTypes,
    LimitPeriods,
    SwitchBillingModes,
)

logger = logging.getLogger(__name__)


def _lock_component(
    component: catalog_models.OfferingComponent,
) -> catalog_models.OfferingComponent:
    return catalog_models.OfferingComponent.objects.select_for_update(of=("self",)).get(
        pk=component.pk
    )


def create_offering_component(
    *, offering: catalog_models.Offering, data: dict[str, Any]
) -> catalog_models.OfferingComponent:
    """Add a custom component to ``offering`` from ``data``, as
    ``OfferingComponentSerializer`` validated it.

    A type the offering's plugin provides, or one the offering has already,
    is refused, as is a precision the offering type cannot bill.
    """
    catalog_limits.validate_component_precision_is_supported(
        offering.type, data.get("limit_decimal_places")
    )
    component_type = data["type"]
    if component_type in plugins.manager.get_component_types(offering.type):
        raise serializers.ValidationError(
            _("Cannot create a component of built-in type: %s") % component_type
        )
    with transaction.atomic():
        offering = _lock_offering(offering)
        if offering.components.filter(type=component_type).exists():
            raise serializers.ValidationError(
                _("Component %s already exists.") % component_type
            )
        return catalog_models.OfferingComponent.objects.create(
            offering=offering, **data
        )


def update_offering_component(
    *,
    component: catalog_models.OfferingComponent,
    changes: dict[str, Any],
    user: User | None = None,
) -> catalog_models.OfferingComponent:
    """Set ``changes`` on ``component``, as ``UpdateOfferingComponent``
    validated them; returns the component as saved.

    What other apps built on the component passes
    ``dependents.Changes.COMPONENT_CHANGED``, asked of the component as it
    would be after the change. A new type is carried into what names the old
    one (limits and usages of resources, their orders and resource projects,
    invoice items) in the same transaction, so a failing rename leaves the
    component as it was.
    """
    with transaction.atomic():
        _lock_offering(component.offering)
        component = _lock_component(component)
        candidate = copy.copy(component)
        for field, value in changes.items():
            setattr(candidate, field, value)
        dependents.guard(dependents.Changes.COMPONENT_CHANGED, candidate, user)

        old_type = component.type
        for field, value in changes.items():
            setattr(component, field, value)
        component.save()
        if component.type != old_type:
            logger.info(
                "Component type change detected: %s -> %s", old_type, component.type
            )
            dependents.component_renamed(component.offering, old_type, component.type)
            logger.info(
                "Successfully migrated component %s -> %s", old_type, component.type
            )
    return component


def remove_offering_component(
    *, component: catalog_models.OfferingComponent, user: User | None = None
) -> None:
    """Delete a custom ``component``, with the agent configuration entries
    and the rest of what names its type.

    Passes ``dependents.Changes.COMPONENT_REMOVED``. A component the plugin
    provides, or one an order or resource option refers to, is refused.
    """
    with transaction.atomic():
        offering = _lock_offering(component.offering)
        component = _lock_component(component)
        dependents.guard(dependents.Changes.COMPONENT_REMOVED, component, user)

        # The stored flag also covers components a plugin creates rather than
        # declares, such as the OpenStack per-volume-type quotas.
        if (
            component.is_builtin
            or component.type in plugins.manager.get_component_types(offering.type)
        ):
            raise rf_exceptions.ValidationError(
                {
                    "details": _(
                        "The component %s cannot be removed because it is builtin"
                    )
                    % component.type
                }
            )

        option = derived_limits.referenced_components(
            (offering.options or {}).get("options")
        ).get(component.type)
        if option:
            raise rf_exceptions.ValidationError(
                {
                    "details": _(
                        "The component %(component)s is used by order option "
                        "%(option)s; change or remove that option first."
                    )
                    % {"component": component.type, "option": option}
                }
            )

        option = display_limits.display_limit_options(offering.resource_options).get(
            component.type
        )
        if option:
            raise rf_exceptions.ValidationError(
                {
                    "details": _(
                        "The component %(component)s is used by resource option "
                        "%(option)s; change or remove that option first."
                    )
                    % {"component": component.type, "option": option}
                }
            )

        dependents.components_removed(offering, [component.type])
        component.delete()


def switch_offering_billing_mode(
    *, offering: catalog_models.Offering, mode: str, user: User | None = None
) -> catalog_models.Offering:
    """Switch the components a plan governs to monthly (limit), prepaid
    (one-time and prepaid) or usage-based billing, and their plans with them.

    ``mode`` is one of ``SwitchBillingModes``. Passes
    ``dependents.Changes.BILLING_MODE_SWITCHED``; an offering with no
    components is refused.
    """
    with transaction.atomic():
        offering = _lock_offering(offering)
        if not offering.components.exists():
            raise rf_exceptions.ValidationError(
                {"detail": _("Billing mode switching requires at least one component.")}
            )
        refusing = dependents.refusals(
            dependents.Changes.BILLING_MODE_SWITCHED, offering, user
        )
        if refusing:
            raise rf_exceptions.ValidationError(
                {"detail": dependents.summary(refusing)}
            )

        plans_follow = billing_mode.offering_has_builtin_components(offering)

        # Switch the components that defer to the plan -- for OpenStack that is
        # cores, ram, storage and the per-volume-type quotas. An offering whose
        # components all carry their own accounting type, such as a site agent
        # offering, has none, and there every component is switched.
        target_components = offering.components.filter(billed_per_plan=True)
        if not target_components.exists() and not plugins.manager.get_component_types(
            offering.type
        ):
            # A generic offering, such as a site agent one, provides no
            # components of its own, so the switch acts on all of them. An
            # offering type that does provide them but has none marked is not
            # such a case, and sweeping in the provider's own components there
            # would rewrite accounting the plan was never meant to govern.
            target_components = offering.components.all()

        if mode == SwitchBillingModes.PREPAID:
            billing_type = BillingTypes.ONE_TIME
            target_components.update(billing_type=billing_type, is_prepaid=True)
            offering.plugin_options["is_resource_termination_date_required"] = True
            offering.save(update_fields=["plugin_options"])
        elif mode == SwitchBillingModes.USAGE:
            billing_type = BillingTypes.USAGE
            target_components.update(billing_type=billing_type, is_prepaid=False)
        else:
            billing_type = BillingTypes.LIMIT
            target_components.update(
                billing_type=billing_type,
                is_prepaid=False,
                limit_period=LimitPeriods.MONTH,
            )

        if offering.type == OPENSTACK_TENANT_OFFERING:
            if mode != SwitchBillingModes.PREPAID:
                # Clear the termination date requirement prepaid mode set. For
                # generic offerings the provider may have set it independently,
                # so it is left alone there.
                offering.plugin_options.pop(
                    "is_resource_termination_date_required", None
                )
                offering.save(update_fields=["plugin_options"])
            # Usage mode tracks component-hours; limit and prepaid raw units.
            for component in target_components:
                component.measured_unit = billing_mode.measured_unit_for(
                    offering.type, component.type, billing_type, component.measured_unit
                )
                component.save(update_fields=["measured_unit"])

        # A plan carrying an explicit mode overrides the components, so changing
        # only the components would leave the switch doing nothing to what is
        # billed. The mode goes to the plans as well, decided against the
        # components as they now are: a switch to prepaid leaves them on inherit,
        # because prepaid lives on the component and inherit is what defers to it.
        if plans_follow:
            plan_mode = PLAN_MODE_BY_SWITCH_MODE[mode]
            if billing_mode.plan_billing_mode_problem(offering, plan_mode):
                plan_mode = BillingModes.INHERIT
            offering.plans.update(billing_mode=plan_mode)
    return offering


ARTICLE_CODE_MAX_LENGTH = 30


def apply_article_codes(
    *, search: str, replace: str, component_uuids: Collection[Any]
) -> int:
    """Replace ``search`` with ``replace`` in the article codes of the named
    components; returns how many were changed.

    All of them change, or none: a component whose code no longer contains
    ``search``, or whose new code would be too long, refuses the lot.
    """
    with transaction.atomic():
        components = list(
            catalog_models.OfferingComponent.objects.select_for_update().filter(
                uuid__in=component_uuids, article_code__contains=search
            )
        )
        if len(components) != len(component_uuids):
            raise rf_exceptions.ValidationError(
                _(
                    "Some components no longer match the search string. "
                    "Please refresh the preview."
                )
            )
        for component in components:
            new_code = component.article_code.replace(search, replace)
            if len(new_code) > ARTICLE_CODE_MAX_LENGTH:
                raise rf_exceptions.ValidationError(
                    _(
                        "Replacement would exceed maximum article code length "
                        "for component '%(name)s' (%(type)s)."
                    )
                    % {"name": component.name, "type": component.type}
                )
            component.article_code = new_code
        catalog_models.OfferingComponent.objects.bulk_update(
            components, ["article_code"]
        )
    return len(components)
