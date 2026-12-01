import django_filters
from django_filters.widgets import BooleanWidget

from waldur_core.core import filters as core_filters

from . import models


class OfferingPartitionFilter(django_filters.FilterSet):
    """Filter for OfferingPartition model."""

    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
        label="Offering UUID",
    )
    offering_name = django_filters.CharFilter(
        field_name="offering__name",
        lookup_expr="icontains",
        label="Offering name contains",
    )
    partition_name = django_filters.CharFilter(
        lookup_expr="icontains", label="Partition name contains"
    )
    qos = django_filters.CharFilter(lookup_expr="icontains", label="QoS contains")
    priority_tier = django_filters.NumberFilter(label="Priority tier")
    exclusive_user = django_filters.BooleanFilter(label="Exclusive user")
    exclusive_topo = django_filters.BooleanFilter(label="Exclusive topology")
    req_resv = django_filters.BooleanFilter(label="Requires reservation")

    # Architecture filters
    cpu_arch = django_filters.CharFilter(
        lookup_expr="icontains", label="CPU architecture"
    )
    gpu_arch = django_filters.CharFilter(
        lookup_expr="icontains", label="GPU architecture"
    )
    has_gpu = django_filters.BooleanFilter(
        method="filter_has_gpu",
        widget=BooleanWidget,
        label="Has GPU",
        help_text="Filter partitions that have GPU architecture",
    )

    # Resource limit filters
    max_cpus_per_node = django_filters.NumberFilter(label="Max CPUs per node")
    max_nodes = django_filters.NumberFilter(label="Max nodes")
    min_nodes = django_filters.NumberFilter(label="Min nodes")
    max_time = django_filters.NumberFilter(label="Max time")
    default_time = django_filters.NumberFilter(label="Default time")

    o = django_filters.OrderingFilter(
        fields=(
            ("partition_name", "partition_name"),
            ("offering__name", "offering_name"),
            ("priority_tier", "priority_tier"),
            ("max_nodes", "max_nodes"),
            ("max_time", "max_time"),
            ("created", "created"),
            ("modified", "modified"),
        ),
        field_labels={
            "partition_name": "Partition Name",
            "offering_name": "Offering Name",
            "priority_tier": "Priority Tier",
            "max_nodes": "Max Nodes",
            "max_time": "Max Time",
            "created": "Created Date",
            "modified": "Modified Date",
        },
    )

    class Meta:
        model = models.OfferingPartition
        fields = [
            "offering_uuid",
            "offering_name",
            "partition_name",
            "cpu_arch",
            "gpu_arch",
            "qos",
            "priority_tier",
            "exclusive_user",
            "exclusive_topo",
            "req_resv",
        ]

    def filter_has_gpu(self, queryset, name, value):
        """Filter partitions that have GPU architecture."""
        if value:
            return queryset.exclude(gpu_arch="")
        return queryset.filter(gpu_arch="")
