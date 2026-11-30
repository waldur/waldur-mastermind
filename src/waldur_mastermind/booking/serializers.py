import copy

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from waldur_core.structure.managers import get_connected_customers
from waldur_mastermind.booking import models as booking_models
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.resources import serializers as resources_serializers


class BookingSlotSerializer(serializers.ModelSerializer):
    class Meta:
        model = booking_models.BookingSlot
        fields = ("start", "end", "backend_id")


class BookingResourceSerializer(resources_serializers.ResourceSerializer):
    created_by = serializers.HyperlinkedRelatedField(
        view_name="user-detail",
        source="creation_order.created_by",
        lookup_field="uuid",
        read_only=True,
    )
    created_by_username = serializers.ReadOnlyField(
        source="creation_order.created_by.username"
    )
    created_by_full_name = serializers.ReadOnlyField(
        source="creation_order.created_by.full_name"
    )
    consumer_reviewed_by = serializers.HyperlinkedRelatedField(
        view_name="user-detail",
        source="creation_order.consumer_reviewed_by",
        lookup_field="uuid",
        read_only=True,
    )
    consumer_reviewed_by_username = serializers.ReadOnlyField(
        source="creation_order.consumer_reviewed_by.username"
    )
    consumer_reviewed_by_full_name = serializers.ReadOnlyField(
        source="creation_order.consumer_reviewed_by.full_name"
    )
    description = serializers.SerializerMethodField()
    slots = serializers.SerializerMethodField()

    class Meta(resources_serializers.ResourceSerializer.Meta):
        view_name = "booking-resource-detail"
        fields = resources_serializers.ResourceSerializer.Meta.fields + (
            "url",
            "created_by",
            "created_by_username",
            "created_by_full_name",
            "consumer_reviewed_by",
            "consumer_reviewed_by_username",
            "consumer_reviewed_by_full_name",
            "description",
            "slots",
        )
        extra_kwargs = copy.copy(
            resources_serializers.ResourceSerializer.Meta.extra_kwargs
        )
        extra_kwargs["url"] = {"lookup_field": "uuid", "read_only": True}

    def get_description(self, resource) -> str:
        return resource.attributes.get("description", "")

    @extend_schema_field(BookingSlotSerializer(many=True))
    def get_slots(self, resource):
        slots = booking_models.BookingSlot.objects.filter(resource=resource).order_by(
            "start"
        )
        return BookingSlotSerializer(instance=slots, many=True).data


class BookingSerializer(serializers.Serializer):
    created_by_full_name = serializers.SerializerMethodField()
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()

    def get_created_by_full_name(self, booking) -> str | None:
        order = booking.order

        if not order:
            return None

        user_customers = get_connected_customers(self.context["request"].user)
        creator_customers = get_connected_customers(order.created_by)

        if user_customers.intersection(creator_customers):
            return order.created_by.full_name


class OfferingSerializer(catalog_serializers.PublicOfferingDetailsSerializer):
    class Meta(catalog_serializers.PublicOfferingDetailsSerializer.Meta):
        view_name = "booking-offering-detail"


class BookingOrderUUIDSerializer(serializers.Serializer):
    order_uuid = serializers.UUIDField()
