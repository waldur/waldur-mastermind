from django.apps import apps
from rest_framework import serializers
from rest_framework.exceptions import ValidationError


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
