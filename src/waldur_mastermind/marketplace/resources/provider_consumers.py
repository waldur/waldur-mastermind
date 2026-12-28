"""The API listing a service provider's consumers under
/api/marketplace-service-providers/<uuid>/: the organizations, projects and
users using its shared offerings through live resources
(``queries``).
"""

from typing import TYPE_CHECKING, cast

from django.contrib.contenttypes.models import ContentType
from django.contrib.contenttypes.prefetch import GenericPrefetch
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import mixins
from rest_framework import viewsets as rf_viewsets
from rest_framework.exceptions import PermissionDenied

from waldur_core.core import access
from waldur_core.core import models as core_models
from waldur_core.core.models import User
from waldur_core.core.utils import is_uuid_like
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.filters import UserPermissionFilter
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import has_permission, has_permission_on_any_source
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import models as structure_models
from waldur_core.structure import serializers as structure_serializers
from waldur_core.structure.managers import (
    get_connected_customers,
    get_connected_projects,
)
from waldur_core.structure.team_visibility import get_user_team_visible_project_q
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import permissions as catalog_permissions
from waldur_mastermind.marketplace.catalog import (
    provider_accounts as provider_accounts_policy,
)
from waldur_mastermind.marketplace.catalog.permissions import (
    SERVICE_PROVIDER_SOURCES,
    on_url_service_provider,
)
from waldur_mastermind.marketplace.catalog.views import SERVICE_PROVIDER_UUID
from waldur_mastermind.marketplace.managers import get_connected_offerings_by_permission
from waldur_mastermind.marketplace.resources import (
    provider_consumer_serializers,
    queries,
)
from waldur_mastermind.marketplace.settings_groups import OfferingAccessSettings

if TYPE_CHECKING:
    # What the mixin below is mixed into.
    _ViewSetHost = rf_viewsets.GenericViewSet
else:
    _ViewSetHost = object


class ServiceProviderConsumersMixin(_ViewSetHost):
    """A list of a service provider's consumers, nested under the provider.

    The provider is looked up and its permission checked once per request.
    A scoped PAT's binding is matched against the provider as well
    (``get_pat_binding_parent``), not against each listed object: the
    consumers belong to other organizations, which no binding of the
    provider's reaches.
    """

    service_provider_permission: PermissionEnum

    def has_service_provider_permission(self, service_provider):
        return has_permission_on_any_source(
            self.request,
            self.service_provider_permission,
            service_provider,
            catalog_permissions.SERVICE_PROVIDER_SOURCES,
        )

    def get_service_provider(self):
        if not hasattr(self, "_service_provider"):
            service_provider = get_object_or_404(
                catalog_models.ServiceProvider,
                uuid=self.kwargs["service_provider_uuid"],
            )
            if not self.has_service_provider_permission(service_provider):
                raise PermissionDenied()
            self._service_provider = service_provider
        return self._service_provider

    def get_pat_binding_parent(self):
        return self.get_service_provider()

    def get_serializer_context(self):
        return {
            **super().get_serializer_context(),
            "service_provider": self.get_service_provider(),
        }

    def get_team_visible_project_q(self):
        """Who holds a role on the provider's projects: whoever may list their
        permissions sees every team the view lists; anyone else, the teams
        their own roles show them."""
        if has_permission(
            self.request,
            PermissionEnum.LIST_SERVICE_PROVIDER_PROJECT_PERMISSIONS,
            self.get_service_provider().customer,
        ):
            return None
        return get_user_team_visible_project_q(self.request.user)


@extend_schema_view(
    list=extend_schema(
        summary="List customers of a service provider",
        description="Returns a paginated list of customers who have consumed resources from the specified service provider.",
        parameters=[SERVICE_PROVIDER_UUID],
    )
)
class ServiceProviderCustomersViewSet(
    ServiceProviderConsumersMixin, mixins.ListModelMixin, rf_viewsets.GenericViewSet
):
    serializer_class = (
        provider_consumer_serializers.MarketplaceProviderCustomerSerializer
    )
    filter_backends = (DjangoFilterBackend,)
    filterset_class = structure_filters.CustomerFilter
    queryset = structure_models.Customer.objects.all()
    service_provider_permission = PermissionEnum.LIST_SERVICE_PROVIDER_CUSTOMERS
    access_declarations = {
        "list": [on_url_service_provider(service_provider_permission)]
    }

    def get_queryset(self):
        customer_ids = queries.get_service_provider_customer_ids(
            self.get_service_provider()
        )
        return super().get_queryset().filter(id__in=customer_ids)


@extend_schema_view(
    list=extend_schema(
        summary="List customer projects of a service provider",
        description="Returns a paginated list of projects belonging to a specific customer that have consumed resources from the specified service provider.",
        parameters=[
            SERVICE_PROVIDER_UUID,
            OpenApiParameter(
                name="project_customer_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                required=True,
                description="UUID of the customer to filter projects by.",
                extensions={"x-waldur-operation-id": "customers_retrieve"},
            ),
        ],
    )
)
class ServiceProviderCustomerProjectsViewSet(
    ServiceProviderConsumersMixin, mixins.ListModelMixin, rf_viewsets.GenericViewSet
):
    serializer_class = (
        provider_consumer_serializers.MarketplaceProviderCustomerProjectSerializer
    )
    filter_backends = (DjangoFilterBackend,)
    filterset_class = structure_filters.ProjectFilter
    queryset = structure_models.Project.available_objects.all()
    service_provider_permission = PermissionEnum.LIST_SERVICE_PROVIDER_CUSTOMER_PROJECTS
    access_declarations = {
        "list": [on_url_service_provider(service_provider_permission)]
    }

    def get_queryset(self):
        service_provider = self.get_service_provider()
        customer_uuid = self.request.query_params.get("project_customer_uuid")
        if not customer_uuid or not is_uuid_like(customer_uuid):
            return super().get_queryset().none()
        project_ids = (
            queries.get_service_provider_resources(service_provider)
            .filter(project__customer__uuid=customer_uuid)
            .values_list("project_id", flat=True)
        )
        return super().get_queryset().filter(id__in=project_ids)


@extend_schema_view(
    list=extend_schema(
        summary="List projects of a service provider",
        description="Returns a paginated list of all projects that have consumed resources from the specified service provider.",
        parameters=[SERVICE_PROVIDER_UUID],
    )
)
class ServiceProviderProjectsViewSet(
    ServiceProviderConsumersMixin, mixins.ListModelMixin, rf_viewsets.GenericViewSet
):
    serializer_class = structure_serializers.ProjectSerializer
    filter_backends = (DjangoFilterBackend,)
    filterset_class = structure_filters.ProjectFilter
    queryset = structure_models.Project.available_objects.all()
    service_provider_permission = PermissionEnum.LIST_SERVICE_PROVIDER_PROJECTS
    access_declarations = {
        "list": [on_url_service_provider(service_provider_permission)]
    }

    def get_queryset(self):
        project_ids = queries.get_service_provider_project_ids(
            self.get_service_provider()
        )
        return super().get_queryset().filter(id__in=project_ids)


@extend_schema_view(
    list=extend_schema(
        summary="List project permissions of a service provider",
        description="Returns a paginated list of project permissions for all projects that have consumed resources from the specified service provider.",
        parameters=[SERVICE_PROVIDER_UUID],
    )
)
class ServiceProviderProjectPermissionsViewSet(
    mixins.ListModelMixin, rf_viewsets.GenericViewSet
):
    serializer_class = structure_serializers.ProjectPermissionLogSerializer
    queryset = UserRole.objects.all().select_related("user", "role", "created_by")
    filter_backends = (DjangoFilterBackend,)
    filterset_class = UserPermissionFilter
    # What get_service_provider checks. Change the two together.
    access_declarations = {
        "list": [
            on_url_service_provider(
                PermissionEnum.LIST_SERVICE_PROVIDER_PROJECT_PERMISSIONS, ["customer"]
            )
        ]
    }

    def get_service_provider(self):
        service_provider = get_object_or_404(
            catalog_models.ServiceProvider, uuid=self.kwargs["service_provider_uuid"]
        )
        if not has_permission(
            self.request,
            PermissionEnum.LIST_SERVICE_PROVIDER_PROJECT_PERMISSIONS,
            service_provider.customer,
        ):
            raise PermissionDenied()
        return service_provider

    def get_queryset(self):
        project_ids = queries.get_service_provider_project_ids(
            self.get_service_provider()
        )
        content_type = ContentType.objects.get_for_model(structure_models.Project)
        return (
            super()
            .get_queryset()
            .filter(
                content_type=content_type,
                object_id__in=project_ids,
                is_active=True,
                user__is_active=True,
            )
            .prefetch_related(
                GenericPrefetch(
                    "scope",
                    [
                        structure_models.Project.available_objects.select_related(
                            "customer"
                        )
                    ],
                ),
            )
        )


@extend_schema_view(
    list=extend_schema(
        summary="List SSH keys of a service provider",
        description="Returns a paginated list of SSH public keys for all users who have consumed resources from the specified service provider.",
        parameters=[SERVICE_PROVIDER_UUID],
    )
)
class ServiceProviderKeysViewSet(mixins.ListModelMixin, rf_viewsets.GenericViewSet):
    serializer_class = structure_serializers.SshKeySerializer
    queryset = core_models.SshPublicKey.objects.all()
    filter_backends = (DjangoFilterBackend,)
    filterset_class = structure_filters.SshKeyFilter
    # What get_service_provider checks. Change the two together.
    access_declarations = {
        "list": [
            access.any_of(
                on_url_service_provider(
                    PermissionEnum.LIST_SERVICE_PROVIDER_KEYS, ["customer"]
                ),
                access.custom(
                    f"{PermissionEnum.LIST_SERVICE_PROVIDER_KEYS.value} on one "
                    "of the provider's offerings, for the keys of that "
                    "offering's users only."
                ),
            )
        ]
    }

    def get_service_provider(self):
        """The provider, and the offerings whose users' keys the caller may
        list: None for every offering of the provider."""
        service_provider = get_object_or_404(
            catalog_models.ServiceProvider, uuid=self.kwargs["service_provider_uuid"]
        )
        permission = PermissionEnum.LIST_SERVICE_PROVIDER_KEYS
        if has_permission(self.request, permission, service_provider.customer):
            return service_provider, None
        # An offering manager runs the offering's site agent, which looks up
        # the keys of the offering's users.
        # A token bound to one offering reaches that offering's users only,
        # whether the role is on the offering or on its organization.
        offerings = catalog_models.Offering.objects.filter(
            customer=service_provider.customer
        )
        user = cast(User, self.request.user)
        if not has_permission(user, permission, service_provider.customer):
            offerings = offerings.filter(
                id__in=get_connected_offerings_by_permission(user, permission)
            )
        offering_ids = [
            offering.id
            for offering in offerings
            if has_permission_on_any_source(
                self.request,
                permission,
                offering,
                ["*", "customer"],
                binding_on_path=True,
            )
        ]
        if not offering_ids:
            raise PermissionDenied()
        return service_provider, offering_ids

    def get_queryset(self):
        service_provider, offering_ids = self.get_service_provider()
        user_ids = queries.get_service_provider_user_ids(
            self.request.user, service_provider, offering_ids=offering_ids
        )
        return (
            super().get_queryset().filter(user_id__in=user_ids).select_related("user")
        )


@extend_schema_view(
    list=extend_schema(
        summary="List users of a service provider",
        description="Returns a paginated list of all users who have consumed resources from the specified service provider.",
        parameters=[SERVICE_PROVIDER_UUID],
    )
)
class ServiceProviderUsersViewSet(mixins.ListModelMixin, rf_viewsets.GenericViewSet):
    serializer_class = (
        provider_consumer_serializers.MarketplaceServiceProviderUserSerializer
    )
    queryset = core_models.User.objects.all()
    filter_backends = (DjangoFilterBackend,)
    filterset_class = structure_filters.UserFilter
    # What get_service_provider checks. Change the two together.
    access_declarations = {
        "list": [on_url_service_provider(PermissionEnum.LIST_SERVICE_PROVIDER_USERS)]
    }

    def get_service_provider(self):
        service_provider = get_object_or_404(
            catalog_models.ServiceProvider, uuid=self.kwargs["service_provider_uuid"]
        )
        if not has_permission_on_any_source(
            self.request,
            PermissionEnum.LIST_SERVICE_PROVIDER_USERS,
            service_provider,
            SERVICE_PROVIDER_SOURCES,
        ):
            raise PermissionDenied()
        return service_provider

    def get_queryset(self):
        service_provider = self.get_service_provider()
        user_ids = queries.get_service_provider_user_ids(
            self.request.user, service_provider
        )
        queryset = super().get_queryset().filter(id__in=user_ids)
        if OfferingAccessSettings.load().enforce_user_consent_for_offerings:
            # Only users with active consent for ToS-required offerings or use offerings that don't require ToS
            queryset = queryset.filter(
                Q(
                    offering_consents__offering__customer=service_provider.customer,
                    offering_consents__offering__plugin_options__service_provider_can_create_offering_user=True,
                    offering_consents__offering__terms_of_service_configs__is_active=True,
                    offering_consents__revocation_date__isnull=True,
                )
                # Users who have resource access to resource from offering that doesn't require ToS
                | Q(
                    id__in=provider_accounts_policy.get().holder_ids_on_offerings_without_tos(
                        service_provider
                    )
                )
            )
        return queryset.distinct()

    def get_serializer_context(self):
        context = super().get_serializer_context()
        # During schema generation, don't query the database
        if getattr(self, "swagger_fake_view", False):
            return context
        return {
            **context,
            "service_provider": self.get_service_provider(),
        }


@extend_schema_view(
    list=extend_schema(
        summary="List customers of a specific user within a service provider's scope",
        description="""Returns a paginated list of customers that a specified user has access to within the scope of a service provider.

        This includes:
        - Customers where the user has direct permissions.
        - Customers with projects where the user has project roles.
        - Customers related to the service provider's resources that the user can access.
        """,
        parameters=[
            SERVICE_PROVIDER_UUID,
            OpenApiParameter(
                name="user_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                required=True,
                description="UUID of the user to get related customers for.",
                extensions={"x-waldur-operation-id": "users_retrieve"},
            ),
        ],
    )
)
class ServiceProviderUserCustomersViewSet(
    ServiceProviderConsumersMixin, mixins.ListModelMixin, rf_viewsets.GenericViewSet
):
    serializer_class = (
        provider_consumer_serializers.MarketplaceProviderCustomerSerializer
    )
    queryset = structure_models.Customer.objects.all()
    filter_backends = (DjangoFilterBackend,)
    filterset_class = structure_filters.CustomerFilter
    service_provider_permission = PermissionEnum.LIST_SERVICE_PROVIDER_USER_CUSTOMERS
    # Checked on the provider's organization alone, as
    # has_service_provider_permission below does.
    access_declarations = {
        "list": [on_url_service_provider(service_provider_permission, ["customer"])]
    }

    # Checked on the provider's organization only, so a PAT is matched there too.
    def has_service_provider_permission(self, service_provider):
        return has_permission(
            self.request, self.service_provider_permission, service_provider.customer
        )

    def get_pat_binding_parent(self):
        return self.get_service_provider().customer

    def get_queryset(self):
        service_provider = self.get_service_provider()

        user_uuid = self.request.query_params.get("user_uuid")
        if not user_uuid or not is_uuid_like(user_uuid):
            return super().get_queryset().none()

        try:
            user = User.objects.get(uuid=user_uuid)
        except User.DoesNotExist:
            return super().get_queryset().none()

        resources = queries.get_service_provider_resources(service_provider)
        resource_projects = resources.values_list("project_id", flat=True)
        connected_projects = get_connected_projects(user)

        resource_customers = resources.values_list("project__customer_id", flat=True)
        connected_customers = get_connected_customers(user)

        valid_projects = resource_projects.intersection(connected_projects)
        valid_customers = resource_customers.intersection(connected_customers)

        project_customers = structure_models.Project.objects.filter(
            id__in=valid_projects
        ).values_list("customer_id", flat=True)

        return (
            super()
            .get_queryset()
            .filter(id__in=project_customers.union(valid_customers))
        )
