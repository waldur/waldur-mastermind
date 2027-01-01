from factory import django, fuzzy

from waldur_core.core.tests.types import BaseMetaFactory
from waldur_core.permissions import models


class RoleFactory(django.DjangoModelFactory, metaclass=BaseMetaFactory[models.Role]):
    class Meta:
        model = models.Role

    name = fuzzy.FuzzyText()
    description_en = fuzzy.FuzzyText()
    description_et = fuzzy.FuzzyText()
    is_active = True

    @classmethod
    def get_url(cls, role, action=None):
        url = f"/api/roles/{role.uuid}/"
        if action:
            url = f"{url}{action}/"
        return url


def rename_role(role, description):
    """Name ``role`` as staff do, leaving the cached system role as it was."""
    fresh = models.Role.objects.get(pk=role.pk)
    fresh.description = description
    fresh.save(update_fields=["description"])
