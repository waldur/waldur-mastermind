import functools
import logging
import uuid as uuid_lib
from typing import Literal

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db.models import QuerySet
from django.urls import resolve
from django.utils.translation import gettext_lazy as _
from drf_spectacular.drainage import set_override
from drf_spectacular.utils import extend_schema_field
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist import utils as checklist_utils
from waldur_core.configuration import config
from waldur_core.core import access
from waldur_core.core import models as core_models
from waldur_core.core import serializers as core_serializers
from waldur_core.core import utils as core_utils
from waldur_core.core.models import (
    User,
    get_ssh_key_fingerprints,
)
from waldur_core.core.validators import validate_ssh_public_key
from waldur_core.permissions import serializers as permission_serializers
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import has_permission, has_permission_on_any_source
from waldur_core.structure import models as structure_models
from waldur_core.structure import serializers as structure_serializers
from waldur_core.structure.enums import ProjectKind
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.accounts import (
    service_accounts as accounts_service_accounts,
)
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.accounts import warnings as account_warnings
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.enums import (
    CourseAccountState,
    OfferingUserRuntimeStates,
    OfferingUserStates,
    OfferingUserStatesType,
    RobotAccountStates,
    ServiceAccountState,
    ServiceAccountStatesType,
)


class AccountOptionsChangeSerializer(serializers.Serializer):
    account_options = catalog_serializers.ProviderAccountOptionsSerializer(
        help_text=(
            "Changes to the provider's account options, merged into the current "
            "ones key by key; a blank value removes a setting."
        )
    )


class AccountSettingChangeSerializer(serializers.Serializer):
    before = catalog_serializers.InheritedAccountSettingSerializer()
    after = catalog_serializers.InheritedAccountSettingSerializer()


class AccountSettingChangesSerializer(serializers.Serializer):
    account_scope = AccountSettingChangeSerializer()
    username_generation_policy = AccountSettingChangeSerializer()
    username_anonymized_prefix = AccountSettingChangeSerializer()
    homedir_prefix = AccountSettingChangeSerializer()
    login_shell = AccountSettingChangeSerializer()


class AccountExampleSerializer(serializers.Serializer):
    username = serializers.CharField(
        allow_blank=True,
        help_text=(
            "The username a person new to the offering would get; placeholders "
            "in angle brackets stand for the person's own values."
        ),
    )
    home_directory = serializers.CharField(allow_blank=True)
    login_shell = serializers.CharField(allow_blank=True)


class AccountRenameSerializer(serializers.Serializer):
    username = serializers.CharField(allow_blank=True)
    new_username = serializers.CharField(
        allow_blank=True,
        allow_null=True,
        help_text="Null when the rename would first allocate a POSIX UID.",
    )
    home_directory = serializers.CharField(allow_blank=True)
    new_home_directory = serializers.CharField(allow_blank=True)


class OfferingAccountPreviewSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()
    settings = AccountSettingChangesSerializer()
    changed = serializers.ListField(child=serializers.CharField())
    example = AccountExampleSerializer()
    renames = AccountRenameSerializer(many=True)
    provider_accounts_kept = serializers.IntegerField(
        help_text="Provider accounts that keep their username and POSIX values."
    )
    accounts_keeping_home_or_shell = serializers.IntegerField(
        help_text=(
            "Existing accounts that keep their home directory and login shell; "
            "the change applies to accounts created afterwards."
        )
    )


class AccountOptionsVersionsSerializer(serializers.Serializer):
    current = catalog_serializers.ProviderAccountOptionsSerializer()
    proposed = catalog_serializers.ProviderAccountOptionsSerializer()


class AccountOptionsPreviewSerializer(serializers.Serializer):
    account_options = AccountOptionsVersionsSerializer()
    warnings = serializers.ListField(
        child=serializers.CharField(),
        help_text=_("Things to settle before saving, e.g. a missing group range."),
    )
    offerings = OfferingAccountPreviewSerializer(many=True)
    renamed = serializers.IntegerField()
    provider_accounts_kept = serializers.IntegerField()
    accounts_keeping_home_or_shell = serializers.IntegerField()
    username_conflicts = serializers.IntegerField(
        help_text=(
            "People whose usernames disagree across offerings. Non-zero blocks "
            "switching to per service provider accounts."
        )
    )


class ServiceProviderComplianceOverviewSerializer(serializers.Serializer):
    """Serializer for service provider compliance statistics overview."""

    offering_uuid = serializers.UUIDField(read_only=True)
    offering_name = serializers.CharField(read_only=True)
    checklist_name = serializers.CharField(read_only=True, allow_null=True)
    total_users = serializers.IntegerField(read_only=True)
    users_with_completions = serializers.IntegerField(read_only=True)
    completed_users = serializers.IntegerField(read_only=True)
    pending_users = serializers.IntegerField(read_only=True)
    compliance_rate = serializers.FloatField(read_only=True)


class ServiceProviderChecklistSummarySerializer(serializers.Serializer):
    """Serializer for service provider checklist summary data."""

    checklist_uuid = serializers.UUIDField(read_only=True)
    checklist_name = serializers.CharField(read_only=True)
    questions_count = serializers.IntegerField(read_only=True)
    offerings_count = serializers.IntegerField(read_only=True)


class SetOfferingsUsernameSerializer(serializers.Serializer):
    user_uuid = serializers.UUIDField(help_text="UUID of the user")
    username = serializers.CharField(
        allow_blank=True, help_text="Username for offering access"
    )


# Response of the profile_field_warnings endpoint: user profile field names
# mapped to the offerings that expose them via OfferingUserAttributeConfig.
# A raw schema, because the keys are dynamic.
PROFILE_FIELD_WARNINGS_SCHEMA = {
    "type": "object",
    "additionalProperties": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "offering_uuid": {"type": "string", "format": "uuid"},
                "offering_name": {"type": "string"},
            },
            "required": ["offering_uuid", "offering_name"],
        },
    },
}


class StateTransitionErrorSerializer(serializers.Serializer):
    detail = serializers.CharField(
        help_text=_("Error message to be displayed to the user")
    )


class NameUUIDSerializer(serializers.Serializer):
    name = serializers.CharField(read_only=True, help_text="Name of the entity")
    uuid = serializers.UUIDField(read_only=True, help_text="UUID of the entity")


logger = logging.getLogger(__name__)


class FingerprintSerializer(serializers.Serializer):
    md5 = serializers.CharField(read_only=True, help_text="MD5 fingerprint of SSH key")
    sha256 = serializers.CharField(
        read_only=True, help_text="SHA256 fingerprint of SSH key"
    )
    sha512 = serializers.CharField(
        read_only=True, help_text="SHA512 fingerprint of SSH key"
    )


class UserProfileAttributeFieldsMixin(serializers.Serializer):
    """
    Read-only ``user_<attr>`` fields for the personal-data attributes an
    offering may expose to its service provider (OfferingUserAttributeConfig).

    Sources are relative to an object with a ``user`` attribute, so the mixin
    serves both offering users and user role grants. Username, full name and
    email are declared by the serializers themselves.
    """

    # Extended profile attributes
    user_phone_number = serializers.ReadOnlyField(source="user.phone_number")
    user_organization = serializers.ReadOnlyField(source="user.organization")
    user_job_title = serializers.ReadOnlyField(source="user.job_title")
    user_affiliations = serializers.ListField(
        child=serializers.CharField(),
        source="user.affiliations",
        read_only=True,
        help_text="Person's affiliation within organization such as student, faculty, staff.",
    )

    # User profile attributes
    user_gender = serializers.ReadOnlyField(source="user.gender")
    user_personal_title = serializers.ReadOnlyField(source="user.personal_title")
    user_place_of_birth = serializers.ReadOnlyField(source="user.place_of_birth")
    user_address = serializers.ReadOnlyField(source="user.address")
    user_country_of_residence = serializers.ReadOnlyField(
        source="user.country_of_residence"
    )
    user_nationality = serializers.ReadOnlyField(source="user.nationality")
    user_nationalities = serializers.ListField(
        child=serializers.CharField(),
        source="user.nationalities",
        read_only=True,
        help_text="List of all citizenships (ISO 3166-1 alpha-2 codes)",
    )
    user_organization_country = serializers.ReadOnlyField(
        source="user.organization_country"
    )
    user_organization_type = serializers.ReadOnlyField(source="user.organization_type")
    user_organization_registry_code = serializers.ReadOnlyField(
        source="user.organization_registry_code"
    )
    user_organization_vat_code = serializers.ReadOnlyField(
        source="user.organization_vat_code"
    )
    user_organization_address = serializers.ReadOnlyField(
        source="user.organization_address"
    )
    user_eduperson_assurance = serializers.ListField(
        child=serializers.CharField(),
        source="user.eduperson_assurance",
        read_only=True,
        help_text="REFEDS assurance profile URIs from identity provider",
    )

    # Legal and identity attributes
    user_civil_number = serializers.ReadOnlyField(source="user.civil_number")
    user_birth_date = serializers.ReadOnlyField(source="user.birth_date")
    user_identity_source = serializers.ReadOnlyField(source="user.identity_source")
    user_uid_number = serializers.ReadOnlyField(source="user.uid_number")
    user_primary_gid = serializers.ReadOnlyField(source="user.primary_gid")

    # Identity Bridge attributes
    user_active_isds = serializers.ListField(
        child=serializers.CharField(),
        source="user.active_isds",
        read_only=True,
        help_text=(
            "List of ISDs that have asserted this user exists. "
            "User is deactivated when this becomes empty."
        ),
    )


# Who OfferingUserSerializer.create lets create an account: the permission held
# on the organization, or its service provider, of the offering the request
# names. Change the two together.
CREATES_OFFERING_USER = access.permission(
    PermissionEnum.CREATE_OFFERING_USER,
    ["offering.customer", "offering.customer.serviceprovider"],
)


# Who OfferingUserSerializer.update and OfferingUserUpdateRestrictionSerializer
# let change an account. Change them together.
UPDATES_OFFERING_USER = access.permission(
    PermissionEnum.UPDATE_OFFERING_USER, ["offering.customer", "offering"]
)


class OfferingUserSerializer(
    UserProfileAttributeFieldsMixin,
    core_serializers.RestrictedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    """
    Serializer for OfferingUser that exposes user attributes based on
    per-offering configuration (OfferingUserAttributeConfig).

    All user attribute fields are defined in the schema for SDK generation.
    At runtime, fields are filtered based on the offering's configuration,
    supporting GDPR compliance by exposing only declared personal data.
    """

    offering = serializers.HyperlinkedRelatedField(
        queryset=catalog_models.Offering.objects.all(),
        view_name="marketplace-provider-offering-detail",
        lookup_field="uuid",
        required=False,
    )
    offering_uuid = serializers.SlugRelatedField(
        queryset=catalog_models.Offering.objects.all(),
        slug_field="uuid",
        required=False,
    )
    offering_name = serializers.ReadOnlyField(source="offering.name")
    user = serializers.HyperlinkedRelatedField(
        queryset=User.objects.all(),
        view_name="user-detail",
        lookup_field="uuid",
        required=False,
    )
    user_uuid = serializers.SlugRelatedField(
        queryset=User.objects.all(), slug_field="uuid", required=False
    )

    # Core user attributes (controlled by OfferingUserAttributeConfig)
    user_username = serializers.ReadOnlyField(source="user.username")
    user_full_name = serializers.ReadOnlyField(source="user.full_name")
    user_first_name = serializers.ReadOnlyField(source="user.first_name")
    user_last_name = serializers.ReadOnlyField(source="user.last_name")
    user_email = serializers.ReadOnlyField(source="user.email")

    customer_uuid = serializers.UUIDField(
        read_only=True, source="offering.customer.uuid"
    )
    customer_name = serializers.ReadOnlyField(source="offering.customer.name")
    # Not part of OfferingUserAttributeConfig: account status, not personal data.
    # Deactivating the Waldur user does not change this offering user's state.
    user_is_active = serializers.BooleanField(
        source="user.is_active",
        read_only=True,
        help_text=(
            "Whether the Waldur account is active. Deactivating the account "
            "does not change this offering user's state."
        ),
    )
    is_restricted = serializers.ReadOnlyField()
    state = serializers.SerializerMethodField()
    runtime_state = serializers.ChoiceField(
        choices=OfferingUserRuntimeStates.VALUES, read_only=True
    )
    warnings = serializers.SerializerMethodField(
        help_text=(
            "What needs the service provider's attention about this account. "
            "Shown to staff, support and the offering's service provider; "
            "empty for everyone else."
        )
    )
    service_provider_comment = serializers.ReadOnlyField()
    service_provider_comment_url = serializers.ReadOnlyField()
    # The provider account this one reads through, when the provider shares
    # accounts across its offerings; null for a per-offering account. Facts
    # about the account, not personal data, so never hidden by the offering's
    # user attribute configuration.
    service_provider_account_uuid = serializers.UUIDField(
        source="service_provider_account.uuid", read_only=True, allow_null=True
    )
    service_provider_account_username = serializers.CharField(
        source="service_provider_account.username", read_only=True, allow_null=True
    )
    has_consent = serializers.SerializerMethodField()
    requires_reconsent = serializers.SerializerMethodField()
    offering_has_active_tos = serializers.SerializerMethodField()
    has_compliance_checklist = serializers.SerializerMethodField()
    has_initial_password = serializers.SerializerMethodField()
    consent_data = serializers.SerializerMethodField()
    is_profile_complete = serializers.SerializerMethodField()
    missing_profile_attributes = serializers.SerializerMethodField()
    uidnumber = serializers.SerializerMethodField()
    primarygroup = serializers.SerializerMethodField()
    login_shell = serializers.SerializerMethodField()
    home_directory = serializers.SerializerMethodField()

    # Extra serializer fields exposed/hidden together with their parent attribute.
    # When expose_full_name is enabled, first/last name are also exposed.
    USER_ATTRIBUTE_EXTRA_FIELDS = {
        "full_name": {"user_first_name", "user_last_name"},
    }

    USER_ATTRIBUTE_FIELD_MAP = {
        "username": "user_username",
        "full_name": "user_full_name",
        "email": "user_email",
        "phone_number": "user_phone_number",
        "organization": "user_organization",
        "job_title": "user_job_title",
        "affiliations": "user_affiliations",
        "gender": "user_gender",
        "personal_title": "user_personal_title",
        "place_of_birth": "user_place_of_birth",
        "address": "user_address",
        "country_of_residence": "user_country_of_residence",
        "nationality": "user_nationality",
        "nationalities": "user_nationalities",
        "organization_country": "user_organization_country",
        "organization_type": "user_organization_type",
        "organization_registry_code": "user_organization_registry_code",
        "organization_vat_code": "user_organization_vat_code",
        "organization_address": "user_organization_address",
        "eduperson_assurance": "user_eduperson_assurance",
        "civil_number": "user_civil_number",
        "birth_date": "user_birth_date",
        "identity_source": "user_identity_source",
        "active_isds": "user_active_isds",
        "uid_number": "user_uid_number",
        "primary_gid": "user_primary_gid",
    }

    class Meta:
        model = accounts_models.OfferingUser
        fields = (
            "url",
            "uuid",
            "user",
            "offering",
            "username",
            "offering_uuid",
            "offering_name",
            "user_uuid",
            # Core user attributes
            "user_username",
            "user_full_name",
            "user_first_name",
            "user_last_name",
            "user_email",
            # Extended profile attributes
            "user_phone_number",
            "user_organization",
            "user_job_title",
            "user_affiliations",
            # User profile attributes
            "user_gender",
            "user_personal_title",
            "user_place_of_birth",
            "user_address",
            "user_country_of_residence",
            "user_nationality",
            "user_nationalities",
            "user_organization_country",
            "user_organization_type",
            "user_organization_registry_code",
            "user_organization_vat_code",
            "user_organization_address",
            "user_eduperson_assurance",
            # Legal and identity attributes
            "user_civil_number",
            "user_birth_date",
            "user_identity_source",
            "user_uid_number",
            "user_primary_gid",
            # Identity Bridge attributes
            "user_active_isds",
            # Other fields
            "created",
            "modified",
            "customer_uuid",
            "customer_name",
            "user_is_active",
            "is_restricted",
            "state",
            "runtime_state",
            "warnings",
            "service_provider_comment",
            "service_provider_comment_url",
            "service_provider_account_uuid",
            "service_provider_account_username",
            "has_consent",
            "requires_reconsent",
            "offering_has_active_tos",
            "has_compliance_checklist",
            "has_initial_password",
            "consent_data",
            "is_profile_complete",
            "missing_profile_attributes",
            "uidnumber",
            "primarygroup",
            "login_shell",
            "home_directory",
        )
        extra_kwargs = dict(
            url={
                "lookup_field": "uuid",
                "view_name": "marketplace-offering-user-detail",
            },
        )

    @extend_schema_field(serializers.ChoiceField(choices=OfferingUserStates.VALUES))
    def get_state(
        self, offering_user: accounts_models.OfferingUser
    ) -> OfferingUserStatesType:
        return offering_user.get_state_display()

    @extend_schema_field(
        serializers.ListField(
            child=serializers.ChoiceField(
                choices=account_warnings.AccountWarnings.VALUES
            )
        )
    )
    def get_warnings(self, offering_user: accounts_models.OfferingUser) -> list[str]:
        request = self.context.get("request")
        if not account_warnings.sees_account_warnings(
            request,
            offering_user.offering,
            self.context.setdefault("_sees_account_warnings", {}),
        ):
            return []
        return account_warnings.account_warnings_of(offering_user)

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_uidnumber(self, offering_user: accounts_models.OfferingUser):
        return (offering_user.backend_metadata or {}).get("uidnumber")

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_primarygroup(self, offering_user: accounts_models.OfferingUser):
        return (offering_user.backend_metadata or {}).get("primarygroup")

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_login_shell(self, offering_user: accounts_models.OfferingUser):
        return (offering_user.backend_metadata or {}).get("loginShell")

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_home_directory(self, offering_user: accounts_models.OfferingUser):
        return (offering_user.backend_metadata or {}).get("homeDir")

    def validate(self, attrs):
        """Refuse writes to fields a provider account owns.

        On a backed account the columns here are a cache of the provider account,
        kept so filtering and ordering keep working. Writing to them directly
        would be silently undone the next time the parent propagates, so say so
        rather than accepting an edit that will not stick.
        """
        instance = self.instance
        if instance is not None and instance.is_provider_backed:
            delegated = {"username"} & set(attrs)
            if delegated:
                raise serializers.ValidationError(
                    {
                        field: _(
                            "This account is owned by the service provider account "
                            "%(uuid)s. Change it there instead; every offering "
                            "account of this user at the provider follows it."
                        )
                        % {"uuid": instance.service_provider_account.uuid.hex}
                        for field in delegated
                    }
                )
        return super().validate(attrs)

    def to_internal_value(self, data):
        # Pre-process data to convert UUID fields to URL fields before field validation
        if self.instance is None:  # Only for creation
            data = data.copy() if hasattr(data, "copy") else dict(data)

            for url_field, uuid_field in (
                ("offering", "offering_uuid"),
                ("user", "user_uuid"),
            ):
                url_provided = url_field in data and data[url_field] is not None
                uuid_provided = uuid_field in data and data[uuid_field] is not None

                if url_provided and uuid_provided:
                    raise serializers.ValidationError(
                        {
                            "non_field_errors": [
                                f"Cannot specify both '{url_field}' URL and '{uuid_field}'. Use one or the other."
                            ]
                        }
                    )

                if not url_provided and not uuid_provided:
                    raise serializers.ValidationError(
                        {
                            "non_field_errors": [
                                f"Either '{url_field}' URL or '{uuid_field}' is required."
                            ]
                        }
                    )

                # If UUID field is provided, convert to URL field format
                if uuid_provided and not url_provided:
                    # Get the field instance to resolve the UUID to the actual object
                    uuid_field_instance = self.fields[uuid_field]
                    url_field_instance = self.fields[url_field]
                    try:
                        # Resolve the UUID to the actual object
                        obj = uuid_field_instance.to_internal_value(data[uuid_field])
                        # Generate the URL for this object
                        request = self.context.get("request")
                        url = url_field_instance.get_url(
                            obj, url_field_instance.view_name, request, format=None
                        )
                        # Remove UUID field and set the URL
                        data.pop(uuid_field)
                        data[url_field] = url
                    except Exception as e:
                        raise serializers.ValidationError({uuid_field: str(e)})

        return super().to_internal_value(data)

    def _has_active_terms_of_service(self, offering) -> bool:
        """Check if offering has active ToS using prefetched data."""
        # Use prefetched terms_of_service_configs to avoid N+1 query
        if (
            hasattr(offering, "_prefetched_objects_cache")
            and "terms_of_service_configs" in offering._prefetched_objects_cache
        ):
            return any(tos.is_active for tos in offering.terms_of_service_configs.all())
        # Fall back to model method if not prefetched
        return offering.has_terms_of_service()

    def _get_active_tos(self, offering):
        """Get active ToS using prefetched data."""
        # Use prefetched terms_of_service_configs to avoid N+1 query
        if (
            hasattr(offering, "_prefetched_objects_cache")
            and "terms_of_service_configs" in offering._prefetched_objects_cache
        ):
            for tos in offering.terms_of_service_configs.all():
                if tos.is_active:
                    return tos
            return None
        # Fall back to query if not prefetched
        return offering.terms_of_service_configs.filter(is_active=True).first()

    def _get_user_consent(self, offering, user):
        """Get user consent using prefetched data."""
        # Use prefetched user_consents to avoid N+1 query
        if (
            hasattr(offering, "_prefetched_objects_cache")
            and "user_consents" in offering._prefetched_objects_cache
        ):
            for consent in offering.user_consents.all():
                if consent.user_id == user.id and consent.revocation_date is None:
                    return consent
            return None
        # Fall back to model method if not prefetched
        return offering.check_user_consent(user)

    def _get_enforce_consent_config(self) -> bool:
        """Get ENFORCE_USER_CONSENT_FOR_OFFERINGS config with request-level caching."""
        request = self.context.get("request")
        if request and hasattr(request, "_enforce_user_consent_cached"):
            return request._enforce_user_consent_cached
        value = config.ENFORCE_USER_CONSENT_FOR_OFFERINGS
        if request:
            request._enforce_user_consent_cached = value
        return value

    def get_has_consent(self, obj) -> bool:
        """Check if the user has active consent for this offering."""
        if not self._has_active_terms_of_service(obj.offering):
            return False
        consent = self._get_user_consent(obj.offering, obj.user)
        return consent is not None

    def get_requires_reconsent(self, obj) -> bool:
        """Check if the user needs to re-consent due to ToS changes."""
        consent = self._get_user_consent(obj.offering, obj.user)
        if not consent:
            return False

        active_tos = self._get_active_tos(obj.offering)
        if not active_tos or not active_tos.requires_reconsent:
            return False
        return active_tos.version != consent.version

    @extend_schema_field(serializers.BooleanField())
    def get_offering_has_active_tos(self, obj) -> bool:
        return self._has_active_terms_of_service(obj.offering)

    def get_has_initial_password(self, offering_user) -> bool:
        """Whether the site agent stored an initial password the user can reveal."""
        return bool(offering_user.initial_password_ciphertext)

    def get_has_compliance_checklist(self, offering_user) -> bool:
        """Check if the offering user has a connected compliance checklist completion."""
        # Check if the offering has compliance requirements
        if not offering_user.offering.compliance_checklist:
            return False

        # Use cached data if available to avoid N+1 queries
        if hasattr(offering_user, "_compliance_completion_exists"):
            return offering_user._compliance_completion_exists

        # Fall back to individual query if not pre-loaded
        offering_user_ct = ContentType.objects.get_for_model(offering_user)
        return checklist_models.ChecklistCompletion.objects.filter(
            scope_content_type=offering_user_ct,
            scope_object_id=offering_user.id,
            checklist=offering_user.offering.compliance_checklist,
        ).exists()

    @extend_schema_field(
        serializers.DictField(
            allow_null=True,
            child=serializers.CharField(),
            help_text="User consent data including uuid, version, and agreement_date",
        )
    )
    def get_consent_data(self, obj):
        """Get the user's consent data for this offering."""
        if not self._get_enforce_consent_config():
            return None

        if not self._has_active_terms_of_service(obj.offering):
            return None

        # Use prefetched user_consents - note: we need any consent for the user,
        # not just active ones, so we iterate through all and find by user
        consent = None
        if (
            hasattr(obj.offering, "_prefetched_objects_cache")
            and "user_consents" in obj.offering._prefetched_objects_cache
        ):
            for c in obj.offering.user_consents.all():
                if c.user_id == obj.user.id:
                    consent = c
                    break
        else:
            consent = obj.offering.user_consents.filter(user=obj.user).first()
        if not consent:
            return None

        return {
            "uuid": str(consent.uuid),
            "version": consent.version,
            "agreement_date": (
                consent.agreement_date.isoformat() if consent.agreement_date else None
            ),
        }

    def _get_missing_attributes(self, obj):
        """Get missing profile attributes for this offering user, with caching."""
        exposed_attributes = self._get_exposed_attributes_cached(obj.offering)
        return accounts_utils.get_missing_profile_attributes(
            obj.user, exposed_attributes
        )

    @extend_schema_field(serializers.BooleanField())
    def get_is_profile_complete(self, obj) -> bool:
        """Whether the user has filled all exposed attributes for this offering."""
        return len(self._get_missing_attributes(obj)) == 0

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_missing_profile_attributes(self, obj) -> list[str]:
        """List of attribute names the user still needs to fill in."""
        return self._get_missing_attributes(obj)

    def get_fields(self):
        """
        Filter user attribute fields based on OfferingUserAttributeConfig.

        During schema generation (swagger_fake_view), all fields are included.
        At runtime, only fields enabled in the offering's config are included.
        """
        request = self.context["request"]
        fields = super().get_fields()

        # Handle UUID field conversion for safe methods
        if request.method in SAFE_METHODS:
            if "user_uuid" in fields:
                fields["user_uuid"] = serializers.UUIDField(source="user.uuid")
            if "offering_uuid" in fields:
                fields["offering_uuid"] = serializers.UUIDField(source="offering.uuid")

        # Skip attribute filtering during schema generation - show all fields in OpenAPI/SDK
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields

        # For detail views with a single instance, filter fields at schema level
        # For list views, filtering happens in to_representation() per-instance
        if self.instance and not isinstance(self.instance, list):
            # Get exposed attributes from the offering's config
            exposed_attributes = catalog_models.OfferingUserAttributeConfig.get_exposed_fields_for_offering(
                self.instance.offering
            )

            # Get serializer field names to keep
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

    def _get_default_offering_user_attributes_cached(self):
        """Get DEFAULT_OFFERING_USER_ATTRIBUTES config with request-level caching."""
        request = self.context.get("request")
        if request and hasattr(request, "_default_offering_user_attrs_cached"):
            return request._default_offering_user_attrs_cached
        value = config.DEFAULT_OFFERING_USER_ATTRIBUTES or [
            "username",
            "full_name",
            "email",
        ]
        if request:
            request._default_offering_user_attrs_cached = value
        return value

    def _get_exposed_attributes_cached(self, offering):
        """Get exposed attributes for an offering with request-level caching."""
        request = self.context.get("request")
        cache_key = f"_offering_exposed_attrs_{offering.id}"

        if request and hasattr(request, cache_key):
            return getattr(request, cache_key)

        # Try to get from offering's config, fallback to cached default
        try:
            exposed_attributes = offering.user_attribute_config.get_exposed_fields()
        except catalog_models.OfferingUserAttributeConfig.DoesNotExist:
            exposed_attributes = self._get_default_offering_user_attributes_cached()

        if request:
            setattr(request, cache_key, exposed_attributes)

        return exposed_attributes

    def to_representation(self, instance):
        """
        Filter user attributes based on offering config during serialization.

        This ensures proper filtering for list views where different offerings
        may have different attribute configurations.
        """
        data = super().to_representation(instance)

        # Skip filtering during schema generation
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return data

        # Get exposed attributes for this specific offering (cached per request)
        exposed_attributes = self._get_exposed_attributes_cached(instance.offering)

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

        # Remove non-exposed user attribute fields from the output
        all_user_attribute_fields = set(self.USER_ATTRIBUTE_FIELD_MAP.values())
        for extra in self.USER_ATTRIBUTE_EXTRA_FIELDS.values():
            all_user_attribute_fields.update(extra)
        fields_to_remove = all_user_attribute_fields - exposed_serializer_fields

        for field_name in fields_to_remove:
            if field_name in data:
                del data[field_name]

        return data

    def create(self, validated_data):
        request = self.context["request"]
        offering: catalog_models.Offering = validated_data["offering"]

        if not has_permission_on_any_source(
            request,
            PermissionEnum.CREATE_OFFERING_USER,
            offering,
            ["customer", "customer.serviceprovider"],
        ):
            raise rf_exceptions.PermissionDenied()

        if not offering.plugin_options.get("service_provider_can_create_offering_user"):
            raise rf_exceptions.ValidationError(
                _("It is not allowed to create users for current offering.")
            )

        # Through the shared creator, so an offering in provider scope gets a
        # backed account here too. Creating the row directly would insert an
        # unbacked one, which is the divergence provider scope exists to
        # remove -- and this is the one public route into it.
        instance, created = accounts_utils.create_offering_user(
            validated_data["user"],
            offering,
            username=validated_data.get("username"),
        )
        if not created:
            raise rf_exceptions.ValidationError(
                _("An account for this user on this offering already exists.")
            )

        # Set state to OK for backward compatibility when username is provided during creation
        if (
            instance.username
            and instance.state == OfferingUserStates.CREATION_REQUESTED
        ):
            instance.set_ok()
            instance.save(update_fields=["state"])

        return instance

    def update(self, instance: accounts_models.OfferingUser, validated_data):
        request = self.context["request"]
        offering = instance.offering

        if not has_permission_on_any_source(
            request,
            PermissionEnum.UPDATE_OFFERING_USER,
            offering,
            ["*", "customer"],
            binding_on_path=True,
        ):
            raise rf_exceptions.PermissionDenied()

        instance = super().update(instance, validated_data)

        return instance


class ProviderUsernameCandidateSerializer(serializers.Serializer):
    """One username competing to survive adoption, with the evidence for choosing it."""

    username = serializers.CharField()
    offering_count = serializers.IntegerField()
    offering_uuids = serializers.ListField(child=serializers.CharField())
    has_active_resources = serializers.BooleanField()
    home_directories = serializers.ListField(child=serializers.CharField())


class ProviderUsernameConflictSerializer(serializers.Serializer):
    """A user whose offering accounts disagree about their username."""

    user_uuid = serializers.CharField()
    user_username = serializers.CharField()
    user_full_name = serializers.CharField()
    candidates = ProviderUsernameCandidateSerializer(many=True)


class AdoptProviderAccountsSerializer(serializers.Serializer):
    """Surviving usernames for the users whose accounts disagree."""

    resolutions = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "User UUID (hex) to the username that survives adoption. Only needed "
            "for users reported by the 'username_conflicts' action."
        ),
    )


class AdoptProviderAccountsResponseSerializer(serializers.Serializer):
    adopted = serializers.IntegerField(help_text="Provider accounts created.")
    backed = serializers.IntegerField(
        help_text="Offering accounts now reading through a provider account."
    )


class ServiceProviderAccountSerializer(
    core_serializers.RestrictedSerializerMixin, serializers.HyperlinkedModelSerializer
):
    """A user's account at a service provider, shared by that provider's offerings."""

    # Read-only rather than writable: the endpoint has no create action, so the
    # only thing a writable identity field could do is re-parent an existing
    # account onto another provider or another person -- silently handing over
    # its username and POSIX identity.
    service_provider = serializers.HyperlinkedRelatedField(
        read_only=True,
        view_name="marketplace-service-provider-detail",
        lookup_field="uuid",
    )
    service_provider_uuid = serializers.ReadOnlyField(source="service_provider.uuid")
    service_provider_name = serializers.ReadOnlyField(
        source="service_provider.customer.name"
    )
    user = serializers.HyperlinkedRelatedField(
        read_only=True,
        view_name="user-detail",
        lookup_field="uuid",
    )
    user_uuid = serializers.ReadOnlyField(source="user.uuid")
    # Null unless every offering the account backs exposes the attribute to
    # the provider; see to_representation.
    user_username = serializers.CharField(
        source="user.username", read_only=True, allow_null=True
    )
    user_full_name = serializers.CharField(
        source="user.full_name", read_only=True, allow_null=True
    )
    user_email = serializers.CharField(
        source="user.email", read_only=True, allow_null=True
    )
    state = serializers.SerializerMethodField()
    uidnumber = serializers.SerializerMethodField()
    primarygroup = serializers.SerializerMethodField()
    login_shell = serializers.SerializerMethodField()
    home_directory = serializers.SerializerMethodField()
    offering_count = serializers.SerializerMethodField()
    # Restriction is enforced per offering -- the GLAuth rendering and the site
    # agent both read OfferingUser.is_restricted, and nothing consults the
    # provider account's copy. Exposing it as writable here would look like a
    # provider-wide switch that silently does nothing, so it is read-only until
    # something actually enforces it.
    is_restricted = serializers.BooleanField(read_only=True)

    class Meta:
        model = accounts_models.ServiceProviderAccount
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "service_provider",
            "service_provider_uuid",
            "service_provider_name",
            "user",
            "user_uuid",
            "user_username",
            "user_full_name",
            "user_email",
            "username",
            "state",
            "runtime_state",
            "is_restricted",
            "service_provider_comment",
            "service_provider_comment_url",
            "uidnumber",
            "primarygroup",
            "login_shell",
            "home_directory",
            "offering_count",
        )
        extra_kwargs = dict(
            url={
                "lookup_field": "uuid",
                "view_name": "marketplace-service-provider-account-detail",
            },
        )

    #: Attributes of the person behind the account, keyed by the exposure
    #: setting that governs each.
    USER_ATTRIBUTE_FIELDS = {
        "username": "user_username",
        "full_name": "user_full_name",
        "email": "user_email",
    }

    def _exposed_attributes(self, account) -> set:
        """What every offering the account backs exposes to the provider.

        The account is shared, so an attribute one of its offerings keeps from
        the provider is kept here too. An account backing no offering exposes
        nothing. Resolved once per offering per request.
        """
        cache = self.context.setdefault("_offering_exposure", {})
        exposed = None
        for offering_user in account.offering_users.all():
            offering = offering_user.offering
            if offering.pk not in cache:
                cache[offering.pk] = set(
                    catalog_models.OfferingUserAttributeConfig.get_exposed_fields_for_scope(
                        offering
                    )
                )
            exposed = (
                cache[offering.pk] if exposed is None else exposed & cache[offering.pk]
            )
        return exposed or set()

    def to_representation(self, instance):
        data = super().to_representation(instance)
        exposed = self._exposed_attributes(instance)
        for attribute, field in self.USER_ATTRIBUTE_FIELDS.items():
            if field in data and attribute not in exposed:
                data[field] = None
        return data

    def validate_username(self, username):
        """One name per provider directory.

        The model carries a partial unique constraint on (service_provider,
        username), but DRF only derives a validator from it when every field of
        the constraint is writable here -- and service_provider is deliberately
        read-only. Without this check a duplicate name would reach the database
        and surface as a 500 instead of a 400. Case-insensitive because the
        directories these names land in (LDAP, POSIX) treat them so.
        """
        if not username or self.instance is None:
            return username
        taken = (
            accounts_models.ServiceProviderAccount.objects.filter(
                service_provider=self.instance.service_provider,
                username__iexact=username,
            )
            .exclude(pk=self.instance.pk)
            .exists()
        )
        if taken:
            raise serializers.ValidationError(
                _("Another account at this service provider already has this username.")
            )
        return username

    @extend_schema_field(serializers.ChoiceField(choices=OfferingUserStates.VALUES))
    def get_state(self, account) -> str:
        return account.get_state_display()

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_uidnumber(self, account):
        return (account.backend_metadata or {}).get("uidnumber")

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_primarygroup(self, account):
        return (account.backend_metadata or {}).get("primarygroup")

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_login_shell(self, account):
        return (account.backend_metadata or {}).get("loginShell")

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_home_directory(self, account):
        return (account.backend_metadata or {}).get("homeDir")

    @extend_schema_field(serializers.IntegerField())
    def get_offering_count(self, account) -> int:
        """How many of the provider's offerings currently read through this account.

        ServiceProviderAccountViewSet annotates this, so a list page costs one
        query instead of a COUNT per row. The fallback keeps the field correct
        for an instance that did not come from that queryset.
        """
        annotated = getattr(account, "offering_count", None)
        if annotated is not None:
            return annotated
        return account.offering_users.count()


class OfferingUserUpdateRestrictionSerializer(serializers.Serializer):
    is_restricted = serializers.BooleanField(
        help_text="Whether the offering user should be restricted from accessing resources"
    )

    def validate(self, attrs):
        request = self.context["request"]
        offering_user = self.instance
        offering = offering_user.offering
        if not has_permission_on_any_source(
            request,
            PermissionEnum.UPDATE_OFFERING_USER,
            offering,
            ["*", "customer"],
            binding_on_path=True,
        ):
            raise rf_exceptions.PermissionDenied()
        return attrs


class OfferingUserUpdateRuntimeStateSerializer(serializers.Serializer):
    runtime_state = serializers.ChoiceField(
        choices=OfferingUserRuntimeStates.VALUES,
        help_text="Operational/access state of the user account.",
    )
    service_provider_comment = core_serializers.HTMLCleanField(
        required=False,
        allow_blank=True,
        help_text="Optional comment explaining the runtime state change.",
    )
    service_provider_comment_url = serializers.URLField(
        required=False,
        allow_blank=True,
        help_text="Optional URL with additional information for the user.",
    )

    def validate(self, attrs):
        request = self.context["request"]
        offering_user = self.instance
        offering = offering_user.offering
        if not has_permission_on_any_source(
            request,
            PermissionEnum.UPDATE_OFFERING_USER,
            offering,
            ["*", "customer"],
            binding_on_path=True,
        ):
            raise rf_exceptions.PermissionDenied()
        if offering_user.state == OfferingUserStates.DELETED:
            raise serializers.ValidationError(
                "Cannot update runtime state for a deleted offering user."
            )
        return attrs


class OfferingUserStateTransitionSerializer(serializers.Serializer):
    comment = core_serializers.HTMLCleanField(
        required=False,
        allow_blank=True,
        help_text="Comment explaining the state transition",
    )
    comment_url = serializers.URLField(
        required=False,
        allow_blank=True,
        help_text="URL reference related to the state transition comment",
    )

    def validate(self, attrs):
        request = self.context["request"]
        offering_user = self.instance
        offering = offering_user.offering

        if not has_permission_on_any_source(
            request,
            PermissionEnum.UPDATE_OFFERING_USER,
            offering,
            ["*", "customer"],
            binding_on_path=True,
        ):
            raise rf_exceptions.PermissionDenied()

        return attrs


class OfferingUserInitialPasswordSerializer(serializers.Serializer):
    """The password the site agent created the user's backend account with."""

    password = serializers.CharField(
        max_length=255,
        trim_whitespace=False,
        help_text=_(
            "The initial password of the user's account at the backend. It stops "
            "working once the user changes it there."
        ),
    )


class OfferingUserSetInitialPasswordSerializer(OfferingUserInitialPasswordSerializer):
    """The agent's request to store an initial password."""

    username = serializers.CharField(
        required=False,
        # Compared exactly with the stored username; trimming would turn a
        # username with surrounding whitespace into a 409 on every pass.
        trim_whitespace=False,
        help_text=_(
            "The offering user's username the password was created for. When "
            "given, the password is refused if the offering user no longer has "
            "it, so a password for a replaced account is never stored."
        ),
    )


class OfferingUserServiceProviderCommentSerializer(serializers.ModelSerializer):
    """Serializer for service providers to update comment fields."""

    service_provider_comment = core_serializers.HTMLCleanField(
        required=False, allow_blank=True
    )

    class Meta:
        model = accounts_models.OfferingUser
        fields = ("service_provider_comment", "service_provider_comment_url")


class BaseServiceAccountSerializer(
    core_serializers.ProtectedFieldsMixin,
    serializers.HyperlinkedModelSerializer,
    core_serializers.AugmentedSerializerMixin,
):
    error_message = serializers.CharField(read_only=True)
    state = serializers.SerializerMethodField()

    class Meta:
        model = accounts_models.BaseServiceAccount
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "username",
            "description",
            "error_message",
            "error_traceback",
            "state",
        )
        read_only_fields = [
            "backend_id",
            "error_message",
            "error_traceback",
        ]

    @extend_schema_field(serializers.ChoiceField(choices=ServiceAccountState.VALUES))
    def get_state(
        self, service_account: accounts_models.BaseServiceAccount
    ) -> ServiceAccountStatesType:
        return service_account.get_state_display()


class BaseScopedServiceAccountSerializer(BaseServiceAccountSerializer):
    token = serializers.SerializerMethodField()
    expires_at = serializers.SerializerMethodField()

    class Meta:
        model = accounts_models.ScopedServiceAccount
        fields = BaseServiceAccountSerializer.Meta.fields + (
            "token",
            "email",
            "expires_at",
            "preferred_identifier",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-service-account-detail",
            },
        }
        # The backend assigns the username on create, and every later backend
        # call addresses the account by it, with a token valid for every
        # tenant. Writable, it let a manager point their own account at
        # another tenant's and close that one.
        read_only_fields = BaseServiceAccountSerializer.Meta.read_only_fields + [
            "username"
        ]

    # Set on create, fixed afterwards, whatever the method: Meta.protected_fields
    # covers only PUT and PATCH. Writable, the scope let a manager move their
    # own account into another tenant's project or customer, or out of every
    # scope with null.
    fields_fixed_after_create = ("project", "customer", "preferred_identifier")

    def get_fields(self):
        fields = super().get_fields()
        if self.instance is not None:
            for name in self.fields_fixed_after_create:
                if name in fields:
                    fields[name].read_only = True
        return fields

    def validate_preferred_identifier(self, value):
        # The backend may name the account after it, and a name outside the
        # allowlist would leave an account Waldur can neither store nor close.
        if value:
            try:
                accounts_service_accounts.validate_account_username(value)
            except accounts_service_accounts.InvalidAccountUsername:
                raise serializers.ValidationError(
                    _(
                        "Use only letters, digits, '.', '_' and '-', "
                        "and not '.' or '..' alone."
                    )
                )
        return value

    def get_token(self, obj) -> str | None:
        if hasattr(obj, "_token"):
            return obj._token
        return None

    def get_expires_at(self, obj) -> str | None:
        if hasattr(obj, "_expires_at"):
            return obj._expires_at
        return None


class ProjectServiceAccountSerializer(BaseScopedServiceAccountSerializer):
    project = serializers.SlugRelatedField(
        queryset=structure_models.Project.available_objects.all(),
        slug_field="uuid",
        allow_null=True,
    )
    project_uuid = serializers.UUIDField(read_only=True, source="project.uuid")
    project_name = serializers.CharField(read_only=True, source="project.name")

    customer_uuid = serializers.UUIDField(
        read_only=True, source="project.customer.uuid"
    )
    customer_name = serializers.CharField(
        read_only=True, source="project.customer.name"
    )
    customer_abbreviation = serializers.CharField(
        read_only=True, source="project.customer.abbreviation"
    )

    class Meta(BaseScopedServiceAccountSerializer.Meta):
        model = accounts_models.ProjectServiceAccount
        fields = BaseScopedServiceAccountSerializer.Meta.fields + (
            "project",
            "project_uuid",
            "project_name",
            "customer_uuid",
            "customer_name",
            "customer_abbreviation",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-project-service-account-detail",
            },
        }


class CustomerServiceAccountSerializer(BaseScopedServiceAccountSerializer):
    customer = serializers.SlugRelatedField(
        queryset=structure_models.Customer.objects.all(),
        slug_field="uuid",
        allow_null=True,
    )
    customer_uuid = serializers.UUIDField(read_only=True, source="customer.uuid")
    customer_name = serializers.CharField(read_only=True, source="customer.name")

    class Meta(BaseScopedServiceAccountSerializer.Meta):
        model = accounts_models.CustomerServiceAccount
        fields = BaseScopedServiceAccountSerializer.Meta.fields + (
            "customer",
            "customer_uuid",
            "customer_name",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-customer-service-account-detail",
            },
        }


# Who RobotAccountSerializer.validate lets create and change a robot account:
# the permission held on the organization of the resource's offering. Change
# them together.
CREATES_ROBOT_ACCOUNT = access.permission(
    PermissionEnum.CREATE_RESOURCE_ROBOT_ACCOUNT, ["resource.offering.customer"]
)


UPDATES_ROBOT_ACCOUNT = access.permission(
    PermissionEnum.UPDATE_RESOURCE_ROBOT_ACCOUNT, ["resource.offering.customer"]
)


class RobotAccountSerializer(BaseServiceAccountSerializer):
    keys = serializers.ListField(child=serializers.CharField(), required=False)
    url = serializers.HyperlinkedIdentityField(
        view_name="marketplace-robot-account-detail", lookup_field="uuid"
    )
    state = serializers.SerializerMethodField()

    @extend_schema_field(serializers.ChoiceField(choices=RobotAccountStates.VALUES))
    def get_state(
        self, robot_account: accounts_models.RobotAccount
    ) -> Literal[
        "Requested",
        "Creating",
        "OK",
        "Requested deletion",
        "Deleted",
        "Error",
    ]:
        return robot_account.get_state_display()

    class Meta:
        model = accounts_models.RobotAccount
        fields = BaseServiceAccountSerializer.Meta.fields + (
            "resource",
            "type",
            "users",
            "keys",
            "backend_id",
            "fingerprints",
            "responsible_user",
            "state",
        )

        protected_fields = ["resource"]
        read_only_fields = BaseServiceAccountSerializer.Meta.read_only_fields + [
            "state",
        ]
        extra_kwargs = dict(
            resource={
                "lookup_field": "uuid",
                "view_name": "marketplace-resource-detail",
            },
            users={"lookup_field": "uuid", "view_name": "user-detail"},
            responsible_user={
                "lookup_field": "uuid",
                "view_name": "user-detail",
                "allow_null": True,
            },
        )

    fingerprints = serializers.SerializerMethodField()

    @extend_schema_field(FingerprintSerializer(many=True))
    def get_fingerprints(self, robot_account):
        fingerprints = []
        for key in robot_account.keys:
            md5_fp, sha256fp, sha512_fp = get_ssh_key_fingerprints(key)
            fingerprints.append(
                {
                    "md5": md5_fp,
                    "sha256": sha256fp,
                    "sha512": sha512_fp,
                }
            )
        return fingerprints

    def validate_keys(self, keys):
        if not isinstance(keys, list):
            raise serializers.ValidationError(
                "JSON list of SSH public keys is expected."
            )
        for key in keys:
            validate_ssh_public_key(key)
        return keys

    def validate(self, validated_data):
        if self.instance:
            resource = self.instance.resource
        else:
            resource = validated_data["resource"]

        request = self.context["request"]
        if self.instance:
            permission = PermissionEnum.UPDATE_RESOURCE_ROBOT_ACCOUNT
        else:
            permission = PermissionEnum.CREATE_RESOURCE_ROBOT_ACCOUNT

        if not has_permission(request, permission, resource.offering.customer):
            raise PermissionDenied()

        if "users" in validated_data:
            users = validated_data["users"]
        elif self.instance:
            users = self.instance.users.all()
        else:
            users = []

        resource_users = accounts_utils.get_resource_users(resource)
        missing_users = set(user.id for user in users) - set(
            user.id for user in resource_users
        )
        if missing_users:
            invalid_user_objects = [user for user in users if user.id in missing_users]
            user_details = []
            for user in invalid_user_objects:
                identifier = user.full_name or user.email
                user_details.append(str(identifier))
            raise serializers.ValidationError(
                f"Users {', '.join(user_details)} should belong to the resource's organization or project, or hold a role on the resource or one of its resource projects."
            )

        responsible_user = validated_data.get("responsible_user")
        if responsible_user and responsible_user not in resource_users:
            identifier = responsible_user.full_name or responsible_user.email
            raise serializers.ValidationError(
                f"The responsible user {identifier} should belong to the resource's organization or project, or hold a role on the resource or one of its resource projects."
            )
        # Only people this request newly links need consent, for every caller
        # including staff. Re-sending links that already exist is allowed, so
        # an edit still succeeds when a linked user has since revoked consent.
        # Reads hide that user from the service provider, and a provider save
        # of that redacted payload does not detach them.
        if accounts_utils.offering_consent_is_enforced(resource.offering) and (
            "users" in validated_data or "responsible_user" in validated_data
        ):
            offering = resource.offering
            existing_users = list(self.instance.users.all()) if self.instance else []
            existing_ids = {user.id for user in existing_users}
            current_responsible_id = (
                self.instance.responsible_user_id if self.instance else None
            )
            people = list(existing_users)
            if "users" in validated_data:
                people.extend(validated_data["users"])
            if responsible_user:
                people.append(responsible_user)
            if current_responsible_id:
                people.append(self.instance.responsible_user)
            consented_ids = accounts_utils.active_offering_consent_user_ids(
                people, offering
            )
            if "users" in validated_data:
                missing_consent = [
                    user
                    for user in validated_data["users"]
                    if user is not None
                    and user.id not in existing_ids
                    and user.id not in consented_ids
                ]
                if missing_consent:
                    names = ", ".join(
                        user.full_name or user.email for user in missing_consent
                    )
                    raise serializers.ValidationError(
                        f"Users {names} have not accepted the Terms of Service for this offering."
                    )
            if (
                "responsible_user" in validated_data
                and responsible_user
                and responsible_user.id != current_responsible_id
                and responsible_user.id not in consented_ids
            ):
                identifier = responsible_user.full_name or responsible_user.email
                raise serializers.ValidationError(
                    f"The responsible user {identifier} has not accepted the Terms of Service for this offering."
                )
            accounts_utils.retain_robot_account_users_hidden_from_caller(
                self.instance,
                validated_data,
                request.user,
                consented_ids,
            )
        return validated_data

    def to_representation(self, instance):
        data = super().to_representation(instance)
        consented_uuids = self._consented_uuids_for_provider(instance)
        if consented_uuids is None:
            return data

        if "users" in data:
            data["users"] = [
                row
                for row in data["users"]
                if self._row_user_uuid(row) in consented_uuids
            ]
        responsible = data.get("responsible_user")
        if responsible and self._row_user_uuid(responsible) not in consented_uuids:
            data["responsible_user"] = None
        if "user_keys" in data:
            data["user_keys"] = [
                row
                for row in data["user_keys"]
                if row.get("user_uuid") in consented_uuids
            ]
        return data

    @staticmethod
    def _row_user_uuid(row):
        # Details rows are nested users; the write serializer renders hyperlinks.
        if isinstance(row, dict):
            return row.get("uuid")
        return uuid_lib.UUID(resolve(core_utils.clear_url(row)).kwargs["uuid"]).hex

    def _consented_uuids_for_provider(self, instance):
        """Uuids to keep, or None when this caller sees every linked user.

        The provider gate and the consent lookup are cached on the serializer
        context once per offering for the whole response, so a list does not
        repeat them per row. Only the consumer-side check runs per account.
        """
        cache = self.context.setdefault("_robot_account_consent_redaction", {})
        resource = instance.resource
        offering = resource.offering
        if offering.pk not in cache:
            cache[offering.pk] = self._load_consented_uuids(offering, cache)
        consented_uuids = cache[offering.pk]
        if consented_uuids is None:
            return None
        if accounts_utils.is_on_consuming_side(resource, cache["scopes"]):
            return None
        return consented_uuids

    def _load_consented_uuids(self, offering, cache):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return None
        if "scopes" not in cache:
            cache["scopes"] = accounts_utils.robot_account_caller_scopes(user)
        if not accounts_utils.is_provider_gated_for_offering(
            user, offering, cache["scopes"]
        ):
            return None
        people = []
        for account in self._accounts_sharing_offering(offering):
            people.extend(account.users.all())
            if account.responsible_user_id:
                people.append(account.responsible_user)
        return {
            person.uuid.hex
            for person in accounts_utils.users_with_active_offering_consent(
                people, offering
            )
        }

    def _accounts_sharing_offering(self, offering):
        # In a list the parent ListSerializer holds the page being rendered.
        parent = self.parent
        accounts = None
        if (
            parent is not None
            and getattr(parent, "many", False)
            and parent.instance is not None
        ):
            accounts = parent.instance
        if accounts is None:
            return [self.instance]
        if isinstance(accounts, QuerySet):
            accounts = list(accounts)
        return [
            account
            for account in accounts
            if account.resource.offering_id == offering.pk
        ]


class RobotAccountErrorSerializer(serializers.Serializer):
    error_message = serializers.CharField(
        required=False, help_text=_("Error message to be saved to the robot account")
    )


class RobotAccountDetailsSerializer(
    core_serializers.RestrictedSerializerMixin, RobotAccountSerializer
):
    users = structure_serializers.BasicUserSerializer(many=True, read_only=True)
    responsible_user = structure_serializers.BasicUserSerializer(
        read_only=True, allow_null=True
    )
    user_keys = serializers.SerializerMethodField()
    resource_uuid = serializers.UUIDField(read_only=True, source="resource.uuid")
    resource_name = serializers.CharField(read_only=True, source="resource.name")
    resource_backend_id = serializers.CharField(
        read_only=True, source="resource.backend_id"
    )
    project_uuid = serializers.UUIDField(read_only=True, source="resource.project.uuid")
    project_name = serializers.CharField(read_only=True, source="resource.project.name")
    customer_uuid = serializers.UUIDField(
        read_only=True, source="resource.project.customer.uuid"
    )
    customer_name = serializers.CharField(
        read_only=True, source="resource.project.customer.name"
    )
    provider_uuid = serializers.UUIDField(
        read_only=True, source="resource.offering.customer.uuid"
    )
    provider_name = serializers.CharField(
        read_only=True, source="resource.offering.customer.name"
    )
    offering_plugin_options = serializers.JSONField(
        read_only=True, source="resource.offering.plugin_options"
    )

    class Meta(RobotAccountSerializer.Meta):
        fields = RobotAccountSerializer.Meta.fields + (
            "user_keys",
            "resource_name",
            "resource_uuid",
            "resource_backend_id",
            "project_name",
            "project_uuid",
            "customer_uuid",
            "customer_name",
            "provider_uuid",
            "provider_name",
            "offering_plugin_options",
        )

    def get_fields(self):
        from waldur_mastermind.marketplace.catalog.serializers import (
            MergedPluginOptionsField,
        )

        fields = super().get_fields()
        if "offering_plugin_options" in fields:
            fields["offering_plugin_options"] = MergedPluginOptionsField(
                read_only=True, source="resource.offering.plugin_options"
            )
        return fields

    @extend_schema_field(structure_serializers.SshKeySerializer(many=True))
    def get_user_keys(self, instance):
        return structure_serializers.SshKeySerializer(
            core_models.SshPublicKey.objects.filter(user__in=instance.users.all()),
            context=self.context,
            many=True,
        ).data


set_override(
    RobotAccountSerializer,
    "optional_fields",
    ["state", "error_message", "error_traceback"],
)


class CourseAccountSerializer(serializers.HyperlinkedModelSerializer):
    project = serializers.SlugRelatedField(
        queryset=structure_models.Project.available_objects.filter(
            kind=ProjectKind.COURSE,
        ),
        slug_field="uuid",
    )
    project_uuid = serializers.UUIDField(read_only=True, source="project.uuid")
    project_name = serializers.CharField(read_only=True, source="project.name")
    project_slug = serializers.CharField(read_only=True, source="project.slug")
    project_start_date = serializers.DateField(
        read_only=True, allow_null=True, source="project.start_date"
    )
    project_end_date = serializers.DateField(
        read_only=True, allow_null=True, source="project.end_date"
    )

    # user is SET_NULL on delete: a course account left over from a failed or
    # partial close can have user=None, so these must tolerate (and emit) null
    # rather than being silently dropped from the response (see get_attribute's
    # SkipField path for a read-only field with no default).
    user_uuid = serializers.UUIDField(
        read_only=True, source="user.uuid", allow_null=True, default=None
    )
    username = serializers.CharField(
        read_only=True, source="user.username", allow_null=True, default=None
    )

    customer_uuid = serializers.UUIDField(
        read_only=True, source="project.customer.uuid"
    )
    customer_name = serializers.CharField(
        read_only=True, source="project.customer.name"
    )

    state = serializers.SerializerMethodField()

    class Meta:
        model = accounts_models.CourseAccount
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "project",
            "project_uuid",
            "project_name",
            "project_slug",
            "project_start_date",
            "project_end_date",
            "user_uuid",
            "username",
            "customer_uuid",
            "customer_name",
            "state",
            "email",
            "description",
            "error_message",
            "error_traceback",
        )
        read_only_fields = [
            "error_message",
            "error_traceback",
        ]
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-course-account-detail",
            },
        }

    @extend_schema_field(serializers.ChoiceField(choices=CourseAccountState.labels))
    def get_state(self, course_account: accounts_models.CourseAccount) -> str:
        return course_account.get_state_display()

    def validate(self, attrs):
        super().validate(attrs)
        project: structure_models.Project = attrs["project"]
        if project.end_date is None:
            message = f"Unable to create a course account for a course project {project} without an end_date"
            logger.error(message)
            raise ValidationError(message)

        return attrs


class CourseAccountCreateNestedSerializer(serializers.HyperlinkedModelSerializer):
    class Meta:
        model = accounts_models.CourseAccount
        fields = (
            "email",
            "description",
        )


class CourseAccountsBulkCreateSerializer(serializers.Serializer):
    course_accounts = CourseAccountCreateNestedSerializer(many=True)
    project = serializers.SlugRelatedField(
        queryset=structure_models.Project.available_objects.filter(
            kind=ProjectKind.COURSE,
        ),
        slug_field="uuid",
    )

    def validate(self, attrs):
        super().validate(attrs)

        # Validate that course_accounts list is not empty
        if not attrs.get("course_accounts"):
            raise ValidationError({"course_accounts": "This field cannot be empty."})

        project: structure_models.Project = attrs["project"]
        if project.end_date is None:
            message = f"Unable to create a course account for a course project {project} without an end_date"
            logger.error(message)
            raise ValidationError(message)

        return attrs


class ProviderUserRoleDetailsSerializer(
    UserProfileAttributeFieldsMixin, permission_serializers.UserRoleDetailsSerializer
):
    """
    A user role grant as the offering's service provider sees it: the role
    details plus the personal-data attributes the offering exposes.

    Username, full name (also as first and last name) and email are returned
    as on every list_users. Each other ``user_<attr>`` field is dropped unless
    the offering's OfferingUserAttributeConfig exposes the attribute. The
    offering comes from ``context["offering"]``; every row of a listing
    shares it.
    """

    # The parts of the full name, for backends that need them apart (e.g. a
    # Keycloak profile). Like the full name itself, they are not gated.
    user_first_name = serializers.ReadOnlyField(source="user.first_name")
    user_last_name = serializers.ReadOnlyField(source="user.last_name")

    # Profile field name -> the attribute name OfferingUserAttributeConfig uses.
    GATED_FIELD_ATTRIBUTES = {
        field_name: attr
        for attr, field_name in OfferingUserSerializer.USER_ATTRIBUTE_FIELD_MAP.items()
        if field_name in UserProfileAttributeFieldsMixin._declared_fields
    }

    class Meta(permission_serializers.UserRoleDetailsSerializer.Meta):
        fields = (
            permission_serializers.UserRoleDetailsSerializer.Meta.fields
            + tuple(UserProfileAttributeFieldsMixin._declared_fields)
            + ("user_first_name", "user_last_name")
        )

    @functools.cached_property
    def _hidden_fields(self) -> set[str]:
        exposed = set(
            catalog_models.OfferingUserAttributeConfig.get_exposed_fields_for_offering(
                self.context["offering"]
            )
        )
        return {
            field_name
            for field_name, attr in self.GATED_FIELD_ATTRIBUTES.items()
            if attr not in exposed
        }

    def to_representation(self, instance):
        data = super().to_representation(instance)
        for field_name in self._hidden_fields:
            data.pop(field_name, None)
        return data


class ServiceProviderOfferingUserComplianceSerializer(serializers.ModelSerializer):
    """Serializer for offering users with compliance status for service providers."""

    user_full_name = serializers.CharField(source="user.get_full_name", read_only=True)
    user_email = serializers.CharField(source="user.email", read_only=True)
    offering_name = serializers.CharField(source="offering.name", read_only=True)
    checklist_name = serializers.CharField(
        source="offering.compliance_checklist.name", read_only=True, allow_null=True
    )
    completion_percentage = serializers.SerializerMethodField()
    compliance_status = serializers.SerializerMethodField()
    last_updated = serializers.SerializerMethodField()

    class Meta:
        model = accounts_models.OfferingUser
        fields = (
            "uuid",
            "user_full_name",
            "user_email",
            "offering_name",
            "checklist_name",
            "username",
            "state",
            "completion_percentage",
            "compliance_status",
            "last_updated",
            "created",
        )
        read_only_fields = fields

    def _get_checklist_completion(self, obj):
        """
        Helper method to retrieve ChecklistCompletion for an OfferingUser.

        Returns:
            tuple: (checklist, completion) where:
                - checklist: The compliance checklist or None if not available
                - completion: ChecklistCompletion instance or None if not found
        """
        checklist = obj.offering.compliance_checklist
        if not checklist:
            return checklist, None

        try:
            content_type = ContentType.objects.get_for_model(obj)
            completion = checklist_models.ChecklistCompletion.objects.get(
                scope_content_type=content_type,
                scope_object_id=obj.id,
                checklist=checklist,
            )
            return checklist, completion
        except checklist_models.ChecklistCompletion.DoesNotExist:
            return checklist, None

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_completion_percentage(self, obj):
        """Get completion percentage for the offering user's checklist."""
        checklist, completion = self._get_checklist_completion(obj)

        if not checklist:
            return None
        if not completion:
            return 0

        return completion.get_completion_percentage()

    @extend_schema_field(serializers.CharField())
    def get_compliance_status(self, obj):
        """Get compliance status: completed, pending, or no_checklist."""
        checklist, completion = self._get_checklist_completion(obj)

        if not checklist:
            return "no_checklist"
        if not completion:
            return "pending"

        return "completed" if completion.is_completed else "pending"

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_last_updated(self, obj):
        """Get the last time the completion was updated."""
        checklist, completion = self._get_checklist_completion(obj)

        if not checklist or not completion:
            return None

        return completion.modified


class UserChecklistCompletionListSerializer(serializers.ListSerializer):
    """
    Handles bulk optimizations for UserChecklistCompletion collections.
    Fetches associated OfferingUser objects ONCE per page and attaches
    them to each instance so child serializers can read them without
    issuing additional queries.
    """

    def to_representation(self, data):
        items = list(data)
        scope_ids = [item.scope_object_id for item in items]
        if scope_ids:
            offering_users_map = {
                ou.id: ou
                for ou in accounts_models.OfferingUser.objects.filter(
                    id__in=scope_ids
                ).select_related("offering", "offering__customer", "user")
            }
            for item in items:
                item._offering_user_cache = offering_users_map.get(item.scope_object_id)
        return super().to_representation(items)


class UserChecklistCompletionOfferingUserSerializer(serializers.ModelSerializer):
    user_full_name = serializers.CharField(source="user.full_name", read_only=True)
    user_email = serializers.EmailField(source="user.email", read_only=True)
    state = serializers.CharField(source="get_state_display", read_only=True)

    class Meta:
        model = accounts_models.OfferingUser
        fields = (
            "uuid",
            "username",
            "user_full_name",
            "user_email",
            "state",
            "is_restricted",
        )


class UserChecklistCompletionSerializer(serializers.ModelSerializer):
    """Serializer for checklist completions associated with user's offering users."""

    offering_user = serializers.SerializerMethodField()
    offering_user_uuid = serializers.SerializerMethodField()
    offering_name = serializers.SerializerMethodField()
    offering_uuid = serializers.SerializerMethodField()
    customer_provider_uuid = serializers.SerializerMethodField()
    customer_provider_name = serializers.SerializerMethodField()
    checklist_name = serializers.CharField(source="checklist.name", read_only=True)
    checklist_uuid = serializers.CharField(source="checklist.uuid", read_only=True)
    checklist_description = serializers.CharField(
        source="checklist.description", read_only=True
    )
    completion_percentage = serializers.SerializerMethodField()
    unanswered_required_questions = serializers.SerializerMethodField()

    class Meta:
        model = checklist_models.ChecklistCompletion
        list_serializer_class = UserChecklistCompletionListSerializer
        fields = (
            "uuid",
            "offering_user",
            "offering_user_uuid",
            "offering_name",
            "offering_uuid",
            "customer_provider_uuid",
            "customer_provider_name",
            "checklist_uuid",
            "checklist_name",
            "checklist_description",
            "is_completed",
            "completion_percentage",
            "unanswered_required_questions",
            "requires_review",
            "reviewed_by",
            "reviewed_at",
            "review_notes",
            "created",
            "modified",
        )
        read_only_fields = fields

    def _get_offering_user(self, obj):
        """Resolve OfferingUser from per-instance cache or the database.

        ``UserChecklistCompletionListSerializer`` populates
        ``_offering_user_cache`` in bulk for list views. For single-object
        views (or any caller that bypasses the list serializer) we fall
        back to a single query and cache the result — including misses
        — on the instance to avoid repeating it across the six method
        fields that consume it.
        """
        if hasattr(obj, "_offering_user_cache"):
            return obj._offering_user_cache
        try:
            obj._offering_user_cache = (
                accounts_models.OfferingUser.objects.select_related(
                    "offering", "user"
                ).get(id=obj.scope_object_id)
            )
        except accounts_models.OfferingUser.DoesNotExist:
            obj._offering_user_cache = None
        return obj._offering_user_cache

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_offering_user_uuid(self, obj):
        """Get the UUID of the associated OfferingUser."""
        offering_user = self._get_offering_user(obj)
        return str(offering_user.uuid) if offering_user else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_offering_name(self, obj):
        """Get the name of the offering."""
        offering_user = self._get_offering_user(obj)
        return offering_user.offering.name if offering_user else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_offering_uuid(self, obj):
        """Get the UUID of the offering."""
        offering_user = self._get_offering_user(obj)
        return str(offering_user.offering.uuid) if offering_user else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_customer_provider_uuid(self, obj):
        """Get the UUID of the provider customer."""
        offering_user = self._get_offering_user(obj)
        return str(offering_user.offering.customer.uuid) if offering_user else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_customer_provider_name(self, obj):
        """Get the name of the provider customer."""
        offering_user = self._get_offering_user(obj)
        return offering_user.offering.customer.name if offering_user else None

    def _get_progress(self, obj):
        """The completion's progress from the answers and questions the view
        prefetched, worked out once."""
        if getattr(self, "_progress_for", None) is not obj:
            self._progress_for = obj
            self._progress = obj.get_progress(
                checklist_utils.latest_answers_by_question(obj.answers.all()),
                list(obj.checklist.questions.all()),
            )
        return self._progress

    @extend_schema_field(serializers.FloatField(min_value=0, max_value=100))
    def get_completion_percentage(self, obj):
        """Percentage of the questions shown to the user that have an answer."""
        return self._get_progress(obj).percentage

    @extend_schema_field(serializers.IntegerField(min_value=0))
    def get_unanswered_required_questions(self, obj):
        """Count of required questions shown to the user that have no answer."""
        return len(self._get_progress(obj).unanswered_required_question_ids)

    @extend_schema_field(UserChecklistCompletionOfferingUserSerializer(allow_null=True))
    def get_offering_user(self, obj):
        """Get the optimized representation of the associated OfferingUser."""
        offering_user = self._get_offering_user(obj)
        if not offering_user:
            return None
        return UserChecklistCompletionOfferingUserSerializer(
            offering_user, context=self.context
        ).data

    def validate(self, attrs):
        request = self.context["request"]
        offering_user = self.instance
        offering = offering_user.offering

        if not has_permission(
            request, PermissionEnum.UPDATE_OFFERING_USER, offering.customer
        ):
            raise rf_exceptions.PermissionDenied()

        return attrs


class OfferingUserWarningCountsSerializer(serializers.Serializer):
    """How many of the offering's accounts carry each account warning."""

    no_username = serializers.IntegerField()
    stuck_creating = serializers.IntegerField()
    stuck_validation = serializers.IntegerField()
    stuck_deleting = serializers.IntegerField()
    error = serializers.IntegerField()
    error_without_reason = serializers.IntegerField()
    without_access = serializers.IntegerField()
    restricted = serializers.IntegerField()
    username_conflict = serializers.IntegerField()
    not_provider_backed = serializers.IntegerField()
    missing_posix_ids = serializers.IntegerField()


class AccountCreationFailureSerializer(serializers.Serializer):
    reason = serializers.CharField()
    created = serializers.DateTimeField()


class WarningProjectSerializer(serializers.Serializer):
    uuid = serializers.UUIDField()
    name = serializers.CharField()


class MissingOfferingUserSerializer(serializers.Serializer):
    """A member expected to hold an account on the offering who has none."""

    kind = serializers.ChoiceField(
        choices=[
            account_warnings.MissingAccountKinds.MISSING,
            account_warnings.MissingAccountKinds.WAITING_FOR_CONSENT,
        ],
        help_text=(
            "missing: Waldur should have created the account. "
            "waiting_for_consent: the user has not accepted the offering's terms "
            "of service, which the account waits for."
        ),
    )
    user_uuid = serializers.UUIDField(source="user.uuid")
    user_username = serializers.CharField(
        source="user.username",
        required=False,
        help_text="Present when the offering exposes usernames to its provider.",
    )
    user_full_name = serializers.CharField(
        source="user.full_name",
        required=False,
        help_text=(
            "Present when the offering exposes full names to its provider and "
            "the user is not waiting for consent."
        ),
    )
    user_email = serializers.EmailField(
        source="user.email",
        allow_blank=True,
        required=False,
        help_text=(
            "Present when the offering exposes emails to its provider and the "
            "user is not waiting for consent."
        ),
    )
    projects = WarningProjectSerializer(many=True)
    last_failure = AccountCreationFailureSerializer(
        allow_null=True,
        help_text="The latest reported failure to create the account, if any.",
    )

    # Shared with the offering users list: what the provider may see of a user.
    USER_ATTRIBUTE_FIELDS = {
        "username": "user_username",
        "full_name": "user_full_name",
        "email": "user_email",
    }
    # A user who has not accepted the offering's terms has not agreed to share
    # their profile with its provider yet.
    WITHHELD_UNTIL_CONSENT = ("user_full_name", "user_email")

    def to_representation(self, instance):
        data = super().to_representation(instance)
        exposed = self.context.get("exposed_attributes")
        if exposed is not None:
            for attribute, field_name in self.USER_ATTRIBUTE_FIELDS.items():
                if attribute not in exposed:
                    data.pop(field_name, None)
        if instance["kind"] == account_warnings.MissingAccountKinds.WAITING_FOR_CONSENT:
            for field_name in self.WITHHELD_UNTIL_CONSENT:
                data.pop(field_name, None)
        return data


class OfferingLevelWarningSerializer(serializers.Serializer):
    code = serializers.ChoiceField(
        choices=[
            account_warnings.OfferingLevelWarnings.USERNAMES_NOT_GENERATED,
            account_warnings.OfferingLevelWarnings.USERNAMES_DISABLED,
            account_warnings.OfferingLevelWarnings.AGENT_DISCONNECTED,
        ],
        help_text=(
            "usernames_not_generated: the username policy is service_provider "
            "and accounts have waited longer than OFFERING_USER_STUCK_AFTER_HOURS "
            "for the provider, or its site agent, to set their usernames. "
            "usernames_disabled: the policy is service_provider but "
            "service_provider_can_create_offering_user is off, so the site agent "
            "generates no usernames and skips membership sync. "
            "agent_disconnected: a site agent integration of the offering has "
            "stopped reporting."
        ),
    )
    count = serializers.IntegerField(
        help_text=(
            "Accounts waiting for a username, members left without an account, "
            "or disconnected integrations."
        )
    )


class ResourceWarningSerializer(serializers.Serializer):
    resource_uuid = serializers.UUIDField(source="resource.uuid")
    resource_name = serializers.CharField(source="resource.name")
    project_uuid = serializers.UUIDField(source="resource.project.uuid")
    project_name = serializers.CharField(source="resource.project.name")
    codes = serializers.ListField(
        child=serializers.ChoiceField(
            choices=[
                account_warnings.ResourceWarnings.NO_BACKEND_ID,
                account_warnings.ResourceWarnings.MEMBER_ACCESS_RESTRICTED,
                account_warnings.ResourceWarnings.NOT_SYNCED,
            ]
        ),
        help_text=(
            "no_backend_id: the site agent leaves the resource out of membership "
            "sync. member_access_restricted: members are given no access. "
            "not_synced: the site agent has run membership sync on the "
            "offering, but not on this resource within the threshold."
        ),
    )


class OfferingUserWarningsSerializer(serializers.Serializer):
    account_warnings = OfferingUserWarningCountsSerializer()
    missing_accounts = MissingOfferingUserSerializer(many=True)
    hidden_incomplete_profile = serializers.IntegerField(
        help_text=(
            "Accounts hidden from service providers because profile completeness "
            "is enforced and their user's profile is incomplete."
        )
    )
    offering_warnings = OfferingLevelWarningSerializer(many=True)
    resources = ResourceWarningSerializer(many=True)
