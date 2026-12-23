"""The sites of a Kubernetes option, as the order form shows them.

Served on the public offerings prefix, where clients have always found it:
``/api/marketplace-public-offerings/{uuid}/k8s_sites/``. The viewset has only
this action, so the prefix's own routes stay catalog's.
"""

from typing import cast

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework import viewsets as rf_viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from waldur_core.core import access
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.managers import OfferingQuerySet
from waldur_mastermind.marketplace_k8s import serializers as k8s_serializers
from waldur_mastermind.marketplace_k8s import sites as k8s_sites
from waldur_mastermind.marketplace_k8s.constants import K8S_CLUSTER_CONFIG_FIELD_TYPE


class K8sSitesViewSet(rf_viewsets.GenericViewSet):
    queryset = catalog_models.Offering.objects.all()
    lookup_field = "uuid"
    permission_classes = []
    # Looks the offering up as the public offerings' retrieve does.
    access_filtered_actions = ("k8s_sites",)
    pat_public_catalog = True

    @access.shows(OfferingQuerySet.ORDERING_AVAILABILITY)
    def get_queryset(self):
        queryset = cast(OfferingQuerySet, self.queryset)
        return queryset.filter_by_ordering_availability_for_user(self.request.user)

    @extend_schema(
        summary="List the sites and common flavors of a Kubernetes option",
        description="For a k8s_cluster_config order option whose provider "
        "fixed the OpenStack sites (infrastructure_mode provider_fixed): the "
        "sites of a topology, in order, and the flavors every site has under "
        "one name with the same vCPUs and RAM. Each flavor lists every site's "
        "own flavor UUID. Works for any caller who can see the offering, "
        "whether or not they can see the OpenStack offerings.",
        parameters=[k8s_serializers.K8sSitesQuerySerializer],
        responses={200: k8s_serializers.K8sSitesSerializer},
    )
    @action(detail=True, methods=["get"], filter_backends=[], pagination_class=None)
    def k8s_sites(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        query = k8s_serializers.K8sSitesQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        name = query.validated_data["option"]
        topology = query.validated_data["topology"]
        # An order option, or a resource option of the same type.
        option = ((offering.options or {}).get("options") or {}).get(name)
        if not option or option.get("type") != K8S_CLUSTER_CONFIG_FIELD_TYPE:
            option = ((offering.resource_options or {}).get("options") or {}).get(name)
        if not option or option.get("type") != K8S_CLUSTER_CONFIG_FIELD_TYPE:
            raise ValidationError(
                {"option": _("Not a Kubernetes cluster option of this offering.")}
            )
        default_configs = option.get("default_configs") or {}
        if not k8s_sites.is_provider_fixed(default_configs):
            raise ValidationError(
                {"option": _("The customer picks the sites of this option.")}
            )
        if topology not in k8s_sites.allowed_topologies(default_configs):
            raise ValidationError(
                {"topology": _("This option does not offer this topology.")}
            )
        sites = k8s_sites.get_sites(default_configs, topology, offering.customer)
        if not sites:
            raise ValidationError(
                {"topology": _("The provider has not set the sites of this topology.")}
            )
        return Response(
            k8s_serializers.K8sSitesSerializer(
                {
                    "sites": [
                        {"uuid": site.uuid.hex, "name": site.name} for site in sites
                    ],
                    "flavors": k8s_sites.common_flavors(sites),
                }
            ).data,
            status=status.HTTP_200_OK,
        )
