import django_filters
from django.contrib.contenttypes.models import ContentType
from django.db.models import (
    F,
    Q,
)
from django_filters import DateFromToRangeFilter
from django_filters.widgets import BooleanWidget

from waldur_core.checklist import models as checklist_models
from waldur_core.core import filters as core_filters
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.accounts import warnings as account_warnings
from waldur_mastermind.marketplace.enums import (
    CourseAccountState,
    OfferingUserRuntimeStates,
    OfferingUserStates,
    RobotAccountStates,
    ServiceAccountState,
)
from waldur_mastermind.marketplace.filter_mixins import OfferingFilterMixin


class BaseScopedServiceAccountFilter(django_filters.FilterSet):
    username = django_filters.CharFilter(field_name="username", label="Username")
    email = django_filters.CharFilter(lookup_expr="icontains", label="Email contains")
    state = core_filters.MappedMultipleChoiceFilter(
        ServiceAccountState.CHOICES, label="Service account state", distinct=False
    )

    class Meta:
        model = accounts_models.ScopedServiceAccount
        fields = ["username", "email"]


class CustomerServiceAccountFilter(BaseScopedServiceAccountFilter):
    customer = core_filters.URLFilter(
        view_name="customer-detail",
        field_name="customer__uuid",
        label="Customer URL",
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid", label="Customer UUID"
    )

    class Meta(BaseScopedServiceAccountFilter.Meta):
        model = accounts_models.CustomerServiceAccount
        fields = BaseScopedServiceAccountFilter.Meta.fields


class ProjectServiceAccountFilter(BaseScopedServiceAccountFilter):
    project = core_filters.URLFilter(
        view_name="project-detail",
        field_name="project__uuid",
        label="Project URL",
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", field_name="project__uuid", label="Project UUID"
    )

    class Meta(BaseScopedServiceAccountFilter.Meta):
        model = accounts_models.ProjectServiceAccount
        fields = BaseScopedServiceAccountFilter.Meta.fields


class RobotAccountFilter(core_filters.CreatedModifiedFilter, django_filters.FilterSet):
    resource = core_filters.URLFilter(
        view_name="marketplace-resource-detail",
        field_name="resource__uuid",
        label="Resource URL",
    )
    resource_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-resource-detail",
        field_name="resource__uuid",
        label="Resource UUID",
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail",
        field_name="resource__project__uuid",
        label="Project UUID",
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="resource__project__customer__uuid",
        label="Customer UUID",
    )
    provider_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-service-provider-detail",
        field_name="resource__offering__customer__uuid",
        label="Provider UUID",
    )
    state = django_filters.ChoiceFilter(
        choices=RobotAccountStates.CHOICES, label="Robot account state"
    )
    username = django_filters.CharFilter(
        lookup_expr="icontains", label="Username contains"
    )
    user_email = django_filters.CharFilter(
        field_name="users__email",
        lookup_expr="icontains",
        label="Connected user email contains",
        distinct=True,
    )
    responsible_user_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail",
        field_name="responsible_user__uuid",
        label="Responsible user UUID",
    )

    class Meta:
        model = accounts_models.RobotAccount
        fields = ["type", "state", "username"]


class OfferingUserFilter(OfferingFilterMixin, core_filters.CreatedModifiedFilter):
    user_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="user__uuid", label="User UUID"
    )
    user_username = django_filters.CharFilter(
        field_name="user__username", lookup_expr="iexact", label="User username"
    )
    # The account's own (POSIX) username; exact because those names are
    # case-sensitive -- use ``query`` for a substring search.
    username = django_filters.CharFilter(
        field_name="username", lookup_expr="exact", label="Username"
    )
    provider_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-service-provider-detail",
        field_name="offering__customer__uuid",
        label="Provider UUID",
    )
    is_restricted = django_filters.BooleanFilter(
        field_name="is_restricted", label="Is restricted"
    )
    service_provider_account_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-service-provider-account-detail",
        field_name="service_provider_account__uuid",
        label="Service provider account UUID",
    )
    is_provider_backed = django_filters.BooleanFilter(
        method="filter_is_provider_backed",
        label="Backed by a service provider account",
        widget=BooleanWidget,
    )
    has_initial_password = django_filters.BooleanFilter(
        method="filter_has_initial_password",
        label="Has an initial password stored",
        widget=BooleanWidget,
    )
    state = core_filters.MappedMultipleChoiceFilter(
        OfferingUserStates.CHOICES, label="Offering user state", distinct=False
    )
    runtime_state = core_filters.MappedMultipleChoiceFilter(
        OfferingUserRuntimeStates.CHOICES,
        label="Offering user runtime state",
        distinct=False,
    )
    has_consent = django_filters.BooleanFilter(
        method="filter_has_consent",
        label="User Has Consent",
        widget=BooleanWidget,
    )
    has_complete_profile = django_filters.BooleanFilter(
        method="filter_has_complete_profile",
        label="User has complete profile for the offering",
        widget=BooleanWidget,
    )
    offering_has_active_tos = django_filters.BooleanFilter(
        method="filter_offering_has_active_tos",
        label="Offering has active Terms of Service",
        widget=BooleanWidget,
    )
    warning = django_filters.MultipleChoiceFilter(
        choices=account_warnings.AccountWarnings.CHOICES,
        method="filter_warning",
        label="Has any of these warnings",
    )

    o = django_filters.OrderingFilter(
        fields=(
            "created",
            "modified",
            "username",
            ("user__first_name", "user_first_name"),
            ("user__last_name", "user_last_name"),
        )
    )
    query = django_filters.CharFilter(
        method="filter_query",
        label="Search by offering name, username, user name, UID or primary GID",
    )

    class Meta:
        model = accounts_models.OfferingUser
        fields = []

    def filter_query(self, queryset, name, value):
        return queryset.filter(
            Q(offering__name__icontains=value)
            | Q(username__icontains=value)
            | Q(user__first_name__icontains=value)
            | Q(user__last_name__icontains=value)
            | Q(user__username__icontains=value)
            | Q(backend_metadata__uidnumber__icontains=value)
            | Q(backend_metadata__primarygroup__icontains=value)
        )

    def filter_is_provider_backed(self, queryset, name, value):
        return queryset.filter(service_provider_account__isnull=not value)

    def filter_has_initial_password(self, queryset, name, value):
        if value is None:
            return queryset
        missing = Q(initial_password_ciphertext="")
        return queryset.exclude(missing) if value else queryset.filter(missing)

    def filter_has_consent(self, queryset, name, value):
        if value is None:
            return queryset
        if value:
            return queryset.filter(
                user__offering_consents__offering=F("offering"),
                user__offering_consents__revocation_date__isnull=True,
            ).distinct()
        else:
            return queryset.exclude(
                user__offering_consents__offering=F("offering"),
                user__offering_consents__revocation_date__isnull=True,
            ).distinct()

    def filter_warning(self, queryset, name, value):
        if not value:
            return queryset
        return account_warnings.filter_by_account_warnings(
            queryset, value, self.request
        )

    def filter_has_complete_profile(self, queryset, name, value):
        if value is None:
            return queryset
        incomplete_q = accounts_utils.build_incomplete_profile_q()
        if value:
            return queryset.exclude(incomplete_q).distinct()
        else:
            return queryset.filter(incomplete_q).distinct()

    def filter_offering_has_active_tos(self, queryset, name, value):
        if value is None:
            return queryset

        if value:
            return queryset.filter(
                offering__terms_of_service_configs__is_active=True
            ).distinct()
        else:
            return queryset.exclude(
                offering__terms_of_service_configs__is_active=True
            ).distinct()


class ServiceProviderAccountFilter(core_filters.CreatedModifiedFilter):
    user_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="user__uuid", label="User UUID"
    )
    user_username = django_filters.CharFilter(
        field_name="user__username", lookup_expr="iexact", label="User username"
    )
    username = django_filters.CharFilter(
        field_name="username", lookup_expr="exact", label="Username"
    )
    provider_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-service-provider-detail",
        field_name="service_provider__uuid",
        label="Service provider UUID",
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="service_provider__customer__uuid",
        label="Provider organization UUID",
    )
    is_restricted = django_filters.BooleanFilter(
        field_name="is_restricted", label="Is restricted"
    )
    state = core_filters.MappedMultipleChoiceFilter(
        OfferingUserStates.CHOICES, label="Account state", distinct=False
    )
    runtime_state = core_filters.MappedMultipleChoiceFilter(
        OfferingUserRuntimeStates.CHOICES, label="Account runtime state", distinct=False
    )

    o = django_filters.OrderingFilter(
        fields=(
            "created",
            "modified",
            "username",
            ("user__first_name", "user_first_name"),
            ("user__last_name", "user_last_name"),
        )
    )
    query = django_filters.CharFilter(
        method="filter_query",
        label="Search by username, user name, UID or primary GID",
    )

    class Meta:
        model = accounts_models.ServiceProviderAccount
        fields = []

    def filter_query(self, queryset, name, value):
        return queryset.filter(
            Q(username__icontains=value)
            | Q(user__first_name__icontains=value)
            | Q(user__last_name__icontains=value)
            | Q(user__username__icontains=value)
            | Q(backend_metadata__uidnumber__icontains=value)
            | Q(backend_metadata__primarygroup__icontains=value)
        )


class OfferingUserChecklistCompletionsFilter(core_filters.CreatedModifiedFilter):
    """Filter for checklist completions related to offering users."""

    user_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail",
        field_name="scope_object_id",
        method="filter_user_uuid",
        label="Filter by user UUID",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        method="filter_offering_uuid",
        label="Filter by offering UUID",
    )
    is_completed = django_filters.BooleanFilter(field_name="is_completed")
    o = django_filters.OrderingFilter(fields=("modified", "is_completed"))

    class Meta:
        model = checklist_models.ChecklistCompletion
        fields = []

    def filter_user_uuid(self, queryset, name, value):
        """Filter completions by the UUID of the OfferingUser's user."""
        if not value:
            return queryset

        # Get content type for OfferingUser
        content_type = ContentType.objects.get_for_model(accounts_models.OfferingUser)

        # Get OfferingUser IDs that belong to the specified user
        offering_user_ids = accounts_models.OfferingUser.objects.filter(
            user__uuid=value
        ).values_list("id", flat=True)

        return queryset.filter(
            scope_content_type=content_type, scope_object_id__in=offering_user_ids
        )

    def filter_offering_uuid(self, queryset, name, value):
        """Filter completions by offering UUID."""
        if not value:
            return queryset

        # Get content type for OfferingUser
        content_type = ContentType.objects.get_for_model(accounts_models.OfferingUser)

        # Get OfferingUser IDs that belong to the specified offering
        offering_user_ids = accounts_models.OfferingUser.objects.filter(
            offering__uuid=value
        ).values_list("id", flat=True)

        return queryset.filter(
            scope_content_type=content_type, scope_object_id__in=offering_user_ids
        )


class CourseAccountFilter(django_filters.FilterSet):
    username = django_filters.CharFilter(field_name="user__username", label="Username")
    email = django_filters.CharFilter(lookup_expr="icontains", label="Email contains")
    state = core_filters.MappedMultipleChoiceFilter(
        CourseAccountState.choices, label="Course account state", distinct=False
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", field_name="project__uuid", label="Project UUID"
    )
    project_start_date = DateFromToRangeFilter(
        field_name="project__start_date", label="Project start date range"
    )
    project_end_date = DateFromToRangeFilter(
        field_name="project__end_date", label="Project end date range"
    )
    o = django_filters.OrderingFilter(
        fields=(
            "created",
            "modified",
            "state",
            "email",
            ("user__username", "username"),
            ("project__name", "project_name"),
            ("project__start_date", "project_start_date"),
            ("project__end_date", "project_end_date"),
        )
    )

    class Meta:
        model = accounts_models.CourseAccount
        fields = [
            "username",
            "email",
            "state",
            "project_uuid",
            "project_start_date",
            "project_end_date",
            "o",
        ]
