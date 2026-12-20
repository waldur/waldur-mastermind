from collections import defaultdict

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_core.core import contributions
from waldur_mastermind.marketplace.shared.fields import LazyModelSlugRelatedField

from . import models


class PartitionSummarySerializer(serializers.ModelSerializer):
    """Summary serializer for OfferingPartition used in nested context."""

    class Meta:
        model = models.OfferingPartition
        fields = (
            "uuid",
            "partition_name",
            "priority_tier",
            "qos",
            "cpu_arch",
            "gpu_arch",
        )


QOS_LIMIT_FIELDS = (
    "name",
    "description",
    "max_nodes",
    "min_nodes",
    "default_time",
    "max_time",
    "grace_time",
    "priority",
    "grp_tres",
    "max_tres_per_job",
    "max_tres_per_node",
    "max_tres_per_user",
    "min_tres_per_job",
    "max_tres_mins_per_job",
    "flags",
)


class OfferingQoSSerializer(serializers.ModelSerializer):
    """Serializer for OfferingQoS model."""

    offering_name = serializers.CharField(source="offering.name", read_only=True)
    offering = LazyModelSlugRelatedField(
        app_label="marketplace",
        model_name="Offering",
        slug_field="uuid",
    )

    class Meta:
        model = models.SlurmOfferingQoS
        fields = (
            "uuid",
            "created",
            "modified",
            "offering",
            "offering_name",
            *QOS_LIMIT_FIELDS,
        )
        read_only_fields = ("uuid", "created", "modified")


class OfferingQoSUpdateSerializer(serializers.ModelSerializer):
    """Serializer for updating OfferingQoS model."""

    qos_uuid = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.SlurmOfferingQoS.objects.all(),
        write_only=True,
    )

    class Meta:
        model = models.SlurmOfferingQoS
        fields = ("qos_uuid", *QOS_LIMIT_FIELDS)


class RemoveQoSSerializer(serializers.Serializer):
    qos_uuid = serializers.UUIDField()


class NestedQoSSerializer(serializers.ModelSerializer):
    """Nested read serializer exposing the QoS catalog on the offering payload."""

    class Meta:
        model = models.SlurmOfferingQoS
        fields = ("uuid", *QOS_LIMIT_FIELDS)


class NestedPartitionQoSSerializer(serializers.ModelSerializer):
    """Nested read serializer for a partition's QoS allow-list entries."""

    qos = serializers.SlugRelatedField(slug_field="uuid", read_only=True)
    qos_name = serializers.CharField(source="qos.name", read_only=True)

    class Meta:
        model = models.SlurmPartitionQoS
        fields = ("uuid", "qos", "qos_name", "is_default")


class PartitionQoSItemSerializer(serializers.Serializer):
    qos_uuid = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.SlurmOfferingQoS.objects.all()
    )
    is_default = serializers.BooleanField(default=False)


class SetPartitionQoSSerializer(serializers.Serializer):
    """Replace a partition's QoS allow-list (SLURM AllowQos gate)."""

    partition_uuid = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.OfferingPartition.objects.all(),
        write_only=True,
    )
    qos_options = PartitionQoSItemSerializer(many=True)

    def validate_qos_options(self, value):
        if sum(1 for item in value if item["is_default"]) > 1:
            raise serializers.ValidationError(
                _("At most one QoS option can be the default.")
            )
        return value


class NestedPartitionSerializer(serializers.ModelSerializer):
    """Nested serializer for OfferingPartition model."""

    qos_options = NestedPartitionQoSSerializer(many=True, read_only=True)

    class Meta:
        model = models.OfferingPartition
        fields = (
            "uuid",
            "partition_name",
            "cpu_arch",
            "gpu_arch",
            "cpu_bind",
            "def_cpu_per_gpu",
            "max_cpus_per_node",
            "max_cpus_per_socket",
            "def_mem_per_cpu",
            "def_mem_per_gpu",
            "def_mem_per_node",
            "max_mem_per_cpu",
            "max_mem_per_node",
            "default_time",
            "max_time",
            "grace_time",
            "max_nodes",
            "min_nodes",
            "exclusive_topo",
            "exclusive_user",
            "priority_tier",
            "qos",
            "qos_options",
            "req_resv",
        )


class OfferingPartitionUpdateSerializer(serializers.ModelSerializer):
    """Serializer for updating OfferingPartition model."""

    partition_uuid = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.OfferingPartition.objects.all(),
        write_only=True,
    )

    class Meta:
        model = models.OfferingPartition
        fields = (
            "partition_uuid",
            "partition_name",
            "cpu_arch",
            "gpu_arch",
            "cpu_bind",
            "def_cpu_per_gpu",
            "max_cpus_per_node",
            "max_cpus_per_socket",
            "def_mem_per_cpu",
            "def_mem_per_gpu",
            "def_mem_per_node",
            "max_mem_per_cpu",
            "max_mem_per_node",
            "default_time",
            "max_time",
            "grace_time",
            "max_nodes",
            "min_nodes",
            "exclusive_topo",
            "exclusive_user",
            "priority_tier",
            "qos",
            "req_resv",
        )


class OfferingPartitionSerializer(serializers.ModelSerializer):
    """Serializer for OfferingPartition model."""

    offering_name = serializers.CharField(source="offering.name", read_only=True)
    offering = LazyModelSlugRelatedField(
        app_label="marketplace",
        model_name="Offering",
        slug_field="uuid",
    )
    qos_options = NestedPartitionQoSSerializer(many=True, read_only=True)

    class Meta:
        model = models.OfferingPartition
        fields = (
            "uuid",
            "created",
            "modified",
            "offering",
            "offering_name",
            "partition_name",
            "cpu_arch",
            "gpu_arch",
            "cpu_bind",
            "def_cpu_per_gpu",
            "max_cpus_per_node",
            "max_cpus_per_socket",
            "def_mem_per_cpu",
            "def_mem_per_gpu",
            "def_mem_per_node",
            "max_mem_per_cpu",
            "max_mem_per_node",
            "default_time",
            "max_time",
            "grace_time",
            "max_nodes",
            "min_nodes",
            "exclusive_topo",
            "exclusive_user",
            "priority_tier",
            "qos",
            "qos_options",
            "req_resv",
        )
        read_only_fields = ("uuid", "created", "modified")
        extra_kwargs = {
            "url": {
                "view_name": "marketplace-offering-partition-detail",
                "lookup_field": "uuid",
            }
        }


class RemovePartitionSerializer(serializers.Serializer):
    partition_uuid = serializers.UUIDField()


def _by_offering(queryset):
    rows = defaultdict(list)
    for row in queryset:
        rows[row.offering_id].append(row)
    return dict(rows)


def load_offering_partitions(offerings, ctx):
    """The SLURM partitions of each offering, with the QoS chain each nests."""
    return _by_offering(
        models.OfferingPartition.objects.filter(
            offering_id__in=[offering.pk for offering in offerings]
        ).prefetch_related("qos_options__qos")
    )


def load_offering_qos_profiles(offerings, ctx):
    return _by_offering(
        models.SlurmOfferingQoS.objects.filter(
            offering_id__in=[offering.pk for offering in offerings]
        )
    )


# The SLURM partitions and QoS profiles of an offering, on its detail
# serializers; catalog keeps their places in Meta.fields.
OFFERING_PARTITIONS = contributions.Contribution(
    key="slurm_qos.offering_partitions",
    load=load_offering_partitions,
    fields={
        "partitions": contributions.Projection(
            NestedPartitionSerializer(many=True, read_only=True), default=[]
        )
    },
)

OFFERING_QOS_PROFILES = contributions.Contribution(
    key="slurm_qos.offering_qos_profiles",
    load=load_offering_qos_profiles,
    fields={
        "qos_profiles": contributions.Projection(
            NestedQoSSerializer(many=True, read_only=True), default=[]
        )
    },
)
