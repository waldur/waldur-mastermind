import datetime
from collections import defaultdict
from typing import cast

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_core.core import access, contributions
from waldur_core.core import serializers as core_serializers
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import has_permission_on_any_source
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.promotions import models


class CampaignOfferingSerializer(serializers.ModelSerializer):
    class Meta:
        model = catalog_models.Offering
        fields = ("uuid", "name")


# What CampaignSerializer.validate checks on create, which the viewset declares.
CREATES_CAMPAIGN = access.any_of(
    access.staff_or_support(),
    access.custom(
        "MANAGE_CAMPAIGN on the requested service provider or its "
        "organization; every offering must belong to that organization."
    ),
)


class CampaignSerializer(
    core_serializers.AugmentedSerializerMixin, serializers.HyperlinkedModelSerializer
):
    offerings = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=catalog_models.Offering.objects.all(),
        many=True,
        required=True,
        write_only=True,
    )

    required_offerings = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=catalog_models.Offering.objects.all(),
        many=True,
        required=False,
    )

    state = serializers.CharField(read_only=True, source="get_state_display")

    def get_fields(self):
        fields = super(core_serializers.AugmentedSerializerMixin, self).get_fields()

        protected_fields = self.Meta.protected_fields

        try:
            method = self.context["view"].request.method
        except (KeyError, AttributeError):
            return fields

        if method in ("PUT", "PATCH"):
            if not self.instance or self.instance.state != models.Campaign.States.DRAFT:
                protected_fields += (
                    self.Meta.protected_fields_if_campaign_has_been_started
                )

            for field in protected_fields:
                fields[field].read_only = True

        if method not in ("PUT", "PATCH", "POST"):
            fields["offerings"] = CampaignOfferingSerializer(read_only=True, many=True)

        return fields

    def validate(self, attrs):
        attrs = super().validate(attrs)
        start_date = attrs.get("start_date")
        end_date = attrs.get("end_date")
        stock = attrs.get("stock")
        auto_apply = attrs.get("auto_apply", True)

        user = self.context["request"].user
        offerings = attrs.get("offerings", [])
        required_offerings = attrs.get("required_offerings", [])
        # Required on create, so there is always one.
        service_provider = cast(
            catalog_models.ServiceProvider,
            attrs.get("service_provider")
            or (self.instance.service_provider if self.instance else None),
        )

        if (
            not user.is_staff
            and not user.is_support
            and not has_permission_on_any_source(
                self.context["request"],
                PermissionEnum.MANAGE_CAMPAIGN,
                service_provider,
                # The same sources as the viewset's update and lifecycle checks.
                ["customer", "*"],
            )
        ):
            raise serializers.ValidationError(
                {
                    "service_provider": _(
                        "You do not have permissions to create campaign for selected service provider."
                    )
                }
            )

        for offering in offerings:
            if service_provider.customer != offering.customer:
                raise serializers.ValidationError(
                    {
                        "offering": _(
                            "You do not have permissions to create campaign in selected offering."
                        )
                    }
                )

        for required_offering in required_offerings:
            if service_provider != required_offering.customer.service_provider:
                raise serializers.ValidationError(
                    {
                        "required_offering": _(
                            "You do not have permissions to create campaign in selected offering."
                        )
                    }
                )

        if start_date and start_date < datetime.date.today():
            raise serializers.ValidationError(
                {"start_date": _("Campaign start cannot be before the current date.")}
            )

        if start_date and end_date and start_date > end_date:
            raise serializers.ValidationError(
                {"end_date": _("Campaign end cannot be before the start date.")}
            )

        if auto_apply and stock:
            raise serializers.ValidationError(
                {"stock": _("Stock cannot be defined if auto_apply is true.")}
            )

        return attrs

    def validate_offerings(self, offerings):
        if not offerings:
            raise serializers.ValidationError(
                {"offering": _("An offering must be specified.")}
            )
        return offerings

    class Meta:
        model = models.Campaign
        fields = (
            "uuid",
            "name",
            "url",
            "start_date",
            "end_date",
            "coupon",
            "discount_type",
            "discount",
            "stock",
            "description",
            "months",
            "auto_apply",
            "state",
            "service_provider",
            "offerings",
            "required_offerings",
        )

        extra_kwargs = {
            "service_provider": {
                "lookup_field": "uuid",
                "view_name": "marketplace-service-provider-detail",
            },
            "url": {
                "lookup_field": "uuid",
                "view_name": "promotions-campaign-detail",
            },
        }

        protected_fields = ("service_provider",)

        protected_fields_if_campaign_has_been_started = (
            "start_date",
            "end_date",
            "discount_type",
            "discount",
            "stock",
            "months",
            "auto_apply",
            "offerings",
            "required_offerings",
        )

        read_only_fields = ("state",)

    def create(self, validated_data):
        offerings = validated_data.pop("offerings")
        required_offerings = validated_data.pop("required_offerings", [])
        campaign = super().create(validated_data)

        campaign.offerings.add(*offerings)
        campaign.required_offerings.add(*required_offerings)
        campaign.save()
        return campaign

    def update(self, instance, validated_data):
        offerings = validated_data.pop("offerings", [])
        required_offerings = validated_data.pop("required_offerings", [])
        campaign = super().update(instance, validated_data)

        if instance.state == models.Campaign.States.DRAFT:
            campaign.offerings.clear()
            campaign.offerings.add(*offerings)

            campaign.required_offerings.clear()
            campaign.required_offerings.add(*required_offerings)
            campaign.save()

        return campaign


core_serializers.register_meta_option(
    "protected_fields_if_campaign_has_been_started", CampaignSerializer
)


class NestedCampaignSerializer(CampaignSerializer):
    def get_fields(self):
        fields = super().get_fields()
        fields.pop("url")
        fields.pop("offerings")
        fields.pop("required_offerings")
        fields.pop("coupon")
        fields.pop("state")
        fields.pop("auto_apply")
        return fields


def load_promotion_campaigns(offerings, ctx):
    """The campaigns running today on each offering, each campaign rendered
    once for the page."""
    today = datetime.date.today()
    active = models.Campaign.objects.filter(
        start_date__lte=today,
        end_date__gte=today,
        state=models.Campaign.States.ACTIVE,
    )
    links = defaultdict(set)
    for campaign_id, offering_id in models.Campaign.offerings.through.objects.filter(
        offering_id__in=[offering.pk for offering in offerings],
        campaign__in=active,
    ).values_list("campaign_id", "offering_id"):
        links[offering_id].add(campaign_id)
    rendered = {}
    for campaign in active.filter(pk__in=set().union(*links.values())):
        try:
            rendered[campaign.pk] = NestedCampaignSerializer(
                instance=campaign, context=ctx.serializer_context
            ).data
        except IndexError:
            continue
    return {
        offering_id: [data for pk, data in rendered.items() if pk in campaign_ids]
        for offering_id, campaign_ids in links.items()
    }


OFFERING_PROMOTION_CAMPAIGNS = contributions.Contribution(
    key="promotions.offering_campaigns",
    load=load_promotion_campaigns,
    fields={
        "promotion_campaigns": contributions.Projection(
            contributions.ValueField(schema=NestedCampaignSerializer(many=True)),
            default=[],
        )
    },
)
