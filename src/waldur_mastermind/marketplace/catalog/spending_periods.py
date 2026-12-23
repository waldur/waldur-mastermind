"""The calendar periods of spending limits and the amounts they take.

``OfferingComponent.spending_limit_periods`` names the periods a component
offers, each with an optional default and maximum; ``usage.spending_limits``
holds a resource's limits and ``api_keys.key_spending_limits`` a key's, over
the same periods, bounds and amounts. Periods are calendar periods in UTC and
a week starts on Monday; ``total`` never resets.
"""

import datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from dateutil.relativedelta import relativedelta
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.marketplace.enums import (
    SPENDING_LIMIT_PERIOD_ORDER,
    BillingTypes,
    SpendingLimitPeriods,
)

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise


PERIODS = SPENDING_LIMIT_PERIOD_ORDER
BOUND_KEYS = ("default", "maximum")
# The precision of ComponentUsage.usage, which limits are compared with.
DECIMAL_PLACES = 2
MAX_AMOUNT = Decimal(10) ** 18


def period_bounds(period: str, day: datetime.date):
    """The first day of the ``period`` that contains ``day``, and the first day after it.

    ``total`` has no bounds: callers handle it before asking.
    """
    if period == SpendingLimitPeriods.DAY:
        start = day
        end = day + datetime.timedelta(days=1)
    elif period == SpendingLimitPeriods.WEEK:
        start = day - datetime.timedelta(days=day.weekday())
        end = start + datetime.timedelta(days=7)
    elif period == SpendingLimitPeriods.MONTH:
        start = day.replace(day=1)
        end = start + relativedelta(months=1)
    elif period == SpendingLimitPeriods.QUARTER:
        start = day.replace(month=3 * ((day.month - 1) // 3) + 1, day=1)
        end = start + relativedelta(months=3)
    elif period == SpendingLimitPeriods.YEAR:
        start = day.replace(month=1, day=1)
        end = start + relativedelta(years=1)
    else:
        raise ValueError(f"Unknown spending limit period: {period}")
    return start, end


def resets_at(period: str, day: datetime.date) -> datetime.datetime | None:
    """When the ``period`` that contains ``day`` ends and its usage starts from zero.

    None for ``total``, which never resets.
    """
    if period == SpendingLimitPeriods.TOTAL:
        return None
    _start, end = period_bounds(period, day)
    return datetime.datetime.combine(end, datetime.time.min, datetime.UTC)


def parse_amount(value, label) -> Decimal:
    """``value`` as a non-negative amount with at most two decimal places."""
    if isinstance(value, bool) or not isinstance(value, int | float | str | Decimal):
        raise serializers.ValidationError(_("%s must be a number.") % label)
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation:
        raise serializers.ValidationError(_("%s must be a number.") % label)
    if not amount.is_finite():
        raise serializers.ValidationError(_("%s must be a number.") % label)
    if amount < 0:
        raise serializers.ValidationError(_("%s must not be negative.") % label)
    if amount >= MAX_AMOUNT:
        raise serializers.ValidationError(_("%s is too large.") % label)
    if amount != amount.quantize(Decimal(1).scaleb(-DECIMAL_PLACES)):
        raise serializers.ValidationError(
            _("%(label)s accepts at most %(places)s decimal places.")
            % {"label": label, "places": DECIMAL_PLACES}
        )
    return amount


def json_number(amount: Decimal) -> int | float:
    if amount == amount.to_integral_value():
        return int(amount)
    return float(amount)


def validate_order(amounts: dict, label: "StrOrPromise"):
    """A shorter period's amount may not exceed a longer one's."""
    present = [period for period in PERIODS if period in amounts]
    for shorter, longer in zip(present, present[1:]):
        if amounts[shorter] > amounts[longer]:
            raise serializers.ValidationError(
                _(
                    "%(label)s: the %(shorter)s amount (%(shorter_amount)s) is above "
                    "the %(longer)s amount (%(longer_amount)s)."
                )
                % {
                    "label": label,
                    "shorter": shorter,
                    "shorter_amount": amounts[shorter],
                    "longer": longer,
                    "longer_amount": amounts[longer],
                }
            )


def validate_component_periods(value, billing_type: str) -> dict:
    """Clean ``OfferingComponent.spending_limit_periods`` for a component billed as ``billing_type``."""
    if not value:
        return {}
    if billing_type != BillingTypes.USAGE:
        raise serializers.ValidationError(
            _("Spending limits are only available on usage-based components.")
        )
    if not isinstance(value, dict):
        raise serializers.ValidationError(
            _("Spending limit periods must be an object keyed by period.")
        )
    unknown = sorted(set(value) - set(PERIODS))
    if unknown:
        raise serializers.ValidationError(
            _("Unknown spending limit periods: %(unknown)s. Choose from %(periods)s.")
            % {"unknown": ", ".join(unknown), "periods": ", ".join(PERIODS)}
        )

    cleaned = {}
    for period in PERIODS:
        if period not in value:
            continue
        bounds = value[period] or {}
        if not isinstance(bounds, dict):
            raise serializers.ValidationError(
                _("The %s period must be an object with a default and a maximum.")
                % period
            )
        unknown_keys = sorted(set(bounds) - set(BOUND_KEYS))
        if unknown_keys:
            raise serializers.ValidationError(
                _("The %(period)s period does not accept %(keys)s.")
                % {"period": period, "keys": ", ".join(unknown_keys)}
            )
        entry = {}
        for key in BOUND_KEYS:
            if bounds.get(key) is not None:
                entry[key] = parse_amount(
                    bounds[key],
                    _("The %(period)s %(key)s") % {"period": period, "key": key},
                )
        if "default" in entry and "maximum" in entry:
            if entry["default"] > entry["maximum"]:
                raise serializers.ValidationError(
                    _("The %s default is above its maximum.") % period
                )
        cleaned[period] = entry

    validate_order(
        {
            period: entry["default"]
            for period, entry in cleaned.items()
            if "default" in entry
        },
        _("Defaults"),
    )
    return {
        period: {key: json_number(amount) for key, amount in entry.items()}
        for period, entry in cleaned.items()
    }


class SpendingLimitBoundsSerializer(serializers.Serializer):
    default = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="Amount the order form starts from; the customer may change or clear it.",
    )
    maximum = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="Highest limit a customer may set for this period.",
    )

    def to_internal_value(self, data):
        # A misspelt bound would otherwise be dropped, and the period saved
        # without the maximum the provider meant to set.
        if isinstance(data, dict):
            unknown = sorted(set(data) - set(self.fields))
            if unknown:
                raise serializers.ValidationError(
                    _("Unknown keys: %s.") % ", ".join(unknown)
                )
        return super().to_internal_value(data)
