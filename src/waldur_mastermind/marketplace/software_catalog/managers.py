"""Querysets of the software catalog models."""

from django.db import models as django_models
from django.db.models import Q

from waldur_core.structure.managers import get_connected_customers
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.managers import get_connected_serviceproviders


class SoftwareCatalogQuerySet(django_models.QuerySet):
    # What filter_for_user leaves. Change the two together.
    USER_VISIBILITY = (
        "Catalogs no push created (EESSI, Spack), to anyone. A pushed catalog "
        "only to members of the organization that owns it and to who can see "
        "an offering it is linked to, in the marketplace or as its provider. "
        "Staff and support see all."
    )

    @staticmethod
    def sees_all(user) -> bool:
        return not user.is_anonymous and (user.is_staff or user.is_support)

    @classmethod
    def visible_offerings(cls, user):
        """Offerings whose software the user may read: those they can order or manage.

        A pushed catalog is shown through these offerings, and the installation
        state an ``offering_uuid`` query reads is limited to them, so a private
        offering's software stays as private as the offering.
        """
        offerings = catalog_models.Offering.objects.all()
        if cls.sees_all(user):
            return offerings
        visible = Q(
            id__in=offerings.filter_by_ordering_availability_for_user(user).values("id")
        )
        if not user.is_anonymous:
            visible |= Q(id__in=offerings.filter_for_user(user).values("id"))
        return offerings.filter(visible)

    def filter_for_user(self, user):
        """Catalogs the user may read, and so their packages, versions and targets.

        A pushed catalog lists what one cluster offers, so it is shown where
        its offerings are: a private offering's software stays as private as
        the offering.
        """
        if self.sees_all(user):
            return self

        visible = Q(pushed=False) | Q(
            id__in=self.model.objects.filter(
                offerings__offering__in=self.visible_offerings(user).values("id")
            ).values("id")
        )
        if not user.is_anonymous:
            visible |= Q(owner__in=get_connected_customers(user)) | Q(
                owner__serviceprovider__in=get_connected_serviceproviders(user)
            )
        return self.filter(visible)
