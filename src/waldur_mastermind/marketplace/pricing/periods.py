"""How many billing periods a stretch of time is charged for."""

import decimal
from calendar import monthrange
from decimal import Decimal

from waldur_core.core import utils as core_utils
from waldur_mastermind.common import mixins as common_mixins
from waldur_mastermind.common.enums import Units
from waldur_mastermind.common.utils import quantize_price


def get_full_days(start, end):
    seconds_in_day = 24 * 60 * 60
    full_days, extra_seconds = divmod((end - start).total_seconds(), seconds_in_day)
    if extra_seconds > 0:
        full_days += 1

    return int(full_days)


def get_full_hours(start, end):
    seconds_in_hour = 60 * 60
    full_hours, extra_seconds = divmod((end - start).total_seconds(), seconds_in_hour)
    if extra_seconds > 0:
        full_hours += 1

    return int(full_hours)


def get_quantity(unit, start, end) -> decimal.Decimal | int:
    """
    For fixed components this method computes number of billing periods resource
    was used from the time it was purchased or from the start of current month
    till the time it was terminated or billing plan has been switched or end of current month.
    """
    month_days = monthrange(start.year, start.month)[1]

    if unit == Units.PER_HOUR:
        return get_full_hours(start, end)
    elif unit == Units.PER_DAY:
        return get_full_days(start, end)
    elif unit == Units.PER_QUARTER:
        return core_utils.get_full_quarters(start, end)
    elif unit == Units.PER_HALF_MONTH:
        if (start.day == 1 and end.day == 15) or (
            start.day == 16 and end.day == month_days
        ):
            return 1
        elif start.day == 1 and end.day == month_days:
            return 2
        elif start.day == 1 and end.day > 15:
            return quantize_price(1 + (end.day - 15) / decimal.Decimal(month_days / 2))
        elif start.day < 16 and end.day == month_days:
            return quantize_price(
                1 + (16 - start.day) / decimal.Decimal(month_days / 2)
            )
        else:
            return quantize_price(
                (end.day - start.day + 1) / decimal.Decimal(month_days / 2.0)
            )
    # By default PER_MONTH
    else:
        if start.day == 1 and end.day == month_days:
            return 1

        use_days = (end - start).days + 1
        return quantize_price(decimal.Decimal(use_days) / month_days)


def prepaid_term_months(start_date, end_date, duration_months=None):
    """The months a prepaid purchase is charged for, as the estimate and the
    invoice both count them: the calendar months from ``start_date`` to
    ``end_date`` (``core_utils.calendar_months``; 0 once the end date is
    reached). A recorded whole number of months stands in only while the
    start or the end of the term is not known yet. None when neither is
    known, for a single period."""
    if start_date and end_date:
        return core_utils.calendar_months(start_date, end_date)
    if duration_months:
        return Decimal(duration_months)
    return None


def term_quantity(difference, months) -> Decimal:
    """The units a change of ``difference`` is charged for over ``months``
    calendar months (``core_utils.calendar_months``), to the precision the
    invoice item stores; a credit negative."""
    precision = Decimal(1).scaleb(-common_mixins.PRICE_DECIMAL_PLACES)
    return (Decimal(difference) * Decimal(months)).quantize(precision)
