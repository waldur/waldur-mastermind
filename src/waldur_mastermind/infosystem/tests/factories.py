import factory
from rest_framework.reverse import reverse

from waldur_core.core.models import Feature
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.infosystem import enums, models


def enable_infosystems():
    """Enable the infosystems and every module of them."""
    for key in (enums.FEATURE, *enums.MODULES):
        Feature.objects.update_or_create(key=key, defaults={"value": True})


class InfosystemFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = models.Infosystem

    name = factory.Sequence(lambda n: f"infosystem-{n}")
    customer = factory.SubFactory(structure_factories.CustomerFactory)

    @classmethod
    def get_url(cls, infosystem=None):
        if infosystem is None:
            return reverse("infosystem-list")
        return reverse("infosystem-detail", kwargs={"uuid": infosystem.uuid.hex})


class ComponentFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = models.Component

    name = factory.Sequence(lambda n: f"component-{n}")
    infosystem = factory.SubFactory(InfosystemFactory)

    @classmethod
    def get_url(cls, component=None):
        if component is None:
            return reverse("infosystem-component-list")
        return reverse(
            "infosystem-component-detail", kwargs={"uuid": component.uuid.hex}
        )


class BindingFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = models.Binding

    component = factory.SubFactory(ComponentFactory)

    @classmethod
    def get_url(cls, binding=None):
        if binding is None:
            return reverse("infosystem-binding-list")
        return reverse("infosystem-binding-detail", kwargs={"uuid": binding.uuid.hex})
