import datetime
from typing import cast

from django.db import models as django_models
from django.db import transaction
from django_fsm import FSMIntegerField, transition
from model_utils import FieldTracker
from model_utils.models import TimeStampedModel
from model_utils.tracker import FieldInstanceTracker

from waldur_core.core.models import DescribableMixin, NameMixin
from waldur_core.logging.models import UuidMixin
from waldur_mastermind.marketplace import managers as marketplace_managers
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import models as resources_models


class DiscountType(django_models.CharField):
    DISCOUNT = "discount"
    SPECIAL_PRICE = "special_price"

    CHOICES = (
        (DISCOUNT, "Discount"),
        (SPECIAL_PRICE, "Special price"),
    )

    def __init__(self, *args, **kwargs):
        kwargs["max_length"] = 30
        kwargs["choices"] = self.CHOICES
        super().__init__(*args, **kwargs)


class Campaign(UuidMixin, DescribableMixin, NameMixin):
    class States:
        DRAFT = 1
        ACTIVE = 2
        TERMINATED = 3

        CHOICES = (
            (DRAFT, "Draft"),
            (ACTIVE, "Active"),
            (TERMINATED, "Terminated"),
        )

    start_date = django_models.DateField(
        help_text="Starting from this date, the campaign is active.",
    )
    end_date = django_models.DateField(
        help_text="The last day the campaign is active.",
    )
    coupon = django_models.CharField(
        blank=True,
        default="",
        max_length=255,
        help_text="If coupon is empty, campaign is available to all users.",
    )
    discount_type = DiscountType()
    discount = django_models.IntegerField()
    offerings = django_models.ManyToManyField(catalog_models.Offering, related_name="+")
    required_offerings = django_models.ManyToManyField(
        catalog_models.Offering, related_name="+"
    )
    stock = django_models.PositiveIntegerField(blank=True, null=True)
    months = django_models.PositiveIntegerField(
        default=1,
        help_text="How many months in a row should the related "
        "service (when activated) get special deal "
        "(0 for indefinitely until active)",
    )
    auto_apply = django_models.BooleanField(default=True, blank=True)
    state = FSMIntegerField(default=States.DRAFT, choices=States.CHOICES)
    service_provider = django_models.ForeignKey(
        catalog_models.ServiceProvider, on_delete=django_models.CASCADE
    )
    tracker = cast(FieldInstanceTracker, FieldTracker())

    class Permissions:
        customer_path = "service_provider__customer"

        @staticmethod
        def build_query(user):
            # A service provider manager holds their role on the
            # ServiceProvider, which customer_path does not reach.
            return django_models.Q(
                service_provider__in=marketplace_managers.get_connected_serviceproviders(
                    user
                )
            )

    @classmethod
    def get_url_name(cls):
        return "promotions-campaign"

    @transition(field=state, source=States.DRAFT, target=States.ACTIVE)
    def activate(self):
        pass

    @transition(field=state, source="*", target=States.TERMINATED)
    def terminate(self):
        pass

    def get_discount_price(self, unit_price):
        if self.discount_type == DiscountType.DISCOUNT:
            return unit_price * (100 - self.discount) / 100
        else:
            return self.discount

    @classmethod
    def get_discount_for_resource(cls, resource, year, month, unit_price):
        discount = None, unit_price

        for dr in DiscountedResource.objects.filter(resource=resource):
            campaign = dr.campaign
            created = dr.created

            invoice_date = datetime.date(year=year, month=month, day=1)
            discount_end = datetime.date(
                year=created.year,
                month=created.month + campaign.months - 1,  # if campaign.months==1
                # then discount price will be on one month only
                day=1,
            )

            if invoice_date > discount_end:
                continue

            unit_price = campaign.get_discount_price(unit_price)

            if not discount[0] or discount[1] > unit_price:
                discount = campaign, unit_price

        return discount

    def check_resource_on_conditions_of_campaign(self, resource):
        other_offerings = (
            resources_models.Resource.objects.exclude(state=ResourceStates.TERMINATED)
            .filter(project__customer=resource.customer)
            .values_list("offering_id", flat=True)
        )

        if (
            self.offerings.filter(id=resource.offering.id).exists()
            and (
                not self.required_offerings.count()
                or not self.required_offerings.exclude(id__in=other_offerings).exists()
            )
            and self.has_stock_for(resource)
        ):
            return True

    def has_stock_for(self, resource) -> bool:
        # Neither an empty stock nor zero limits the campaign.
        if not self.stock:
            return True
        # A resource that already has the discount keeps its place.
        taken = DiscountedResource.objects.filter(campaign=self).exclude(
            resource=resource
        )
        return taken.count() < self.stock

    def grant_discount(self, resource) -> bool:
        """Give the resource the discount if it meets the conditions.

        Returns whether the discount is new.
        """
        if DiscountedResource.objects.filter(campaign=self, resource=resource).exists():
            return False
        if not self.check_resource_on_conditions_of_campaign(resource):
            return False
        with transaction.atomic():
            if self.stock:
                # Resources activated at the same time must not share the last
                # place: wait for the others, then count again.
                Campaign.objects.select_for_update().get(pk=self.pk)
                if not self.has_stock_for(resource):
                    return False
            _, created = DiscountedResource.objects.get_or_create(
                campaign=self, resource=resource
            )
        return created


class DiscountedResource(TimeStampedModel):
    # We add resource in this model when it approved and
    # after checking coupon, stock, state, start/end dates and offerings.

    campaign = django_models.ForeignKey(Campaign, on_delete=django_models.CASCADE)
    resource = django_models.ForeignKey[resources_models.Resource](
        "marketplace.Resource", on_delete=django_models.CASCADE
    )
