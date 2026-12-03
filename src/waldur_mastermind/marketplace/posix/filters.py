import django_filters
from django.contrib.contenttypes.models import ContentType
from django.db.models import (
    Q,
)
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions

from waldur_core.core import filters as core_filters
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.posix import models as posix_models

from . import project_groups


class PosixIdPoolFilter(django_filters.FilterSet):
    class Meta:
        model = posix_models.PosixIdPool
        fields = []

    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        method="filter_customer_uuid",
        label="Customer UUID",
    )
    service_provider_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-service-provider-detail",
        field_name="service_provider__uuid",
        label="Service provider UUID",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
        label="Offering UUID",
    )

    def filter_customer_uuid(self, queryset, name, value):
        return queryset.filter(
            Q(service_provider__customer__uuid=value)
            | Q(offering__customer__uuid=value)
        )


class ServiceProviderProjectGroupFilter(core_filters.CreatedModifiedFilter):
    service_provider_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-service-provider-detail",
        field_name="service_provider__uuid",
        label="Service provider UUID",
    )
    provider_offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        method="filter_provider_offering_uuid",
        label="Every group of the service provider that owns this offering",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        method="filter_offering_uuid",
        label="Groups of projects with a non-terminated resource on this offering",
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail",
        field_name="project__uuid",
        label="Project UUID",
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="project__customer__uuid",
        label="UUID of the project's organization",
    )
    query = django_filters.CharFilter(
        method="filter_query",
        label="Search by group name, project name or slug, organization name or GID",
    )
    in_use = django_filters.BooleanFilter(field_name="in_use", label="In use")
    name = django_filters.CharFilter(field_name="name", lookup_expr="exact")
    gid = django_filters.NumberFilter(method="filter_gid")
    o = django_filters.OrderingFilter(fields=("name", "gid", "created", "modified"))

    class Meta:
        model = posix_models.ServiceProviderProjectGroup
        fields = []

    def filter_gid(self, queryset, name, value):
        if value != int(value) or not 0 <= value <= posix_models.PosixIdPool.MAX_ID:
            raise rf_exceptions.ValidationError(
                {
                    "gid": _("Give a GID between 0 and %s.")
                    % posix_models.PosixIdPool.MAX_ID
                }
            )
        return queryset.filter(gid=int(value))

    def filter_query(self, queryset, name, value):
        value = value.strip()
        condition = (
            Q(name__icontains=value)
            | Q(project__name__icontains=value)
            | Q(project__slug__icontains=value)
            | Q(project__customer__name__icontains=value)
        )
        if value.isdigit() and int(value) <= posix_models.PosixIdPool.MAX_ID:
            condition |= Q(gid=int(value))
        return queryset.filter(condition)

    def filter_provider_offering_uuid(self, queryset, name, value):
        offering = catalog_models.Offering.objects.filter(uuid=value).first()
        if offering is None:
            return queryset.none()
        return queryset.filter(service_provider__customer_id=offering.customer_id)

    def filter_offering_uuid(self, queryset, name, value):
        offering = catalog_models.Offering.objects.filter(uuid=value).first()
        if offering is None or not project_groups.offering_qualifies(offering):
            return queryset.none()
        project_ids = (
            project_groups.active_resources()
            .filter(offering=offering)
            .values_list("project_id", flat=True)
        )
        return queryset.filter(
            service_provider__customer_id=offering.customer_id,
            project_id__in=project_ids,
        )


class PosixIdentityFilter(django_filters.FilterSet):
    """Filters for the POSIX identity audit list.

    A pool covers a whole numeric range, so the list is paginated and has to be
    narrowed server-side: filtering the page the client happens to hold would
    report "not found" for values that exist further down the range.
    """

    # Non-user principals whose identity can be looked up by consumer kind. The
    # user-scoped rows are keyed on ``user`` instead of a content type.
    CONSUMER_TYPES = {
        "robotaccount": accounts_models.RobotAccount,
        "offeringusergroup": accounts_models.OfferingUserGroup,
        "offeringrolegroup": accounts_models.OfferingRoleGroup,
    }

    class Meta:
        model = posix_models.PosixIdentity
        fields = []

    pool_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-posix-id-pool-detail",
        field_name="pool__uuid",
        label="POSIX ID pool UUID",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
        label="Offering UUID",
    )
    user_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail",
        field_name="user__uuid",
        label="User UUID",
    )
    is_released = django_filters.BooleanFilter(
        field_name="released_at", lookup_expr="isnull", exclude=True
    )
    recyclable = django_filters.BooleanFilter(
        field_name="recyclable",
        label="Recyclable (false lists released values withheld from the pool)",
    )
    uid = django_filters.NumberFilter(field_name="uid", label="UID")
    gid = django_filters.NumberFilter(field_name="gid", label="GID")
    uid_min = django_filters.NumberFilter(
        field_name="uid", lookup_expr="gte", label="Minimum UID"
    )
    uid_max = django_filters.NumberFilter(
        field_name="uid", lookup_expr="lte", label="Maximum UID"
    )
    gid_min = django_filters.NumberFilter(
        field_name="gid", lookup_expr="gte", label="Minimum GID"
    )
    gid_max = django_filters.NumberFilter(
        field_name="gid", lookup_expr="lte", label="Maximum GID"
    )
    consumer_type = django_filters.ChoiceFilter(
        method="filter_consumer_type",
        label="Principal kind",
        choices=[
            ("user", "User"),
            ("robotaccount", "Robot account"),
            ("offeringusergroup", "Project group"),
            ("offeringrolegroup", "Role group"),
        ],
    )
    keyword = django_filters.CharFilter(
        method="filter_keyword",
        label="Keyword (account username, first or last name, robot account name)",
    )
    o = django_filters.OrderingFilter(
        fields=("uid", "gid", "created", "released_at"),
        field_labels={
            "uid": "UID",
            "gid": "GID",
            "created": "Issued",
            "released_at": "Released",
        },
    )

    def filter_consumer_type(self, queryset, name, value):
        if value == "user":
            return queryset.filter(user__isnull=False)
        model = self.CONSUMER_TYPES.get(value)
        if model is None:
            return queryset.none()
        return queryset.filter(content_type=ContentType.objects.get_for_model(model))

    def filter_keyword(self, queryset, name, value):
        # Only two principal kinds carry a name: the Waldur user behind an
        # offering account, and a robot account. Groups are found by their GID.
        # The generic FK cannot be joined, so robot accounts are matched through
        # a subquery on their own table.
        robot_accounts = accounts_models.RobotAccount.objects.filter(
            username__icontains=value
        ).values("id")
        return queryset.filter(
            Q(user__username__icontains=value)
            | Q(user__first_name__icontains=value)
            | Q(user__last_name__icontains=value)
            | Q(
                content_type=ContentType.objects.get_for_model(
                    accounts_models.RobotAccount
                ),
                object_id__in=robot_accounts,
            )
        )
