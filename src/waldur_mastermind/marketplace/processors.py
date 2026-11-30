"""Backward-compatible re-exports from ``waldur_mastermind.marketplace.orders.processors``."""

from waldur_mastermind.marketplace.orders.processors import (  # noqa: F401
    AbstractCreateResourceProcessor,
    AbstractDeleteResourceProcessor,
    AbstractUpdateResourceProcessor,
    BaseCreateResourceProcessor,
    BaseOrderProcessor,
    BasicCreateResourceProcessor,
    BasicDeleteResourceProcessor,
    BasicUpdateResourceProcessor,
    CreateResourceProcessor,
    DeleteScopedResourceProcessor,
    UpdateScopedResourceProcessor,
    copy_attributes,
    get_order_post_data,
)
