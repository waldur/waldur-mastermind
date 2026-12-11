"""OpenStack instance reports for support staff.

They are served under ``/api/marketplace-stats/`` next to the marketplace's
own statistics, by a viewset of this app registered on that prefix: the
marketplace does not know OpenStack, and the routes, operation ids and schema
components stay those clients already use.
"""

from typing import Any

import django_filters
from django.db.models import Count, OuterRef, Subquery, Sum
from django.db.models.functions import Coalesce
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import permissions as rf_permissions
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from waldur_core.core import filters as core_filters
from waldur_core.core import permissions as core_permissions
from waldur_core.core.enums import CoreStates
from waldur_core.core.pagination import LinkHeaderPagination
from waldur_core.core.serializers import EmptySerializer
from waldur_openstack import models as openstack_models


class OpenStackInstanceReportFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    flavor_name = django_filters.CharFilter(lookup_expr="icontains")
    image_name = django_filters.CharFilter(lookup_expr="icontains")
    hypervisor_hostname = django_filters.CharFilter(lookup_expr="icontains")

    runtime_state = django_filters.CharFilter()
    availability_zone_name = django_filters.CharFilter(
        field_name="availability_zone__name",
    )

    cores_min = django_filters.NumberFilter(field_name="cores", lookup_expr="gte")
    cores_max = django_filters.NumberFilter(field_name="cores", lookup_expr="lte")
    ram_min = django_filters.NumberFilter(field_name="ram", lookup_expr="gte")
    ram_max = django_filters.NumberFilter(field_name="ram", lookup_expr="lte")
    disk_min = django_filters.NumberFilter(field_name="disk", lookup_expr="gte")
    disk_max = django_filters.NumberFilter(field_name="disk", lookup_expr="lte")

    service_settings_uuid = django_filters.UUIDFilter(
        field_name="service_settings__uuid",
    )
    customer_uuid = django_filters.UUIDFilter(
        field_name="project__customer__uuid",
    )
    project_uuid = django_filters.UUIDFilter(
        field_name="project__uuid",
    )
    tenant_uuid = django_filters.UUIDFilter(
        field_name="tenant__uuid",
    )

    state = core_filters.MappedMultipleChoiceFilter(
        choices=CoreStates.choices,
        distinct=False,
    )

    o = django_filters.OrderingFilter(
        fields=(
            ("name", "name"),
            ("cores", "cores"),
            ("ram", "ram"),
            ("disk", "disk"),
            ("created", "created"),
            ("runtime_state", "runtime_state"),
            ("flavor_name", "flavor_name"),
            ("hypervisor_hostname", "hypervisor_hostname"),
            ("project__customer__name", "customer_name"),
            ("project__name", "project_name"),
            ("service_settings__name", "cluster_name"),
            ("start_time", "start_time"),
        ),
    )

    class Meta:
        model = openstack_models.Instance
        fields = []


def get_instance_report_queryset(request):
    queryset = (
        openstack_models.Instance.objects.all()
        .select_related(
            "service_settings",
            "project__customer",
            "tenant",
            "availability_zone",
        )
        .prefetch_related("ports__floating_ips", "volumes")
    )

    filterset = OpenStackInstanceReportFilter(request.query_params, queryset=queryset)
    return filterset.qs


def build_instance_report_rows(instances) -> list[dict[str, Any]]:
    data = []
    for instance in instances:
        volumes = instance.volumes.all()
        ports = instance.ports.all()
        floating_ips = []
        internal_ips = set()
        for port in ports:
            for fip in port.floating_ips.all():
                floating_ips.append(fip)
            if port.fixed_ips:
                for fixed_ip in port.fixed_ips:
                    ip_address = (
                        fixed_ip.get("ip_address")
                        if isinstance(fixed_ip, dict)
                        else None
                    )
                    if ip_address:
                        internal_ips.add(ip_address)

        data.append(
            {
                "uuid": instance.uuid,
                "name": instance.name,
                "created": instance.created,
                "cores": instance.cores,
                "ram": instance.ram,
                "disk": instance.disk,
                "flavor_name": instance.flavor_name,
                "flavor_disk": instance.flavor_disk,
                "image_name": instance.image_name,
                "hypervisor_hostname": instance.hypervisor_hostname,
                "runtime_state": instance.runtime_state,
                "state": instance.get_state_display(),
                "availability_zone_name": (
                    instance.availability_zone.name
                    if instance.availability_zone
                    else None
                ),
                "start_time": instance.start_time,
                "service_settings_uuid": instance.service_settings.uuid,
                "service_settings_name": instance.service_settings.name,
                "tenant_uuid": instance.tenant.uuid if instance.tenant else None,
                "tenant_name": instance.tenant.name if instance.tenant else "",
                "project_uuid": instance.project.uuid,
                "project_name": instance.project.name,
                "customer_uuid": instance.project.customer.uuid,
                "customer_name": instance.project.customer.name,
                "customer_abbreviation": instance.project.customer.abbreviation,
                "volume_count": len(volumes),
                "total_volume_size_mb": sum(v.size for v in volumes),
                "floating_ip_count": len(floating_ips),
                "port_count": len(ports),
                "internal_ips": sorted(internal_ips),
                "external_ips": sorted(
                    {fip.address for fip in floating_ips if fip.address}
                ),
            }
        )
    return data


def aggregate_instance_report(request, mapping: dict[str, Any]) -> list[dict[str, Any]]:
    key_field = mapping["key_field"]
    label_field = mapping.get("label_field")

    queryset = openstack_models.Instance.objects.all()
    filterset = OpenStackInstanceReportFilter(request.query_params, queryset=queryset)
    queryset = filterset.qs

    group_fields = [key_field]
    if label_field:
        group_fields.append(label_field)

    # Use per-instance subqueries for volume size and floating IP count,
    # then aggregate the subquery results per group. This avoids both
    # cross-join inflation and the N+1 of per-group queries.
    volume_size_subquery = (
        openstack_models.Volume.objects.filter(instance=OuterRef("pk"))
        .order_by()
        .values("instance")
        .annotate(total=Sum("size"))
        .values("total")
    )
    floating_ip_subquery = (
        openstack_models.FloatingIP.objects.filter(port__instance=OuterRef("pk"))
        .order_by()
        .values("port__instance")
        .annotate(total=Count("id"))
        .values("total")
    )

    annotated_qs = queryset.annotate(
        _vol_size=Coalesce(Subquery(volume_size_subquery), 0),
        _fip_count=Coalesce(Subquery(floating_ip_subquery), 0),
    )

    aggregated = (
        annotated_qs.values(*group_fields)
        .annotate(
            instance_count=Count("id"),
            total_cores=Sum("cores"),
            total_ram_mb=Sum("ram"),
            total_disk_mb=Sum("disk"),
            total_volume_size_mb=Sum("_vol_size"),
            total_floating_ips=Sum("_fip_count"),
        )
        .order_by("-instance_count")
    )

    data = []
    for row in aggregated:
        key = row[key_field]
        label = row.get(label_field, key) if label_field else key
        data.append(
            {
                "group_key": str(key) if key is not None else "",
                "group_label": str(label) if label is not None else "",
                "instance_count": row["instance_count"],
                "total_cores": row["total_cores"],
                "total_ram_mb": row["total_ram_mb"],
                "total_disk_mb": row["total_disk_mb"],
                "total_volume_size_mb": row["total_volume_size_mb"],
                "total_floating_ips": row["total_floating_ips"],
            }
        )
    return data


class OpenStackInstanceReportSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(help_text="Instance UUID")
    name = serializers.CharField(help_text="Instance name")
    created = serializers.DateTimeField(help_text="Creation timestamp")
    cores = serializers.IntegerField(help_text="Number of vCPUs")
    ram = serializers.IntegerField(help_text="RAM in MiB")
    disk = serializers.IntegerField(help_text="Root disk in MiB")
    flavor_name = serializers.CharField(help_text="Flavor name")
    flavor_disk = serializers.IntegerField(help_text="Flavor disk in MiB")
    image_name = serializers.CharField(help_text="Image name")
    hypervisor_hostname = serializers.CharField(help_text="Hypervisor hostname")
    runtime_state = serializers.CharField(
        help_text="Runtime state (e.g. ACTIVE, SHUTOFF)"
    )
    state = serializers.CharField(help_text="Provisioning state")
    availability_zone_name = serializers.CharField(
        allow_null=True, help_text="Availability zone name"
    )
    start_time = serializers.DateTimeField(
        allow_null=True, help_text="Last start time of the VM"
    )
    service_settings_uuid = serializers.UUIDField(help_text="Cluster UUID")
    service_settings_name = serializers.CharField(help_text="Cluster name")
    tenant_uuid = serializers.UUIDField(help_text="Tenant UUID")
    tenant_name = serializers.CharField(help_text="Tenant name")
    project_uuid = serializers.UUIDField(help_text="Project UUID")
    project_name = serializers.CharField(help_text="Project name")
    customer_uuid = serializers.UUIDField(help_text="Customer UUID")
    customer_name = serializers.CharField(help_text="Customer name")
    customer_abbreviation = serializers.CharField(help_text="Customer abbreviation")
    volume_count = serializers.IntegerField(help_text="Number of attached volumes")
    total_volume_size_mb = serializers.IntegerField(
        help_text="Total attached volume size in MiB"
    )
    floating_ip_count = serializers.IntegerField(help_text="Number of floating IPs")
    port_count = serializers.IntegerField(help_text="Number of ports")
    internal_ips = serializers.ListField(
        child=serializers.CharField(), help_text="List of internal IP addresses"
    )
    external_ips = serializers.ListField(
        child=serializers.CharField(), help_text="List of external IP addresses"
    )


class OpenStackInstanceAggregateSerializer(serializers.Serializer):
    group_key = serializers.CharField(help_text="Group key value")
    group_label = serializers.CharField(help_text="Human-readable group label")
    instance_count = serializers.IntegerField(help_text="Number of instances")
    total_cores = serializers.IntegerField(help_text="Total vCPUs")
    total_ram_mb = serializers.IntegerField(help_text="Total RAM in MiB")
    total_disk_mb = serializers.IntegerField(help_text="Total disk in MiB")
    total_volume_size_mb = serializers.IntegerField(
        help_text="Total attached volume size in MiB"
    )
    total_floating_ips = serializers.IntegerField(
        help_text="Total number of floating IPs"
    )


class OpenStackInstanceReportViewSet(viewsets.GenericViewSet):
    filter_backends = []
    permission_classes = [rf_permissions.IsAuthenticated, core_permissions.IsSupport]
    serializer_class = EmptySerializer

    def get_queryset(self):
        return openstack_models.Instance.objects.none()

    @extend_schema(
        summary="List all OpenStack instances with infrastructure details.",
        description="Returns a paginated flat list of all OpenStack instances across all clusters. "
        "Staff and support users can filter by infrastructure properties.",
        parameters=[
            OpenApiParameter(
                "name",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by instance name (case-insensitive partial match).",
            ),
            OpenApiParameter(
                "flavor_name",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by flavor name (case-insensitive partial match).",
            ),
            OpenApiParameter(
                "image_name",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by image name (case-insensitive partial match).",
            ),
            OpenApiParameter(
                "hypervisor_hostname",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by hypervisor hostname (case-insensitive partial match).",
            ),
            OpenApiParameter(
                "runtime_state",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by runtime state (e.g. ACTIVE, SHUTOFF).",
            ),
            OpenApiParameter(
                "availability_zone_name",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by availability zone name.",
            ),
            OpenApiParameter(
                "cores_min",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Minimum number of vCPUs.",
            ),
            OpenApiParameter(
                "cores_max",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Maximum number of vCPUs.",
            ),
            OpenApiParameter(
                "ram_min",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Minimum RAM in MiB.",
            ),
            OpenApiParameter(
                "ram_max",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Maximum RAM in MiB.",
            ),
            OpenApiParameter(
                "disk_min",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Minimum disk in MiB.",
            ),
            OpenApiParameter(
                "disk_max",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Maximum disk in MiB.",
            ),
            OpenApiParameter(
                "service_settings_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter by cluster (service settings) UUID.",
                extensions={"x-waldur-operation-id": "service_settings_retrieve"},
            ),
            OpenApiParameter(
                "customer_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter by customer UUID.",
                extensions={"x-waldur-operation-id": "customers_retrieve"},
            ),
            OpenApiParameter(
                "project_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter by project UUID.",
                extensions={"x-waldur-operation-id": "projects_retrieve"},
            ),
            OpenApiParameter(
                "tenant_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter by tenant UUID.",
                extensions={"x-waldur-operation-id": "openstack_tenants_retrieve"},
            ),
            OpenApiParameter(
                "state",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by provisioning state (e.g. OK, ERRED). Supports multiple values.",
            ),
            OpenApiParameter(
                "o",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Ordering field. Prefix with - for descending. "
                "Options: name, cores, ram, disk, created, runtime_state, "
                "flavor_name, hypervisor_hostname, customer_name, project_name, "
                "cluster_name, start_time.",
            ),
            OpenApiParameter(
                "page",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Page number.",
            ),
            OpenApiParameter(
                "page_size",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Number of results per page (max 300).",
            ),
        ],
        responses={200: OpenStackInstanceReportSerializer(many=True)},
    )
    @action(detail=False, methods=["get"])
    def openstack_instances(self, request):
        queryset = get_instance_report_queryset(request)
        paginator = LinkHeaderPagination()
        page = paginator.paginate_queryset(queryset, request)
        instances = page if page is not None else queryset

        data = build_instance_report_rows(instances)
        serializer = OpenStackInstanceReportSerializer(data, many=True)
        if page is not None:
            return paginator.get_paginated_response(serializer.data)
        return Response(serializer.data, status=status.HTTP_200_OK)

    OPENSTACK_INSTANCE_GROUP_BY_MAPPING = {
        "hypervisor_hostname": {
            "key_field": "hypervisor_hostname",
        },
        "flavor_name": {
            "key_field": "flavor_name",
        },
        "image_name": {
            "key_field": "image_name",
        },
        "availability_zone": {
            "key_field": "availability_zone__name",
        },
        "service_settings": {
            "key_field": "service_settings__uuid",
            "label_field": "service_settings__name",
        },
        "customer": {
            "key_field": "project__customer__uuid",
            "label_field": "project__customer__name",
        },
        "runtime_state": {
            "key_field": "runtime_state",
        },
    }

    @extend_schema(
        summary="Aggregate OpenStack instances by a dimension.",
        description="Returns aggregated metrics (count, cores, RAM, disk) grouped by the specified dimension.",
        parameters=[
            OpenApiParameter(
                "group_by",
                type=str,
                location=OpenApiParameter.QUERY,
                required=True,
                enum=list(OPENSTACK_INSTANCE_GROUP_BY_MAPPING.keys()),
                description="Dimension to group by.",
            ),
            OpenApiParameter(
                "name",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by instance name (case-insensitive partial match).",
            ),
            OpenApiParameter(
                "flavor_name",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by flavor name (case-insensitive partial match).",
            ),
            OpenApiParameter(
                "image_name",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by image name (case-insensitive partial match).",
            ),
            OpenApiParameter(
                "hypervisor_hostname",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by hypervisor hostname (case-insensitive partial match).",
            ),
            OpenApiParameter(
                "runtime_state",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by runtime state (e.g. ACTIVE, SHUTOFF).",
            ),
            OpenApiParameter(
                "service_settings_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter by cluster (service settings) UUID.",
                extensions={"x-waldur-operation-id": "service_settings_retrieve"},
            ),
            OpenApiParameter(
                "customer_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter by customer UUID.",
                extensions={"x-waldur-operation-id": "customers_retrieve"},
            ),
            OpenApiParameter(
                "project_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter by project UUID.",
                extensions={"x-waldur-operation-id": "projects_retrieve"},
            ),
            OpenApiParameter(
                "tenant_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter by tenant UUID.",
                extensions={"x-waldur-operation-id": "openstack_tenants_retrieve"},
            ),
            OpenApiParameter(
                "state",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by provisioning state (e.g. OK, ERRED).",
            ),
        ],
        responses={200: OpenStackInstanceAggregateSerializer(many=True)},
    )
    @action(detail=False, methods=["get"])
    def openstack_instances_aggregate(self, request):
        group_by = request.query_params.get("group_by")
        if not group_by or group_by not in self.OPENSTACK_INSTANCE_GROUP_BY_MAPPING:
            raise ValidationError(
                {
                    "group_by": f"This parameter is required. Valid values: "
                    f"{', '.join(sorted(self.OPENSTACK_INSTANCE_GROUP_BY_MAPPING.keys()))}"
                }
            )

        mapping = self.OPENSTACK_INSTANCE_GROUP_BY_MAPPING[group_by]
        data = aggregate_instance_report(request, mapping)
        serializer = OpenStackInstanceAggregateSerializer(data, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)
