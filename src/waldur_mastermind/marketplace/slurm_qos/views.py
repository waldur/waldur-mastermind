from typing import TYPE_CHECKING

from django.db import transaction
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from waldur_core.core.utils import request_object
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import permission_factory
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.slurm_qos import models as slurm_qos_models
from waldur_mastermind.marketplace.slurm_qos import serializers as slurm_qos_serializers

if TYPE_CHECKING:
    # What the mixin below is mixed into.
    _ViewSetHost = GenericViewSet
else:
    _ViewSetHost = object


class ProviderOfferingSlurmQosMixin(_ViewSetHost):
    """SLURM partitions and QoS of a provider offering.

    Its actions are served under /api/marketplace-provider-offerings/: the
    composition root, waldur_mastermind.marketplace.provider_offerings, mixes
    it into ProviderOfferingViewSet, so the offering is looked up, and its
    visibility applied, as for every other action there.
    """

    @extend_schema(
        summary="Add a partition to an offering",
        description="Adds a new partition configuration to an offering.",
        request=slurm_qos_serializers.OfferingPartitionSerializer,
        responses={201: slurm_qos_serializers.OfferingPartitionSerializer},
    )
    @action(detail=True, methods=["post"])
    def add_partition(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        data = request_object(request).copy()
        data["offering"] = offering.uuid.hex
        serializer = slurm_qos_serializers.OfferingPartitionSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save()

        return Response(
            {"uuid": instance.uuid},
            status=status.HTTP_201_CREATED,
        )

    add_partition_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    add_partition_serializer_class = slurm_qos_serializers.OfferingPartitionSerializer

    @extend_schema(
        summary="Update a partition of an offering",
        description="Updates the configuration of an existing partition associated with an offering.",
        request=slurm_qos_serializers.OfferingPartitionUpdateSerializer,
        responses={200: slurm_qos_serializers.OfferingPartitionSerializer},
    )
    @action(
        detail=True,
        methods=["patch"],
    )
    def update_partition(self, request, uuid=None):
        offering = self.get_object()
        partition_uuid = request_object(request).get("partition_uuid")
        try:
            partition = slurm_qos_models.OfferingPartition.objects.get(
                uuid=partition_uuid, offering=offering
            )
        except slurm_qos_models.OfferingPartition.DoesNotExist:
            return Response(
                {"error": "Partition not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        serializer = slurm_qos_serializers.OfferingPartitionUpdateSerializer(
            partition, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        updated_partition = serializer.save()
        response_serializer = slurm_qos_serializers.OfferingPartitionSerializer(
            updated_partition, context=self.get_serializer_context()
        )
        return Response(response_serializer.data)

    update_partition_serializer_class = (
        slurm_qos_serializers.OfferingPartitionUpdateSerializer
    )

    update_partition_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    @extend_schema(
        summary="Remove a partition from an offering",
        description="Removes a partition configuration from an offering.",
        request=slurm_qos_serializers.RemovePartitionSerializer,
        responses={204: None},
    )
    @action(
        detail=True,
        methods=["post"],
    )
    def remove_partition(self, request, uuid=None):
        offering = self.get_object()
        serializer = slurm_qos_serializers.RemovePartitionSerializer(
            data=request_object(request)
        )
        serializer.is_valid(raise_exception=True)
        partition_uuid = serializer.validated_data["partition_uuid"]
        try:
            partition = slurm_qos_models.OfferingPartition.objects.get(
                uuid=partition_uuid, offering=offering
            )
        except slurm_qos_models.OfferingPartition.DoesNotExist:
            return Response(
                {"error": "Partition not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        partition.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    remove_partition_serializer_class = slurm_qos_serializers.RemovePartitionSerializer

    remove_partition_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    @extend_schema(
        summary="Add a QoS profile to an offering",
        description="Adds a new Quality of Service profile to an offering.",
        request=slurm_qos_serializers.OfferingQoSSerializer,
        responses={201: slurm_qos_serializers.OfferingQoSSerializer},
    )
    @action(detail=True, methods=["post"])
    def add_qos(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        data = request_object(request).copy()
        data["offering"] = offering.uuid.hex
        serializer = slurm_qos_serializers.OfferingQoSSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save()
        return Response(
            {"uuid": instance.uuid},
            status=status.HTTP_201_CREATED,
        )

    add_qos_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    add_qos_serializer_class = slurm_qos_serializers.OfferingQoSSerializer

    @extend_schema(
        summary="Update a QoS profile of an offering",
        description="Updates an existing Quality of Service profile of an offering.",
        request=slurm_qos_serializers.OfferingQoSUpdateSerializer,
        responses={200: slurm_qos_serializers.OfferingQoSSerializer},
    )
    @action(detail=True, methods=["patch"])
    def update_qos(self, request, uuid=None):
        offering = self.get_object()
        qos_uuid = request_object(request).get("qos_uuid")
        try:
            qos = slurm_qos_models.SlurmOfferingQoS.objects.get(
                uuid=qos_uuid, offering=offering
            )
        except slurm_qos_models.SlurmOfferingQoS.DoesNotExist:
            return Response(
                {"error": "QoS profile not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        serializer = slurm_qos_serializers.OfferingQoSUpdateSerializer(
            qos, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        updated_qos = serializer.save()
        response_serializer = slurm_qos_serializers.OfferingQoSSerializer(
            updated_qos, context=self.get_serializer_context()
        )
        return Response(response_serializer.data)

    update_qos_serializer_class = slurm_qos_serializers.OfferingQoSUpdateSerializer

    update_qos_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    @extend_schema(
        summary="Remove a QoS profile from an offering",
        description="Removes a Quality of Service profile from an offering.",
        request=slurm_qos_serializers.RemoveQoSSerializer,
        responses={204: None},
    )
    @action(detail=True, methods=["post"])
    def remove_qos(self, request, uuid=None):
        offering = self.get_object()
        serializer = slurm_qos_serializers.RemoveQoSSerializer(
            data=request_object(request)
        )
        serializer.is_valid(raise_exception=True)
        qos_uuid = serializer.validated_data["qos_uuid"]
        try:
            qos = slurm_qos_models.SlurmOfferingQoS.objects.get(
                uuid=qos_uuid, offering=offering
            )
        except slurm_qos_models.SlurmOfferingQoS.DoesNotExist:
            return Response(
                {"error": "QoS profile not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        qos.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    remove_qos_serializer_class = slurm_qos_serializers.RemoveQoSSerializer

    remove_qos_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    @extend_schema(
        summary="Set the QoS allow-list of a partition",
        description="Replaces the QoS allow-list (SLURM AllowQos gate) of a "
        "partition. An empty list permits all of the offering's QoS.",
        request=slurm_qos_serializers.SetPartitionQoSSerializer,
        responses={200: slurm_qos_serializers.OfferingPartitionSerializer},
    )
    @action(detail=True, methods=["post"])
    def set_partition_qos(self, request, uuid=None):
        offering = self.get_object()
        serializer = slurm_qos_serializers.SetPartitionQoSSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        partition = serializer.validated_data["partition_uuid"]
        qos_options = serializer.validated_data["qos_options"]
        if partition.offering_id != offering.id:
            return Response(
                {"error": "Partition does not belong to this offering"},
                status=status.HTTP_404_NOT_FOUND,
            )
        for item in qos_options:
            if item["qos_uuid"].offering_id != offering.id:
                return Response(
                    {"error": "QoS profile does not belong to this offering"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        with transaction.atomic():
            partition.qos_options.all().delete()
            for item in qos_options:
                slurm_qos_models.SlurmPartitionQoS.objects.create(
                    partition=partition,
                    qos=item["qos_uuid"],
                    is_default=item["is_default"],
                )
        response_serializer = slurm_qos_serializers.OfferingPartitionSerializer(
            partition, context=self.get_serializer_context()
        )
        return Response(response_serializer.data)

    set_partition_qos_serializer_class = slurm_qos_serializers.SetPartitionQoSSerializer

    set_partition_qos_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
