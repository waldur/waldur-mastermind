"""Request and response shapes of spending limits (``spending_limits``).

A resource's limits and its API keys' share the
``{component_type: {period: amount}}`` shape and the per-period status.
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


class SpendingLimitStatusSerializer(SpendingLimitUsageSerializer):
    last_reported_at = serializers.DateTimeField(
        allow_null=True, help_text="When usage of the component was last reported."
    )


class SetResourceSpendingLimitsSerializer(serializers.Serializer):
    """Body of ``set_spending_limits``.

    The component must not be named ``ResourceSpendingLimits``. The Python
    client names the inline ``spending_limits`` object on ``Resource`` that,
    and a clash makes it drop the ``Resource`` model.
    """

    spending_limits = SpendingLimitsField(
        help_text="The resource's spending limits, replacing the current ones: "
        "{component_type: {period: amount}}. A missing or null period clears "
        "that limit; an empty object clears them all.",
    )
