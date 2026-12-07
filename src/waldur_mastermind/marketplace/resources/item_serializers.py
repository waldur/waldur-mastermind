"""The base of the resource and order serializers: an offering, its plan, limits
and attributes, validated together.
"""

from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers

from waldur_core.core import serializers as core_serializers
from waldur_mastermind.common.serializers import get_submitted_secrets, validate_options
from waldur_mastermind.marketplace import model_lists
from waldur_mastermind.marketplace.catalog import limits as catalog_limits
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog.fields import PublicPlanField
from waldur_mastermind.marketplace.catalog.options import network_options
from waldur_mastermind.marketplace.enums import OfferingStates
from waldur_mastermind.marketplace.resources import limits as resources_limits


def validate_plan(plan: catalog_models.Plan):
    """ "
    Ensure that maximum amount of resources with current plan is not reached yet.
    """
    if not plan.is_active:
        raise rf_exceptions.ValidationError(
            {"plan": _("Plan is not available because limit has been reached.")}
        )


class BaseItemSerializer(
    core_serializers.RestrictedSerializerMixin,
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    plan = PublicPlanField(
        lookup_field="uuid",
        lookup_url_kwarg="plan_uuid",
        view_name="marketplace-public-offering-plan-detail",
        queryset=catalog_models.Plan.objects.all(),
        required=False,
    )

    class Meta:
        fields = (
            "offering",
            "offering_name",
            "offering_uuid",
            "offering_description",
            "offering_image",
            "offering_thumbnail",
            "offering_type",
            "offering_shared",
            "offering_billable",
            "offering_plugin_options",
            "provider_name",
            "provider_uuid",
            "provider_slug",
            "provider_description",
            "category_title",
            "category_uuid",
            "category_icon",
            "plan",
            "plan_unit",
            "plan_name",
            "plan_uuid",
            "plan_description",
            "attributes",
            "limits",
            "uuid",
            "created",
            "modified",
        )
        related_paths = {
            "offering": (
                "name",
                "uuid",
                "description",
                "image",
                "thumbnail",
                "type",
                "shared",
                "billable",
                "plugin_options",
            ),
            "plan": ("unit", "uuid", "name", "description"),
        }
        protected_fields = ("offering",)
        extra_kwargs = {
            "offering": {
                "lookup_field": "uuid",
                "view_name": "marketplace-public-offering-detail",
            },
        }

    provider_name = serializers.ReadOnlyField(source="offering.customer.name")
    provider_uuid = serializers.UUIDField(
        read_only=True, source="offering.customer.uuid"
    )
    provider_slug = serializers.ReadOnlyField(
        read_only=True, source="offering.customer.slug"
    )
    provider_description = serializers.ReadOnlyField(
        source="offering.customer.description"
    )
    category_title = serializers.ReadOnlyField(source="offering.category.title")
    category_icon = serializers.ImageField(
        source="offering.category.icon", read_only=True
    )
    category_uuid = serializers.UUIDField(
        read_only=True, source="offering.category.uuid"
    )
    offering_thumbnail = serializers.ImageField(
        source="offering.thumbnail", read_only=True
    )
    offering_image = serializers.ImageField(source="offering.image", read_only=True)

    def validate_offering(self, offering):
        if not offering.state == OfferingStates.ACTIVE:
            raise rf_exceptions.ValidationError(_("Offering is not available."))
        return offering

    def validate(self, attrs):
        offering = attrs.get("offering")
        plan = attrs.get("plan")

        if not offering:
            if not self.instance:
                raise rf_exceptions.ValidationError(
                    {"offering": _("This field is required.")}
                )
            offering = self.instance.offering

        if plan:
            if plan.offering != offering:
                raise rf_exceptions.ValidationError(
                    {"plan": _("This plan is not available for selected offering.")}
                )

            validate_plan(plan)

        if offering.options:
            attributes = validate_options(
                model_lists.selection_options(
                    offering, offering.options.get("options", {})
                ),
                attrs.get("attributes"),
            )
            model_lists.validate_selection(offering, attributes)
            # Pre-shared keys sent with the values: stored encrypted against
            # the order's resource once it exists, never in its attributes.
            self._option_secrets = get_submitted_secrets(
                offering.options.get("options", {}), attrs.get("attributes")
            )
            if "attributes" in attrs:
                attrs["attributes"] = attributes
            limits = catalog_limits.apply_derived_limits(
                attrs.get("limits"), offering, attributes, plan=plan
            )
            if limits is not attrs.get("limits"):
                attrs["limits"] = limits
        if "attributes" in attrs:
            attrs["attributes"] = network_options.strip_secrets(
                offering, attrs["attributes"]
            )

        limits = attrs.get("limits")
        if limits:
            if offering.parent:
                parent_component_types = set(
                    offering.parent.components.values_list("type", flat=True)
                )
                limits = {
                    k: v for k, v in limits.items() if k not in parent_component_types
                }
                attrs["limits"] = limits
            if limits:
                resources_limits.validate_limits(
                    limits, offering, is_creation=True, plan=attrs.get("plan")
                )
        return attrs

    def get_fields(self):
        fields = super().get_fields()
        method = self.context["view"].request.method

        if method == "GET" and "attributes" in fields:
            fields["attributes"] = serializers.JSONField(
                read_only=True, source="safe_attributes"
            )

        return fields
