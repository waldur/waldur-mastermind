"""Spending-limit shapes several contexts share.

A resource's spending limits (``resources``), its API keys' (``api_keys``)
and an order's requested ones (``orders``) share the
``{component_type: {period: amount}}`` shape and the per-period usage.
"""

from rest_framework import serializers

from waldur_mastermind.marketplace.enums import SpendingLimitPeriods


class SpendingLimitsField(serializers.DictField):
    """``{component_type: {period: amount}}``; a null amount clears that period's limit."""

    child = serializers.DictField(
        child=serializers.FloatField(allow_null=True, min_value=0), allow_null=True
    )


class SpendingLimitUsageSerializer(serializers.Serializer):
    component_type = serializers.CharField()
    period = serializers.ChoiceField(choices=SpendingLimitPeriods.CHOICES)
    limit = serializers.FloatField()
    used = serializers.FloatField(help_text="Usage reported in the current period.")
    resets_at = serializers.DateTimeField(
        allow_null=True,
        help_text="When the current period ends and its usage starts from zero. "
        "Null for total, which never resets.",
    )
    reached = serializers.BooleanField()
