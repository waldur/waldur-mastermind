"""Public API extension targets for ``waldur_mastermind.marketplace.orders``.

Downstream apps import filterset targets from here when registering
``waldur_core.core.filter_contributions`` so they depend on orders' public
surface rather than its internal ``filters`` module.
"""

from waldur_mastermind.marketplace.orders.filters import OrderFilter

__all__ = ["OrderFilter"]
