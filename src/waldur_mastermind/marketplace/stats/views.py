"""Marketplace statistics and reporting endpoints (``/api/marketplace-stats/``).

Support-only, read-only aggregates over catalog, resources, orders, usage and
users. Nothing in marketplace depends on this package.
"""

import copy
import datetime
import logging
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.db.models import CharField, Count, F, Func, Max, Q
from django.db.models.aggregates import Sum
from django.db.models.functions import Coalesce, Lower, Trim, TruncDate, TruncMonth
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_page
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import exceptions as rf_exceptions
from rest_framework import permissions as rf_permissions
from rest_framework import status
from rest_framework import viewsets as rf_viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from waldur_core.configuration import config
from waldur_core.core import models as core_models
from waldur_core.core import permissions as core_permissions
from waldur_core.core.mixins import EagerLoadMixin
from waldur_core.core.pagination import LinkHeaderPagination
from waldur_core.core.serializers import EmptySerializer
from waldur_core.logging import models as logging_models
from waldur_core.logging.enums import EventType
from waldur_core.quotas.models import QuotaUsage
from waldur_core.structure import models as structure_models
from waldur_core.structure.utils import get_identity_provider_name
from waldur_core.users.affiliations import parse_affiliation
from waldur_mastermind.marketplace import billing_mode, hooks
from waldur_mastermind.marketplace import enums as marketplace_enums
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import (
    provider_consumer_queries as resources_provider_consumer_queries,
)
from waldur_mastermind.marketplace.stats import serializers as stats_serializers
from waldur_mastermind.marketplace.usage import models as usage_models

logger = logging.getLogger(__name__)


class StatsViewSet(EagerLoadMixin, rf_viewsets.GenericViewSet):
    filter_backends = []
    permission_classes = [rf_permissions.IsAuthenticated, core_permissions.IsSupport]
    serializer_class = EmptySerializer

    def get_queryset(self):
        return resources_models.Resource.objects.none()

    @extend_schema(
        responses=stats_serializers.MarketplaceCustomerStatsSerializer(many=True),
        description="Return project count per organization.",
    )
    @action(detail=False, methods=["get"])
    def organization_project_count(self, request, *args, **kwargs):
        data = structure_models.Project.available_objects.values(
            "customer__abbreviation", "customer__name", "customer__uuid"
        ).annotate(count=Count("customer__uuid"))
        serializer = stats_serializers.MarketplaceCustomerStatsSerializer(
            data, many=True
        )
        return Response(status=status.HTTP_200_OK, data=serializer.data)

    @extend_schema(
        description="Return user count per nationality.",
        responses=stats_serializers.UserNationalityStatsSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def user_nationality(self, request):
        stats = (
            core_models.User.objects.values("nationality")
            .annotate(count=Count("nationality"))
            .order_by("-count")
        )
        serializer = stats_serializers.UserNationalityStatsSerializer(stats, many=True)
        return Response(status=status.HTTP_200_OK, data=serializer.data)

    @extend_schema(
        description="Return user count per residence country.",
        responses=stats_serializers.UserResidenceCountryStatsSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def user_residence_country(self, request):
        stats = (
            core_models.User.objects.values("country_of_residence")
            .annotate(count=Count("country_of_residence"))
            .order_by("-count")
        )
        serializer = stats_serializers.UserResidenceCountryStatsSerializer(
            stats, many=True
        )
        return Response(status=status.HTTP_200_OK, data=serializer.data)

    @extend_schema(
        description="Return project creation counts grouped by month.",
        responses=stats_serializers.ProjectCreationTrendSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def project_creation_trend(self, request):
        monthly_counts = (
            structure_models.Project.available_objects.annotate(
                month=TruncMonth("created")
            )
            .values("month")
            .annotate(count=Count("id"))
            .order_by("month")
        )
        data = [
            {
                "month": item["month"].strftime("%Y-%m")
                if item["month"]
                else "unknown",
                "count": item["count"],
            }
            for item in monthly_counts
        ]
        serializer = stats_serializers.ProjectCreationTrendSerializer(data, many=True)
        return Response(status=status.HTTP_200_OK, data=serializer.data)

    @extend_schema(
        description="Return resource creation counts grouped by month.",
        responses=stats_serializers.ProjectCreationTrendSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def resource_creation_trend(self, request):
        monthly_counts = (
            resources_models.Resource.objects.annotate(month=TruncMonth("created"))
            .values("month")
            .annotate(count=Count("id"))
            .order_by("month")
        )
        data = [
            {
                "month": item["month"].strftime("%Y-%m")
                if item["month"]
                else "unknown",
                "count": item["count"],
            }
            for item in monthly_counts
        ]
        serializer = stats_serializers.ProjectCreationTrendSerializer(data, many=True)
        return Response(status=status.HTTP_200_OK, data=serializer.data)

    @extend_schema(
        description="Return top service providers by number of active resources.",
        parameters=[
            OpenApiParameter(
                name="limit",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Number of top providers to return. Default is 5.",
            ),
        ],
        responses=stats_serializers.TopServiceProviderByResourcesSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def top_service_providers_by_resources(self, request):
        try:
            limit = int(request.query_params.get("limit", 5))
        except ValueError:
            limit = 5
        result = (
            self.get_active_resources()
            .values(
                customer_uuid=F("offering__customer__uuid"),
                customer_name=F("offering__customer__name"),
            )
            .annotate(
                resources_count=Count("id"),
                projects_count=Count("project_id", distinct=True),
            )
            .order_by("-resources_count")[:limit]
        )
        serializer = stats_serializers.TopServiceProviderByResourcesSerializer(
            result, many=True
        )
        return Response(status=status.HTTP_200_OK, data=serializer.data)

    @extend_schema(
        description="Retrieve statistics about the number of offerings, grouped by category and service provider.",
        responses=stats_serializers.OfferingStatsCounterSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def offerings_counter_stats(self, request):
        excluded_states = (
            OfferingStates.ARCHIVED,
            OfferingStates.DRAFT,
        )
        try:
            offerings_stats = (
                catalog_models.Offering.objects.select_related("category", "customer")
                .exclude(state__in=excluded_states)
                .values(
                    category_uuid=F("category__uuid"),
                    category_title=F("category__title"),
                    service_provider_name=F("customer__name"),
                    service_provider_uuid=F("customer__uuid"),
                )
                .annotate(count=Count("uuid", distinct=True))
            )
            serialized_data = stats_serializers.OfferingStatsCounterSerializer(
                offerings_stats, many=True
            ).data

            return Response(
                serialized_data,
                status=status.HTTP_200_OK,
            )
        except catalog_models.Offering.DoesNotExist as e:
            logger.error(f"Offerings not found: {str(e)}")
            return Response(
                {"error": "Offerings not found"}, status=status.HTTP_404_NOT_FOUND
            )
        except Exception as e:
            logger.error(f"Unexpected error fetching offering stats: {str(e)}")
            return Response(
                {"error": "An unexpected error occurred"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    @extend_schema(
        description="Return resource count per organization.",
        responses=stats_serializers.MarketplaceCustomerStatsSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def organization_resource_count(self, request, *args, **kwargs):
        data = (
            resources_models.Resource.objects.filter(state=ResourceStates.OK)
            .values(
                "project__customer__abbreviation",
                "project__customer__name",
                "project__customer__uuid",
            )
            .annotate(count=Count("project__customer__uuid"))
        )
        serializer = stats_serializers.MarketplaceCustomerStatsSerializer(
            data, many=True
        )
        return Response(status=status.HTTP_200_OK, data=serializer.data)

    @extend_schema(
        description="Return count of customer members.",
        request=None,
        responses=stats_serializers.CustomerMemberCountSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def customer_member_count(self, request, *args, **kwargs):
        # Pre-compute customer IDs that have active resources (single query)
        customers_with_resources = set(
            resources_models.Resource.objects.filter(
                state__in=(ResourceStates.OK, ResourceStates.UPDATING),
            )
            .values_list("project__customer_id", flat=True)
            .distinct()
        )

        # Pre-aggregate user counts per customer (single query with GROUP BY)
        customer_ct = ContentType.objects.get_for_model(structure_models.Customer)
        user_counts = dict(
            QuotaUsage.objects.filter(
                content_type=customer_ct,
                name="nc_user_count",
            )
            .values("object_id")
            .annotate(total=Sum("delta"))
            .values_list("object_id", "total")
        )

        # Simple query for customers without correlated subqueries
        customers = structure_models.Customer.objects.values(
            "id", "uuid", "name", "abbreviation"
        )

        # Combine results in Python (very fast for reasonable customer counts)
        result = [
            {
                "uuid": c["uuid"],
                "name": c["name"],
                "abbreviation": c["abbreviation"],
                "count": user_counts.get(c["id"]),
                "has_resources": c["id"] in customers_with_resources,
            }
            for c in customers
        ]

        return Response(result)

    @extend_schema(
        description="Return resources limits per offering.",
        responses=stats_serializers.ResourcesLimitsSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def resources_limits(self, request, *args, **kwargs):
        data = []
        for resource in (
            resources_models.Resource.objects.filter(state=ResourceStates.OK)
            .exclude(limits={})
            .values("offering__uuid", "limits")
        ):
            limits = resource["limits"]

            for name, value in limits.items():
                if value > 0:
                    try:
                        prev = next(
                            filter(
                                lambda x: (
                                    x["offering_uuid"] == resource["offering__uuid"]
                                    and x["name"] == name
                                ),
                                data,
                            )
                        )
                    except StopIteration:
                        prev = None

                    if not prev:
                        data.append(
                            {
                                "offering_uuid": resource["offering__uuid"],
                                "name": name,
                                "value": value,
                            }
                        )
                    else:
                        prev["value"] += value

        return Response(
            self._expand_result_with_information_of_organization_groups(data),
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description="Return component usages for current month.",
        responses=stats_serializers.ComponentUsagesStatsSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def component_usages(self, request, *args, **kwargs):
        now = timezone.now()
        data = (
            usage_models.ComponentUsage.objects.filter(
                billing_period__year=now.year, billing_period__month=now.month
            )
            .values("resource__offering__uuid", "component__type")
            .annotate(usage=Sum("usage"))
        )
        serializer = stats_serializers.ComponentUsagesStatsSerializer(data, many=True)
        return Response(
            self._expand_result_with_information_of_organization_groups(
                serializer.data
            ),
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description="Return component usages per project.",
        responses=stats_serializers.ComponentUsagesPerProjectSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def component_usages_per_project(self, request, *args, **kwargs):
        now = timezone.now()
        data = (
            usage_models.ComponentUsage.objects.filter(
                billing_period__year=now.year, billing_period__month=now.month
            )
            .annotate(
                project_uuid=F("resource__project__uuid"),
                component_type=F("component__type"),
            )
            .values("project_uuid", "component_type")
            .annotate(usage=Sum("usage"))
        )
        return Response(
            data,
            status=status.HTTP_200_OK,
        )

    # cache for 1 hour
    @method_decorator(cache_page(60 * 60))
    @extend_schema(
        description="Return component usages per month.",
        responses=stats_serializers.ComponentUsagesPerMonthStatsSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def component_usages_per_month(self, request, *args, **kwargs):
        start, end = catalog_utils.get_start_and_end_dates_from_request(self.request)
        usages = usage_models.ComponentUsage.objects.filter(
            billing_period__gte=start, billing_period__lte=end
        )

        data = usages.values(
            "resource__offering__uuid",
            "component__type",
            "billing_period__year",
            "billing_period__month",
        ).annotate(usage=Sum("usage"))
        serializer = stats_serializers.ComponentUsagesPerMonthStatsSerializer(
            data, many=True
        )
        return Response(
            self._expand_result_with_information_of_organization_groups(
                serializer.data
            ),
            status=status.HTTP_200_OK,
        )

    @staticmethod
    def _expand_result_with_information_of_organization_groups(result):
        data_with_organization_groups = []

        # Collect all offering UUIDs and prefetch offerings with related data in bulk
        offering_uuids = {record["offering_uuid"] for record in result}
        offerings = (
            catalog_models.Offering.objects.filter(uuid__in=offering_uuids)
            .select_related("customer")
            .prefetch_related("organization_groups")
        )
        # Use string keys to handle both UUID objects and string UUIDs from serializers
        offerings_by_uuid = {str(o.uuid): o for o in offerings}

        for record in result:
            offering = offerings_by_uuid.get(str(record["offering_uuid"]))
            if not offering:
                continue
            record["offering_country"] = offering.country or offering.customer.country
            organization_groups = offering.organization_groups.all()

            if not organization_groups:
                new_data = copy.copy(record)
                new_data["organization_group_name"] = ""
                new_data["organization_group_uuid"] = ""
                data_with_organization_groups.append(new_data)
            else:
                for organization_group in organization_groups:
                    new_data = copy.copy(record)
                    new_data["organization_group_name"] = organization_group.name
                    new_data["organization_group_uuid"] = organization_group.uuid.hex
                    data_with_organization_groups.append(new_data)

        return data_with_organization_groups

    @extend_schema(
        description="Count users of service providers.",
        responses=stats_serializers.CountUsersOfServiceProvidersSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def count_users_of_service_providers(self, request, *args, **kwargs):
        result = []
        for sp in catalog_models.ServiceProvider.objects.all().prefetch_related(
            "customer__organization_groups"
        ):
            for group in sp.customer.organization_groups.all():
                # Get base user IDs from projects, we filter users by ToS consent for sp offerings
                user_ids = (
                    resources_provider_consumer_queries.get_service_provider_user_ids(
                        self.request.user, sp
                    )
                )

                sp_offerings = catalog_models.Offering.objects.filter(
                    customer=sp.customer
                )
                if config.ENFORCE_USER_CONSENT_FOR_OFFERINGS:
                    consented_user_ids = (
                        catalog_models.UserOfferingConsent.objects.filter(
                            offering__in=sp_offerings,
                            revocation_date__isnull=True,
                        )
                        .values_list("user_id", flat=True)
                        .distinct()
                    )
                    final_user_ids = set(user_ids) & set(consented_user_ids)
                else:
                    final_user_ids = user_ids

                data = {
                    "count": len(final_user_ids),
                    "customer_organization_group_uuid": group.uuid.hex,
                    "customer_organization_group_name": group.name,
                }
                data.update(self._get_service_provider_info(sp))
                result.append(data)

        return Response(result, status=status.HTTP_200_OK)

    @extend_schema(
        description="Count projects of service providers.",
        responses=stats_serializers.CountProjectsOfServiceProvidersSerializer(
            many=True
        ),
    )
    @action(detail=False, methods=["get"])
    def count_projects_of_service_providers(self, request, *args, **kwargs):
        result = []

        for sp in catalog_models.ServiceProvider.objects.all().prefetch_related(
            "customer__organization_groups"
        ):
            for group in sp.customer.organization_groups.all():
                data = {
                    "count": resources_provider_consumer_queries.get_service_provider_project_ids(
                        sp
                    ).count(),
                    "customer_organization_group_uuid": group.uuid.hex,
                    "customer_organization_group_name": group.name,
                }
                data.update(self._get_service_provider_info(sp))
                result.append(data)
        return Response(result, status=status.HTTP_200_OK)

    @extend_schema(
        description="Count projects of service providers grouped by OECD.",
        responses=stats_serializers.CountProjectsOfServiceProvidersGroupedByOecdSerializer(
            many=True
        ),
    )
    @action(detail=False, methods=["get"])
    def count_projects_of_service_providers_grouped_by_oecd(
        self, request, *args, **kwargs
    ):
        result = []

        for sp in catalog_models.ServiceProvider.objects.all().prefetch_related(
            "customer__organization_groups"
        ):
            for group in sp.customer.organization_groups.all():
                project_ids = resources_provider_consumer_queries.get_service_provider_project_ids(
                    sp
                )
                projects = (
                    structure_models.Project.available_objects.filter(
                        id__in=project_ids
                    )
                    .values("oecd_fos_2007_code")
                    .annotate(count=Count("id"))
                )

                for p in projects:
                    data = {
                        "count": p["count"],
                        "oecd_fos_2007_code": p["oecd_fos_2007_code"],
                        "customer_organization_group_uuid": group.uuid.hex,
                        "customer_organization_group_name": group.name,
                    }
                    data.update(self._get_service_provider_info(sp))
                    result.append(data)

        return Response(
            self._expand_result_with_oecd_name(result), status=status.HTTP_200_OK
        )

    def _projects_usages_grouped_by_field(self, field_name):
        results = {}

        for project in structure_models.Project.objects.all():
            field_value = str(getattr(project, field_name))
            if field_value in results:
                results[field_value]["projects_ids"].append(project.id)
            else:
                results[field_value] = {
                    "projects_ids": [project.id],
                }

        now = timezone.now()

        for key, result in results.items():
            ids = result.pop("projects_ids")
            usages = (
                usage_models.ComponentUsage.objects.filter(
                    billing_period__year=now.year,
                    billing_period__month=now.month,
                    resource__project__id__in=ids,
                )
                .values("component__type")
                .annotate(usage=Sum("usage"))
            )

            for usage in usages:
                result[usage["component__type"]] = usage["usage"]

        return results

    @extend_schema(
        description="Group project usages by OECD code.",
        responses=stats_serializers.ProjectsUsagesGroupedByOecdSerializer,
    )
    @action(detail=False, methods=["get"])
    def projects_usages_grouped_by_oecd(self, request, *args, **kwargs):
        data = self._replace_keys_from_oecd_code_to_oecd_name(
            self._projects_usages_grouped_by_field("oecd_fos_2007_code")
        )
        return Response(
            {"usages": data},
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description="Group project usages by industry flag.",
        responses=stats_serializers.ProjectsUsagesGroupedByIndustryFlagSerializer,
    )
    @action(detail=False, methods=["get"])
    def projects_usages_grouped_by_industry_flag(self, request, *args, **kwargs):
        data = self._projects_usages_grouped_by_field("is_industry")
        return Response(
            {"usages": data},
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description="Return user count grouped by authentication method.",
        responses=stats_serializers.UserAuthMethodCountSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def user_auth_method_count(self, request, *args, **kwargs):
        users = (
            core_models.User.objects.all()
            .values("registration_method")
            .annotate(count=Count("id"))
        )
        data = []
        for user in users:
            method = user["registration_method"]
            label = get_identity_provider_name(method)
            data.append({"method": label, "count": user["count"]})

        return Response(data, status=status.HTTP_200_OK)

    @extend_schema(
        description="Return user count grouped by identity source.",
        responses=stats_serializers.UserIdentitySourceCountSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def user_identity_source_count(self, request, *args, **kwargs):
        users = (
            core_models.User.objects.all()
            .values("identity_source")
            .annotate(count=Count("id"))
        )
        data = [
            {"identity_source": user["identity_source"], "count": user["count"]}
            for user in users
        ]
        return Response(data, status=status.HTTP_200_OK)

    @extend_schema(
        description="Return user count grouped by organization.",
        responses=stats_serializers.UserOrganizationCountSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def user_organization_count(self, request, *args, **kwargs):
        users = (
            core_models.User.objects.exclude(organization="")
            .values("organization")
            .annotate(count=Count("id"))
        )
        data = [
            {"organization": user["organization"], "count": user["count"]}
            for user in users
        ]
        return Response(data, status=status.HTTP_200_OK)

    @extend_schema(
        description="Return user count grouped by affiliation.",
        responses=stats_serializers.UserAffiliationCountSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def user_affiliation_count(self, request, *args, **kwargs):
        query_set = self._get_affiliation_count_queryset()
        return Response(query_set, status=status.HTTP_200_OK)

    @extend_schema(
        description=(
            "Paginated affiliation rows with parsed organization, country, "
            "category and identifier fields. Drives the affiliation details "
            "table; the unparsed aggregate counts remain available via "
            "user_affiliation_count."
        ),
        parameters=[
            OpenApiParameter(
                name="country",
                type=str,
                location=OpenApiParameter.QUERY,
                description="ISO country code (case-insensitive).",
            ),
            OpenApiParameter(
                name="category",
                type=str,
                location=OpenApiParameter.QUERY,
                description=(
                    "One of: home-organization, personal-identifier, "
                    "organization-type, user-status, eduperson, other."
                ),
            ),
            OpenApiParameter(
                name="organization",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Exact organization domain match.",
            ),
            OpenApiParameter(
                name="search",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Substring match against raw URN or organization.",
            ),
            OpenApiParameter(
                name="o",
                type=str,
                location=OpenApiParameter.QUERY,
                description=(
                    "Ordering field; prefix with - for descending. "
                    "Allowed: count, organization, country, category, affiliation. "
                    "Defaults to -count."
                ),
            ),
        ],
        responses=stats_serializers.UserAffiliationDetailSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def user_affiliation_details(self, request, *args, **kwargs):
        rows = [
            self._build_affiliation_row(item)
            for item in self._get_affiliation_count_queryset()
        ]
        rows = self._filter_affiliation_rows(rows, request.query_params)
        rows = self._order_affiliation_rows(rows, request.query_params.get("o"))
        page = self.paginate_queryset(rows)
        serializer = stats_serializers.UserAffiliationDetailSerializer(page, many=True)
        return self.get_paginated_response(serializer.data)

    user_affiliation_details_permissions = [core_permissions.IsSupport]

    @staticmethod
    def _get_affiliation_count_queryset():
        class JsonbArrayElementsText(Func):
            """Custom function to call PostgreSQL jsonb_array_elements_text."""

            function = "jsonb_array_elements_text"
            output_field = CharField()

        return (
            core_models.User.objects.annotate(
                affiliation=JsonbArrayElementsText(
                    F("affiliations"), output_field=CharField()
                )
            )
            .values("affiliation")
            .annotate(count=Count("id"))
            .order_by("-count")
        )

    @staticmethod
    def _build_affiliation_row(item: dict) -> dict:
        parsed = parse_affiliation(item["affiliation"])
        return {
            "affiliation": parsed.raw,
            "organization": parsed.organization,
            "country": parsed.country,
            "category": parsed.category,
            "identifier": parsed.identifier,
            "count": item["count"],
        }

    @staticmethod
    def _filter_affiliation_rows(rows: list[dict], params) -> list[dict]:
        country = (params.get("country") or "").lower() or None
        category = (params.get("category") or "").lower() or None
        organization = params.get("organization") or None
        search = (params.get("search") or "").lower() or None

        def keep(row: dict) -> bool:
            if country and (row["country"] or "").lower() != country:
                return False
            if category and row["category"] != category:
                return False
            if organization and row["organization"] != organization:
                return False
            if search:
                haystack = (row["affiliation"] or "").lower()
                org = (row["organization"] or "").lower()
                if search not in haystack and search not in org:
                    return False
            return True

        return [row for row in rows if keep(row)]

    @staticmethod
    def _order_affiliation_rows(rows: list[dict], ordering: str | None) -> list[dict]:
        allowed = {"count", "organization", "country", "category", "affiliation"}
        field = (ordering or "-count").strip()
        reverse = field.startswith("-")
        key = field.lstrip("-")
        if key not in allowed:
            key, reverse = "count", True

        def sort_key(row: dict):
            value = row.get(key)
            # Secondary key on the raw URN keeps page boundaries deterministic
            # when many rows share the same primary value.
            return (value is None, value or "", row["affiliation"])

        return sorted(rows, key=sort_key, reverse=reverse)

    @extend_schema(
        description="Return user count grouped by organization type (SCHAC URN).",
        responses=stats_serializers.UserOrganizationTypeCountSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def user_organization_type_count(self, request, *args, **kwargs):
        users = (
            core_models.User.objects.exclude(organization_type="")
            .values("organization_type")
            .annotate(count=Count("id"))
            .order_by("-count")
        )
        data = [
            {
                "organization_type": user["organization_type"],
                "count": user["count"],
            }
            for user in users
        ]
        return Response(data, status=status.HTTP_200_OK)

    user_organization_type_count_permissions = [core_permissions.IsSupport]

    @extend_schema(
        description="Return user count grouped by job title.",
        responses=stats_serializers.UserJobTitleCountSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def user_job_title_count(self, request, *args, **kwargs):
        users = (
            core_models.User.objects.exclude(job_title="")
            .annotate(normalized_job_title=Trim(Lower("job_title")))
            .values("normalized_job_title")
            .annotate(count=Count("id"))
            .order_by("-count")
        )
        data = [
            {
                "job_title": user["normalized_job_title"],
                "count": user["count"],
            }
            for user in users
        ]
        return Response(data, status=status.HTTP_200_OK)

    user_job_title_count_permissions = [core_permissions.IsSupport]

    @extend_schema(
        description="Get resource provisioning statistics.",
        parameters=[
            OpenApiParameter(
                name="last_minutes",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Filter by last N minutes. Default is 60.",
            ),
        ],
        responses=stats_serializers.ResourceProvisioningStatsSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def resource_provisioning_stats(self, request, *args, **kwargs):
        try:
            last_minutes = int(request.query_params.get("last_minutes", 60))
        except ValueError:
            raise rf_exceptions.ValidationError("last_minutes must be an integer.")
        cutoff = timezone.now() - datetime.timedelta(minutes=last_minutes)

        # Get completed orders in the time window
        completed_orders = orders_models.Order.objects.filter(
            type=OrderTypes.CREATE,
            state__in=(OrderStates.DONE, OrderStates.ERRED),
            completed_at__gte=cutoff,
        ).select_related("offering", "offering__customer")

        # Get in-progress orders (no time filter, or maybe apply cutoff to created?)
        # For "in progress count", we usually want current snapshot.
        in_progress_orders = orders_models.Order.objects.filter(
            type=OrderTypes.CREATE,
            state__in=marketplace_enums.OrderStates.PENDING_STATES,
        ).select_related("offering", "offering__customer")

        stats = {}

        # Process completed orders
        completed_order_ids = [order.id for order in completed_orders]
        order_ct = ContentType.objects.get_for_model(orders_models.Order)

        feeds = logging_models.Feed.objects.filter(
            content_type=order_ct,
            object_id__in=completed_order_ids,
            event__event_type=EventType.MARKETPLACE_ORDER_APPROVED,
        ).select_related("event")

        order_executing_starts = {feed.object_id: feed.event.created for feed in feeds}

        def get_or_create_entry(offering):
            if offering.uuid not in stats:
                stats[offering.uuid] = {
                    "offering_uuid": offering.uuid,
                    "offering_name": offering.name,
                    "service_provider_uuid": offering.customer.uuid,
                    "service_provider_name": offering.customer.name,
                    "provisioning_count": 0,
                    "provisioning_success_count": 0,
                    "provisioning_error_count": 0,
                    "provisioning_in_progress_count": 0,
                    "total_provisioning_duration": 0.0,
                    "total_pending_duration": 0.0,
                    "duration_count": 0,
                }
            return stats[offering.uuid]

        for order in completed_orders:
            entry = get_or_create_entry(order.offering)
            entry["provisioning_count"] += 1
            if order.state == OrderStates.DONE:
                entry["provisioning_success_count"] += 1
            else:
                entry["provisioning_error_count"] += 1

            start_executing = order_executing_starts.get(order.id)
            if not start_executing:
                if not order.consumer_reviewed_at and not order.provider_reviewed_at:
                    start_executing = order.created
                else:
                    start_executing = (
                        order.provider_reviewed_at
                        or order.consumer_reviewed_at
                        or order.created
                    )

            if start_executing:
                pending_duration = (start_executing - order.created).total_seconds()
                completed_at = order.completed_at or timezone.now()
                provisioning_duration = (completed_at - start_executing).total_seconds()

                entry["total_pending_duration"] += max(0, pending_duration)
                entry["total_provisioning_duration"] += max(0, provisioning_duration)
                entry["duration_count"] += 1

        # Process in-progress orders
        for order in in_progress_orders:
            entry = get_or_create_entry(order.offering)
            entry["provisioning_in_progress_count"] += 1

        results = []
        for entry in stats.values():
            count = entry["duration_count"]
            entry["avg_provisioning_duration"] = (
                entry["total_provisioning_duration"] / count if count else 0
            )
            entry["avg_pending_duration"] = (
                entry["total_pending_duration"] / count if count else 0
            )
            entry["provisioning_success_rate"] = (
                entry["provisioning_success_count"] / entry["provisioning_count"]
                if entry["provisioning_count"]
                else 0
            )

            entry.pop("total_provisioning_duration")
            entry.pop("total_pending_duration")
            entry.pop("duration_count")
            results.append(entry)

        serializer = stats_serializers.ResourceProvisioningStatsSerializer(
            results, many=True
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    def _projects_limits_grouped_by_field(self, field_name):
        results = {}

        # Single query: join Resource → Project to avoid consecutive DB queries
        resources = (
            resources_models.Resource.objects.filter(state=ResourceStates.OK)
            .exclude(limits={})
            .values(f"project__{field_name}", "limits")
        )

        for resource in resources:
            field_value = str(resource[f"project__{field_name}"])
            if field_value not in results:
                results[field_value] = {}

            for name, value in resource["limits"].items():
                if value > 0:
                    if name in results[field_value]:
                        results[field_value][name] += value
                    else:
                        results[field_value][name] = value

        return results

    @extend_schema(
        description="Group project limits by OECD code.",
        responses=stats_serializers.ProjectsLimitsGroupedByOecdSerializer,
    )
    @action(detail=False, methods=["get"])
    def projects_limits_grouped_by_oecd(self, request, *args, **kwargs):
        data = self._replace_keys_from_oecd_code_to_oecd_name(
            self._projects_limits_grouped_by_field("oecd_fos_2007_code")
        )
        return Response(
            {"limits": data},
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description="Group project limits by industry flag.",
        responses=stats_serializers.ProjectsLimitsGroupedByIndustryFlagSerializer,
    )
    @action(detail=False, methods=["get"])
    def projects_limits_grouped_by_industry_flag(self, request, *args, **kwargs):
        data = self._projects_limits_grouped_by_field("is_industry")
        return Response(
            {"limits": data},
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description="Total cost of active resources per offering.",
        responses=stats_serializers.OfferingCostSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def total_cost_of_active_resources_per_offering(self, request, *args, **kwargs):
        start, end = catalog_utils.get_start_and_end_dates_from_request(self.request)
        queryset = hooks.get_total_cost_of_active_resources_per_offering(start, end)

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = stats_serializers.OfferingCostSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = stats_serializers.OfferingCostSerializer(queryset, many=True)

        return Response(
            serializer.data,
            status=status.HTTP_200_OK,
        )

    @staticmethod
    def _get_service_provider_info(service_provider):
        customer = service_provider.customer
        # organization_groups = customer.organization_groups.all()
        return {
            "service_provider_uuid": service_provider.uuid.hex,
            "customer_uuid": customer.uuid.hex,
            "customer_name": customer.name,
            # "customer_organization_groups": [
            #     {"uuid": group.uuid.hex, "name": group.name}
            #     for group in organization_groups
            # ],
        }

    @staticmethod
    def _expand_result_with_oecd_name(data):
        if not hasattr(data, "__iter__"):
            return data

        for d in data:
            if not isinstance(d, dict):
                return data

            if "oecd_fos_2007_code" in d.keys():
                name = [
                    c[1]
                    for c in structure_models.Project.OECD_FOS_2007_CODES
                    if c[0] == d["oecd_fos_2007_code"]
                ]
                if name:
                    d["oecd_fos_2007_name"] = name[0]
                else:
                    d["oecd_fos_2007_name"] = ""

        return data

    @staticmethod
    def _replace_keys_from_oecd_code_to_oecd_name(data):
        if not isinstance(data, dict):
            return data

        results = {}
        for code, value in data.items():
            name = [
                c[1]
                for c in structure_models.Project.OECD_FOS_2007_CODES
                if c[0] == code
            ]
            if name:
                results[f"{code} {str(name[0])}"] = value
            else:
                results[code] = value

        return results

    @extend_schema(
        description="Count unique users connected with active resources of service provider.",
        responses=stats_serializers.CountUniqueUsersConnectedWithActiveResourcesOfServiceProviderSerializer(
            many=True
        ),
    )
    @action(detail=False, methods=["get"])
    def count_unique_users_connected_with_active_resources_of_service_provider(
        self, request, *args, **kwargs
    ):
        raw_query = """
            SELECT "customer_uuid", "customer_name", COUNT("user_id") AS "count_users"
            FROM
                (SELECT DISTINCT
                    CUSTOMERS."uuid" AS "customer_uuid",
                    CUSTOMERS."name" AS "customer_name",
                    ROLES."user_id" AS "user_id"
                FROM (
                        SELECT *
                        FROM "marketplace_resource"
                        WHERE "marketplace_resource"."state" IN (%s, %s, %s)
                     ) RESOURCES
                    INNER JOIN "marketplace_offering" OFFERINGS
                        ON (RESOURCES."offering_id" = OFFERINGS."id")
                    INNER JOIN "structure_customer" CUSTOMERS
                        ON (OFFERINGS."customer_id" = CUSTOMERS."id")
                    LEFT JOIN (
                            SELECT *
                            FROM "permissions_userrole"
                            WHERE
                                "permissions_userrole"."content_type_id" = %s
                                AND "permissions_userrole"."is_active"
                            ) ROLES
                        ON (ROLES."object_id" = RESOURCES."project_id")
                ) U0
            GROUP BY "customer_uuid", "customer_name"
        """
        ctype = ContentType.objects.get_for_model(structure_models.Project)

        with connection.cursor() as cursor:
            cursor.execute(
                raw_query,
                [
                    ResourceStates.OK,
                    ResourceStates.UPDATING,
                    ResourceStates.TERMINATING,
                    ctype.id,
                ],
            )
            result = cursor.fetchall()

        return Response(
            list(
                map(
                    lambda x: dict(
                        customer_uuid=x[0].hex, customer_name=x[1], count_users=x[2]
                    ),
                    result,
                )
            ),
            status=status.HTTP_200_OK,
        )

    def get_active_resources(self):
        return resources_models.Resource.objects.filter(
            state__in=(
                ResourceStates.OK,
                ResourceStates.UPDATING,
                ResourceStates.TERMINATING,
            )
        )

    @extend_schema(
        description="Count active resources grouped by offering.",
        responses=stats_serializers.OfferingStatsSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def count_active_resources_grouped_by_offering(self, request, *args, **kwargs):
        queryset = (
            self.get_active_resources()
            .values("offering__uuid", "offering__name", "offering__country")
            .annotate(count=Count("id"))
            .order_by("-count")
        )
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = stats_serializers.OfferingStatsSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = stats_serializers.OfferingStatsSerializer(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(
        responses=stats_serializers.OfferingCountryStatsSerializer(many=True),
        description="Count active resources grouped by offering country.",
    )
    @action(detail=False, methods=["get"])
    def count_active_resources_grouped_by_offering_country(
        self, request, *args, **kwargs
    ):
        result = (
            self.get_active_resources()
            .values("offering__country")
            .annotate(count=Count("id"))
            .order_by()
        )

        return Response(
            stats_serializers.OfferingCountryStatsSerializer(result, many=True).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        responses=stats_serializers.CountStatsSerializer(many=True),
        description="Count active resources grouped by organization group.",
    )
    @action(detail=False, methods=["get"])
    def count_active_resources_grouped_by_organization_group(
        self, request, *args, **kwargs
    ):
        # Single grouped aggregate instead of one COUNT query per organization
        # group (was an N+1). Groups without active resources are naturally
        # excluded because they produce no rows.
        grouped = (
            self.get_active_resources()
            .filter(offering__customer__organization_groups__isnull=False)
            .values(
                "offering__customer__organization_groups__uuid",
                "offering__customer__organization_groups__name",
            )
            .annotate(count=Count("id"))
            .order_by()
        )

        results = [
            {
                "organization_group_uuid": row[
                    "offering__customer__organization_groups__uuid"
                ].hex,
                "organization_group_name": row[
                    "offering__customer__organization_groups__name"
                ],
                "count": row["count"],
            }
            for row in grouped
        ]

        serialized_results = stats_serializers.CountStatsSerializer(
            results, many=True
        ).data

        return Response(
            serialized_results,
            status=status.HTTP_200_OK,
        )

    def _get_count_projects_with_active_resources_grouped_by_provider_and_field(
        self, grouped_field
    ):
        return (
            structure_models.Project.objects.filter(is_removed=False)
            .filter(
                resource__state__in=(
                    ResourceStates.OK,
                    ResourceStates.UPDATING,
                    ResourceStates.TERMINATING,
                )
            )
            .values(
                "resource__offering__customer__name",
                "resource__offering__customer__abbreviation",
                "resource__offering__customer__uuid",
                grouped_field,
            )
            .annotate(count=Count("id"))
            .order_by("resource__offering__customer__name")
        )

    @extend_schema(
        responses=stats_serializers.CustomerOecdCodeStatsSerializer(many=True),
        description="Count projects grouped by provider and OECD code",
    )
    @action(detail=False, methods=["get"])
    def count_projects_grouped_by_provider_and_oecd(self, request, *args, **kwargs):
        result = self._get_count_projects_with_active_resources_grouped_by_provider_and_field(
            "oecd_fos_2007_code"
        )
        result = self._expand_result_with_oecd_name(result)
        return Response(
            stats_serializers.CustomerOecdCodeStatsSerializer(result, many=True).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        responses=stats_serializers.CustomerIndustryFlagStatsSerializer(many=True),
        description="Count projects grouped by provider and industry flag",
    )
    @action(detail=False, methods=["get"])
    def count_projects_grouped_by_provider_and_industry_flag(
        self, request, *args, **kwargs
    ):
        result = self._get_count_projects_with_active_resources_grouped_by_provider_and_field(
            "is_industry"
        )
        return Response(
            stats_serializers.CustomerIndustryFlagStatsSerializer(
                result, many=True
            ).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description="Return summary statistics for offering costs.",
        responses=stats_serializers.OfferingCostsSummarySerializer,
    )
    @action(detail=False, methods=["get"])
    def offering_costs_summary(self, request, *args, **kwargs):
        """Return aggregated offering costs summary."""

        # Aggregate cost data directly in the database
        result = (
            resources_models.Resource.objects.filter(
                state__in=(
                    ResourceStates.OK,
                    ResourceStates.UPDATING,
                )
            )
            .values("offering__uuid")
            .annotate(cost=Sum("cost"))
            .aggregate(
                total_cost=Coalesce(Sum("cost"), Decimal("0")),
                offering_count=Count("offering__uuid", distinct=True),
            )
        )

        total_cost = result["total_cost"] or Decimal("0")
        offering_count = result["offering_count"] or 0
        average_cost = (
            total_cost / offering_count if offering_count > 0 else Decimal("0")
        )

        data = {
            "total_cost": total_cost,
            "offering_count": offering_count,
            "average_cost": average_cost,
        }

        return Response(
            stats_serializers.OfferingCostsSummarySerializer(data).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description="Return summary statistics for resource geographic distribution.",
        responses=stats_serializers.ResourcesGeographySummarySerializer,
    )
    @action(detail=False, methods=["get"])
    def resources_geography_summary(self, request, *args, **kwargs):
        """Return aggregated resource geography summary."""
        active_resources = self.get_active_resources()

        total_resources = active_resources.count()

        # Count distinct countries
        countries_count = (
            active_resources.exclude(offering__country="")
            .values("offering__country")
            .distinct()
            .count()
        )

        # Count distinct organization groups
        # Get customer IDs that have active resources via their offerings
        customer_ids_with_resources = active_resources.values_list(
            "offering__customer_id", flat=True
        ).distinct()
        org_groups_count = (
            structure_models.OrganizationGroup.objects.filter(
                customers__id__in=customer_ids_with_resources
            )
            .distinct()
            .count()
        )

        # Count distinct offerings with resources
        offerings_count = (
            active_resources.order_by().values("offering__uuid").distinct().count()
        )

        data = {
            "total_resources": total_resources,
            "countries_count": countries_count,
            "org_groups_count": org_groups_count,
            "offerings_count": offerings_count,
        }

        return Response(
            stats_serializers.ResourcesGeographySummarySerializer(data).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description="Return summary statistics for customer members.",
        responses=stats_serializers.CustomerMemberSummarySerializer,
    )
    @action(detail=False, methods=["get"])
    def customer_member_summary(self, request, *args, **kwargs):
        """Return aggregated customer member summary."""
        # Pre-compute customer IDs that have active resources
        customers_with_resources = set(
            resources_models.Resource.objects.filter(
                state__in=(ResourceStates.OK, ResourceStates.UPDATING),
            )
            .values_list("project__customer_id", flat=True)
            .distinct()
        )

        # Pre-aggregate user counts per customer
        customer_ct = ContentType.objects.get_for_model(structure_models.Customer)
        user_counts = dict(
            QuotaUsage.objects.filter(
                content_type=customer_ct,
                name="nc_user_count",
            )
            .values("object_id")
            .annotate(total=Sum("delta"))
            .values_list("object_id", "total")
        )

        # Get all customer IDs
        customer_ids = structure_models.Customer.objects.values_list("id", flat=True)

        total_organizations = len(customer_ids)
        total_members = sum(user_counts.get(cid, 0) or 0 for cid in customer_ids)
        organizations_with_resources = len(customers_with_resources)
        average_members_per_org = (
            round(total_members / total_organizations) if total_organizations > 0 else 0
        )

        data = {
            "total_organizations": total_organizations,
            "total_members": total_members,
            "organizations_with_resources": organizations_with_resources,
            "average_members_per_org": average_members_per_org,
        }

        return Response(
            stats_serializers.CustomerMemberSummarySerializer(data).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description="Return summary statistics for project classification.",
        responses=stats_serializers.ProjectClassificationSummarySerializer,
    )
    @action(detail=False, methods=["get"])
    def project_classification_summary(self, request, *args, **kwargs):
        """Return aggregated project classification summary."""
        # Count projects grouped by industry flag
        result = (
            structure_models.Project.objects.filter(is_removed=False)
            .filter(
                resource__state__in=(
                    ResourceStates.OK,
                    ResourceStates.UPDATING,
                    ResourceStates.TERMINATING,
                )
            )
            .values("is_industry")
            .annotate(count=Count("id", distinct=True))
        )

        industry_projects = 0
        academic_projects = 0

        for item in result:
            if item["is_industry"]:
                industry_projects = item["count"]
            else:
                academic_projects = item["count"]

        total_projects = industry_projects + academic_projects

        data = {
            "total_projects": total_projects,
            "academic_projects": academic_projects,
            "industry_projects": industry_projects,
        }

        return Response(
            stats_serializers.ProjectClassificationSummarySerializer(data).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description="Return usage-based resources with no usage reported in the specified billing period.",
        parameters=[
            OpenApiParameter(
                name="billing_period",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Billing period in YYYY-MM format. Defaults to current month.",
            ),
            OpenApiParameter(
                name="provider_uuid",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by service provider UUID.",
            ),
        ],
        responses=stats_serializers.ResourceMissingUsageSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def resources_missing_usage(self, request, *args, **kwargs):
        """Return usage-based resources with no usage reported for the billing period."""

        billing_period = request.query_params.get("billing_period")
        if billing_period:
            try:
                year, month = map(int, billing_period.split("-"))
                target_year = year
                target_month = month
            except (ValueError, AttributeError):
                raise rf_exceptions.ValidationError(
                    "billing_period must be in YYYY-MM format"
                )
        else:
            now = timezone.now()
            target_year = now.year
            target_month = now.month

        provider_uuid = request.query_params.get("provider_uuid")

        # Get resources with usage-based billing components in OK or Updating state
        queryset = (
            resources_models.Resource.objects.filter(
                state__in=[ResourceStates.OK, ResourceStates.UPDATING],
            )
            .filter(billing_mode.usage_resource_q())
            .distinct()
        )

        if provider_uuid:
            queryset = queryset.filter(offering__customer__uuid=provider_uuid)

        # Exclude resources that have usage for this billing period
        queryset = queryset.exclude(
            usages__billing_period__year=target_year,
            usages__billing_period__month=target_month,
        )

        # Add last_usage_date annotation and eager load
        queryset = queryset.annotate(last_usage_date=Max("usages__date")).order_by(
            "-created"
        )

        queryset = stats_serializers.ResourceMissingUsageSerializer.eager_load(queryset)

        page = self.paginate_queryset(queryset)

        serializer = stats_serializers.ResourceMissingUsageSerializer(
            page if page is not None else queryset,
            many=True,
            context={"request": self.request},
        )
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        description="Return comprehensive order statistics including daily breakdown, state/type aggregations, and summary stats.",
        parameters=[
            OpenApiParameter(
                name="start",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Start date in YYYY-MM-DD format. Defaults to 30 days ago.",
            ),
            OpenApiParameter(
                name="end",
                type=str,
                location=OpenApiParameter.QUERY,
                description="End date in YYYY-MM-DD format. Defaults to today.",
            ),
            OpenApiParameter(
                name="provider_uuid",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by service provider UUID.",
            ),
            OpenApiParameter(
                name="customer_uuid",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by customer UUID.",
            ),
        ],
        responses=stats_serializers.OrderStatsResponseSerializer,
    )
    @action(detail=False, methods=["get"])
    def order_stats(self, request, *args, **kwargs):
        """Return comprehensive order statistics for reporting.

        Costs are the orders' ``cost``: for a renewal, its charge; for a limit
        change of prepaid components quoted on the order, its one-off prepaid
        charge (negative for a credit) plus the estimated change of the
        recurring cost of its other components -- not the resource's cost
        over its term."""

        # Parse date parameters
        start_str = request.query_params.get("start")
        end_str = request.query_params.get("end")

        if start_str:
            try:
                start_date = datetime.datetime.strptime(start_str, "%Y-%m-%d").date()
            except ValueError:
                raise rf_exceptions.ValidationError(
                    "start must be in YYYY-MM-DD format"
                )
        else:
            start_date = (timezone.now() - datetime.timedelta(days=30)).date()

        if end_str:
            try:
                end_date = datetime.datetime.strptime(end_str, "%Y-%m-%d").date()
            except ValueError:
                raise rf_exceptions.ValidationError("end must be in YYYY-MM-DD format")
        else:
            end_date = timezone.now().date()

        # Build base queryset
        queryset = orders_models.Order.objects.filter(
            created__date__gte=start_date,
            created__date__lte=end_date,
        )

        # Apply optional filters
        provider_uuid = request.query_params.get("provider_uuid")
        customer_uuid = request.query_params.get("customer_uuid")

        if provider_uuid:
            queryset = queryset.filter(offering__customer__uuid=provider_uuid)
        if customer_uuid:
            queryset = queryset.filter(project__customer__uuid=customer_uuid)

        # Calculate summary stats
        total = queryset.count()
        total_cost = queryset.aggregate(total=Sum("cost"))["total"] or 0

        # Calculate revenue (cost from create/update orders only)
        revenue_queryset = queryset.filter(
            type__in=[OrderTypes.CREATE, OrderTypes.UPDATE]
        )
        total_revenue = revenue_queryset.aggregate(total=Sum("cost"))["total"] or 0

        # State counts using ORM
        state_counts_raw = dict(
            queryset.values("state")
            .annotate(count=Count("id"))
            .values_list("state", "count")
        )
        # Convert integer state keys to string labels
        state_int_to_label = dict(OrderStates.CHOICES)
        state_counts = {
            state_int_to_label.get(state, state): count
            for state, count in state_counts_raw.items()
        }
        # Convert integer type keys to string labels
        type_int_to_label = dict(OrderTypes.CHOICES)
        type_counts_raw = dict(
            queryset.values("type")
            .annotate(count=Count("id"))
            .values_list("type", "count")
        )
        type_counts = {
            type_int_to_label.get(t, t): count for t, count in type_counts_raw.items()
        }

        # Summary breakdown - use string labels since state_counts keys are converted to labels
        summary = {
            "total": total,
            "total_cost": total_cost,
            "total_revenue": total_revenue,
            "pending": (
                state_counts.get("pending-consumer", 0)
                + state_counts.get("pending-provider", 0)
                + state_counts.get("pending-project", 0)
                + state_counts.get("pending-start-date", 0)
            ),
            "executing": state_counts.get("executing", 0),
            "done": state_counts.get("done", 0),
            "erred": state_counts.get("erred", 0),
            "canceled": state_counts.get("canceled", 0),
            "rejected": state_counts.get("rejected", 0),
        }

        # Daily breakdown using ORM aggregation
        daily_stats = list(
            queryset.annotate(date=TruncDate("created"))
            .values("date")
            .annotate(total=Count("id"), total_cost=Sum("cost"))
            .order_by("date")
        )

        # Daily revenue (cost from create/update orders)
        daily_revenue = dict(
            revenue_queryset.annotate(date=TruncDate("created"))
            .values("date")
            .annotate(revenue=Sum("cost"))
            .values_list("date", "revenue")
        )

        # Get state and type breakdown per day efficiently
        daily_state_counts = {}
        daily_type_counts = {}

        state_by_day = (
            queryset.annotate(date=TruncDate("created"))
            .values("date", "state")
            .annotate(count=Count("id"))
        )
        for row in state_by_day:
            date_str = row["date"].isoformat()
            if date_str not in daily_state_counts:
                daily_state_counts[date_str] = {}
            # Convert integer state to string label
            state_label = state_int_to_label.get(row["state"], row["state"])
            daily_state_counts[date_str][state_label] = row["count"]

        type_by_day = (
            queryset.annotate(date=TruncDate("created"))
            .values("date", "type")
            .annotate(count=Count("id"))
        )
        for row in type_by_day:
            date_str = row["date"].isoformat()
            if date_str not in daily_type_counts:
                daily_type_counts[date_str] = {}
            # Convert integer type to string label
            type_label = type_int_to_label.get(row["type"], row["type"])
            daily_type_counts[date_str][type_label] = row["count"]

        # Combine daily data
        daily_data = []
        for row in daily_stats:
            date_str = row["date"].isoformat()
            daily_data.append(
                {
                    "date": row["date"],
                    "total": row["total"],
                    "total_cost": row["total_cost"],
                    "revenue": daily_revenue.get(row["date"]) or 0,
                    "by_state": daily_state_counts.get(date_str, {}),
                    "by_type": daily_type_counts.get(date_str, {}),
                }
            )

        result = {
            "summary": summary,
            "by_state": state_counts,
            "by_type": type_counts,
            "daily": daily_data,
        }

        serializer = stats_serializers.OrderStatsResponseSerializer(result)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        description="Return resource statistics for a service provider.",
        parameters=[
            OpenApiParameter(
                name="provider_uuid",
                type=str,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Service provider UUID.",
            ),
        ],
        responses=stats_serializers.ProviderResourceStatsSerializer,
    )
    @action(detail=False, methods=["get"])
    def provider_resources(self, request, *args, **kwargs):
        """Return resource statistics for a service provider."""

        provider_uuid = request.query_params.get("provider_uuid")
        if not provider_uuid:
            raise rf_exceptions.ValidationError("provider_uuid is required")

        # Get provider
        try:
            provider = catalog_models.ServiceProvider.objects.get(uuid=provider_uuid)
        except catalog_models.ServiceProvider.DoesNotExist:
            raise rf_exceptions.NotFound("Service provider not found")

        # Base queryset for provider's resources
        queryset = resources_models.Resource.objects.filter(
            offering__customer=provider.customer
        )

        # Total and by state
        total = queryset.exclude(state=ResourceStates.TERMINATED).count()
        state_names = dict(resources_models.Resource.States.CHOICES)
        state_counts = {
            state_names[state]: count
            for state, count in queryset.values("state")
            .annotate(count=Count("id"))
            .values_list("state", "count")
        }

        # By offering (top 10)
        by_offering = list(
            queryset.exclude(state=ResourceStates.TERMINATED)
            .values(
                offering_uuid=F("offering__uuid"),
                offering_name=F("offering__name"),
            )
            .annotate(count=Count("id"))
            .order_by("-count")[:10]
        )

        # Monthly trend (last 12 months)
        start_date = timezone.now() - relativedelta(months=12)
        monthly = list(
            queryset.filter(created__gte=start_date)
            .annotate(month=TruncMonth("created"))
            .values("month")
            .annotate(count=Count("id"))
            .order_by("month")
        )
        # Convert datetime to string for JSON serialization
        for item in monthly:
            item["month"] = item["month"].strftime("%Y-%m")

        result = {
            "total": total,
            "by_state": state_counts,
            "by_offering": by_offering,
            "monthly": monthly,
        }

        serializer = stats_serializers.ProviderResourceStatsSerializer(result)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        description="Return customer statistics for a service provider.",
        parameters=[
            OpenApiParameter(
                name="provider_uuid",
                type=str,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Service provider UUID.",
            ),
        ],
        responses=stats_serializers.ProviderCustomerStatsSerializer,
    )
    @action(detail=False, methods=["get"])
    def provider_customers(self, request, *args, **kwargs):
        """Return customer statistics for a service provider."""

        provider_uuid = request.query_params.get("provider_uuid")
        if not provider_uuid:
            raise rf_exceptions.ValidationError("provider_uuid is required")

        # Get provider
        try:
            provider = catalog_models.ServiceProvider.objects.get(uuid=provider_uuid)
        except catalog_models.ServiceProvider.DoesNotExist:
            raise rf_exceptions.NotFound("Service provider not found")

        # Get distinct customers with active resources
        active_resources = resources_models.Resource.objects.filter(
            offering__customer=provider.customer
        ).exclude(state=ResourceStates.TERMINATED)

        customer_ids = active_resources.values_list(
            "project__customer_id", flat=True
        ).distinct()
        total = len(set(customer_ids))

        # New customers this month
        month_start = timezone.now().replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        new_this_month = (
            active_resources.filter(created__gte=month_start)
            .values_list("project__customer_id", flat=True)
            .distinct()
            .count()
        )

        # Top customers by resource count
        top_by_resources = list(
            active_resources.values(
                customer_uuid=F("project__customer__uuid"),
                customer_name=F("project__customer__name"),
            )
            .annotate(resource_count=Count("id"))
            .order_by("-resource_count")[:10]
        )

        # Top customers by revenue (last 12 months)
        start_date = timezone.now() - relativedelta(months=12)
        top_by_revenue = hooks.get_provider_top_customers_by_revenue(
            provider.customer, start_date, limit=10
        )

        # Monthly customer trend (last 12 months) - customers with resources created that month
        monthly = list(
            active_resources.filter(created__gte=start_date)
            .annotate(month=TruncMonth("created"))
            .values("month")
            .annotate(customer_count=Count("project__customer_id", distinct=True))
            .order_by("month")
        )
        for item in monthly:
            item["month"] = item["month"].strftime("%Y-%m")

        result = {
            "total": total,
            "new_this_month": new_this_month,
            "top_by_revenue": top_by_revenue,
            "top_by_resources": top_by_resources,
            "monthly": monthly,
        }

        serializer = stats_serializers.ProviderCustomerStatsSerializer(result)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        description="Return offering performance statistics for a service provider.",
        parameters=[
            OpenApiParameter(
                name="provider_uuid",
                type=str,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Service provider UUID.",
            ),
        ],
        responses=stats_serializers.ProviderOfferingStatsSerializer,
    )
    @action(detail=False, methods=["get"])
    def provider_offerings(self, request, *args, **kwargs):
        """Return offering performance statistics for a service provider."""

        provider_uuid = request.query_params.get("provider_uuid")
        if not provider_uuid:
            raise rf_exceptions.ValidationError("provider_uuid is required")

        # Get provider
        try:
            provider = catalog_models.ServiceProvider.objects.get(uuid=provider_uuid)
        except catalog_models.ServiceProvider.DoesNotExist:
            raise rf_exceptions.NotFound("Service provider not found")

        # Get all active/paused offerings for the provider
        offerings = catalog_models.Offering.objects.filter(
            customer=provider.customer,
            state__in=(
                OfferingStates.ACTIVE,
                OfferingStates.PAUSED,
                OfferingStates.UNAVAILABLE,
            ),
        )

        # Calculate stats for each offering
        start_date = timezone.now() - relativedelta(months=12)
        result_offerings = []

        for offering in offerings:
            # Resource counts by state
            resources = resources_models.Resource.objects.filter(offering=offering)
            active_count = resources.filter(
                state__in=(ResourceStates.OK, ResourceStates.UPDATING)
            ).count()
            total_count = resources.exclude(state=ResourceStates.TERMINATED).count()

            # Revenue (last 12 months)
            revenue = hooks.get_offering_revenue_since(offering, start_date)

            # Plan utilization (if plans have limits)
            plans_data = []
            for plan in offering.plans.filter(archived=False):
                plan_usage = (
                    resources_models.Resource.objects.filter(
                        offering=offering,
                        plan=plan,
                    )
                    .exclude(state=ResourceStates.TERMINATED)
                    .count()
                )

                plans_data.append(
                    {
                        "plan_uuid": str(plan.uuid),
                        "plan_name": plan.name,
                        "usage": plan_usage,
                        "limit": plan.max_amount,
                        "utilization": (
                            round(plan_usage / plan.max_amount * 100, 1)
                            if plan.max_amount
                            else None
                        ),
                    }
                )

            result_offerings.append(
                {
                    "offering_uuid": str(offering.uuid),
                    "offering_name": offering.name,
                    "category_name": offering.category.title
                    if offering.category
                    else None,
                    "state": offering.state,
                    "active_resources": active_count,
                    "total_resources": total_count,
                    "revenue": revenue,
                    "plans": plans_data,
                }
            )

        # Sort by active resources descending
        result_offerings.sort(key=lambda x: x["active_resources"], reverse=True)

        result = {"offerings": result_offerings}
        serializer = stats_serializers.ProviderOfferingStatsSerializer(result)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        description="Return component usages grouped by project members' organization type.",
        responses=stats_serializers.ResourceUsageByOrgTypeSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def resource_usage_by_organization_type(self, request, *args, **kwargs):
        """
        Aggregate component usages by organization_type of users
        who are members of the resource's project.
        """
        now = timezone.now()
        billing_period = now.date().replace(day=1)
        project_content_type_id = ContentType.objects.get_for_model(
            structure_models.Project
        ).id

        raw_query = """
            SELECT
                COALESCE(u.organization_type, '') as organization_type,
                oc.type as component_type,
                SUM(cu.usage) as usage,
                COUNT(DISTINCT r.id) as resource_count
            FROM marketplace_componentusage cu
            JOIN marketplace_resource r ON cu.resource_id = r.id
            JOIN marketplace_offeringcomponent oc ON cu.component_id = oc.id
            JOIN structure_project p ON r.project_id = p.id
            JOIN permissions_userrole ur ON ur.object_id = p.id
                AND ur.content_type_id = %s
                AND ur.is_active = TRUE
            JOIN core_user u ON ur.user_id = u.id
            WHERE cu.billing_period = %s
            GROUP BY u.organization_type, oc.type
            ORDER BY resource_count DESC
        """

        with connection.cursor() as cursor:
            cursor.execute(raw_query, [project_content_type_id, billing_period])
            columns = [col[0] for col in cursor.description]
            results = [dict(zip(columns, row)) for row in cursor.fetchall()]

        serializer = stats_serializers.ResourceUsageByOrgTypeSerializer(
            results, many=True
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        description="Return resource usage statistics grouped by customer.",
        responses=stats_serializers.ResourceUsageByCustomerSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def resource_usage_by_customer(self, request, *args, **kwargs):
        """
        Aggregate resource data per customer including:
        - Component usages (current month)
        - Resource limits (sum)
        - Total cost
        - Resource count by state
        """
        now = timezone.now()

        # Get customers with their resource stats
        customers = (
            structure_models.Customer.objects.annotate(
                resources_ok=Count(
                    "projects__resource",
                    filter=Q(projects__resource__state=ResourceStates.OK),
                ),
                resources_erred=Count(
                    "projects__resource",
                    filter=Q(projects__resource__state=ResourceStates.ERRED),
                ),
                resources_total=Count(
                    "projects__resource",
                    filter=~Q(projects__resource__state=ResourceStates.TERMINATED),
                ),
                total_cost=Sum(
                    "projects__resource__cost",
                    filter=Q(
                        projects__resource__state__in=[
                            ResourceStates.OK,
                            ResourceStates.UPDATING,
                        ]
                    ),
                ),
            )
            .filter(resources_total__gt=0)
            .order_by("-resources_total")
            .values(
                "uuid",
                "name",
                "abbreviation",
                "resources_ok",
                "resources_erred",
                "resources_total",
                "total_cost",
            )
        )

        # Pre-fetch usages for all customers
        customer_usages = {}
        usages = (
            usage_models.ComponentUsage.objects.filter(
                billing_period__year=now.year,
                billing_period__month=now.month,
            )
            .values(
                "resource__project__customer__uuid",
                "component__type",
            )
            .annotate(usage=Sum("usage"))
        )
        for u in usages:
            customer_uuid = str(u["resource__project__customer__uuid"])
            if customer_uuid not in customer_usages:
                customer_usages[customer_uuid] = {}
            customer_usages[customer_uuid][u["component__type"]] = u["usage"]

        # Pre-fetch limits for all customers
        customer_limits = {}
        for resource in (
            resources_models.Resource.objects.filter(state=ResourceStates.OK)
            .exclude(limits={})
            .values("project__customer__uuid", "limits")
        ):
            customer_uuid = str(resource["project__customer__uuid"])
            if customer_uuid not in customer_limits:
                customer_limits[customer_uuid] = {}
            for name, value in resource["limits"].items():
                if value > 0:
                    if name in customer_limits[customer_uuid]:
                        customer_limits[customer_uuid][name] += value
                    else:
                        customer_limits[customer_uuid][name] = value

        # Build result
        result = []
        for customer in customers:
            customer_uuid = str(customer["uuid"])
            result.append(
                {
                    "customer_uuid": customer["uuid"],
                    "customer_name": customer["name"],
                    "customer_abbreviation": customer["abbreviation"],
                    "resources_ok": customer["resources_ok"],
                    "resources_erred": customer["resources_erred"],
                    "resources_total": customer["resources_total"],
                    "total_cost": customer["total_cost"] or 0,
                    "usages": customer_usages.get(customer_uuid, {}),
                    "limits": customer_limits.get(customer_uuid, {}),
                }
            )

        serializer = stats_serializers.ResourceUsageByCustomerSerializer(
            result, many=True
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        description="Return resource usage grouped by creator's affiliation.",
        responses=stats_serializers.ResourceUsageByAffiliationSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def resource_usage_by_creator_affiliation(self, request, *args, **kwargs):
        """
        Aggregate usage by user affiliations.
        Users with multiple affiliations are counted in each.
        Uses PostgreSQL jsonb_array_elements_text to expand affiliations.
        """
        now = timezone.now()
        billing_period = now.date().replace(day=1)

        # Use raw SQL for jsonb_array_elements_text expansion
        raw_query = """
            SELECT
                affiliation,
                component_type,
                SUM(usage) as total_usage,
                SUM(cost) as total_cost,
                COUNT(DISTINCT resource_id) as resource_count
            FROM (
                SELECT
                    jsonb_array_elements_text(u.affiliations) as affiliation,
                    oc.type as component_type,
                    cu.usage,
                    r.cost,
                    r.id as resource_id
                FROM marketplace_componentusage cu
                JOIN marketplace_resource r ON cu.resource_id = r.id
                JOIN marketplace_order o ON o.resource_id = r.id AND o.type = %s
                JOIN core_user u ON o.created_by_id = u.id
                JOIN marketplace_offeringcomponent oc ON cu.component_id = oc.id
                WHERE cu.billing_period = %s
                  AND u.affiliations IS NOT NULL
                  AND jsonb_array_length(u.affiliations) > 0
            ) subq
            GROUP BY affiliation, component_type
            ORDER BY resource_count DESC, affiliation, component_type
        """

        with connection.cursor() as cursor:
            cursor.execute(raw_query, [OrderTypes.CREATE, billing_period])
            columns = [col[0] for col in cursor.description]
            results = [dict(zip(columns, row)) for row in cursor.fetchall()]

        serializer = stats_serializers.ResourceUsageByAffiliationSerializer(
            results, many=True
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        description="Return aggregated usage trends per month.",
        responses=stats_serializers.AggregatedUsageTrendSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def aggregated_usage_trends(self, request, *args, **kwargs):
        """
        Aggregate component usages by year/month for trends reporting.
        Returns total usage, resource count, and component count per period.
        """
        usages = (
            usage_models.ComponentUsage.objects.values(
                "billing_period__year",
                "billing_period__month",
            )
            .annotate(
                total_usage=Sum("usage"),
                resource_count=Count("resource_id", distinct=True),
                component_count=Count("id"),
            )
            .order_by("billing_period__year", "billing_period__month")
        )

        result = [
            {
                "period": f"{u['billing_period__year']}-{u['billing_period__month']:02d}",
                "year": u["billing_period__year"],
                "month": u["billing_period__month"],
                "total_usage": u["total_usage"],
                "resource_count": u["resource_count"],
                "component_count": u["component_count"],
            }
            for u in usages
        ]

        serializer = stats_serializers.AggregatedUsageTrendSerializer(result, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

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
        responses={200: stats_serializers.OpenStackInstanceReportSerializer(many=True)},
    )
    @action(detail=False, methods=["get"])
    def openstack_instances(self, request):
        provider = hooks.get_openstack_instance_report_provider()
        if provider is None:
            return Response([], status=status.HTTP_200_OK)

        queryset = provider.get_instance_queryset(request)
        paginator = LinkHeaderPagination()
        page = paginator.paginate_queryset(queryset, request)
        instances = page if page is not None else queryset

        data = provider.serialize_instances(instances)
        serializer = stats_serializers.OpenStackInstanceReportSerializer(
            data, many=True
        )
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
        responses={
            200: stats_serializers.OpenStackInstanceAggregateSerializer(many=True)
        },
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

        provider = hooks.get_openstack_instance_report_provider()
        if provider is None:
            return Response([], status=status.HTTP_200_OK)

        mapping = self.OPENSTACK_INSTANCE_GROUP_BY_MAPPING[group_by]
        data = provider.aggregate_instances(request, mapping)
        serializer = stats_serializers.OpenStackInstanceAggregateSerializer(
            data, many=True
        )
        return Response(serializer.data, status=status.HTTP_200_OK)
