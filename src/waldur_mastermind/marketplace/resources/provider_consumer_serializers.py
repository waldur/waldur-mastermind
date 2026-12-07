"""How a service provider's consumers are shown: see provider_consumers."""

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from waldur_core.configuration import config
from waldur_core.core import serializers as core_serializers
from waldur_core.core.models import User
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import count_users
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import (
    provider_accounts as provider_accounts_policy,
)
from waldur_mastermind.marketplace.resources import (
    provider_consumer_queries as resources_provider_consumer_queries,
)
from waldur_mastermind.marketplace.resources.provider_consumer_queries import (
    get_service_provider_resources,
    get_service_provider_user_ids,
)


class ProviderProjectSerializer(serializers.ModelSerializer):
    class Meta:
        model = structure_models.Project
        fields = (
            "uuid",
            "name",
            "image",
        )


class ProviderUserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = (
            "uuid",
            "full_name",
            "email",
            "image",
        )


class MarketplaceProviderCustomerProjectSerializer(
    core_serializers.RestrictedSerializerMixin,
    core_serializers.AugmentedSerializerMixin,
    serializers.ModelSerializer,
):
    class Meta:
        model = structure_models.Project
        fields = (
            "uuid",
            "name",
            "description",
            "end_date",
            "resources_count",
            "users_count",
        )

    resources_count = serializers.SerializerMethodField()
    users_count = serializers.SerializerMethodField()

    def get_resources(self, instance):
        service_provider = self.context["service_provider"]
        return resources_provider_consumer_queries.get_service_provider_resources(
            service_provider
        ).filter(project=instance)

    def get_resources_count(self, instance) -> int:
        return self.get_resources(instance).count()

    def get_users_count(self, instance) -> int:
        return count_users(instance)


class MarketplaceServiceProviderUserSerializer(
    core_serializers.RestrictedSerializerMixin, serializers.ModelSerializer
):
    """
    Serializer for users in the service provider users endpoint.

    Applies GDPR-aware attribute filtering based on the union of exposed
    fields from all offerings of the service provider. If at least one
    offering exposes an attribute, it is shown.
    """

    # Extra serializer fields exposed/hidden together with their parent attribute.
    USER_ATTRIBUTE_EXTRA_FIELDS = {
        "full_name": {"first_name", "last_name"},
    }

    # Map attribute names to serializer field names
    # For User model, field names match attribute names (unlike OfferingUserSerializer)
    USER_ATTRIBUTE_FIELD_MAP = {
        "username": "username",
        "full_name": "full_name",
        "email": "email",
        "phone_number": "phone_number",
        "organization": "organization",
        "job_title": "job_title",
        "affiliations": "affiliations",
        "registration_method": "registration_method",
        "gender": "gender",
        "personal_title": "personal_title",
        "place_of_birth": "place_of_birth",
        "address": "address",
        "country_of_residence": "country_of_residence",
        "nationality": "nationality",
        "nationalities": "nationalities",
        "organization_country": "organization_country",
        "organization_type": "organization_type",
        "organization_registry_code": "organization_registry_code",
        "organization_vat_code": "organization_vat_code",
        "organization_address": "organization_address",
        "eduperson_assurance": "eduperson_assurance",
        "civil_number": "civil_number",
        "birth_date": "birth_date",
        "identity_source": "identity_source",
        "active_isds": "active_isds",
    }

    affiliations = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Person's affiliation within organization such as student, faculty, staff.",
    )
    nationalities = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="List of all citizenships (ISO 3166-1 alpha-2 codes)",
    )
    eduperson_assurance = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="REFEDS assurance profile URIs from identity provider",
    )
    active_isds = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "List of ISDs that have asserted this user exists. "
            "User is deactivated when this becomes empty."
        ),
    )

    class Meta:
        model = User
        fields = (
            "uuid",
            "username",
            "full_name",
            "first_name",
            "last_name",
            "organization",
            "email",
            "phone_number",
            "projects_count",
            "registration_method",
            "affiliations",
            "is_active",
            # User profile attributes
            "job_title",
            "gender",
            "personal_title",
            "place_of_birth",
            "address",
            "country_of_residence",
            "nationality",
            "nationalities",
            "organization_country",
            "organization_type",
            "organization_registry_code",
            "organization_vat_code",
            "organization_address",
            "eduperson_assurance",
            # Legal and identity attributes
            "civil_number",
            "birth_date",
            "identity_source",
            # Identity Bridge attributes
            "active_isds",
        )

    projects_count = serializers.SerializerMethodField()

    def get_projects_count(self, user) -> int:
        service_provider = self.context["service_provider"]
        projects = resources_provider_consumer_queries.get_service_provider_project_ids(
            service_provider
        )
        content_type = ContentType.objects.get_for_model(structure_models.Project)
        return UserRole.objects.filter(
            user=user, object_id__in=projects, content_type=content_type, is_active=True
        ).count()

    # Default attributes when no config exists
    DEFAULT_EXPOSED_ATTRIBUTES = ["username", "full_name", "email"]

    def _get_service_provider_exposed_attributes(self):
        """
        Get the union of exposed attributes across all service provider offerings.

        Uses request-level caching to avoid repeated database queries.
        Returns the least restrictive set of attributes (union) — if any offering
        exposes a field, it is shown.
        """
        # Check if this is schema generation context - return ALL possible attributes
        # so the OpenAPI schema shows the maximum possible response shape
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return list(self.USER_ATTRIBUTE_FIELD_MAP.keys())

        request = self.context.get("request")
        service_provider = self.context.get("service_provider")

        if not service_provider:
            # Fallback to default if no service provider in context
            return (
                config.DEFAULT_OFFERING_USER_ATTRIBUTES
                or self.DEFAULT_EXPOSED_ATTRIBUTES
            )

        cache_key = f"_sp_exposed_attrs_{service_provider.id}"
        if request and hasattr(request, cache_key):
            return getattr(request, cache_key)

        # Get all offerings for this service provider that can have offering users
        offerings = catalog_models.Offering.objects.filter(
            customer=service_provider.customer,
            plugin_options__service_provider_can_create_offering_user=True,
        ).prefetch_related("user_attribute_config")

        if not offerings.exists():
            # No offerings, use default
            default_attrs = (
                config.DEFAULT_OFFERING_USER_ATTRIBUTES
                or self.DEFAULT_EXPOSED_ATTRIBUTES
            )
            if request:
                setattr(request, cache_key, default_attrs)
            return default_attrs

        # Pre-fetch the constance default once to avoid N+1 queries
        # when multiple offerings lack a user_attribute_config.
        default_attrs = (
            config.DEFAULT_OFFERING_USER_ATTRIBUTES or self.DEFAULT_EXPOSED_ATTRIBUTES
        )

        # Get union of exposed fields from all offerings
        exposed_sets = []
        for offering in offerings:
            exposed_fields = catalog_models.OfferingUserAttributeConfig.get_exposed_fields_for_offering(
                offering, default_attributes=default_attrs
            )
            exposed_sets.append(set(exposed_fields))

        # Union of all sets (least restrictive — if any offering exposes a field, show it)
        if exposed_sets:
            result = set.union(*exposed_sets)
        else:
            result = set()

        result_list = list(result)
        if request:
            setattr(request, cache_key, result_list)
        return result_list

    def get_fields(self):
        fields = super().get_fields()

        try:
            request = self.context["request"]
            user = request.user
        except (KeyError, AttributeError):
            return fields

        # Check if this is schema generation context (drf-spectacular)
        # When generating schema, we want to include all fields
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields

        # Remove is_active for non-staff/non-support users
        if (
            user.is_authenticated
            and "is_active" in fields
            and not user.is_staff
            and not user.is_support
        ):
            del fields["is_active"]

        # Apply GDPR-aware attribute filtering
        exposed_attributes = self._get_service_provider_exposed_attributes()

        # Get serializer field names that should be exposed
        exposed_serializer_fields = {
            self.USER_ATTRIBUTE_FIELD_MAP[attr]
            for attr in exposed_attributes
            if attr in self.USER_ATTRIBUTE_FIELD_MAP
        }
        # Include extra fields linked to exposed attributes
        for attr in exposed_attributes:
            extra = self.USER_ATTRIBUTE_EXTRA_FIELDS.get(attr)
            if extra:
                exposed_serializer_fields.update(extra)

        # Remove user attribute fields that are not exposed
        all_user_attribute_fields = set(self.USER_ATTRIBUTE_FIELD_MAP.values())
        for extra in self.USER_ATTRIBUTE_EXTRA_FIELDS.values():
            all_user_attribute_fields.update(extra)
        fields_to_remove = all_user_attribute_fields - exposed_serializer_fields

        for field_name in fields_to_remove:
            if field_name in fields:
                del fields[field_name]

        return fields


class ProviderOfferingCustomerSerializer(
    core_serializers.RestrictedSerializerMixin,
    core_serializers.AugmentedSerializerMixin,
    serializers.ModelSerializer,
):
    class Meta:
        model = structure_models.Customer
        fields = (
            "uuid",
            "name",
            "slug",
            "abbreviation",
            "phone_number",
            "email",
        )


class MarketplaceProviderCustomerSerializer(ProviderOfferingCustomerSerializer):
    class Meta:
        model = structure_models.Customer
        fields = ProviderOfferingCustomerSerializer.Meta.fields + (
            "uuid",
            "name",
            "slug",
            "abbreviation",
            "phone_number",
            "email",
            "projects_count",
            "users_count",
            "projects",
            "users",
        )

    projects_count = serializers.SerializerMethodField()
    users_count = serializers.SerializerMethodField()
    projects = serializers.SerializerMethodField()
    users = serializers.SerializerMethodField()

    def get_resources(self, customer):
        service_provider = self.context["service_provider"]
        return get_service_provider_resources(service_provider).filter(
            project__customer=customer
        )

    def get_users_qs(self, customer):
        service_provider = self.context["service_provider"]
        user = self.context["view"].request.user
        ids = get_service_provider_user_ids(user, service_provider, customer)

        queryset = User.objects.filter(id__in=ids)
        if config.ENFORCE_USER_CONSENT_FOR_OFFERINGS:
            # Only users with active consent for ToS-required offerings or use offerings that don't require ToS
            queryset = queryset.filter(
                Q(
                    offering_consents__offering__customer=service_provider.customer,
                    offering_consents__offering__plugin_options__service_provider_can_create_offering_user=True,
                    offering_consents__offering__terms_of_service_configs__is_active=True,
                    offering_consents__revocation_date__isnull=True,
                )
                | Q(
                    id__in=provider_accounts_policy.get().holder_ids_on_offerings_without_tos(
                        service_provider
                    )
                )
            )

        return queryset.distinct()

    def get_projects_count(self, customer) -> int:
        return (
            self.get_resources(customer)
            .order_by()
            .values_list("project_id")
            .distinct()
            .count()
        )

    def get_users_count(self, customer) -> int:
        return self.get_users_qs(customer).count()

    @extend_schema_field(ProviderProjectSerializer(many=True))
    def get_projects(self, customer):
        resources = self.get_resources(customer)
        projects = structure_models.Project.available_objects.filter(
            id__in=resources.values_list("project_id")
        )[:5]
        serializer = ProviderProjectSerializer(
            instance=projects, many=True, context=self.context
        )
        return serializer.data

    @extend_schema_field(ProviderUserSerializer(many=True))
    def get_users(self, customer):
        users = self.get_users_qs(customer)[:5]
        serializer = ProviderUserSerializer(
            instance=users, many=True, context=self.context
        )
        return serializer.data
