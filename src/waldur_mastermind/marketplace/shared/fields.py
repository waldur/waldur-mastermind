import math

from django.apps import apps
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

MAX_DAILY_USAGE_ITEMS = 1000


def narrow_limit_value(value):
    """Render a limit or bound as the JSON-native number it should be.

    Limits live in JSONFields and bounds are Decimal columns, but both are
    exchanged as JSON numbers. Whole values stay int so that a limit of 5 is
    still 5 rather than 5.0 or "5.00", which keeps payloads for integer-only
    deployments byte-identical.
    """
    number = float(value)
    return int(number) if number.is_integer() else number


class LimitValueField(serializers.FloatField):
    """A component limit, which may be fractional.

    Order.limits and Resource.limits are JSONFields written with the stdlib
    encoder, so the value has to stay JSON-native — a Decimal raises at save
    time. Whole numbers are returned as int so that a limit of 5 keeps
    serialising as 5 rather than 5.0 and existing payloads are unchanged.
    """

    @staticmethod
    def _narrow(value):
        # FloatField, unlike DecimalField, accepts nan and inf, and
        # MinValueValidator waves nan through because every comparison against
        # it is False. Persisting one into a jsonb column is a DataError.
        if not math.isfinite(float(value)):
            raise serializers.ValidationError(_("A valid number is required."))
        return narrow_limit_value(value)

    def to_internal_value(self, data):
        return self._narrow(super().to_internal_value(data))

    def to_representation(self, value):
        # FloatField.to_representation would render a stored 2 as 2.0. These
        # fields are read as well as written — orders and proposal resources
        # both return their limits — so narrowing here too is what keeps an
        # integer-only deployment's payloads byte-identical.
        return self._narrow(value)


class ComponentDailyUsageItemSerializer(serializers.Serializer):
    type = serializers.CharField(help_text="Type of the usage-based component")
    date = serializers.DateField(help_text="UTC date the amount was used on")
    amount = serializers.DecimalField(
        decimal_places=2,
        max_digits=20,
        min_value=0,
        help_text="Usage on that date. Replaces the amount reported for it before.",
    )


class LazyModelSlugRelatedField(serializers.SlugRelatedField):
    """SlugRelatedField resolving its target model lazily via Django's app registry.

    Allows domain modules inside ``waldur_mastermind.marketplace`` to reference
    sibling marketplace models (such as ``Offering`` or ``OfferingPartition``)
    without creating circular Python imports back into the root facade.
    """

    def __init__(self, app_label: str, model_name: str, **kwargs):
        self.app_label = app_label
        self.model_name = model_name
        super().__init__(**kwargs)

    def get_queryset(self):
        if not apps.ready:
            return None
        try:
            model = apps.get_model(self.app_label, self.model_name)
        except LookupError:
            return None
        return model.objects.all()

    @property
    def queryset(self):
        return self.get_queryset()

    @queryset.setter
    def queryset(self, value):
        pass

    def to_internal_value(self, data):
        if self.get_queryset() is None:
            raise ValidationError(
                f"Target model {self.app_label}.{self.model_name} is not available."
            )
        return super().to_internal_value(data)
