"""Extension points ``invoices`` calls back into apps that depend on it.

``promotions`` and ``policy`` import ``invoices``, so ``invoices`` cannot import
them back. They fill these slots from ``AppConfig.ready()``; the conventions are
those of ``waldur_mastermind.marketplace.hooks``.

Every provider is registered by an app shipped in the same package, so an empty
slot whose app is installed means a broken ``ready()``: ``missing_providers()``
names them, and the ``waldur.invoices.E001`` system check fails on it. The
fallbacks only keep a partially configured process working.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol

from waldur_core.core.slots import Slot, missing

if TYPE_CHECKING:
    from django.db.models import Model

    from waldur_mastermind.marketplace.resources.models import Resource


class GetDiscountForResource(Protocol):
    """(campaign or None, the unit price to bill) for a month of ``resource``.
    A campaign may discount the price to a plain ``0``. The campaign is ``Any``:
    its model lives in ``promotions``, which ``invoices`` must not import."""

    def __call__(
        self, resource: Resource, year: int, month: int, unit_price: Decimal
    ) -> tuple[Any | None, Decimal | int]: ...


@dataclass(frozen=True)
class PromotionsProvider:
    """Campaign discounts applied while billing a resource (``promotions``)."""

    create_discounted_resource_on_activation: Callable[[Resource], None]
    get_discount_for_resource: GetDiscountForResource


class PreviewPolicyActionResources(Protocol):
    """(whether the action resets, the resources it would act on or None)."""

    def __call__(
        self, policy: Model, action_name: str, meta: dict[str, Any], now_triggered: bool
    ) -> tuple[bool, list[Any] | None]: ...


@dataclass(frozen=True)
class PolicyProvider:
    """The rebill preview's policy figures (``policy``). Billed usage reaches
    policy as ``signals.component_usage_billed``."""

    # (resource) -> [(cost policy in scope, whether it has fired)]
    snapshot_estimated_cost_policies: Callable[[Resource], list[tuple[Model, bool]]]
    get_policy_scope_label: Callable[[Model], str]
    preview_policy_action_resources: PreviewPolicyActionResources


promotions = Slot[PromotionsProvider](
    "promotions", providing_app="waldur_mastermind.promotions"
)
policy = Slot[PolicyProvider]("policy", providing_app="waldur_mastermind.policy")

SLOTS: tuple[Slot, ...] = (promotions, policy)


def missing_providers() -> list[tuple[str, str]]:
    """``(slot, app)`` for each slot whose app is installed but never filled it."""
    return [(slot.name, slot.providing_app) for slot in missing(SLOTS)]


def create_discounted_resource_on_activation(resource: Resource) -> None:
    if (provider := promotions.get()) is not None:
        provider.create_discounted_resource_on_activation(resource)


def get_discount_for_resource(
    resource: Resource, year: int, month: int, unit_price: Decimal
) -> tuple[Any | None, Decimal | int]:
    if (provider := promotions.get()) is None:
        return None, unit_price
    return provider.get_discount_for_resource(
        resource=resource, year=year, month=month, unit_price=unit_price
    )
