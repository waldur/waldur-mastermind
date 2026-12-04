"""How a reported usage or limit converts into the units a plan prices."""

import math
from decimal import Decimal

from waldur_mastermind.marketplace.enums import (
    OPENSTACK_RAM_TYPE,
    OPENSTACK_STORAGE_TYPE,
    OPENSTACK_TENANT_OFFERING,
    SLURM_OFFERING,
    BillingTypes,
)


def convert_slurm_usage(usage: int | float | Decimal, component_type: str) -> int:
    minutes_in_hour = 60
    usage_float = float(usage)
    if component_type in ["ram", "mem"]:
        mb_in_gb = 1024
        quantity = int(math.ceil(usage_float / mb_in_gb / minutes_in_hour))
    else:
        quantity = int(math.ceil(usage_float / minutes_in_hour))
    return quantity


def convert_quantity(usage, offering_type, component_type: str, billing_type=None):
    """
    Convert usage quantity for billing purposes.

    Base implementation returns usage as-is. Can be overridden in
    subclasses to apply component-specific conversion factors.

    Args:
        usage: Raw usage quantity
        component_type: Type of component being processed
        billing_type: Optional billing type for precision control.
            When USAGE, returns Decimal instead of int to preserve
            fractional component-hours.

    Returns:
        Converted quantity for billing
    """
    if offering_type == SLURM_OFFERING:
        return convert_slurm_usage(usage, component_type)
    if offering_type == OPENSTACK_TENANT_OFFERING:
        if component_type in (OPENSTACK_STORAGE_TYPE, OPENSTACK_RAM_TYPE):
            result = Decimal(str(usage)) / 1024
        else:
            result = Decimal(str(usage))
        if billing_type == BillingTypes.USAGE:
            return result.quantize(Decimal("0.01"))
        return int(result)
    return usage
