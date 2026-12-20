"""Public API extension targets for ``waldur_mastermind.marketplace.catalog``.

Downstream apps import filterset targets from here when registering
``waldur_core.core.filter_contributions`` so they depend on the catalog's
public surface rather than its internal ``filters`` module.
"""

from waldur_mastermind.marketplace.catalog.filters import (
    CategoryFilter,
    OfferingFilter,
)

__all__ = ["CategoryFilter", "OfferingFilter"]
