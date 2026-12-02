from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.orders import models as orders_models


def get_order_scopes(order: orders_models.Order):
    return [order, order.project, order.project.customer, order.resource]
