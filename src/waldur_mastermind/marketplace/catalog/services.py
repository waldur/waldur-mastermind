"""Catalog commands for other apps.

Request-free functions that apps outside the marketplace call to keep the
offerings they write consistent with the catalog's rules.
"""

from typing import Any

from waldur_mastermind.marketplace.catalog.options import option_order


def normalize_offering_options(data: dict[str, Any]) -> dict[str, Any]:
    """``data`` with its ``options`` and ``resource_options`` normalized.

    For offering fields copied from elsewhere (another Waldur, a preset)
    without going through ``OfferingOptionsSerializer``: each field gets the
    ``order`` that ``option_order.normalize_options_order`` gives it.
    """
    return {
        **data,
        **{
            key: option_order.normalize_options_order(data[key])
            for key in option_order.OPTION_FIELDS
            if key in data
        },
    }
