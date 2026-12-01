import base64
import copy
import datetime
import logging
from decimal import Decimal

import reversion
import tomli_w
from dateutil.relativedelta import relativedelta
from django.contrib.contenttypes.models import ContentType
from django.contrib.contenttypes.prefetch import GenericPrefetch
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.base import ContentFile
from django.db import connection, transaction
from django.db.models import (
    CharField,
    Count,
    DecimalField,
    F,
    Func,
    OuterRef,
    Prefetch,
    Q,
)
from django.db.models.aggregates import Sum
from django.db.models.fields import IntegerField
from django.db.models.functions import Coalesce, Lower, Trim, TruncDate, TruncMonth
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import cache_page
from django.views.decorators.csrf import csrf_exempt
from django_filters.rest_framework import DjangoFilterBackend
from django_fsm import TransitionNotAllowed
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_view,
)
from rest_framework import exceptions as rf_exceptions
from rest_framework import (
    mixins,
    response,
    status,
    views,
)
from rest_framework import permissions as rf_permissions
from rest_framework import (
    serializers as drf_serializers,
)
from rest_framework import viewsets as rf_viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.filters import OrderingFilter
from rest_framework.generics import ListAPIView
from rest_framework.permissions import SAFE_METHODS
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import Serializer

from waldur_core.checklist import models as checklist_models
from waldur_core.configuration import config
from waldur_core.core import access, yaml_utils
from waldur_core.core import models as core_models
from waldur_core.core import permissions as core_permissions
from waldur_core.core import utils as core_utils
from waldur_core.core import validators as core_validators
from waldur_core.core import views as core_views
from waldur_core.core.enums import CoreStates
from waldur_core.core.facets import FacetsMixin
from waldur_core.core.mixins import EagerLoadMixin
from waldur_core.core.models import User
from waldur_core.core.pagination import LinkHeaderPagination
from waldur_core.core.permissions import has_staff_access
from waldur_core.core.renderers import PlainTextRenderer
from waldur_core.core.serializers import (
    EmptySerializer,
    StatusSerializer,
)
from waldur_core.core.utils import (
    is_uuid_like,
    month_start,
)
from waldur_core.logging import event_logger
from waldur_core.logging import models as logging_models
from waldur_core.logging.enums import EventType
from waldur_core.media import utils as media_utils
from waldur_core.permissions import models as permission_models
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.filters import UserPermissionFilter
from waldur_core.permissions.fixtures import (
    CustomerRole,
)
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import (
    check_pat_support_scope,
    get_user_ids,
    has_permission,
    has_permission_on_any_source,
    permission_factory,
)
from waldur_core.permissions.views import UserRoleMixin
from waldur_core.quotas.models import QuotaUsage
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import models as structure_models
from waldur_core.structure import permissions as structure_permissions
from waldur_core.structure import serializers as structure_serializers
from waldur_core.structure import utils as structure_utils
from waldur_core.structure.executors import ServiceSettingsPullExecutor
from waldur_core.structure.managers import (
    filter_queryset_by_user_ip,
    filter_queryset_for_user,
    get_connected_customers,
    get_connected_projects,
    get_organization_groups,
)
from waldur_core.structure.registry import SupportedServices
from waldur_core.structure.utils import get_identity_provider_name
from waldur_core.structure.utils_data_access import bulk_log_user_data_access
from waldur_core.users.affiliations import parse_affiliation
from waldur_mastermind.common.serializers import K8S_CLUSTER_CONFIG_FIELD_TYPE
from waldur_mastermind.marketplace import (
    billing_mode,
    dependents,
    display_limits,
    hooks,
    k8s_sites,
    models,
    offering_templates,
    permissions,
    plugins,
    utils,
)
from waldur_mastermind.marketplace import permissions as marketplace_permissions
from waldur_mastermind.marketplace.accounts import filters as accounts_filters
from waldur_mastermind.marketplace.accounts import provider_accounts
from waldur_mastermind.marketplace.accounts import serializers as accounts_serializers
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.api_keys import (
    key_spending_limits as api_key_spending_limits,
)
from waldur_mastermind.marketplace.api_keys import serializers as api_keys_serializers
from waldur_mastermind.marketplace.api_keys import (
    spending_limits,
)
from waldur_mastermind.marketplace.catalog import filters as catalog_filters
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.catalog.handlers import get_plan_scopes
from waldur_mastermind.marketplace.catalog.utils import validate_attributes
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_TENANT_OFFERING,
    PLAN_MODE_BY_SWITCH_MODE,
    SITE_AGENT_OFFERING,
    BillingModes,
    BillingTypes,
    LimitPeriods,
    OfferingStates,
    OfferingUserStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
    RobotAccountStates,
    normalize_offering_type,
)
from waldur_mastermind.marketplace.import_fields import (
    COMPONENT_IMPORT_FIELDS,
    ENDPOINT_IMPORT_FIELDS,
    OFFERING_IMPORT_FIELDS,
    PLAN_COMPONENT_IMPORT_FIELDS,
    PLAN_IMPORT_FIELDS,
    TERMS_OF_SERVICE_IMPORT_FIELDS,
)
from waldur_mastermind.marketplace.maintenance import (
    reservations as maintenance_reservations,
)
from waldur_mastermind.marketplace.maintenance import (
    serializers as maintenance_serializers,
)
from waldur_mastermind.marketplace.managers import (
    OFFERING_PERMISSIONS_VISIBILITY,
    OfferingQuerySet,
    ResourceQuerySet,
    filter_offering_permissions,
    get_connected_offerings,
    get_connected_offerings_by_permission,
)
from waldur_mastermind.marketplace.offering_templates import (
    serializers as offering_templates_serializers,
)
from waldur_mastermind.marketplace.orders import filters as orders_filters
from waldur_mastermind.marketplace.orders import order_flow_description
from waldur_mastermind.marketplace.orders import serializers as orders_serializers
from waldur_mastermind.marketplace.posix import glauth as posix_glauth
from waldur_mastermind.marketplace.posix import ids as posix_ids
from waldur_mastermind.marketplace.posix import project_groups
from waldur_mastermind.marketplace.posix import serializers as posix_serializers
from waldur_mastermind.marketplace.resources import filters as resources_filters
from waldur_mastermind.marketplace.resources import serializers as resources_serializers
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.shared.permissions import (
    any_permission,  # noqa: F401
)
from waldur_mastermind.marketplace.shared.public_access import (  # noqa: F401
    PUBLIC_CATALOG_ACCESS,
    PublicViewsetMixin,
)
from waldur_mastermind.marketplace.site_agent import (
    agent_configuration as site_agent_configuration,
)
from waldur_mastermind.marketplace.site_agent import (
    agent_import_serializers,
    consistency,
)
from waldur_mastermind.marketplace.site_agent import (
    serializers as site_agent_serializers,
)
from waldur_mastermind.marketplace.site_agent import utils as site_agent_utils
from waldur_mastermind.marketplace.slurm_qos import serializers as slurm_qos_serializers
from waldur_mastermind.marketplace.software_catalog import (
    serializers as software_catalog_serializers,
)
from waldur_mastermind.marketplace.usage import derived_limits
from waldur_mastermind.marketplace.usage import serializers as usage_serializers
from waldur_mastermind.marketplace.usage.views import PlanUsageReporter
from waldur_mastermind.marketplace.utils import validate_endpoint_domain

logger = logging.getLogger(__name__)


# Permission scopes accepting an offering-level role.
#
# has_permission_on_any_source walks only the paths listed here, so omitting
# "offering" means a role granted on the offering itself (OFFERING.MANAGER) is
# never consulted and the caller has to hold a customer-wide role instead. Both
# scopes are listed wherever an offering-level grant should be sufficient.
#
# The provider's actions on one resource that use it opt in to binding_on_path:
# each changes the resource and what belongs to it alone, so a token bound to the
# offering or its provider may use a role on the offering's organization.
OFFERING_SCOPED_SOURCES = ["offering", "offering.customer"]


# A service provider manager holds their role on the ServiceProvider itself,
# while organization owners hold theirs on its customer; accept either.
SERVICE_PROVIDER_SOURCES = ["*", "customer"]


def on_url_service_provider(permission, sources=SERVICE_PROVIDER_SOURCES) -> dict:
    """``permission`` on the service provider named in the URL, as the views
    nested under it check it: on any of ``sources`` of the provider, ``"*"``
    being the provider itself."""
    return access.permission(
        permission,
        [
            "service_provider" if source == "*" else f"service_provider.{source}"
            for source in sources
        ],
    )


# The same two holders, reached from an offering: the provider's organization
# and the ServiceProvider record behind it.
OFFERING_PROVIDER_SOURCES = ["customer", "customer.serviceprovider"]


# Who may report usage for an offering's resources: an offering manager on the
# offering, an owner on its organization, a service provider manager on the
# ServiceProvider record.
USAGE_REPORTER_SOURCES = ["*", *OFFERING_PROVIDER_SOURCES]


# The same, reached from a component usage.
USER_USAGE_REPORTER_SOURCES = [
    "resource.offering",
    *(f"resource.offering.{source}" for source in OFFERING_PROVIDER_SOURCES),
]


# Provider side of an order; defined with the checks that read it too.
ORDER_PROVIDER_SOURCES = permissions.ORDER_PROVIDER_SOURCES


# Where an offering's provider-side settings may be administered from
# (OFFERING_ADMIN_SOURCES, which can_see_secret_options reads), reached from
# one of its resources.
RESOURCE_OFFERING_ADMIN_SOURCES = [
    "offering" if source == "*" else f"offering.{source}"
    for source in catalog_utils.OFFERING_ADMIN_SOURCES
]


def readable_by_support(permission_function):
    """Let global support through a read gate otherwise held by scoped roles.

    Support can read every other reporting endpoint; an oversight body given
    that role should not lose the provider-level reports.
    """

    def check(request, view, scope=None):
        user = request.user
        if user.is_active and user.is_support and check_pat_support_scope(request):
            return
        permission_function(request, view, scope)

    # ActionsPermission hands the object to checks that carry `sources`.
    for attribute in ("permission", "sources"):
        if hasattr(permission_function, attribute):
            setattr(check, attribute, getattr(permission_function, attribute))
    check.access_entries = [
        access.any_of(
            access.staff_or_support(), *access.describe_check(permission_function)
        )
    ]
    check.needs_object = access.needs_object(permission_function)

    return check


def _stamp_glauth_integration_status(offering, request):
    """Mark this offering's GLAUTH_SYNC integration as active and timestamped."""
    integration_status, _ = models.IntegrationStatus.objects.get_or_create(
        offering=offering,
        agent_type=models.IntegrationStatus.AgentTypes.GLAUTH_SYNC,
    )
    integration_status.set_last_request_timestamp()
    integration_status.service_name = request.headers.get("User-Agent", "")
    integration_status.set_backend_active()
    integration_status.save()


def _strip_internal(tree: dict) -> dict:
    """Drop the private keys that `build_glauth_tree` carries for the TOML emitter."""
    return {k: v for k, v in tree.items() if not k.startswith("_")}


def _glauth_users_for_toml(user_records):
    prepared = []
    for user in user_records:
        record = dict(user)
        custom_attributes = record.get("customattributes")
        if custom_attributes is not None:
            record["customattributes"] = [custom_attributes]
        prepared.append(record)
    return prepared


def _glauth_toml(groups, users) -> str:
    """GLAuth TOML for ``groups`` and ``users`` records.

    Groups are rendered as ``[[groups]]`` array-of-tables blocks rather than
    letting tomli_w emit a top-level ``groups = [ {..}, .. ]`` inline array.
    GLAuth's config backend (and the glauth image, which *concatenates* this
    output onto a base config that already declares its service-account
    ``[[groups]]``) requires array-of-tables so the groups accumulate into one
    list. A bare ``groups = [...]`` key collides with the pre-existing
    ``[[groups]]`` and is dropped, so none of the Waldur project/role groups
    reach LDAP. Emitting ``[[groups]]`` parses to the identical structure while
    merging cleanly.
    """
    group_blocks = "".join(
        "[[groups]]\n"
        + tomli_w.dumps({"name": group["name"], "gidnumber": int(group["gidnumber"])})
        for group in groups
    )
    users_toml = tomli_w.dumps({"users": _glauth_users_for_toml(users)})
    return group_blocks + users_toml


def _render_glauth_toml(offering, *, resource_filter=None) -> str:
    """Render the glauth TOML config for an offering or single resource.

    Builds the structured tree, then derives the TOML output from it so
    the role-aware ``[[groups]]`` blocks and per-user ``otherGroups``
    additions stay aligned with what `glauth_tree` returns.
    """
    tree = posix_glauth.build_glauth_tree(offering, resource_filter=resource_filter)

    user_data = posix_glauth.generate_glauth_records_for_offering_users(
        offering,
        tree["_offering_users"],
        extra_user_gids=tree["_user_role_gids"],
    )

    robot_qs = models.RobotAccount.objects.filter(resource__offering=offering)
    if resource_filter is not None:
        robot_qs = robot_qs.filter(resource=resource_filter)
    robot_data = posix_glauth.generate_glauth_records_for_robot_accounts(
        offering, robot_qs
    )

    groups = user_data["groups"] + robot_data["groups"]
    for group in tree["groups"]:
        # Per-user personal groups are already emitted by
        # generate_glauth_records_for_offering_users above; the tree carries them
        # only so the JSON view can show them. Skip here to avoid double-emitting.
        if group.get("kind") == "personal":
            continue
        groups.append(
            {
                "name": group["name"],
                "gidnumber": int(group["gid"]),
            }
        )

    return _glauth_toml(groups, user_data["users"] + robot_data["users"])


class BaseMarketplaceView(core_views.ActionsViewSet):
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    update_permissions = partial_update_permissions = destroy_permissions = [
        structure_permissions.is_owner
    ]


class ConnectedOfferingDetailsMixin:
    """Mixin to provide offering details action for connected resources."""

    @extend_schema(
        summary="Get offering details",
        description="Returns details of the offering connected to the requested object.",
        responses=catalog_serializers.PublicOfferingDetailsSerializer,
        filters=False,
    )
    @action(detail=True, methods=["get"])
    def offering(self, request, *args, **kwargs):
        requested_object = self.get_object()
        if hasattr(requested_object, "offering"):
            offering = requested_object.offering
            serializer = catalog_serializers.PublicOfferingDetailsSerializer(
                instance=offering, context=self.get_serializer_context()
            )
            return Response(serializer.data, status=status.HTTP_200_OK)
        else:
            return Response(status.HTTP_204_NO_CONTENT)


@access.describes(
    access.custom(
        "Reading the code takes "
        f"{PermissionEnum.GET_SERVICE_PROVIDER_API_SECRET_CODE.value} on the "
        "service provider's organization or site-wide; any other method "
        "generates a new one and takes "
        f"{PermissionEnum.GENERATE_SERVICE_PROVIDER_API_SECRET_CODE.value} in the "
        "same places. Staff pass both."
    ),
    needs_object=True,
)
def can_use_api_secret_code(request, view, obj: models.ServiceProvider | None = None):
    if not obj:
        return
    # As the action tells reading from generating: a safe method (GET, HEAD)
    # reads, any other generates a new code.
    if request.method in SAFE_METHODS:
        permission = PermissionEnum.GET_SERVICE_PROVIDER_API_SECRET_CODE
    else:
        permission = PermissionEnum.GENERATE_SERVICE_PROVIDER_API_SECRET_CODE
    if not has_permission(request, permission, obj.customer):
        raise PermissionDenied()


def service_provider_has_no_active_offerings(service_provider):
    if service_provider.has_active_offerings:
        raise rf_exceptions.ValidationError(
            _("Service provider has active offerings. Please archive them first.")
        )


# Who may list and retrieve service providers: PublicViewsetMixin.get_permissions
# lets anonymous callers in when the setting is on. Change the two together.
SERVICE_PROVIDER_DIRECTORY_ACCESS = access.custom(
    "Any signed-in user, and anyone at all when ANONYMOUS_USER_CAN_VIEW_OFFERINGS "
    "is on."
)


# Who may read the site agent configuration of a service provider's offerings:
# who may generate its configuration file reads every offering; anyone else
# only the offerings whose own site_agent_config they may read, such as a site
# agent whose token is bound to them.
SITE_AGENT_CONFIG_ACCESS = access.custom(
    "SERVICE_PROVIDER.GET_API_SECRET_CODE on the organization for every site "
    "agent offering; otherwise the offerings whose own site_agent_config the "
    "caller may read, refused when there is none."
)


@extend_schema_view(
    list=extend_schema(
        summary="List service providers",
        description="Returns a paginated list of service providers.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a service provider",
        description="Returns details of a specific service provider.",
    ),
    create=extend_schema(
        summary="Create a service provider",
        description="Creates a new service provider profile for a customer.",
    ),
    update=extend_schema(
        summary="Update a service provider",
        description="Updates an existing service provider profile.",
    ),
    partial_update=extend_schema(
        summary="Partially update a service provider",
        description="Partially updates an existing service provider profile.",
    ),
    destroy=extend_schema(
        summary="Delete a service provider",
        description="Deletes a service provider profile. Only possible if there are no active offerings.",
    ),
)
class ServiceProviderViewSet(UserRoleMixin, PublicViewsetMixin, BaseMarketplaceView):
    queryset = models.ServiceProvider.objects.all().order_by("customer__name")
    serializer_class = catalog_serializers.ServiceProviderSerializer
    filterset_class = catalog_filters.ServiceProviderFilter

    # add_user, update_user and delete_user are described by UserRoleMixin:
    # an owner manages the provider's team like any other scope's (#986).
    access_declarations = {
        # Service providers are a public directory: the queryset is not
        # narrowed, and PublicViewsetMixin opens it to anonymous callers too.
        "list": [SERVICE_PROVIDER_DIRECTORY_ACCESS],
        "retrieve": [SERVICE_PROVIDER_DIRECTORY_ACCESS],
        "create": [permissions.REGISTERS_SERVICE_PROVIDER],
        "site_agent_config": [SITE_AGENT_CONFIG_ACCESS],
    }

    @extend_schema(
        operation_id="service_provider_api_secret_code_retrieve",
        summary="Get service provider API secret code",
        description="Returns the API secret code for a service provider. Requires service provider owner permission.",
        request=None,
        responses={
            status.HTTP_200_OK: catalog_serializers.ServiceProviderApiSecretCodeSerializer
        },
        filters=False,
        methods=["GET"],
    )
    @extend_schema(
        operation_id="service_provider_api_secret_code_generate",
        summary="Generate new service provider API secret code",
        description="Generates a new API secret code for a service provider, invalidating the old one. Requires service provider owner permission.",
        request=None,
        responses={
            status.HTTP_200_OK: catalog_serializers.ServiceProviderApiSecretCodeSerializer
        },
        methods=["POST"],
    )
    @action(detail=True, methods=["GET", "POST"])
    def api_secret_code(self, request, uuid=None):
        service_provider: models.ServiceProvider = self.get_object()
        # HEAD is a safe method: CSRF protection lets it through, so it must
        # not change anything.
        if request.method in SAFE_METHODS:
            return Response(
                {"api_secret_code": service_provider.api_secret_code},
                status=status.HTTP_200_OK,
            )
        else:
            service_provider.generate_api_secret_code()
            service_provider.save()
            return Response(
                {
                    "detail": _("Api secret code updated."),
                    "api_secret_code": service_provider.api_secret_code,
                },
                status=status.HTTP_200_OK,
            )

    api_secret_code_permissions = [can_use_api_secret_code]

    destroy_permissions = [structure_permissions.is_owner]
    destroy_validators = [service_provider_has_no_active_offerings]

    set_offerings_username_permissions = [
        permission_factory(
            PermissionEnum.SET_SERVICE_PROVIDER_OFFERINGS_USERNAME,
            ["customer"],
        )
    ]

    @extend_schema(
        summary="Set offering username for a user",
        description="Sets or updates the offering-specific username for a user across all offerings managed by the service provider that the user has access to.",
        request=catalog_serializers.SetOfferingsUsernameSerializer,
        responses={status.HTTP_201_CREATED: None},
    )
    @action(detail=True, methods=["POST"])
    def set_offerings_username(self, request, uuid=None):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user_uuid = serializer.validated_data["user_uuid"]
        username = serializer.validated_data["username"]

        try:
            user = core_models.User.objects.get(uuid=user_uuid)
        except core_models.User.DoesNotExist:
            validation_message = f"A user with the uuid [{user_uuid}] is not found."
            raise rf_exceptions.ValidationError(_(validation_message))

        user_projects_ids = get_connected_projects(user)
        offering_ids = (
            models.Resource.objects.exclude(state=ResourceStates.TERMINATED)
            .filter(
                project_id__in=user_projects_ids,
                offering__customer=self.get_object().customer,
            )
            .values_list("offering_id", flat=True)
        )

        # One transaction: the allocator can raise 409 when a pool is exhausted,
        # and this action is the entry point of the Terraform provisioning flow —
        # failing on the third of five offerings must not leave the first two
        # half-applied.
        with transaction.atomic():
            for offering in models.Offering.objects.filter(id__in=set(offering_ids)):
                offering_user, created = accounts_utils.create_offering_user(
                    user, offering, username=username
                )
                if offering_user.is_provider_backed:
                    # The model refuses this write, but a bare 500 from the
                    # collector is no use to the caller: say which account owns
                    # the name, as OfferingUserSerializer.validate does.
                    parent = offering_user.service_provider_account
                    raise rf_exceptions.ValidationError(
                        _(
                            "The account for %(offering)s is owned by service "
                            "provider account %(uuid)s. Change the username "
                            "there; every offering account of this user at the "
                            "provider follows it."
                        )
                        % {"offering": offering.name, "uuid": parent.uuid.hex}
                    )
                old_username = offering_user.username
                previous_home_dir = (offering_user.backend_metadata or {}).get(
                    "homeDir"
                )
                # Update username - only set if non-empty to avoid unwanted state transitions
                if username:
                    offering_user.username = username
                else:
                    logger.info(
                        "ServiceProvider set_offerings_username called with empty username: service_provider_uuid=%s user_uuid=%s offering_id=%s actor_uuid=%s",
                        uuid,
                        user_uuid.hex,
                        offering.id,
                        getattr(request.user, "uuid", None) and request.user.uuid.hex,
                    )
                # Populate the POSIX projection (UID, primary GID, home directory,
                # login shell). Without this an account first materialised here
                # carries a username and empty backend_metadata, so the site agent
                # has nothing to write into the provider's directory. The allocator
                # is idempotent and shares the user's identity across the provider's
                # offerings, so repeated calls keep handing out the same values.
                accounts_utils.setup_linux_related_data(offering_user, offering)
                # Same rule as OfferingUsersViewSet.perform_update: the derived
                # home directory is re-applied only when the stored one was
                # absent or still matched the previous username. An operator's
                # explicit override survives both paths.
                prefix = offering.resolve_account_setting("homedir_prefix", "/home/")
                if previous_home_dir not in (None, f"{prefix}{old_username}"):
                    offering_user.backend_metadata["homeDir"] = previous_home_dir
                # save() without update_fields so OfferingUser.save() runs the FSM
                # transition once the username becomes available.
                offering_user.save()

        return Response(
            {
                "detail": _("Offering users have been set."),
            },
            status=status.HTTP_201_CREATED,
        )

    set_offerings_username_serializer_class = (
        catalog_serializers.SetOfferingsUsernameSerializer
    )

    @extend_schema(
        summary="Report username conflicts before adopting provider accounts",
        description=(
            "Lists every user whose offering accounts at this provider disagree "
            "about the username, with the evidence needed to choose which one "
            "survives: how many offerings use it, whether any of those accounts "
            "belongs to a user with a live resource, and the home directories "
            "recorded for it. An empty list means the provider can adopt "
            "provider-level accounts without operator input."
        ),
        request=None,
        responses={
            status.HTTP_200_OK: accounts_serializers.ProviderUsernameConflictSerializer(
                many=True
            )
        },
    )
    @action(detail=True, methods=["get"])
    def username_conflicts(self, request, uuid=None):
        provider: models.ServiceProvider = self.get_object()
        conflicts = accounts_utils.provider_username_conflicts(provider)
        return Response(conflicts, status=status.HTTP_200_OK)

    username_conflicts_permissions = [structure_permissions.is_owner]

    @extend_schema(
        summary="Adopt provider-level accounts",
        description=(
            "Backs every offering account at this provider with one provider-level "
            "account per user, so a person resolves to a single username and POSIX "
            "identity across the provider's offerings.\n\n"
            "Users whose accounts already agree are adopted without input. A user "
            "whose accounts disagree must be given a surviving username in "
            "'resolutions', keyed by user UUID — see the 'username_conflicts' "
            "action. The call is refused while any conflict is unresolved, rather "
            "than adopting part of the provider and leaving the rest on the old "
            "per-offering behavior."
        ),
        request=accounts_serializers.AdoptProviderAccountsSerializer,
        responses={
            status.HTTP_200_OK: accounts_serializers.AdoptProviderAccountsResponseSerializer
        },
    )
    @action(detail=True, methods=["post"])
    def adopt_provider_accounts(self, request, uuid=None):
        provider: models.ServiceProvider = self.get_object()
        serializer = accounts_serializers.AdoptProviderAccountsSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        result = accounts_utils.adopt_provider_accounts(
            provider, serializer.validated_data.get("resolutions") or {}
        )
        return Response(result, status=status.HTTP_200_OK)

    adopt_provider_accounts_permissions = [structure_permissions.is_owner]
    adopt_provider_accounts_serializer_class = (
        accounts_serializers.AdoptProviderAccountsSerializer
    )

    @extend_schema(
        summary="Preview a change of the provider's account options",
        description=(
            "Shows what a change of the provider's account options would do, "
            "without saving it: each offering's account settings before and after, "
            "the offering accounts that would be renamed, the provider accounts "
            "that keep their names, and what a new person would get. The options "
            "are merged into the current ones key by key, as the provider update "
            "does; a blank value removes a setting."
        ),
        request=catalog_serializers.AccountOptionsChangeSerializer,
        responses={
            status.HTTP_200_OK: catalog_serializers.AccountOptionsPreviewSerializer
        },
    )
    @action(detail=True, methods=["post"])
    def account_options_preview(self, request, uuid=None):
        provider: models.ServiceProvider = self.get_object()
        serializer = catalog_serializers.AccountOptionsChangeSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        proposed = catalog_serializers.merge_account_options(
            provider.account_options, serializer.validated_data["account_options"]
        )
        preview = provider_accounts.preview_account_options(provider, proposed)
        preview["warnings"] = project_groups.switch_warnings(provider, proposed)
        return Response(preview, status=status.HTTP_200_OK)

    account_options_preview_permissions = [structure_permissions.is_owner]
    account_options_preview_serializer_class = (
        catalog_serializers.AccountOptionsChangeSerializer
    )

    @extend_schema(
        summary="Get the GLAuth configuration of the provider's shared accounts",
        description=(
            "One GLAuth config for the offerings of this provider that use "
            "provider accounts, as a directory shared by them serves it: each "
            "person once, with the groups of all those offerings. Disagreements "
            "between the offerings are listed as comments at the top."
        ),
        request=None,
        responses=str,
        parameters=[],
    )
    @action(detail=True, methods=["GET"], renderer_classes=[PlainTextRenderer])
    def glauth_users_config(self, request, uuid=None):
        provider: models.ServiceProvider = self.get_object()
        directory = provider_accounts.build_provider_glauth(provider)
        header = "".join(f"# {warning}\n" for warning in directory["warnings"])
        return Response(
            header + _glauth_toml(directory["_toml_groups"], directory["_toml_users"])
        )

    glauth_users_config_permissions = [structure_permissions.is_service_manager]

    @extend_schema(
        summary="Get the structured GLAuth tree of the provider's shared accounts",
        description=(
            "The same directory as the provider's `glauth_users_config`, as a "
            "structured JSON tree."
        ),
        request=None,
        responses={
            status.HTTP_200_OK: catalog_serializers.ProviderGlauthTreeSerializer
        },
        parameters=[],
    )
    @action(detail=True, methods=["GET"])
    def glauth_tree(self, request, uuid=None):
        provider: models.ServiceProvider = self.get_object()
        directory = provider_accounts.build_provider_glauth(provider)
        serializer = catalog_serializers.ProviderGlauthTreeSerializer(
            _strip_internal(directory)
        )
        return Response(serializer.data)

    glauth_tree_permissions = [structure_permissions.is_service_manager]

    stat_permissions = [
        readable_by_support(
            permission_factory(
                PermissionEnum.GET_SERVICE_PROVIDER_STATISTICS,
                SERVICE_PROVIDER_SOURCES,
            )
        )
    ]

    @extend_schema(
        summary="Get service provider statistics",
        description="Returns various statistics for the service provider, such as number of active campaigns, customers, and resources.",
        responses=catalog_serializers.ServiceProviderStatisticsSerializer,
        filters=False,
    )
    @action(detail=True, methods=["GET"])
    def stat(self, request, uuid=None):
        to_day = timezone.datetime.today().date()
        service_provider: models.ServiceProvider = self.get_object()

        active_campaigns = hooks.count_active_campaigns(service_provider, to_day)

        current_customers = (
            models.Resource.objects.filter(
                offering__customer=service_provider.customer,
            )
            .exclude(state=ResourceStates.TERMINATED)
            .order_by()
            .values_list("project__customer", flat=True)
            .distinct()
            .count()
        )

        active_resources = models.Resource.objects.filter(
            offering__customer=service_provider.customer,
        ).exclude(state=ResourceStates.TERMINATED)

        active_and_paused_offerings = models.Offering.objects.filter(
            customer=service_provider.customer,
            billable=True,
            shared=True,
            state__in=(
                OfferingStates.ACTIVE,
                OfferingStates.PAUSED,
                OfferingStates.UNAVAILABLE,
            ),
        ).count()

        unresolved_tickets = hooks.count_unresolved_tickets(active_resources)

        pending_orders = models.Order.objects.filter(
            offering__customer=service_provider.customer,
            state=OrderStates.PENDING_PROVIDER,
        ).count()

        erred_resources = models.Resource.objects.filter(
            offering__customer=service_provider.customer,
            state=ResourceStates.ERRED,
        ).count()

        return Response(
            dict(
                active_campaigns=active_campaigns,
                current_customers=current_customers,
                customers_number_change=catalog_utils.count_customers_number_change(
                    service_provider
                ),
                active_resources=active_resources.count(),
                resources_number_change=catalog_utils.count_resources_number_change(
                    service_provider
                ),
                active_and_paused_offerings=active_and_paused_offerings,
                unresolved_tickets=unresolved_tickets,
                pending_orders=pending_orders,
                erred_resources=erred_resources,
            ),
            status=status.HTTP_200_OK,
        )

    revenue_permissions = [
        readable_by_support(
            permission_factory(
                PermissionEnum.GET_SERVICE_PROVIDER_REVENUE,
                SERVICE_PROVIDER_SOURCES,
            )
        )
    ]

    @extend_schema(
        summary="Get service provider revenue",
        description="Returns monthly revenue data for the last year for the service provider.",
        responses=catalog_serializers.ServiceProviderRevenues(many=True),
        filters=False,
    )
    @action(detail=True, methods=["GET"])
    def revenue(self, request, uuid=None):
        start = month_start(timezone.datetime.today()) - relativedelta(years=1)
        service_provider: models.ServiceProvider = self.get_object()
        customer = service_provider.customer

        data = hooks.get_service_provider_revenue(customer, start)

        return Response(
            catalog_serializers.ServiceProviderRevenues(data, many=True).data,
            status=status.HTTP_200_OK,
        )

    robot_account_customers_permissions = [
        permission_factory(
            PermissionEnum.GET_SERVICE_PROVIDER_ROBOT_ACCOUNT_CUSTOMERS,
            ["customer"],
        )
    ]

    @extend_schema(
        summary="List customers with robot accounts",
        description="Returns a paginated list of customers who have robot accounts for resources managed by this service provider.",
        responses=catalog_serializers.NameUUIDSerializer(many=True),
        parameters=[
            OpenApiParameter(
                name="customer_name",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by customer name (case-insensitive partial match).",
            ),
        ],
        filters=False,
    )
    @action(detail=True, methods=["GET"])
    def robot_account_customers(self, request, uuid=None):
        service_provider: models.ServiceProvider = self.get_object()
        valid_states = [
            RobotAccountStates.OK,
            RobotAccountStates.REQUESTED_DELETION,
        ]
        qs = models.RobotAccount.objects.filter(
            resource__offering__customer=service_provider.customer,
            state__in=valid_states,
        )
        customer_name = request.query_params.get("customer_name")
        if customer_name:
            qs = qs.filter(resource__project__customer__name__icontains=customer_name)
        customer_ids = (
            qs.order_by().values_list("resource__project__customer_id").distinct()
        )
        customers = structure_models.Customer.objects.filter(
            id__in=customer_ids
        ).order_by("name")
        page = self.paginate_queryset(customers)
        data = catalog_serializers.NameUUIDSerializer(page, many=True).data
        return self.get_paginated_response(data)

    robot_account_projects_permissions = [
        permission_factory(
            PermissionEnum.GET_SERVICE_PROVIDER_ROBOT_ACCOUNT_PROJECTS,
            ["customer"],
        )
    ]

    @extend_schema(
        summary="List projects with robot accounts",
        description="Returns a paginated list of projects which have robot accounts for resources managed by this service provider.",
        responses=catalog_serializers.NameUUIDSerializer(many=True),
        parameters=[
            OpenApiParameter(
                name="project_name",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Filter by project name (case-insensitive partial match).",
            ),
        ],
        filters=False,
    )
    @action(detail=True, methods=["GET"])
    def robot_account_projects(self, request, uuid=None):
        service_provider: models.ServiceProvider = self.get_object()
        valid_states = [
            RobotAccountStates.OK,
            RobotAccountStates.REQUESTED_DELETION,
        ]
        qs = models.RobotAccount.objects.filter(
            resource__offering__customer=service_provider.customer,
            state__in=valid_states,
        )
        project_name = request.query_params.get("project_name")
        if project_name:
            qs = qs.filter(resource__offering__project__name__icontains=project_name)
        project_ids = qs.order_by().values_list("resource__project_id").distinct()
        projects = structure_models.Project.objects.filter(id__in=project_ids).order_by(
            "name"
        )
        page = self.paginate_queryset(projects)
        data = catalog_serializers.NameUUIDSerializer(page, many=True).data
        return self.get_paginated_response(data)

    @extend_schema(
        summary="Generate site agent configuration",
        description=(
            "Generates a YAML configuration file for waldur-site-agent based on "
            "selected site agent offerings. The configuration includes offering "
            "details, the agent roles, event and backend settings, components, and "
            "optionally SLURM periodic usage policy settings. Secrets are never "
            "included: each is left as a placeholder (secret_format) and listed in "
            "the header; site_agent_config_secrets lists them as data. With "
            "configuration_source 'waldur' each offering holds only how to reach "
            "Waldur and the secret placeholders, and the agent reads the rest from "
            "site_agent_config."
        ),
        request=site_agent_serializers.SiteAgentConfigGenerationSerializer,
        responses={
            status.HTTP_200_OK: OpenApiTypes.BINARY,
        },
    )
    @action(detail=True, methods=["POST"])
    def generate_site_agent_config(self, request, uuid=None):
        """Generate site agent configuration YAML for site agent offerings."""
        generated = self._generate_site_agent_config(request)
        return HttpResponse(
            generated.yaml_content(), content_type="text/plain; charset=utf-8"
        )

    generate_site_agent_config_permissions = [
        permission_factory(
            PermissionEnum.GET_SERVICE_PROVIDER_API_SECRET_CODE,
            ["customer"],
        )
    ]

    @extend_schema(
        summary="List the secrets of a generated site agent configuration",
        description=(
            "The secrets the operator adds to the configuration that "
            "generate_site_agent_config returns for the same request: the Waldur "
            "API token of each offering and the secret settings of its backends, "
            "with where each goes and whether the file holds a placeholder for it."
        ),
        request=site_agent_serializers.SiteAgentConfigGenerationSerializer,
        responses={
            status.HTTP_200_OK: site_agent_serializers.SiteAgentConfigSecretSerializer(
                many=True
            )
        },
    )
    @action(detail=True, methods=["POST"])
    def site_agent_config_secrets(self, request, uuid=None):
        generated = self._generate_site_agent_config(request)
        return Response(
            site_agent_serializers.SiteAgentConfigSecretSerializer(
                generated.secrets, many=True
            ).data
        )

    site_agent_config_secrets_permissions = generate_site_agent_config_permissions

    @extend_schema(
        summary="Site agent configuration of the service provider's offerings",
        description=(
            "For each site agent offering of the service provider that the "
            "filters select, the block the offering's own site_agent_config "
            "returns: its configuration without secrets, the backend secrets "
            "the agent keeps in its own configuration, and the version. "
            "backend_id matches exactly and backend_id_startswith by prefix, "
            "such as every offering of one cluster; archived offerings are left "
            "out of those. Without filters, every site agent offering. Who may "
            "generate the provider's configuration file gets every offering; "
            "anyone else, such as a site agent whose token is bound to some of "
            "the offerings, only those whose own site_agent_config they may "
            "read."
        ),
        parameters=[site_agent_serializers.SiteAgentConfigQuerySerializer],
        responses={
            status.HTTP_200_OK: site_agent_serializers.ProviderSiteAgentOfferingConfigSerializer(
                many=True
            )
        },
        filters=False,
    )
    @action(detail=True, methods=["get"], pagination_class=None)
    def site_agent_config(self, request, uuid=None):
        service_provider: models.ServiceProvider = self.get_object()
        may_generate = self._may_generate_site_agent_config(request, service_provider)
        # Access is decided before the query is read, so that how a query is
        # answered cannot tell a stranger which offerings the provider has.
        if not may_generate and not any(
            self._offerings_with_readable_agent_config(
                request,
                site_agent_serializers.select_site_agent_offerings(service_provider),
            )
        ):
            raise PermissionDenied()
        query = site_agent_serializers.SiteAgentConfigQuerySerializer(
            data={
                **request.query_params.dict(),
                "offering_uuid": request.query_params.getlist("offering_uuid"),
            },
            context={"request": request, "service_provider": service_provider},
        )
        query.is_valid(raise_exception=True)
        offerings = query.context["validated_offerings"]
        if not may_generate:
            offerings = list(
                self._offerings_with_readable_agent_config(request, offerings)
            )
        provider = hooks.get_site_agent_provider()
        if provider is None:
            raise rf_exceptions.APIException(
                "Site agent integration is not configured."
            )
        return Response(
            [
                {
                    "offering_uuid": str(offering.uuid),
                    "offering_name": offering.name,
                    **provider.offering_agent_config(offering),
                }
                for offering in offerings
            ]
        )

    @staticmethod
    def _may_generate_site_agent_config(request, service_provider) -> bool:
        try:
            for check in ServiceProviderViewSet.generate_site_agent_config_permissions:
                check(request, None, service_provider)
        except PermissionDenied:
            return False
        return True

    @staticmethod
    def _offerings_with_readable_agent_config(request, offerings):
        """The offerings whose own site_agent_config the caller may read, one
        at a time, so that a caller who needs only the first stops there: the
        same checks as that endpoint, so the two cannot disagree."""
        for offering in offerings:
            try:
                for check in ProviderOfferingViewSet.site_agent_config_permissions:
                    check(request, None, offering)
            except PermissionDenied:
                continue
            yield offering

    def _generate_site_agent_config(self, request):
        service_provider: models.ServiceProvider = self.get_object()

        serializer = site_agent_serializers.SiteAgentConfigGenerationSerializer(
            data=request.data,
            context={"request": request, "service_provider": service_provider},
        )
        serializer.is_valid(raise_exception=True)
        validated_data = serializer.validated_data
        provider = hooks.get_site_agent_provider()
        if provider is None:
            raise rf_exceptions.APIException(
                "Site agent integration is not configured."
            )

        waldur_api_url = validated_data.get(
            "waldur_api_url"
        ) or request.build_absolute_uri("/api/")
        return provider.generate_agent_config(
            serializer.context.get("validated_offerings", []),
            validated_data,
            waldur_api_url,
        )


SERVICE_PROVIDER_UUID = OpenApiParameter(
    name="service_provider_uuid",
    type=OpenApiTypes.UUID,
    location=OpenApiParameter.PATH,
)


class ServiceProviderConsumersMixin:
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
            SERVICE_PROVIDER_SOURCES,
        )

    def get_service_provider(self):
        if not hasattr(self, "_service_provider"):
            service_provider = get_object_or_404(
                models.ServiceProvider, uuid=self.kwargs["service_provider_uuid"]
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
    serializer_class = catalog_serializers.MarketplaceProviderCustomerSerializer
    filter_backends = (DjangoFilterBackend,)
    filterset_class = structure_filters.CustomerFilter
    queryset = structure_models.Customer.objects.all()
    service_provider_permission = PermissionEnum.LIST_SERVICE_PROVIDER_CUSTOMERS
    access_declarations = {
        "list": [on_url_service_provider(service_provider_permission)]
    }

    def get_queryset(self):
        customer_ids = catalog_utils.get_service_provider_customer_ids(
            self.get_service_provider()
        )
        return self.queryset.filter(id__in=customer_ids)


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
    serializer_class = catalog_serializers.MarketplaceProviderCustomerProjectSerializer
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
            return self.queryset.none()
        project_ids = (
            catalog_utils.get_service_provider_resources(service_provider)
            .filter(project__customer__uuid=customer_uuid)
            .values_list("project_id", flat=True)
        )
        return self.queryset.filter(id__in=project_ids)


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
        project_ids = catalog_utils.get_service_provider_project_ids(
            self.get_service_provider()
        )
        return self.queryset.filter(id__in=project_ids)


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
            models.ServiceProvider, uuid=self.kwargs["service_provider_uuid"]
        )
        if not has_permission(
            self.request,
            PermissionEnum.LIST_SERVICE_PROVIDER_PROJECT_PERMISSIONS,
            service_provider.customer,
        ):
            raise PermissionDenied()
        return service_provider

    def get_queryset(self):
        project_ids = catalog_utils.get_service_provider_project_ids(
            self.get_service_provider()
        )
        content_type = ContentType.objects.get_for_model(structure_models.Project)
        return self.queryset.filter(
            content_type=content_type,
            object_id__in=project_ids,
            is_active=True,
            user__is_active=True,
        ).prefetch_related(
            GenericPrefetch(
                "scope",
                [structure_models.Project.available_objects.select_related("customer")],
            ),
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
            models.ServiceProvider, uuid=self.kwargs["service_provider_uuid"]
        )
        permission = PermissionEnum.LIST_SERVICE_PROVIDER_KEYS
        if has_permission(self.request, permission, service_provider.customer):
            return service_provider, None
        # An offering manager runs the offering's site agent, which looks up
        # the keys of the offering's users.
        # A token bound to one offering reaches that offering's users only,
        # whether the role is on the offering or on its organization.
        offerings = models.Offering.objects.filter(customer=service_provider.customer)
        if not has_permission(self.request.user, permission, service_provider.customer):
            offerings = offerings.filter(
                id__in=get_connected_offerings_by_permission(
                    self.request.user, permission
                )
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
        user_ids = catalog_utils.get_service_provider_user_ids(
            self.request.user, service_provider, offering_ids=offering_ids
        )
        return self.queryset.filter(user_id__in=user_ids).select_related("user")


@extend_schema_view(
    list=extend_schema(
        summary="List users of a service provider",
        description="Returns a paginated list of all users who have consumed resources from the specified service provider.",
        parameters=[SERVICE_PROVIDER_UUID],
    )
)
class ServiceProviderUsersViewSet(mixins.ListModelMixin, rf_viewsets.GenericViewSet):
    serializer_class = catalog_serializers.MarketplaceServiceProviderUserSerializer
    queryset = core_models.User.objects.all()
    filter_backends = (DjangoFilterBackend,)
    filterset_class = structure_filters.UserFilter
    # What get_service_provider checks. Change the two together.
    access_declarations = {
        "list": [on_url_service_provider(PermissionEnum.LIST_SERVICE_PROVIDER_USERS)]
    }

    def get_service_provider(self):
        service_provider = get_object_or_404(
            models.ServiceProvider, uuid=self.kwargs["service_provider_uuid"]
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
        user_ids = catalog_utils.get_service_provider_user_ids(
            self.request.user, service_provider
        )
        queryset = self.queryset.filter(id__in=user_ids)
        if config.ENFORCE_USER_CONSENT_FOR_OFFERINGS:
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
                    id__in=models.OfferingUser.objects.filter(
                        offering__customer=service_provider.customer,
                        offering__plugin_options__service_provider_can_create_offering_user=True,
                        offering__terms_of_service_configs__isnull=True,
                    ).values_list("user_id", flat=True)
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
        summary="List offerings of a service provider",
        description="Returns a paginated list of all billable, shared offerings provided by the specified service provider.",
        parameters=[SERVICE_PROVIDER_UUID],
    ),
    facets=extend_schema(parameters=[SERVICE_PROVIDER_UUID]),
)
class ServiceProviderOfferingsViewSet(
    FacetsMixin, mixins.ListModelMixin, rf_viewsets.GenericViewSet
):
    serializer_class = catalog_serializers.ProviderOfferingSerializer
    queryset = models.Offering.objects.all()
    filter_backends = (DjangoFilterBackend,)
    filterset_class = catalog_filters.OfferingFilter
    facet_fields = catalog_filters.OFFERING_FACETS
    # types counts the rows that list shows.
    access_filtered_actions = ("types",)

    def get_service_provider(self):
        uuid = self.kwargs["service_provider_uuid"]
        # Try to find by service provider UUID first
        service_provider = models.ServiceProvider.objects.filter(uuid=uuid).first()
        if service_provider:
            return service_provider
        # Fallback: try to find by customer UUID (for frontend compatibility)
        return get_object_or_404(models.ServiceProvider, customer__uuid=uuid)

    @access.shows(
        "Billable, shared offerings of this service provider that provider "
        f"offerings show the caller: {OfferingQuerySet.USER_VISIBILITY}"
    )
    def get_queryset(self):
        # Each row asks whether the caller may see its secret options, and the
        # provider-side sources of that question are the customer and its
        # service provider.
        return (
            self.queryset.filter(
                customer=self.get_service_provider().customer,
                billable=True,
                shared=True,
            )
            .filter_for_user(self.request.user)
            .select_related("customer__serviceprovider")
        )

    @extend_schema(
        summary="List distinct offering types for a service provider",
        parameters=[SERVICE_PROVIDER_UUID],
        responses={
            status.HTTP_200_OK: drf_serializers.ListSerializer(
                child=drf_serializers.CharField()
            )
        },
    )
    @action(detail=False, methods=["GET"])
    def types(self, request, **kwargs):
        types = sorted(
            self.filter_queryset(self.get_queryset())
            .order_by()
            .values_list("type", flat=True)
            .distinct()
        )
        serializer = drf_serializers.ListSerializer(
            instance=types, child=drf_serializers.CharField()
        )
        return Response(serializer.data)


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
    serializer_class = catalog_serializers.MarketplaceProviderCustomerSerializer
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
            return self.queryset.none()

        try:
            user = User.objects.get(uuid=user_uuid)
        except User.DoesNotExist:
            return self.queryset.none()

        resources = catalog_utils.get_service_provider_resources(service_provider)
        resource_projects = resources.values_list("project_id", flat=True)
        connected_projects = get_connected_projects(user)

        resource_customers = resources.values_list("project__customer_id", flat=True)
        connected_customers = get_connected_customers(user)

        valid_projects = resource_projects.intersection(connected_projects)
        valid_customers = resource_customers.intersection(connected_customers)

        project_customers = structure_models.Project.objects.filter(
            id__in=valid_projects
        ).values_list("customer_id", flat=True)

        return self.queryset.filter(id__in=project_customers.union(valid_customers))


@extend_schema_view(
    compliance_overview=extend_schema(
        operation_id="service_provider_compliance_overview",
        summary="Get compliance overview for a service provider",
        description="Returns compliance overview statistics for all offerings managed by this service provider.",
        responses={
            status.HTTP_200_OK: catalog_serializers.ServiceProviderComplianceOverviewSerializer(
                many=True
            )
        },
        parameters=[SERVICE_PROVIDER_UUID],
        methods=["GET"],
    ),
    offering_users=extend_schema(
        operation_id="service_provider_offering_users_compliance",
        summary="List offering users' compliance status",
        description="Returns a list of offering users with their compliance status for this service provider. Can be filtered by offering and compliance status.",
        responses={
            status.HTTP_200_OK: catalog_serializers.ServiceProviderOfferingUserComplianceSerializer(
                many=True
            )
        },
        parameters=[
            SERVICE_PROVIDER_UUID,
            OpenApiParameter(
                name="offering_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter by offering UUID.",
                required=False,
                extensions={
                    "x-waldur-operation-id": "marketplace_provider_offerings_list"
                },
            ),
            OpenApiParameter(
                name="compliance_status",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Filter by compliance status: completed, pending, no_checklist.",
                required=False,
            ),
        ],
        methods=["GET"],
    ),
    checklists_summary=extend_schema(
        operation_id="service_provider_checklists_summary",
        summary="Get summary of compliance checklists",
        description="Returns a summary of all compliance checklists used by this service provider with usage counts.",
        responses={
            status.HTTP_200_OK: catalog_serializers.ServiceProviderChecklistSummarySerializer(
                many=True
            )
        },
        parameters=[SERVICE_PROVIDER_UUID],
        methods=["GET"],
    ),
)
# Declare the nested parent path parameter at class level so it is typed for
# every operation, including the auto-generated HEAD `count` companions (the
# per-action annotations above are restricted to methods=["GET"]).
@extend_schema(parameters=[SERVICE_PROVIDER_UUID])
class ServiceProviderComplianceViewSet(rf_viewsets.GenericViewSet):
    """
    ViewSet for service providers to manage and view compliance data.

    Provides endpoints for service providers to:
    - View compliance statistics across all their offerings
    - List offering users with compliance status
    - Monitor completion rates and identify users needing attention
    """

    # Required for OpenAPI schema generation
    queryset = models.ServiceProvider.objects.none()

    # What get_service_provider checks, which every action calls first. Change
    # the two together.
    access_declarations = dict.fromkeys(
        ("compliance_overview", "offering_users", "checklists_summary"),
        [on_url_service_provider(PermissionEnum.LIST_SERVICE_PROVIDER_CUSTOMERS)],
    )

    def get_service_provider(self):
        """Get service provider and check permissions."""
        service_provider = get_object_or_404(
            models.ServiceProvider, uuid=self.kwargs["service_provider_uuid"]
        )
        if not has_permission_on_any_source(
            self.request,
            PermissionEnum.LIST_SERVICE_PROVIDER_CUSTOMERS,
            service_provider,
            SERVICE_PROVIDER_SOURCES,
        ):
            raise PermissionDenied()
        return service_provider

    @extend_schema(
        responses={
            status.HTTP_200_OK: catalog_serializers.ServiceProviderComplianceOverviewSerializer
        }
    )
    @action(detail=False, methods=["get"])
    def compliance_overview(self, request, service_provider_uuid=None):
        """Get compliance overview statistics for all offerings."""
        service_provider = self.get_service_provider()

        # Get ContentType for OfferingUser (cached after first call)
        content_type = ContentType.objects.get_for_model(models.OfferingUser)

        # Build base queryset with optimized prefetching
        base_queryset = (
            models.Offering.objects.filter(
                customer=service_provider.customer,
                compliance_checklist__isnull=False,  # Only include offerings with checklist
            )
            .select_related("compliance_checklist")  # Avoid N+1 for checklist names
            .prefetch_related(
                # Prefetch offering users
                Prefetch("offeringuser_set", queryset=models.OfferingUser.objects.all())
            )
            .annotate(total_users=Count("offeringuser", distinct=True))
            .order_by("name")  # Ensure consistent ordering
        )

        # Apply pagination to the QuerySet BEFORE processing
        paginated_offerings = self.paginate_queryset(base_queryset)
        if paginated_offerings is None:
            # No pagination requested, return empty response
            return self.get_paginated_response([])

        # Get completion data only for paginated offerings
        all_completion_data = {}
        offering_ids = [offering.id for offering in paginated_offerings]

        if offering_ids:
            # Bulk query for completions only for paginated offerings
            completions_qs = (
                checklist_models.ChecklistCompletion.objects.filter(
                    scope_content_type=content_type,
                    scope_object_id__in=models.OfferingUser.objects.filter(
                        offering_id__in=offering_ids
                    ).values("id"),
                )
                .select_related("checklist")
                .values("checklist_id", "scope_object_id", "is_completed")
            )

            # Group completion data by offering
            offering_user_to_offering = {}
            for offering in paginated_offerings:
                for user in offering.offeringuser_set.all():
                    offering_user_to_offering[user.id] = offering.id

            for completion in completions_qs:
                offering_id = offering_user_to_offering.get(
                    completion["scope_object_id"]
                )
                if offering_id:
                    if offering_id not in all_completion_data:
                        all_completion_data[offering_id] = {
                            "users_with_completions": set(),
                            "completed_users": set(),
                        }

                    all_completion_data[offering_id]["users_with_completions"].add(
                        completion["scope_object_id"]
                    )

                    if completion["is_completed"]:
                        all_completion_data[offering_id]["completed_users"].add(
                            completion["scope_object_id"]
                        )

        # Build response data from paginated offerings only
        overview_data = []
        for offering in paginated_offerings:
            # All offerings now have checklists due to filtering
            completion_data = all_completion_data.get(
                offering.id, {"users_with_completions": set(), "completed_users": set()}
            )

            users_with_completions = len(completion_data["users_with_completions"])
            completed_users = len(completion_data["completed_users"])
            pending_users = users_with_completions - completed_users
            compliance_rate = (
                (completed_users / offering.total_users) * 100
                if offering.total_users > 0
                else 0.0
            )

            overview_data.append(
                {
                    "offering_uuid": offering.uuid,
                    "offering_name": offering.name,
                    "checklist_name": offering.compliance_checklist.name,
                    "total_users": offering.total_users,
                    "users_with_completions": users_with_completions,
                    "completed_users": completed_users,
                    "pending_users": pending_users,
                    "compliance_rate": compliance_rate,
                }
            )

        # Serialize only the paginated data
        serializer = catalog_serializers.ServiceProviderComplianceOverviewSerializer(
            overview_data, many=True
        )
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        responses={
            status.HTTP_200_OK: catalog_serializers.ServiceProviderOfferingUserComplianceSerializer
        }
    )
    @action(detail=False, methods=["get"])
    def offering_users(self, request, service_provider_uuid=None):
        """List offering users with their compliance status."""
        service_provider = self.get_service_provider()

        # Get all offering users for this service provider. When ToS
        # enforcement is on, hide users without active consent for offerings
        # that require ToS (same predicate as marketplace-offering-users).
        queryset = (
            models.OfferingUser.objects.filter(
                offering__customer=service_provider.customer
            )
            .select_related("user", "offering", "offering__compliance_checklist")
            .order_by("offering__name", "user__last_name", "user__first_name")
        )
        queryset = accounts_utils.filter_offering_users_queryset_by_consent(queryset)

        # Apply filters
        offering_uuid = request.query_params.get("offering_uuid")
        if offering_uuid:
            queryset = queryset.filter(offering__uuid=offering_uuid)

        compliance_status = request.query_params.get("compliance_status")
        if compliance_status:
            if compliance_status == "no_checklist":
                queryset = queryset.filter(offering__compliance_checklist__isnull=True)
            elif compliance_status == "completed":
                # Users with completed checklists
                content_type = ContentType.objects.get_for_model(models.OfferingUser)
                completed_ids = checklist_models.ChecklistCompletion.objects.filter(
                    is_completed=True,
                    scope_content_type=content_type,
                    checklist__offerings__customer=service_provider.customer,
                ).values_list("scope_object_id", flat=True)
                queryset = queryset.filter(id__in=completed_ids)
            elif compliance_status == "pending":
                # Users with incomplete or missing completions
                content_type = ContentType.objects.get_for_model(models.OfferingUser)
                completed_ids = checklist_models.ChecklistCompletion.objects.filter(
                    is_completed=True,
                    scope_content_type=content_type,
                    checklist__offerings__customer=service_provider.customer,
                ).values_list("scope_object_id", flat=True)
                queryset = queryset.exclude(id__in=completed_ids).exclude(
                    offering__compliance_checklist__isnull=True
                )

        # Paginate results
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = (
                catalog_serializers.ServiceProviderOfferingUserComplianceSerializer(
                    page, many=True, context={"request": request}
                )
            )
            return self.get_paginated_response(serializer.data)

        serializer = (
            catalog_serializers.ServiceProviderOfferingUserComplianceSerializer(
                queryset, many=True, context={"request": request}
            )
        )
        return Response(serializer.data)

    @extend_schema(
        responses={
            status.HTTP_200_OK: catalog_serializers.ServiceProviderChecklistSummarySerializer
        }
    )
    @action(detail=False, methods=["get"])
    def checklists_summary(self, request, service_provider_uuid=None):
        """Get summary of all checklists used by this service provider's offerings."""
        service_provider = self.get_service_provider()

        # Create a more efficient query that gets unique checklists with all needed data
        checklists_queryset = (
            checklist_models.Checklist.objects.filter(
                offerings__customer=service_provider.customer,
                offerings__compliance_checklist__isnull=False,
            )
            .prefetch_related("questions")
            .annotate(
                offerings_count=Count("offerings", distinct=True),
                questions_count=Count("questions", distinct=True),
            )
            .distinct()
            .order_by("-offerings_count", "name")
        )

        # Apply pagination to the QuerySet
        page = self.paginate_queryset(checklists_queryset)
        if page is not None:
            # Transform paginated checklists to expected format
            summary_data = [
                {
                    "checklist_uuid": checklist.uuid,
                    "checklist_name": checklist.name,
                    "questions_count": checklist.questions_count,
                    "offerings_count": checklist.offerings_count,
                }
                for checklist in page
            ]

            serializer = catalog_serializers.ServiceProviderChecklistSummarySerializer(
                summary_data, many=True
            )
            return self.get_paginated_response(serializer.data)

        # Fallback for no pagination (shouldn't happen with DRF pagination enabled)
        summary_data = [
            {
                "checklist_uuid": checklist.uuid,
                "checklist_name": checklist.name,
                "questions_count": checklist.questions_count,
                "offerings_count": checklist.offerings_count,
            }
            for checklist in checklists_queryset
        ]

        serializer = catalog_serializers.ServiceProviderChecklistSummarySerializer(
            summary_data, many=True
        )
        return Response(serializer.data)


@extend_schema_view(
    list=extend_schema(
        summary="List project service accounts for a service provider",
        description="""Returns a paginated list of project service accounts that have access to resources managed by the provider.

        This includes:
        - Projects with active resources of the service provider.
        - Service accounts with non-blank usernames.
        """,
        parameters=[
            SERVICE_PROVIDER_UUID,
        ],
    )
)
class ServiceProviderProjectServiceAccountsViewSet(
    mixins.ListModelMixin, rf_viewsets.GenericViewSet
):
    serializer_class = accounts_serializers.ProjectServiceAccountSerializer
    queryset = models.ProjectServiceAccount.objects.all()
    filter_backends = (DjangoFilterBackend,)
    filterset_class = accounts_filters.ProjectServiceAccountFilter
    # What get_service_provider checks. Change the two together.
    access_declarations = {
        "list": [
            on_url_service_provider(
                PermissionEnum.LIST_SERVICE_PROVIDER_SERVICE_ACCOUNTS, ["customer"]
            )
        ]
    }

    def get_service_provider(self):
        service_provider = get_object_or_404(
            models.ServiceProvider, uuid=self.kwargs["service_provider_uuid"]
        )
        if not has_permission(
            self.request,
            PermissionEnum.LIST_SERVICE_PROVIDER_SERVICE_ACCOUNTS,
            service_provider.customer,
        ):
            raise PermissionDenied()
        return service_provider

    def get_queryset(self):
        service_provider = self.get_service_provider()

        resources = catalog_utils.get_service_provider_resources(service_provider)
        project_ids = resources.values_list("project_id", flat=True)

        return self.queryset.filter(
            project_id__in=project_ids,
        ).exclude(username=None)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        return {
            **context,
            "service_provider": self.get_service_provider(),
        }

    def filter_queryset(self, queryset):
        return super().filter_queryset(queryset)


@extend_schema_view(
    list=extend_schema(
        summary="List course project accounts for a service provider",
        description="""Returns a paginated list of course project accounts that have access to resources managed by the provider.

        This includes:
        - Projects with active resources of the service provider.
        - Course accounts with non-blank users.
        """,
        parameters=[
            SERVICE_PROVIDER_UUID,
        ],
    )
)
class ServiceProviderCourseAccountsViewSet(
    mixins.ListModelMixin, rf_viewsets.GenericViewSet
):
    serializer_class = accounts_serializers.CourseAccountSerializer
    queryset = models.CourseAccount.objects.all()
    filter_backends = (DjangoFilterBackend,)
    filterset_class = accounts_filters.CourseAccountFilter
    # What get_service_provider checks. Change the two together.
    access_declarations = {
        "list": [
            on_url_service_provider(
                PermissionEnum.LIST_SERVICE_PROVIDER_COURSE_ACCOUNTS, ["customer"]
            )
        ]
    }

    def get_service_provider(self):
        service_provider = get_object_or_404(
            models.ServiceProvider, uuid=self.kwargs["service_provider_uuid"]
        )
        if not has_permission(
            self.request,
            PermissionEnum.LIST_SERVICE_PROVIDER_COURSE_ACCOUNTS,
            service_provider.customer,
        ):
            raise PermissionDenied()
        return service_provider

    def get_queryset(self):
        service_provider = self.get_service_provider()

        resources = catalog_utils.get_service_provider_resources(service_provider)
        project_ids = resources.values_list("project_id", flat=True)

        return self.queryset.filter(
            project_id__in=project_ids,
        ).exclude(user=None)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        return {
            **context,
            "service_provider": self.get_service_provider(),
        }

    def filter_queryset(self, queryset):
        return super().filter_queryset(queryset)


@extend_schema_view(
    list=extend_schema(
        summary="List categories",
        description="Returns a paginated list of marketplace categories.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a category",
        description="Returns details of a specific marketplace category.",
    ),
    create=extend_schema(
        summary="Create a category",
        description="Creates a new marketplace category. Requires staff permissions.",
    ),
    update=extend_schema(
        summary="Update a category",
        description="Updates an existing marketplace category. Requires staff permissions.",
    ),
    partial_update=extend_schema(
        summary="Partially update a category",
        description="Partially updates an existing marketplace category. Requires staff permissions.",
    ),
    destroy=extend_schema(
        summary="Delete a category",
        description="Deletes a marketplace category. Requires staff permissions.",
    ),
)
class CategoryViewSet(PublicViewsetMixin, EagerLoadMixin, core_views.ActionsViewSet):
    queryset = models.Category.objects.all()
    serializer_class = catalog_serializers.MarketplaceCategorySerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend, OrderingFilter)
    filterset_class = catalog_filters.CategoryFilter
    ordering_fields = ("title", "group__title")
    ordering = ("group__title", "title")

    create_permissions = update_permissions = partial_update_permissions = (
        destroy_permissions
    ) = [structure_permissions.is_staff]

    access_declarations = {
        "list": [PUBLIC_CATALOG_ACCESS],
        "retrieve": [PUBLIC_CATALOG_ACCESS],
    }


@extend_schema_view(
    list=extend_schema(
        summary="List category columns",
        description="Returns a paginated list of category columns used for resource table rendering.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a category column",
        description="Returns details of a specific category column.",
    ),
    create=extend_schema(
        summary="Create a category column",
        description="Creates a new category column. Requires staff permissions.",
    ),
    update=extend_schema(
        summary="Update a category column",
        description="Updates an existing category column. Requires staff permissions.",
    ),
    partial_update=extend_schema(
        summary="Partially update a category column",
        description="Partially updates an existing category column. Requires staff permissions.",
    ),
    destroy=extend_schema(
        summary="Delete a category column",
        description="Deletes a category column. Requires staff permissions.",
    ),
)
class CategoryColumnsViewSet(PublicViewsetMixin, core_views.ActionsViewSet):
    queryset = models.CategoryColumn.objects.all()
    serializer_class = catalog_serializers.CategoryColumnSerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = catalog_filters.CategoryColumnFilter

    create_permissions = update_permissions = partial_update_permissions = (
        destroy_permissions
    ) = [structure_permissions.is_staff]

    access_declarations = {
        "list": [PUBLIC_CATALOG_ACCESS],
        "retrieve": [PUBLIC_CATALOG_ACCESS],
    }


@extend_schema_view(
    list=extend_schema(
        summary="List category groups",
        description="Returns a paginated list of category groups.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a category group",
        description="Returns details of a specific category group.",
    ),
    create=extend_schema(
        summary="Create a category group",
        description="Creates a new category group. Requires staff permissions.",
    ),
    update=extend_schema(
        summary="Update a category group",
        description="Updates an existing category group. Requires staff permissions.",
    ),
    partial_update=extend_schema(
        summary="Partially update a category group",
        description="Partially updates an existing category group. Requires staff permissions.",
    ),
    destroy=extend_schema(
        summary="Delete a category group",
        description="Deletes a category group. Requires staff permissions.",
    ),
)
class CategoryGroupViewSet(PublicViewsetMixin, core_views.ActionsViewSet):
    queryset = models.CategoryGroup.objects.all()
    serializer_class = catalog_serializers.CategoryGroupSerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = catalog_filters.CategoryGroupFilter

    create_permissions = update_permissions = partial_update_permissions = (
        destroy_permissions
    ) = [structure_permissions.is_staff]

    access_declarations = {
        "list": [PUBLIC_CATALOG_ACCESS],
        "retrieve": [PUBLIC_CATALOG_ACCESS],
    }


class OfferingGroupViewSet(core_views.ActionsViewSet):
    """Manage logical groups of offerings within a service provider.

    Service providers manage their own groups (read/write scoped via
    ``GenericRoleFilter`` against ``OfferingGroup.Permissions.customer_path``);
    staff have full access. Groups are used to express that several
    offerings (e.g. SLURM partitions) belong to the same backend entity.
    """

    queryset = models.OfferingGroup.objects.all()
    serializer_class = catalog_serializers.OfferingGroupSerializer
    lookup_field = "uuid"
    filter_backends = (structure_filters.GenericRoleFilter, DjangoFilterBackend)
    filterset_class = catalog_filters.OfferingGroupFilter

    # Create permission check happens in the serializer (it needs access to
    # the validated ``customer`` field). Object-bound CRUD uses
    # permission_factory with the same paths as offering CRUD so that
    # service-provider owners can manage their own groups.
    update_permissions = partial_update_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
    destroy_permissions = [
        permission_factory(
            PermissionEnum.DELETE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    access_declarations = {"create": [catalog_serializers.OFFERING_GROUP_CREATE_ACCESS]}


class TagViewSet(PublicViewsetMixin, core_views.ActionsViewSet):
    """
    Manage offering tags.

    Staff users have full control.
    Service providers can create tags and modify/delete their own tags.
    All users (including anonymous) can list and retrieve tags.
    """

    queryset = models.Tag.objects.all()
    serializer_class = catalog_serializers.TagSerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = catalog_filters.TagFilter

    # Only service providers and staff can create tags
    create_permissions = [marketplace_permissions.is_service_provider_or_staff]

    # Only tag owner or staff can update/delete
    update_permissions = partial_update_permissions = destroy_permissions = [
        marketplace_permissions.can_manage_tag
    ]

    access_declarations = {
        "list": [PUBLIC_CATALOG_ACCESS],
        "retrieve": [PUBLIC_CATALOG_ACCESS],
    }


@access.describes(
    access.permission(
        PermissionEnum.UPDATE_OFFERING, ["*", "customer", "customer.serviceprovider"]
    ),
    access.custom(
        "While ALLOW_SERVICE_PROVIDER_OFFERING_MANAGEMENT is off, only staff may "
        "change an offering that is not a draft."
    ),
    needs_object=True,
)
def can_update_offering(request, view, obj: models.Offering | None = None):
    offering = obj

    if not offering:
        return

    if has_staff_access(request):
        return

    # Every action behind this gate changes the offering alone, so a token bound
    # to it or to its provider may use a role on its organization.
    has_update_permission = catalog_utils.can_update_offering_in_any_scope(
        request, offering, binding_on_path=True
    )

    if config.ALLOW_SERVICE_PROVIDER_OFFERING_MANAGEMENT:
        if has_update_permission:
            return
        raise rf_exceptions.PermissionDenied()
    else:
        if has_update_permission and offering.state == OfferingStates.DRAFT:
            return
        raise rf_exceptions.PermissionDenied()


def validate_offering_update(offering):
    if offering.state == OfferingStates.ARCHIVED:
        raise rf_exceptions.ValidationError(
            _("It is not possible to update archived offering.")
        )


def validate_offering_owns_components(offering):
    # The API and ordering resolve a child offering's components from its
    # parent, so one written onto the child would never be shown or used.
    if not catalog_utils.offering_owns_pricing(offering):
        raise rf_exceptions.ValidationError(
            _(
                "This offering is a child offering, so its components belong "
                "to the parent."
            )
        )


def validate_offering_has_plans(offering):
    if not models.offering_has_plans(offering):
        raise rf_exceptions.ValidationError(
            _("Offering does not have any billing plans.")
        )


def validate_offering_username_generation_policy(offering):
    service_provider_policy = utils.UsernameGenerationPolicy.SERVICE_PROVIDER.value
    if (
        offering.resolve_account_setting("username_generation_policy")
        == service_provider_policy
    ):
        raise rf_exceptions.ValidationError(
            _(
                f"Invalid generation policy service_provider_policy {service_provider_policy}"
            )
        )


def _import_error(path, message):
    return rf_exceptions.ValidationError({path: [message]})


# What an import may hold besides the content of its screenshots and files,
# which an export embeds and an import writes to media storage, not to JSON
# columns. An export is tens of kilobytes without them.
OFFERING_IMPORT_MAX_BYTES = 1024 * 1024


# The base64 content of each item of these sections.
IMPORT_ATTACHMENT_FIELDS = {"screenshots": "image_content", "files": "file_content"}


def _check_import_size(import_data):
    measured = dict(import_data)
    for section, field in IMPORT_ATTACHMENT_FIELDS.items():
        items = measured.get(section)
        if isinstance(items, list):
            measured[section] = [
                {key: value for key, value in item.items() if key != field}
                if isinstance(item, dict)
                else item
                for item in items
            ]
    if yaml_utils.json_size(measured) > OFFERING_IMPORT_MAX_BYTES:
        raise rf_exceptions.ValidationError(
            yaml_utils.too_large_message(
                "offering document, without the content of its screenshots and files,",
                OFFERING_IMPORT_MAX_BYTES,
            )
        )


def _import_mapping(value, path):
    """Return an imported mapping; a missing or null one is empty."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _import_error(path, "Expected a mapping.")
    return value


def _import_list(data, key, path=None):
    """Return the list of mappings stored under key.

    A null section is treated as an absent one: it imports nothing, the same
    way a null value is treated as an absent value everywhere else here.
    """
    path = path or key
    items = data.get(key)
    if items is None:
        return []
    if not isinstance(items, list):
        raise _import_error(path, "Expected a list.")
    for index, item in enumerate(items):
        _import_mapping(item, f"{path}[{index}]")
    return [item or {} for item in items]


def _import_value(field, value, path):
    """Convert one imported value to the Python type of a model field.

    Raises a 400 naming the field instead of letting the database reject it.
    """
    if isinstance(value, dict | list):
        raise _import_error(path, "Expected a single value.")
    if isinstance(field, DecimalField) and isinstance(value, float):
        # The export writes decimals as numbers, so 0.05 arrives as a float.
        # Parsed as a float it would keep its binary digits (0.05000...0277)
        # and fail the digit checks; its shortest repr is the value meant.
        value = repr(value)
    try:
        value = field.to_python(value)
        if value not in field.empty_values:
            if field.choices and value not in {
                choice for choice, _label in field.flatchoices
            }:
                raise DjangoValidationError(
                    f"'{value}' is not a valid choice.", code="invalid_choice"
                )
            field.run_validators(value)
    except DjangoValidationError as e:
        raise rf_exceptions.ValidationError({path: e.messages})
    return value


def _export_decimal(value):
    """A decimal component field as the export writes numbers: a float, or None."""
    return float(value) if value is not None else None


def _import_fields(model, data, field_names, path):
    """Return the imported values of field_names that should be written.

    A missing key, or null for a column that cannot hold null, is left out, so
    the object keeps its current value on update and its model default on
    create. A nullable column takes null as a value.
    """
    values = {}
    for name in field_names:
        if name not in data:
            continue
        field = model._meta.get_field(name)
        value = data[name]
        if value is None:
            if field.null:
                values[name] = None
            continue
        values[name] = _import_value(field, value, f"{path}.{name}")
    return values


def _import_lookup(model, data, key, path):
    """Return the required, non-empty value that identifies an imported object."""
    value = data.get(key)
    if value is None or value == "":
        raise _import_error(f"{path}.{key}", "This field is required.")
    return _import_value(model._meta.get_field(key), value, f"{path}.{key}")


# What an offering is compared with its template on: what a template holds.
TEMPLATE_DIFF_EXPORT = {
    # A template fills it from a parameter; an export leaves it out.
    "include_backend_id": True,
    "include_secret_options": False,
    "include_screenshots": False,
    "include_files": False,
    "include_organization_groups": False,
}


def _filled_with(document: dict, values: dict) -> dict:
    """A template document filled in with an offering's recorded parameter
    values; a parameter the offering has no value for takes its default."""
    parameters = document.get(offering_templates.PARAMETERS_KEY) or []
    return offering_templates.fill_document(
        document,
        {
            parameter["key"]: values.get(parameter["key"], parameter.get("default"))
            for parameter in parameters
        },
    )


class _DryRunRollback(Exception):
    """Raised inside a dry run's transaction to roll back what it created."""


# Who may call a ProviderOfferingViewSet read action guarded only by its
# lookup: OfferingCustomersFilterBackend narrows it. Change the two together.
OFFERING_SEEN_ACCESS = access.custom(
    "Anyone the provider offering list shows the offering to, with no further "
    "check. It shows: " + OfferingQuerySet.USER_VISIBILITY
)


@extend_schema_view(
    list=extend_schema(
        summary="List provider offerings",
        description="Returns a paginated list of offerings for the provider.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a provider offering",
        description="Returns details of a specific provider offering.",
    ),
    create=extend_schema(
        summary="Create a provider offering",
        description="Creates a new provider offering.",
        request=catalog_serializers.OfferingCreateSerializer,
        responses={201: catalog_serializers.ProviderOfferingDetailsSerializer},
    ),
    destroy=extend_schema(
        summary="Delete a provider offering",
        description="Deletes a provider offering. Only possible for offerings in a Draft state with no associated resources.",
    ),
)
class ProviderOfferingViewSet(
    FacetsMixin,
    UserRoleMixin,
    PublicViewsetMixin,
    core_views.HistoryViewSetMixin,
    core_views.CreateReversionMixin,
    core_views.UpdateReversionMixin,
    core_views.ActionsViewSet,
):
    """
    Resource import is delegated to the offering plugin, which registers:

    * get_importable_resources_backend_method -- name of the backend method returning
      list of dicts, each of which contains two mandatory fields: name and backend_id,
      and one optional field called extra. This optional field should be list of dicts,
      each of which contains two mandatory fields: name and value.
    * resource_importer -- function importing a backend resource, see PluginManager.register.
    """

    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    queryset = models.Offering.objects.all()
    serializer_class = catalog_serializers.ProviderOfferingDetailsSerializer
    create_serializer_class = catalog_serializers.OfferingCreateSerializer
    disabled_actions = ["update", "partial_update"]
    filterset_class = catalog_filters.OfferingFilter
    facet_fields = catalog_filters.OFFERING_FACETS
    filter_backends = (
        DjangoFilterBackend,
        catalog_filters.OfferingCustomersFilterBackend,
        catalog_filters.OfferingImportableFilterBackend,
        catalog_filters.ExternalOfferingFilterBackend,
    )

    # Read actions that look the offering up as retrieve does and return what
    # belongs to it. effective_posix_id_pool is not one: the pool it returns
    # may be the service provider's, and it is declared below.
    access_filtered_actions = ("tos_stats",)

    # PublicViewsetMixin opens these to anonymous callers while
    # ANONYMOUS_USER_CAN_VIEW_OFFERINGS is on.
    public_actions = ("groups",)

    access_declarations = {
        "create": [catalog_serializers.OFFERING_CREATE_ACCESS],
        "groups": [PUBLIC_CATALOG_ACCESS],
        "aggregated_access_subnets": [
            marketplace_permissions.OFFERINGS_PROVIDER_ACCESS
        ],
        "list_customer_service_accounts": [OFFERING_SEEN_ACCESS],
        "list_project_service_accounts": [OFFERING_SEEN_ACCESS],
        "list_course_accounts": [OFFERING_SEEN_ACCESS],
        "user_has_resource_access": [OFFERING_SEEN_ACCESS],
        # Looks the offering up as retrieve does; the pool it returns may be
        # the service provider's default.
        "effective_posix_id_pool": [OFFERING_SEEN_ACCESS],
        "import_offering": [
            access.custom(
                "Overwriting an existing offering also takes what updating its "
                "overview does: UPDATE_OFFERING on it, its organization or its "
                "service provider, and while "
                "ALLOW_SERVICE_PROVIDER_OFFERING_MANAGEMENT is off, staff unless "
                "it is a draft."
            )
        ],
    }

    def _check_extra_field_needed(self, field_name):
        # The annotations below are expensive subqueries, so they are added only
        # when the client actually consumes the field: either it sorts by it or
        # it asks for it explicitly via the `field` param handled by
        # RestrictedSerializerMixin. A plain list request gets neither.
        # `o` is a CSV filter, so it may name several fields at once.
        ordering = self.request.query_params.get("o", "").split(",")
        return (
            field_name in ordering
            or "-" + field_name in ordering
            or field_name in self.request.query_params.getlist("field")
            or self.detail
        )

    def get_queryset(self):
        queryset = super().get_queryset().select_related("template")

        # add total_customers
        if self._check_extra_field_needed("total_customers"):
            resources = (
                models.Resource.objects.filter(
                    offering=OuterRef("pk"),
                    state__in=(
                        ResourceStates.OK,
                        ResourceStates.UPDATING,
                        ResourceStates.TERMINATING,
                    ),
                )
                .order_by()
                .values("offering")
            )
            total_customers = resources.annotate(
                total=Count(
                    "project__customer_id",
                    distinct=True,
                    output_field=IntegerField(),
                )
            ).values("total")
            queryset = queryset.annotate(total_customers=Coalesce(total_customers, 0))

        # add total_cost / total_cost_estimated
        include_total_cost = self._check_extra_field_needed("total_cost")
        include_total_cost_estimated = self._check_extra_field_needed(
            "total_cost_estimated"
        )
        if include_total_cost or include_total_cost_estimated:
            queryset = hooks.annotate_offerings_with_invoice_costs(
                queryset, include_total_cost, include_total_cost_estimated
            )

        # Prefetch nested SLURM relations to avoid N+1 when the offering detail
        # payload includes partitions/qos_profiles — each partition nests a
        # qos_options -> SlurmOfferingQoS chain and each QoS FKs the offering.
        if self.detail:
            queryset = queryset.prefetch_related(
                "qos_profiles",
                "partitions__qos_options__qos",
            )
            queryset = resources_utils.annotate_scope_resource(queryset)

        # account_settings falls back to the offering's service provider.
        return queryset.select_related(
            "customer__serviceprovider", "compliance_checklist"
        )

    destroy_permissions = [
        marketplace_permissions.can_manage_offering_lifecycle,
        permission_factory(
            PermissionEnum.DELETE_OFFERING,
            ["customer"],
        ),
    ]

    def destroy(self, request, *args, **kwargs):
        offering: models.Offering = self.get_object()
        dependents.guard(
            dependents.Changes.OFFERING_DELETED, offering, self.request.user
        )

        if offering.plugin_options.get(
            "restrict_deletion_with_active_resources", False
        ):
            active_resources_count = (
                models.Resource.objects.filter(offering=offering)
                .exclude(state=ResourceStates.TERMINATED)
                .count()
            )
            if active_resources_count > 0:
                return Response(
                    {
                        "detail": _(
                            "Offering cannot be deleted since it has active resources and deletion restriction is enabled."
                        )
                    },
                    status=status.HTTP_409_CONFLICT,
                )

        serializer = catalog_serializers.ProviderOfferingSerializer(
            offering, many=False, context=self.get_serializer_context()
        )
        if not has_staff_access(self.request):
            if serializer.data["resources_count"] != 0:
                return Response(
                    {"detail": _("Offering was not deleted since it has resources.")},
                    status=status.HTTP_403_FORBIDDEN,
                )
            elif offering.state != OfferingStates.DRAFT:
                return Response(
                    {
                        "detail": _(
                            "Offering was not deleted since offering is not in draft state."
                        )
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )
            else:
                self.perform_destroy(offering)
                return Response(
                    status=status.HTTP_204_NO_CONTENT,
                )
        return super().destroy(request, *args, **kwargs)

    def perform_destroy(self, instance):
        # Emitted here rather than from post_delete: a customer deletion
        # cascades to its offerings after the customer row is gone, and
        # cleanup commands delete offerings that nobody removed by hand.
        customer = instance.customer
        super().perform_destroy(instance)
        event_logger.emit(
            "Offering {offering_name} has been deleted.",
            event_type=EventType.MARKETPLACE_OFFERING_DELETED,
            event_context={"offering": instance},
            scopes=[customer],
        )

    @extend_schema(
        summary="Activate an offering",
        description="Activates a draft or paused offering, making it available for ordering.",
        request=None,
        responses=catalog_serializers.DetailStateSerializer,
    )
    @action(detail=True, methods=["post"])
    def activate(self, request, uuid=None):
        return self._update_state("activate")

    @extend_schema(
        summary="Move an offering to draft",
        description="Moves an active or paused offering back to the draft state for editing.",
        request=None,
        responses=catalog_serializers.DetailStateSerializer,
    )
    @action(detail=True, methods=["post"])
    def draft(self, request, uuid=None):
        return self._update_state("draft")

    @extend_schema(
        summary="List access subnets for an offering",
        description="Returns the access subnets consumers defined for the "
        "offering, in two forms: 'expanded' — every subnet with its customer and "
        "offering context; and 'packed' — the same subnets collapsed into the "
        "minimal set of CIDRs (adjacent/overlapping networks merged). Consumer "
        "subnets are defined per (customer, offering) pair and apply to all of "
        "that customer's resources of the offering. Intended for service "
        "providers building an external firewall allow-list. Available to staff, "
        "support, the offering's service manager and the offering customer owner.",
        responses=catalog_serializers.OfferingAccessSubnetsSerializer,
    )
    @action(detail=True, methods=["get"], filter_backends=[])
    def access_subnets(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        subnets = (
            models.AccessSubnetOfferingScope.objects.filter(offering=offering)
            .exclude(access_subnet__inet__isnull=True)
            # Dormant scopes — the organization terminated its last resource of
            # this offering — are kept but must not reach the allow-list.
            .filter(catalog_utils._live_resource_exists())
            .select_related("access_subnet", "access_subnet__customer", "offering")
            .order_by("access_subnet__inet")
        )
        expanded = [self._expand_consumer_subnet(scope) for scope in subnets]
        default_subnets = list(
            models.OfferingAccessSubnet.objects.filter(offering=offering)
            .exclude(inet__isnull=True)
            .values_list("inet", flat=True)
        )
        defaults = [str(inet) for inet in default_subnets]
        # The packed allow-list merges the consumer subnets with the
        # provider-default subnets of the offering.
        consumer_inets = [scope.access_subnet.inet for scope in subnets]
        packed = [
            str(network)
            for network in core_utils.merge_access_subnets(
                consumer_inets + default_subnets
            )
        ]
        serializer = catalog_serializers.OfferingAccessSubnetsSerializer(
            {"expanded": expanded, "packed": packed, "defaults": defaults}
        )
        return Response(serializer.data)

    @staticmethod
    def _expand_consumer_subnet(scope):
        subnet = scope.access_subnet
        return {
            "inet": str(subnet.inet),
            "description": subnet.description,
            "is_staff_managed": subnet.is_staff_managed,
            "customer_uuid": subnet.customer.uuid.hex,
            "customer_name": subnet.customer.name,
            "offering_uuid": scope.offering.uuid.hex,
            "offering_name": scope.offering.name,
        }

    @extend_schema(
        summary="Aggregate access subnets across offerings",
        description="Returns the combined access-subnet allow-list of the given "
        "offerings: 'expanded' — every consumer subnet with its customer and "
        "offering context; 'defaults' — the provider-default subnets "
        "of each offering; 'organization_subnets' — organization-level access "
        "subnets of customers owning non-terminated resources of the offerings "
        "(populated only when include_organization_subnets is true); and 'packed' "
        "— all of the above collapsed into the minimal set of CIDRs. Intended for "
        "service providers building an external firewall allow-list spanning "
        "several offerings. The caller must be staff, support, a service manager "
        "of every requested offering or an owner of its customer.",
        parameters=[
            OpenApiParameter(
                name="offering_uuid",
                type=OpenApiTypes.UUID,
                many=True,
                required=True,
                location=OpenApiParameter.QUERY,
                description="UUID of an offering to include. May be repeated.",
            ),
            OpenApiParameter(
                name="include_organization_subnets",
                type=OpenApiTypes.BOOL,
                required=False,
                location=OpenApiParameter.QUERY,
                description="Also merge in the organization-level access subnets "
                "of customers owning non-terminated resources of the offerings.",
            ),
        ],
        responses=catalog_serializers.AggregatedAccessSubnetsSerializer,
    )
    @action(detail=False, methods=["get"], filter_backends=[])
    def aggregated_access_subnets(self, request):
        request_serializer = (
            catalog_serializers.AggregatedAccessSubnetsRequestSerializer(
                data={
                    "offering_uuid": request.query_params.getlist("offering_uuid"),
                    "include_organization_subnets": request.query_params.get(
                        "include_organization_subnets", False
                    ),
                }
            )
        )
        request_serializer.is_valid(raise_exception=True)
        offering_uuids = request_serializer.validated_data["offering_uuid"]
        include_organization_subnets = request_serializer.validated_data[
            "include_organization_subnets"
        ]

        offerings = list(models.Offering.objects.filter(uuid__in=offering_uuids))
        missing = {u.hex for u in offering_uuids} - {o.uuid.hex for o in offerings}
        if missing:
            raise rf_exceptions.ValidationError(
                {
                    "offering_uuid": _("Offerings not found: %s")
                    % ", ".join(sorted(missing))
                }
            )
        for offering in offerings:
            marketplace_permissions.ensure_offering_provider_access(
                request.user, offering
            )

        data = catalog_utils.aggregate_access_subnets(
            offering_uuids=offering_uuids,
            include_organization_subnets=include_organization_subnets,
        )
        expanded = [
            self._expand_consumer_subnet(subnet) for subnet in data["consumer_subnets"]
        ]
        defaults = [
            {
                "inet": str(subnet.inet),
                "description": subnet.description,
                "offering_uuid": subnet.offering.uuid.hex,
                "offering_name": subnet.offering.name,
            }
            for subnet in data["offering_defaults"]
        ]
        organization_subnets = [
            {
                "inet": str(subnet.inet),
                "description": subnet.description,
                "customer_uuid": subnet.customer.uuid.hex,
                "customer_name": subnet.customer.name,
            }
            for subnet in data["organization_subnets"]
        ]
        serializer = catalog_serializers.AggregatedAccessSubnetsSerializer(
            {
                "expanded": expanded,
                "packed": data["packed"],
                "defaults": defaults,
                "organization_subnets": organization_subnets,
            }
        )
        return Response(serializer.data)

    @extend_schema(
        summary="List orders for an offering",
        description="Returns a paginated list of orders associated with a specific offering.",
        responses=orders_serializers.OrderDetailsSerializer(many=True),
        filters=True,
    )
    @action(detail=True, methods=["get"], filter_backends=[])
    def orders(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        queryset = models.Order.objects.filter(offering=offering)
        filterset = orders_filters.OrderFilter(request.query_params, queryset=queryset)
        queryset = filterset.qs
        # Paginate queryset
        page = self.paginate_queryset(queryset)
        serializer = orders_serializers.OrderDetailsSerializer(
            page, many=True, context=self.get_serializer_context()
        )
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        summary="Retrieve a specific order for an offering",
        description="Returns details of a specific order associated with an offering.",
        responses=orders_serializers.OrderDetailsSerializer,
    )
    def order_detail(self, request, uuid=None, order_uuid=None):
        offering: models.Offering = self.get_object()
        try:
            order = models.Order.objects.get(offering=offering, uuid=order_uuid)
        except models.Order.DoesNotExist:
            error_message = _("The order with uuid %s does not exist!" % order_uuid)
            logger.error(error_message)
            return Response(status=status.HTTP_404_NOT_FOUND)
        serializer = orders_serializers.OrderDetailsSerializer(
            order, context=self.get_serializer_context()
        )
        return Response(serializer.data)

    access_subnets_permissions = orders_permissions = order_detail_permissions = [
        marketplace_permissions.is_offering_provider
    ]

    @extend_schema(
        summary="Pause an offering",
        description="Pauses an active offering, preventing new orders from being created.",
        responses=catalog_serializers.DetailStateSerializer,
        request=catalog_serializers.OfferingPauseSerializer,
    )
    @action(detail=True, methods=["post"])
    def pause(self, request, uuid=None):
        return self._update_state("pause", request)

    pause_serializer_class = catalog_serializers.OfferingPauseSerializer

    @extend_schema(
        summary="Unpause an offering",
        description="Resumes a paused offering, making it available for ordering again.",
        request=None,
        responses=catalog_serializers.DetailStateSerializer,
    )
    @action(detail=True, methods=["post"])
    def unpause(self, request, uuid=None):
        return self._update_state("unpause")

    @extend_schema(
        summary="Mark an offering as unavailable",
        description="Marks an active offering as unavailable, blocking all operations on its resources.",
        responses=catalog_serializers.DetailStateSerializer,
        request=None,
    )
    @action(detail=True, methods=["post"])
    def make_unavailable(self, request, uuid=None):
        return self._update_state("make_unavailable")

    @extend_schema(
        summary="Mark an offering as available",
        description="Marks an unavailable offering as available.",
        responses=catalog_serializers.DetailStateSerializer,
        request=None,
    )
    @action(detail=True, methods=["post"])
    def make_available(self, request, uuid=None):
        return self._update_state("make_available")

    @extend_schema(
        summary="Archive an offering",
        description="Archives an offering, making it permanently unavailable for new orders.",
        request=None,
        responses=catalog_serializers.DetailStateSerializer,
    )
    @action(detail=True, methods=["post"])
    def archive(self, request, uuid=None):
        return self._update_state("archive")

    @extend_schema(
        summary="Effective POSIX ID pool",
        description=(
            "The POSIX ID pool that governs this offering: its own override "
            "pool if present, otherwise the service provider's default pool. "
            "Returns null when no pool is configured."
        ),
        responses={200: posix_serializers.PosixIdPoolSerializer(allow_null=True)},
    )
    @action(detail=True, methods=["get"])
    def effective_posix_id_pool(self, request, uuid=None):
        offering = self.get_object()
        pool = posix_ids.resolve(offering)
        if pool is None:
            return Response(None)
        serializer = posix_serializers.PosixIdPoolSerializer(
            pool, context=self.get_serializer_context()
        )
        return Response(serializer.data)

    # The state changes that stop an offering from taking orders.
    WITHDRAWING_ACTIONS = ("archive", "pause", "draft", "make_unavailable")

    def _update_state(self, action, request=None):
        offering: models.Offering = self.get_object()
        if action in self.WITHDRAWING_ACTIONS:
            dependents.guard(
                dependents.Changes.OFFERING_WITHDRAWN, offering, self.request.user
            )

        try:
            getattr(offering, action)()
        except TransitionNotAllowed:
            raise rf_exceptions.ValidationError(_("Offering state is invalid."))

        with reversion.create_revision():
            if request:
                serializer = self.get_serializer(
                    offering, data=request.data, partial=True
                )
                serializer.is_valid(raise_exception=True)
                offering: models.Offering = serializer.save()

            offering.save(update_fields=["state"])
            reversion.set_user(self.request.user)
            reversion.set_comment(
                f"Offering state has been updated using method {action}"
            )
        return Response(
            {
                "detail": _("Offering state updated."),
                "state": offering.get_state_display(),
            },
            status=status.HTTP_200_OK,
        )

    pause_permissions = [
        marketplace_permissions.can_manage_offering_lifecycle,
        permission_factory(
            PermissionEnum.PAUSE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        ),
    ]
    make_unavailable_permissions = make_available_permissions = pause_permissions

    unpause_permissions = [
        marketplace_permissions.can_manage_offering_lifecycle,
        permission_factory(
            PermissionEnum.UNPAUSE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        ),
    ]

    archive_permissions = [
        marketplace_permissions.can_manage_offering_lifecycle,
        permission_factory(
            PermissionEnum.ARCHIVE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        ),
    ]

    activate_permissions = [
        marketplace_permissions.can_manage_offering_lifecycle,
        permission_factory(
            PermissionEnum.CREATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        ),
    ]

    draft_permissions = [
        marketplace_permissions.can_manage_offering_lifecycle,
        permission_factory(
            PermissionEnum.CREATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        ),
    ]

    @extend_schema(
        summary="What depends on an offering",
        description=(
            "What other parts of the portal -- calls for proposals, say -- "
            "have built on the offering, one of its plans or one of its "
            "components, and whether they would refuse the given change. "
            "Shown before the change is confirmed. Open to whoever may change "
            "the offering: staff, and holders of OFFERING.UPDATE on the "
            "offering, its organization or its service provider. They see every "
            "dependent, including calls run by other organizations, since those "
            "are what the change would break."
        ),
        parameters=[
            OpenApiParameter(
                "change",
                {
                    "type": "string",
                    "enum": [
                        value
                        for key, value in vars(dependents.Changes).items()
                        if key.isupper()
                    ],
                },
                location=OpenApiParameter.QUERY,
                required=True,
            ),
            OpenApiParameter(
                "plan_uuid",
                OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="For a plan change: the plan.",
                extensions={"x-waldur-operation-id": "marketplace_plans_retrieve"},
            ),
            OpenApiParameter(
                "component_type",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="For a component change: the component's type.",
            ),
        ],
        responses=catalog_serializers.OfferingDependentSerializer(many=True),
    )
    @action(
        detail=True,
        methods=["get"],
        # The offering is looked up as retrieve does; the list filterset is
        # left out, since change, plan_uuid and component_type are not its.
        filter_backends=[catalog_filters.OfferingCustomersFilterBackend],
        pagination_class=None,
    )
    def dependents(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        change = request.query_params.get("change")
        known = {
            value for key, value in vars(dependents.Changes).items() if key.isupper()
        }
        if change not in known:
            raise rf_exceptions.ValidationError({"change": _("Unknown change.")})
        obj = offering
        if change in (
            dependents.Changes.PLAN_ARCHIVED,
            dependents.Changes.PLAN_DELETED,
        ):
            obj = get_object_or_404(
                models.Plan,
                offering=offering,
                uuid=request.query_params.get("plan_uuid"),
            )
        elif change in (
            dependents.Changes.COMPONENT_REMOVED,
            dependents.Changes.COMPONENT_CHANGED,
        ):
            obj = get_object_or_404(
                models.OfferingComponent,
                offering=offering,
                type=request.query_params.get("component_type"),
            )
        return Response(
            catalog_serializers.OfferingDependentSerializer(
                dependents.dependents(change, obj, request.user), many=True
            ).data
        )

    # The warning before a change, so for whoever may change the offering. Not
    # can_update_offering: its draft-only rule while
    # ALLOW_SERVICE_PROVIDER_OFFERING_MANAGEMENT is off gates writes, and plan
    # archiving, which this route warns about, is not under that rule.
    dependents_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            marketplace_permissions.OFFERING_ADMIN_SOURCES,
            binding_on_path=True,
        )
    ]

    # Each validator list is built independently on purpose. Previously these
    # were created via chained assignment and `activate_validators += [...]`,
    # whose in-place mutation leaked validate_offering_has_plans into the
    # pause/archive/destroy/make_unavailable lists too — so e.g. deleting a
    # plan-less draft offering wrongly failed with "Offering does not have any
    # billing plans". Only activate and unpause require plans.
    activate_validators = [
        structure_utils.check_customer_blocked_or_archived,
        validate_offering_has_plans,
    ]
    unpause_validators = [validate_offering_has_plans]
    pause_validators = [structure_utils.check_customer_blocked_or_archived]
    archive_validators = [structure_utils.check_customer_blocked_or_archived]
    destroy_validators = [structure_utils.check_customer_blocked_or_archived]
    make_unavailable_validators = [structure_utils.check_customer_blocked_or_archived]

    update_permissions = [can_update_offering]

    update_validators = [
        validate_offering_update,
        structure_utils.check_customer_blocked_or_archived,
    ]

    def perform_create(self, serializer):
        customer = serializer.validated_data["customer"]
        structure_utils.check_customer_blocked_or_archived(customer)

        super().perform_create(serializer)

    @extend_schema(
        summary="List importable resources",
        description="Returns a paginated list of resources that can be imported for this offering.",
        filters=False,
        request=None,
        responses=resources_serializers.ImportableResourceSerializer(many=True),
    )
    @action(detail=True, methods=["get"])
    def importable_resources(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        method = plugins.manager.get_importable_resources_backend_method(offering.type)
        if (
            not method
            or not offering.scope
            or not hasattr(offering.scope, "get_backend")
        ):
            raise rf_exceptions.ValidationError(
                "Current offering plugin does not support resource import"
            )

        backend = offering.scope.get_backend()

        try:
            if isinstance(offering.scope, structure_models.BaseResource):
                resources = getattr(backend, method)(offering.scope)
            else:
                resources = getattr(backend, method)()
        except Exception as e:
            resources = []
            logger.error(
                "Listing importable resources of offering %s failed. Error %s",
                offering,
                str(e),
            )

        page = self.paginate_queryset(resources)
        return self.get_paginated_response(page)

    importable_resources_permissions = [permissions.user_can_list_importable_resources]

    import_resource_permissions = [permissions.user_can_list_importable_resources]

    import_resource_serializer_class = resources_serializers.ImportResourceSerializer

    @extend_schema(
        summary="Import a resource",
        description="Imports a backend resource into the marketplace.",
        request=resources_serializers.ImportResourceSerializer,
        responses=resources_serializers.ResourceSerializer,
    )
    @action(detail=True, methods=["post"])
    def import_resource(self, request, uuid=None):
        import_resource_serializer = self.get_serializer(data=request.data)
        import_resource_serializer.is_valid(raise_exception=True)

        plan = import_resource_serializer.validated_data.get("plan", None)
        project = import_resource_serializer.validated_data["project"]
        backend_id = import_resource_serializer.validated_data["backend_id"]
        additional_details = (
            import_resource_serializer.validated_data.get("additional_details") or {}
        )

        offering: models.Offering = self.get_object()
        if not plugins.manager.can_import_resource(offering.type):
            raise rf_exceptions.ValidationError(
                "Current offering plugin does not support resource import"
            )
        catalog_utils.validate_backend_id(backend_id, offering)

        marketplace_resource = plugins.manager.import_resource(
            offering, plan, project, backend_id, additional_details
        )
        resource_serializer = resources_serializers.ResourceSerializer(
            marketplace_resource, context=self.get_serializer_context()
        )

        return Response(data=resource_serializer.data, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary="Update offering attributes",
        description="Updates the attributes of an offering.",
        request=dict,
        responses=None,
    )
    @action(detail=True, methods=["post"])
    def update_attributes(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        if not isinstance(request.data, dict):
            raise rf_exceptions.ValidationError("Dictionary is expected.")
        validate_attributes(request.data, offering.category)
        offering.attributes = request.data
        with reversion.create_revision():
            offering.save(update_fields=["attributes"])
            reversion.set_user(self.request.user)
            reversion.set_comment("Offering attributes have been updated via REST API")
        return Response(status=status.HTTP_200_OK)

    update_attributes_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_ATTRIBUTES,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
    update_attributes_validators = update_validators

    def _update_action(self, request):
        offering: models.Offering = self.get_object()
        serializer = self.get_serializer(offering, data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(status=status.HTTP_200_OK)

    @staticmethod
    def _extract_validation_errors(exc):
        """Extract flat list of error strings from a DRF ValidationError."""
        messages = []
        detail = exc.detail
        if isinstance(detail, dict):
            for field_errors in detail.values():
                if isinstance(field_errors, list):
                    messages.extend(str(err) for err in field_errors)
                else:
                    messages.append(str(field_errors))
        elif isinstance(detail, list):
            messages.extend(str(err) for err in detail)
        else:
            messages.append(str(detail))
        return messages

    @extend_schema(
        summary="Update offering location",
        description="Updates the geographical location (latitude and longitude) of an offering.",
        request=catalog_serializers.OfferingLocationUpdateSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_location(self, request, uuid=None):
        return self._update_action(request)

    update_location_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_LOCATION,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
    update_location_validators = update_validators
    update_location_serializer_class = (
        catalog_serializers.OfferingLocationUpdateSerializer
    )

    @extend_schema(
        summary="Update offering category",
        description="Updates the category of an offering.",
        request=catalog_serializers.OfferingDescriptionUpdateSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_description(self, request, uuid=None):
        return self._update_action(request)

    update_description_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_DESCRIPTION,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
    update_description_validators = update_validators
    update_description_serializer_class = (
        catalog_serializers.OfferingDescriptionUpdateSerializer
    )

    @extend_schema(
        summary="Update offering overview",
        description="Updates the overview fields of an offering, such as name, description, and getting started guide.",
        request=catalog_serializers.OfferingOverviewUpdateSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_overview(self, request, uuid=None):
        return self._update_action(request)

    update_overview_permissions = [can_update_offering]
    update_overview_validators = update_validators
    update_overview_serializer_class = (
        catalog_serializers.OfferingOverviewUpdateSerializer
    )

    @extend_schema(
        summary="Swap offering type",
        description=(
            "Changes the offering's `type` between Marketplace.Basic and the "
            "site-agent type (Marketplace.SiteAgent; the legacy name Marketplace.Slurm is accepted). Both plugins share the same "
            "data shape (the site-agent processors inherit from Basic and only "
            "delegate the send paths to the external agent), so the swap is "
            "safe in either direction. Refused if the offering's current type "
            "is not in the swappable set."
        ),
        request=catalog_serializers.OfferingTypeUpdateSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_type(self, request, uuid=None):
        return self._update_action(request)

    update_type_permissions = [can_update_offering]
    update_type_validators = update_validators
    update_type_serializer_class = catalog_serializers.OfferingTypeUpdateSerializer

    @extend_schema(
        summary="Update offering options",
        description="Updates the order form options for an offering.",
        request=catalog_serializers.OfferingOptionsUpdateSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_options(self, request, uuid=None):
        return self._update_action(request)

    update_options_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_OPTIONS,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
    update_options_validators = update_validators
    update_options_serializer_class = (
        catalog_serializers.OfferingOptionsUpdateSerializer
    )

    @extend_schema(
        summary="Bind / unbind offering to a service profile",
        description=(
            "Sets the offering's `profile` FK. Pass `profile: <uuid>` to bind, "
            "or `profile: null` to unbind. Requires UPDATE_OFFERING permission "
            "on the offering's customer (service-provider owners and staff). "
            "Triggers async reconciliation of RoleAvailability rows on this "
            "offering against the profile's role catalog (or wipes them on "
            "unbind)."
        ),
        request=catalog_serializers.OfferingProfileBindSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def set_profile(self, request, uuid=None):
        offering = self.get_object()
        ser = catalog_serializers.OfferingProfileBindSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        profile_uuid = ser.validated_data.get("profile")
        if profile_uuid is None:
            offering.profile = None
        else:
            try:
                offering.profile = models.OfferingProfile.objects.get(uuid=profile_uuid)
            except models.OfferingProfile.DoesNotExist:
                raise rf_exceptions.NotFound("OfferingProfile not found.")
        offering.save(update_fields=["profile"])
        return Response(
            {
                "profile_uuid": offering.profile.uuid.hex if offering.profile else None,
                "profile_name": offering.profile.name if offering.profile else None,
            }
        )

    set_profile_serializer_class = catalog_serializers.OfferingProfileBindSerializer
    set_profile_permissions = [
        permission_factory(PermissionEnum.UPDATE_OFFERING, ["customer"])
    ]

    @extend_schema(
        summary="Assign or clear the offering group",
        description=(
            "Sets the offering's ``offering_group`` FK. Pass "
            "``offering_group: <uuid>`` to assign a group, or "
            "``offering_group: null`` to clear it. The group must belong to "
            "the same customer as the offering."
        ),
        request=catalog_serializers.OfferingGroupAssignSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def set_offering_group(self, request, uuid=None):
        offering = self.get_object()
        ser = catalog_serializers.OfferingGroupAssignSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        offering_group = ser.validated_data["offering_group"]
        if (
            offering_group is not None
            and offering_group.customer_id != offering.customer_id
        ):
            raise rf_exceptions.ValidationError(
                {
                    "offering_group": _(
                        "Offering group must belong to the same customer as the offering."
                    )
                }
            )
        offering.offering_group = offering_group
        offering.save(update_fields=["offering_group"])
        return Response(
            {
                "offering_group_uuid": (
                    offering.offering_group.uuid.hex
                    if offering.offering_group
                    else None
                ),
                "offering_group_title": (
                    offering.offering_group.title if offering.offering_group else None
                ),
            }
        )

    set_offering_group_permissions = [can_update_offering]
    set_offering_group_validators = [validate_offering_update]
    set_offering_group_serializer_class = (
        catalog_serializers.OfferingGroupAssignSerializer
    )

    @extend_schema(
        summary="Update offering resource options",
        description="Updates the resource report form options for an offering.",
        request=catalog_serializers.OfferingResourceOptionsUpdateSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_resource_options(self, request, uuid=None):
        return self._update_action(request)

    update_resource_options_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_OPTIONS,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
    update_resource_options_validators = update_validators
    update_resource_options_serializer_class = (
        catalog_serializers.OfferingResourceOptionsUpdateSerializer
    )

    @extend_schema(
        summary="Update offering integration settings",
        description="Updates the backend integration settings for an offering, including plugin options, secret options, and service attributes.",
        request=catalog_serializers.OfferingIntegrationUpdateSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_integration(self, request, uuid=None):
        return self._update_action(request)

    update_integration_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_INTEGRATION,
            marketplace_permissions.OFFERING_ADMIN_SOURCES,
        )
    ]
    update_integration_validators = update_validators

    @extend_schema(
        summary="Maintenance reservations the cluster should hold",
        description="For site agents with maintenance sync enabled on the offering "
        "(plugin option slurm_maintenance_sync_enabled): the Slurm MAINT "
        "reservations that published maintenance announcements call for. The agent "
        "creates, updates and removes reservations named with `prefix` to match "
        "this list and leaves every other reservation alone.",
        responses={200: maintenance_serializers.MaintenanceReservationListSerializer},
    )
    @action(detail=True, methods=["get"])
    def maintenance_reservations(self, request, uuid=None):
        offering = self.get_object()
        data = {
            "enabled": maintenance_reservations.is_enabled(offering),
            "prefix": maintenance_reservations.RESERVATION_PREFIX,
            "reservations": maintenance_reservations.desired_reservations(offering),
        }
        return Response(
            maintenance_serializers.MaintenanceReservationListSerializer(data).data
        )

    maintenance_reservations_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_INTEGRATION,
            marketplace_permissions.OFFERING_ADMIN_SOURCES,
        )
    ]

    @extend_schema(
        summary="Site agent configuration of an offering",
        description=(
            "The configuration a site agent loads for this offering: the offering "
            "block that generate_site_agent_config writes, from the same build, "
            "without the Waldur API URL, token and offering UUID the agent needs to "
            "make this call. No secret is included, not even as a placeholder: each "
            "secret the offering's backends declare is listed in secrets, for the "
            "agent to take from its own configuration. version changes when, and "
            "only when, offering does. Site agent offerings only."
        ),
        responses={
            status.HTTP_200_OK: site_agent_serializers.SiteAgentOfferingConfigSerializer,
            status.HTTP_400_BAD_REQUEST: OpenApiResponse(
                description="The offering is not a site agent offering."
            ),
        },
    )
    @action(detail=True, methods=["get"])
    def site_agent_config(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        if offering.type != SITE_AGENT_OFFERING:
            raise ValidationError(
                _("Only site agent offerings have a site agent configuration.")
            )
        # Returned as built rather than through the serializer, which only
        # describes it: offering must stay the generator's block key for key.
        provider = hooks.get_site_agent_provider()
        if provider is None:
            raise rf_exceptions.APIException(
                "Site agent integration is not configured."
            )
        return Response(provider.offering_agent_config(offering))

    # Who may update the offering's integration, or the site agent itself,
    # whose token carries OFFERING.MANAGE_AGENT and loads this at startup
    # (waldur/waldur-site-agent#80). Nothing secret is returned.
    site_agent_config_permissions = [
        any_permission(
            permission_factory(
                PermissionEnum.UPDATE_OFFERING_INTEGRATION,
                marketplace_permissions.OFFERING_ADMIN_SOURCES,
            ),
            permission_factory(
                PermissionEnum.MANAGE_OFFERING_AGENT,
                ["*", "customer"],
                binding_on_path=True,
            ),
        )
    ]

    @extend_schema(
        summary="Import a site agent configuration file into the agent configuration",
        description=(
            "Reads one offering block of an existing site agent configuration "
            "file (YAML) into this offering's agent configuration: role backends "
            "(backend_type fills the three agent roles when the block sets none), "
            "event and agent settings, backend_settings and the agent-only fields "
            "of backend_components. Secrets, including ${VARIABLE} placeholders, "
            "are left out and listed in dropped_secrets: they stay on the agent "
            "host. A ${VARIABLE} placeholder of a setting that is not secret is "
            "left out and listed in unresolved; values gives such settings, or "
            "ones the file lacks, their values. How the agent reaches Waldur and other keys Waldur does not "
            "hold are listed in ignored. Component fields the offering's "
            "components hold are not imported; where they differ they are listed "
            "in component_differences. The block is chosen by offering_index, "
            "else the one whose waldur_offering_uuid is this offering, else the "
            "only one; otherwise the 400 on offering_index lists the file's "
            "offerings. With dry_run (the default) nothing is saved, and a "
            "configuration that could not be saved is still previewed, with "
            "the reasons in errors; otherwise the configuration is saved as update_integration saves it, with "
            "the same validation, permission check and change record. By "
            "choice the import also sets component fields the file holds "
            "(apply_components, as update_offering_component would, with its "
            "permission) and creates or updates the offering's SLURM periodic "
            "usage policy from policy_settings (apply_policy, as that policy's "
            "own endpoint would); everything is saved together or not at all. "
            "Site agent offerings only."
        ),
        request=agent_import_serializers.AgentConfigurationImportSerializer,
        responses={
            status.HTTP_200_OK: agent_import_serializers.AgentConfigurationImportResultSerializer,
            status.HTTP_400_BAD_REQUEST: OpenApiResponse(
                description="The file cannot be read, no single offering of it "
                "is chosen, a value cannot be given, or (when not a dry run) the "
                "configuration it gives is not valid."
            ),
        },
    )
    @action(detail=True, methods=["post"])
    def import_agent_configuration(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        if offering.type != SITE_AGENT_OFFERING:
            raise ValidationError(
                _("Only site agent offerings have an agent configuration.")
            )
        serializer = agent_import_serializers.AgentConfigurationImportSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        provider = hooks.get_site_agent_provider()
        if provider is None:
            raise rf_exceptions.APIException(
                "Site agent integration is not configured."
            )
        return Response(
            agent_import_serializers.AgentConfigurationImportResultSerializer(
                provider.import_agent_configuration(
                    request, self, offering, serializer.validated_data
                )
            ).data
        )

    import_agent_configuration_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_INTEGRATION,
            marketplace_permissions.OFFERING_ADMIN_SOURCES,
        )
    ]
    import_agent_configuration_validators = update_validators
    import_agent_configuration_serializer_class = (
        agent_import_serializers.AgentConfigurationImportSerializer
    )

    @extend_schema(
        summary="Check a site agent offering against the consistency rules",
        description=(
            "Rules that span the site agent's plugins, applied per role from the "
            "offering's agent configuration: SLURM components are TRES names, "
            "DWDI compute reporting has a node component, a node component "
            "SLURM limits and DWDI reports sets unit_factor_reporting, the "
            "offering's backend ID equals SLURM's cluster_name, every backend's "
            "required settings are set, and every active plan prices every "
            "component. Errors first. Site agent offerings only."
        ),
        responses={
            status.HTTP_200_OK: site_agent_serializers.OfferingConfigurationFindingSerializer(
                many=True
            ),
            status.HTTP_400_BAD_REQUEST: OpenApiResponse(
                description="The offering is not a site agent offering."
            ),
        },
        filters=False,
    )
    @action(detail=True, methods=["get"], pagination_class=None)
    def check_configuration(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        if offering.type != SITE_AGENT_OFFERING:
            raise ValidationError(
                _("Only site agent offerings are checked against these rules.")
            )
        findings = consistency.check_offering(offering)
        return Response(
            site_agent_serializers.OfferingConfigurationFindingSerializer(
                findings, many=True
            ).data
        )

    check_configuration_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_INTEGRATION,
            marketplace_permissions.OFFERING_ADMIN_SOURCES,
        )
    ]

    @extend_schema(
        summary="Describe how orders for the offering move from placement to done",
        description="For one kind of order and one kind of orderer: the steps an "
        "order goes through, who acts at each, the rules that decide whether a "
        "review step runs and the settings each rule reads. Review steps are "
        "decided by the same rules that route real orders. A fact that depends on "
        "the order, such as an attached purchase order, is drawn as a branch. "
        "With `with_stats`, how many of the offering's orders are in each state "
        "and how long each step has taken.",
        parameters=[orders_serializers.OrderFlowQuerySerializer],
        responses={200: orders_serializers.OrderFlowDescriptionSerializer},
    )
    @action(detail=True, methods=["get"])
    def order_flow_description(self, request, uuid=None):
        offering = self.get_object()
        query = orders_serializers.OrderFlowQuerySerializer(
            data=request.query_params, context={"offering": offering}
        )
        query.is_valid(raise_exception=True)
        description = order_flow_description.describe(
            offering,
            order_kind=query.validated_data["order_kind"],
            orderer_kind=query.validated_data["orderer"],
            role=query.validated_data.get("role"),
            with_stats=query.validated_data["with_stats"],
        )
        return Response(
            orders_serializers.OrderFlowDescriptionSerializer(description).data
        )

    order_flow_description_permissions = [
        readable_by_support(
            permission_factory(
                PermissionEnum.UPDATE_OFFERING_INTEGRATION,
                marketplace_permissions.OFFERING_ADMIN_SOURCES,
            )
        )
    ]

    @extend_schema(
        summary="Import the cluster's maintenance reservations as drafts",
        description="Site agents report the MAINT reservations made on the cluster; "
        "each becomes a draft maintenance announcement for the provider to review "
        "and publish. Reservations named with the Waldur prefix are ignored. Only "
        "when maintenance sync is enabled on the offering.",
        request=maintenance_serializers.MaintenanceReservationImportSerializer,
        responses={
            200: maintenance_serializers.MaintenanceReservationImportResultSerializer
        },
    )
    @action(detail=True, methods=["post"])
    def import_maintenance_reservations(self, request, uuid=None):
        offering = self.get_object()
        if not maintenance_reservations.is_enabled(offering):
            raise ValidationError("Maintenance sync is not enabled for this offering.")
        serializer = maintenance_serializers.MaintenanceReservationImportSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        result = maintenance_reservations.import_site_reservations(
            offering,
            [
                maintenance_reservations.SiteReservation(**item)
                for item in serializer.validated_data["reservations"]
            ],
            request.user,
        )
        return Response(
            maintenance_serializers.MaintenanceReservationImportResultSerializer(
                result
            ).data
        )

    import_maintenance_reservations_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_INTEGRATION,
            marketplace_permissions.OFFERING_ADMIN_SOURCES,
        )
    ]
    update_integration_serializer_class = (
        catalog_serializers.OfferingIntegrationUpdateSerializer
    )

    @extend_schema(
        summary="Update offering compliance checklist",
        description="Associates a compliance checklist with an offering.",
        request=catalog_serializers.OfferingComplianceChecklistUpdateSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_compliance_checklist(self, request, uuid=None):
        return self._update_action(request)

    update_compliance_checklist_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_OPTIONS,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
    update_compliance_checklist_validators = update_validators
    update_compliance_checklist_serializer_class = (
        catalog_serializers.OfferingComplianceChecklistUpdateSerializer
    )

    def _update_media(
        self, request: Request, serializer_class: type[Serializer]
    ) -> Response:
        """Helper for updating offering media."""
        offering: models.Offering = self.get_object()
        serializer = serializer_class(instance=offering, data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(status=status.HTTP_200_OK)

    def _delete_media(self, media_field: str) -> Response:
        """Helper for deleting offering media."""
        offering: models.Offering = self.get_object()
        getattr(offering, media_field).delete()
        offering.save()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="Update offering thumbnail",
        description="Uploads or replaces the thumbnail image for an offering.",
        request=catalog_serializers.OfferingThumbnailSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_thumbnail(self, request, uuid=None):
        return self._update_media(
            request, catalog_serializers.OfferingThumbnailSerializer
        )

    @extend_schema(
        summary="Delete offering thumbnail",
        description="Deletes the thumbnail image of an offering.",
        request=None,
        responses={204: None},
    )
    @action(detail=True, methods=["post"])
    def delete_thumbnail(self, request, uuid=None):
        return self._delete_media("thumbnail")

    @extend_schema(
        summary="Update offering image",
        description="Uploads or replaces the main image for an offering.",
        request=catalog_serializers.OfferingImageSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_image(self, request, uuid=None):
        return self._update_media(request, catalog_serializers.OfferingImageSerializer)

    @extend_schema(
        summary="Delete offering image",
        description="Deletes the main image of an offering.",
        request=None,
        responses={204: None},
    )
    @action(detail=True, methods=["post"])
    def delete_image(self, request, uuid=None):
        return self._delete_media("image")

    @extend_schema(
        summary="Upload markdown image",
        description=(
            "Uploads an image for embedding in offering markdown descriptions. "
            "Requires the ENABLE_MARKDOWN_IMAGE_UPLOAD setting."
        ),
        request=catalog_serializers.MarkdownImageUploadSerializer,
        responses={201: catalog_serializers.MarkdownImageUploadResponseSerializer},
    )
    @action(detail=True, methods=["post"])
    def upload_markdown_image(self, request, uuid=None):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        file_obj = media_utils.store_markdown_image(serializer.validated_data["image"])
        media_url = request.build_absolute_uri(
            reverse("media", kwargs={"uuid": file_obj.uuid.hex})
        )
        response_serializer = catalog_serializers.MarkdownImageUploadResponseSerializer(
            {"url": media_url}
        )
        return Response(response_serializer.data, status=status.HTTP_201_CREATED)

    upload_markdown_image_permissions = [
        marketplace_permissions.markdown_image_upload_is_enabled,
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_DESCRIPTION,
            ["*", "customer", "customer.serviceprovider"],
        ),
    ]
    upload_markdown_image_validators = update_validators
    upload_markdown_image_serializer_class = (
        catalog_serializers.MarkdownImageUploadSerializer
    )

    media_permissions = [permissions.user_can_update_thumbnail]
    update_thumbnail_permissions = media_permissions
    delete_thumbnail_permissions = media_permissions
    update_image_permissions = media_permissions
    delete_image_permissions = media_permissions

    @extend_schema(
        summary="Get customers for an offering",
        description="Returns a paginated list of customers who have resources for this offering.",
        responses=catalog_serializers.ProviderOfferingCustomerSerializer(many=True),
    )
    @action(detail=True)
    def customers(self, request, uuid):
        offering: models.Offering = self.get_object()
        active_customers = catalog_utils.get_active_customers(request, self)
        customer_queryset = catalog_utils.get_offering_customers(
            offering, active_customers
        )
        serializer_class = catalog_serializers.ProviderOfferingCustomerSerializer
        serializer = serializer_class(
            instance=customer_queryset, many=True, context=self.get_serializer_context()
        )
        page = self.paginate_queryset(serializer.data)
        return self.get_paginated_response(page)

    customers_permissions = [
        readable_by_support(
            permission_factory(
                PermissionEnum.LIST_SERVICE_PROVIDER_CUSTOMERS,
                OFFERING_PROVIDER_SOURCES,
            )
        )
    ]

    def get_stats(self, get_queryset, serializer, serializer_context=None):
        offering: models.Offering = self.get_object()
        active_customers = catalog_utils.get_active_customers(self.request, self)
        start, end = catalog_utils.get_start_and_end_dates_from_request(self.request)
        invoice_items = hooks.get_offering_invoice_items(
            offering, active_customers, start, end
        )
        queryset = [] if invoice_items is None else get_queryset(invoice_items)
        serializer = serializer(
            instance=queryset, many=True, context=serializer_context
        )
        page = self.paginate_queryset(serializer.data)
        return self.get_paginated_response(page)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="start",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Start date in format YYYY-MM.",
            ),
            OpenApiParameter(
                name="end",
                type=str,
                location=OpenApiParameter.QUERY,
                description="End date in format YYYY-MM.",
            ),
            OpenApiParameter(
                name="accounting_is_running",
                type=bool,
                location=OpenApiParameter.QUERY,
            ),
        ],
        responses=catalog_serializers.ProviderOfferingCostsSerializer(many=True),
        summary="Get costs for an offering",
        description="Returns monthly cost data for an offering within a specified date range.",
    )
    @action(detail=True)
    def costs(self, *args, **kwargs):
        return self.get_stats(
            catalog_utils.get_offering_costs,
            catalog_serializers.ProviderOfferingCostsSerializer,
        )

    costs_permissions = [
        readable_by_support(
            permission_factory(
                PermissionEnum.GET_SERVICE_PROVIDER_REVENUE, OFFERING_PROVIDER_SOURCES
            )
        )
    ]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="start",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Start date in format YYYY-MM.",
            ),
            OpenApiParameter(
                name="end",
                type=str,
                location=OpenApiParameter.QUERY,
                description="End date in format YYYY-MM.",
            ),
        ],
        responses=catalog_serializers.OfferingComponentStatSerializer(many=True),
        summary="Get statistics for offering components",
        description=(
            "Returns monthly usage statistics for the components of an offering "
            "within a specified date range. Requires SERVICE_PROVIDER.GET_STATISTICS "
            "on the offering's customer or its service provider, or ORDER.LIST on "
            "the offering, its customer, or that customer's service provider."
        ),
    )
    @action(detail=True)
    def component_stats(self, *args, **kwargs):
        offering: models.Offering = self.get_object()
        offering_components_map = {
            component.type: component for component in offering.components.all()
        }

        def get_offering_component_stats(invoice_items):
            # Discount and compensation lines copy the component type of
            # the item they lower, each with quantity 1: summed here they
            # would read as one unit of usage apiece.
            filtered_items = hooks.exclude_credit_compensation(
                invoice_items.filter(
                    details__offering_component_type__in=offering_components_map.keys()
                ).exclude(details__has_key="is_discount")
            )
            return (
                filtered_items.values(
                    "details__offering_component_type",
                    "invoice__year",
                    "invoice__month",
                )
                .order_by(
                    "details__offering_component_type",
                    "invoice__year",
                    "invoice__month",
                )
                .annotate(total_quantity=Sum("quantity"))
            )

        serializer_context = {
            "offering_components_map": offering_components_map,
        }
        return self.get_stats(
            get_offering_component_stats,
            catalog_serializers.OfferingComponentStatSerializer,
            serializer_context,
        )

    @extend_schema(
        summary="Get offering statistics",
        description="Returns basic statistics for an offering, such as the number of active resources and customers.",
        responses={
            200: {
                "type": "object",
                "properties": {
                    "resources_count": {"type": "integer"},
                    "customers_count": {"type": "integer"},
                },
            }
        },
    )
    @action(detail=True)
    def stats(self, *args, **kwargs):
        offering: models.Offering = self.get_object()
        resources_count = (
            models.Resource.objects.filter(offering=offering)
            .exclude(state=ResourceStates.TERMINATED)
            .count()
        )
        customers_count = (
            models.Resource.objects.filter(offering=offering)
            .exclude(state=ResourceStates.TERMINATED)
            .values("project__customer")
            .distinct()
            .count()
        )
        return Response(
            {
                "resources_count": resources_count,
                "customers_count": customers_count,
            },
            status=status.HTTP_200_OK,
        )

    stats_permissions = [
        readable_by_support(
            permission_factory(
                PermissionEnum.GET_SERVICE_PROVIDER_STATISTICS,
                OFFERING_PROVIDER_SOURCES,
            )
        )
    ]

    @extend_schema(
        summary="Get offering resource and user state counters",
        description=(
            "Returns resource and offering-user counts grouped by state for the "
            "given offering. Requires SERVICE_PROVIDER.GET_STATISTICS on the "
            "offering's customer or its service provider, or ORDER.LIST on the "
            "offering, its customer, or that customer's service provider."
        ),
        responses=catalog_serializers.OfferingStateCountersSerializer,
    )
    @action(detail=True)
    def state_counters(self, request, uuid=None):
        offering: models.Offering = self.get_object()

        resource_counts = (
            models.Resource.objects.filter(offering=offering)
            .values("state")
            .annotate(count=Count("id"))
            .order_by("state")
        )

        user_counts = (
            models.OfferingUser.objects.filter(offering=offering)
            .values("state")
            .annotate(count=Count("id"))
            .order_by("state")
        )

        resource_state_map = dict(ResourceStates.CHOICES)
        user_state_map = dict(OfferingUserStates.CHOICES)

        data = {
            "resources": [
                {
                    "state": resource_state_map.get(item["state"], str(item["state"])),
                    "count": item["count"],
                }
                for item in resource_counts
            ],
            "users": [
                {
                    "state": user_state_map.get(item["state"], str(item["state"])),
                    "count": item["count"],
                }
                for item in user_counts
            ],
        }
        serializer = catalog_serializers.OfferingStateCountersSerializer(instance=data)
        return Response(serializer.data, status=status.HTTP_200_OK)

    # Provider statistics, as for `stats`, or the right to list this
    # offering's orders: held on the offering (OFFERING.MANAGER and custom
    # offering roles), its customer, or that customer's service provider.
    # Either one is enough, so offering managers get in and no role or token
    # that could read these before loses them. Staff pass through the
    # permission checks themselves.
    component_stats_permissions = state_counters_permissions = [
        readable_by_support(
            any_permission(
                permission_factory(
                    PermissionEnum.GET_SERVICE_PROVIDER_STATISTICS,
                    OFFERING_PROVIDER_SOURCES,
                ),
                permission_factory(
                    PermissionEnum.LIST_ORDERS,
                    marketplace_permissions.OFFERING_ADMIN_SOURCES,
                ),
            )
        )
    ]

    @extend_schema(
        summary="Update organization groups for offering",
        description="Sets the list of organization groups that can access this offering.",
        request=structure_serializers.OrganizationGroupsSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_organization_groups(self, request, uuid):
        offering: models.Offering = self.get_object()
        serializer = structure_serializers.OrganizationGroupsSerializer(
            instance=offering, context={"request": request}, data=request.data
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(status=status.HTTP_200_OK)

    update_organization_groups_permissions = [structure_permissions.is_owner]
    update_organization_groups_validators = update_validators

    @extend_schema(
        summary="Delete organization groups for offering",
        description="Removes all organization group associations from this offering, making it accessible to all.",
        request=None,
        responses={204: None},
    )
    @action(detail=True, methods=["post"])
    def delete_organization_groups(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        offering.organization_groups.clear()
        return Response(status=status.HTTP_204_NO_CONTENT)

    delete_organization_groups_permissions = update_organization_groups_permissions
    delete_organization_groups_validators = update_validators

    @extend_schema(
        summary="Update tags for offering",
        description="Sets the list of tags for this offering.",
        request=catalog_serializers.TagsSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_tags(self, request, uuid):
        offering: models.Offering = self.get_object()
        serializer = catalog_serializers.TagsSerializer(
            instance=offering, context={"request": request}, data=request.data
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(status=status.HTTP_200_OK)

    update_tags_permissions = [structure_permissions.is_owner]
    update_tags_validators = update_validators

    @extend_schema(
        summary="Delete tags for offering",
        description="Removes all tag associations from this offering.",
        request=None,
        responses={204: None},
    )
    @action(detail=True, methods=["post"])
    def delete_tags(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        offering.tags.clear()
        return Response(status=status.HTTP_204_NO_CONTENT)

    delete_tags_permissions = update_tags_permissions
    delete_tags_validators = update_validators

    @extend_schema(
        summary="Add an access endpoint to an offering",
        description="Adds a new access endpoint (URL) to an offering.",
        request=catalog_serializers.NestedEndpointSerializer,
        responses={201: catalog_serializers.EndpointUUIDSerializer},
    )
    @action(detail=True, methods=["post"])
    def add_endpoint(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        url = serializer.validated_data["url"]
        validate_endpoint_domain(offering, url)

        endpoint = models.OfferingAccessEndpoint.objects.create(
            offering=offering,
            url=url,
            name=serializer.validated_data["name"],
        )

        return Response(
            {"uuid": endpoint.uuid},
            status=status.HTTP_201_CREATED,
        )

    add_endpoint_permissions = [
        permission_factory(
            PermissionEnum.ADD_OFFERING_ENDPOINT,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
    add_endpoint_serializer_class = catalog_serializers.NestedEndpointSerializer
    add_endpoint_validators = update_validators

    @extend_schema(
        summary="Update an access endpoint of an offering",
        description="Updates the name and/or URL of an existing access endpoint "
        "of an offering, identified by its UUID.",
        request=catalog_serializers.UpdateEndpointSerializer,
        responses={200: catalog_serializers.NestedEndpointSerializer},
    )
    @action(detail=True, methods=["post"])
    def update_endpoint(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        endpoint = get_object_or_404(
            offering.endpoints, uuid=serializer.validated_data["uuid"]
        )

        if "url" in serializer.validated_data:
            url = serializer.validated_data["url"]
            validate_endpoint_domain(offering, url)
            endpoint.url = url
        if "name" in serializer.validated_data:
            endpoint.name = serializer.validated_data["name"]
        endpoint.save()

        return Response(
            catalog_serializers.NestedEndpointSerializer(endpoint).data,
            status=status.HTTP_200_OK,
        )

    update_endpoint_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_ENDPOINT,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
    update_endpoint_serializer_class = catalog_serializers.UpdateEndpointSerializer
    update_endpoint_validators = update_validators

    @extend_schema(
        summary="Delete an access endpoint from an offering",
        description="Deletes an existing access endpoint from an offering by its UUID.",
        request=catalog_serializers.EndpointUUIDSerializer,
        responses={204: None},
    )
    @action(detail=True, methods=["post"])
    def delete_endpoint(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        offering.endpoints.filter(uuid=serializer.validated_data["uuid"]).delete()
        return Response(
            status=status.HTTP_204_NO_CONTENT,
        )

    delete_endpoint_serializer_class = catalog_serializers.EndpointUUIDSerializer
    delete_endpoint_permissions = [
        permission_factory(
            PermissionEnum.DELETE_OFFERING_ENDPOINT,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
    delete_endpoint_validators = update_validators

    @extend_schema(
        summary="List offerings grouped by provider",
        description=(
            "Returns a paginated list of active, shared offerings grouped by their "
            "service provider. Only offerings the caller may see in the public "
            "offerings list are included."
        ),
        responses=catalog_serializers.OfferingGroupsSerializer(many=True),
    )
    @action(detail=False, filter_backends=[DjangoFilterBackend])
    def groups(self, request, *args, **kwargs):
        OFFERING_LIMIT = 4
        # What /api/marketplace-public-offerings/ shows the caller, so that
        # organization groups, role restrictions and
        # RESTRICTED_OFFERING_VISIBILITY_MODE apply here too.
        # get_queryset keeps the annotations that ordering by total_customers
        # and the cost totals needs.
        qs = self.filter_queryset(
            self.get_queryset()
            .filter_by_ordering_availability_for_user(request.user)
            .filter(shared=True, state=OfferingStates.ACTIVE)
        )
        customer_ids = self.paginate_queryset(
            qs.order_by("customer__name")
            .values_list("customer_id", flat=True)
            .distinct()
        )
        customers = {
            customer.id: customer
            for customer in structure_models.Customer.objects.filter(
                id__in=customer_ids
            )
        }
        return self.get_paginated_response(
            data=[
                {
                    "customer_name": customers[customer_id].name,
                    "customer_uuid": customers[customer_id].uuid.hex,
                    "offerings": [
                        {
                            "offering_name": offering.name,
                            "offering_uuid": offering.uuid.hex,
                        }
                        for offering in qs.filter(customer_id=customer_id)[
                            :OFFERING_LIMIT
                        ]
                    ],
                }
                for customer_id in customer_ids
            ]
        )

    @extend_schema(
        summary="Get GLauth user configuration",
        description="""
        This endpoint provides a configuration file for GLauth.
        It is intended to be used by an external agent to synchronize user data from Waldur to GLauth.

        Example output format:
        ```
        [[users]]
          name = "johndoe"
          givenname="John"
          sn="Doe"
          mail = "john.doe@example.com"
          ...
        [[groups]]
          name = "group1"
          gidnumber = 1001
        ```
        """,
        request=None,
        responses=str,
        parameters=[],
    )
    @action(
        detail=True,
        methods=["GET"],
        renderer_classes=[PlainTextRenderer],
    )
    def glauth_users_config(self, request, uuid=None):
        """
        This endpoint provides a config file for GLauth
        Example: https://github.com/glauth/glauth/blob/master/v2/sample-simple.cfg
        It is assumed that the config is used by an external agent,
        which synchronizes data from Waldur to GLauth
        """
        offering: models.Offering = self.get_object()
        if not offering.plugin_options.get(
            "service_provider_can_create_offering_user", False
        ):
            logger.warning(
                "Offering %s doesn't have feature service_provider_can_create_offering_user enabled, skipping GLauth config generation",
                offering,
            )
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data="Offering %s doesn't have feature service_provider_can_create_offering_user enabled"
                % offering,
            )

        _stamp_glauth_integration_status(offering, request)

        response_text = _render_glauth_toml(offering, resource_filter=None)
        return Response(response_text)

    glauth_users_config_permissions = [structure_permissions.is_offering_manager]

    @extend_schema(
        summary="Get structured GLauth tree for an offering",
        description=(
            "Returns the same set of users, groups and robot accounts as "
            "`glauth_users_config`, but as a structured JSON tree suitable "
            "for navigation in admin UIs. Source of truth for the TOML "
            "endpoint."
        ),
        request=None,
        responses={status.HTTP_200_OK: catalog_serializers.GlauthTreeSerializer},
        parameters=[],
    )
    @action(detail=True, methods=["GET"])
    def glauth_tree(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        if not offering.plugin_options.get(
            "service_provider_can_create_offering_user", False
        ):
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data=(
                    "Offering %s doesn't have feature "
                    "service_provider_can_create_offering_user enabled" % offering
                ),
            )
        _stamp_glauth_integration_status(offering, request)
        tree = posix_glauth.build_glauth_tree(offering)
        serializer = catalog_serializers.GlauthTreeSerializer(_strip_internal(tree))
        return Response(serializer.data)

    glauth_tree_permissions = [structure_permissions.is_offering_manager]

    @extend_schema(
        summary="Check whether a user has an offering account",
        description=(
            "Checks whether a specified user has an offering account on this "
            "offering: a role on a project with a non-terminated resource of "
            "it. Roles held only on a resource or a resource project create no "
            "offering account and are not counted."
        ),
        request=None,
        parameters=[
            OpenApiParameter(
                name="username",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Username of the user to check.",
                required=True,
            ),
        ],
        filters=False,
    )
    @extend_schema(
        responses={
            status.HTTP_200_OK: resources_serializers.UserHasResourceAccessSerializer
        }
    )
    @action(detail=True, methods=["GET"])
    def user_has_resource_access(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        username = request.query_params.get("username")
        if username is None:
            raise rf_exceptions.ValidationError(
                _("Username is missing in query parameters.")
            )

        try:
            user = core_models.User.objects.get(username=username)
        except core_models.User.DoesNotExist:
            error_message = _("The user with username %s does not exist!" % username)
            logger.error(error_message)
            raise rf_exceptions.ValidationError(error_message)

        has_access = catalog_utils.is_user_related_to_offering(offering, user)

        return Response(
            {"has_access": has_access},
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        summary="List a user's roles on the offering's resources",
        description=(
            "Active roles the user with the given civil number holds on the "
            "offering's non-terminated resources and their resource projects. "
            "Meant for an identity provider that turns them into group claims "
            "at login. Answers only when the offering exposes civil_number to "
            "the provider. Roles that are revoked, expired or switched off, and "
            "roles of deactivated users, are left out. When the offering "
            "enforces terms of service, roles of users who have not accepted "
            "them are left out too, except for staff and support callers, who "
            "bypass that filter. Call it as a dedicated user that is neither "
            "staff nor support and is an offering manager of the listed "
            "offerings. The civil number travels in the query string: mask the "
            "civil_number parameter in reverse proxy access logs."
        ),
        request=None,
        parameters=[
            OpenApiParameter(
                name="civil_number",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Civil number of the user.",
                required=True,
            ),
        ],
        responses={200: resources_serializers.UserResourceRoleSerializer(many=True)},
        filters=False,
    )
    @action(detail=True, methods=["GET"])
    def user_resource_roles(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        civil_number = request.query_params.get("civil_number")
        if not civil_number:
            raise rf_exceptions.ValidationError(
                _("civil_number is missing in query parameters.")
            )
        # The caller resolves a person by civil number, so it may only do that
        # for offerings whose provider was granted that attribute.
        if (
            "civil_number"
            not in models.OfferingUserAttributeConfig.get_exposed_fields_for_offering(
                offering
            )
        ):
            raise rf_exceptions.PermissionDenied(
                _("The offering does not expose civil_number to its provider.")
            )

        # This runs on every login and token refresh, so the person's roles
        # are read first and only the scopes they point at are loaded.
        live_resources = models.Resource.objects.filter(offering=offering).exclude(
            state=models.Resource.States.TERMINATED
        )
        live_resource_projects = models.ResourceProject.available_objects.filter(
            resource__in=live_resources
        )
        resource_ct = ContentType.objects.get_for_model(models.Resource)
        rp_ct = ContentType.objects.get_for_model(models.ResourceProject)
        # Only roles that grant access now, as Waldur's own permission checks
        # count them.
        roles = (
            UserRole.objects.filter(
                user__civil_number=civil_number,
                user__is_active=True,
                is_active=True,
                role__is_active=True,
            )
            .filter(Q(expiration_time=None) | Q(expiration_time__gte=timezone.now()))
            .filter(
                Q(content_type=resource_ct, object_id__in=live_resources.values("id"))
                | Q(
                    content_type=rp_ct,
                    object_id__in=live_resource_projects.values("id"),
                )
            )
            .select_related("role")
        )
        roles = list(
            accounts_utils.filter_user_roles_by_offering_consent(
                roles, request.user, offering
            )
        )

        resource_ids = {
            r.object_id for r in roles if r.content_type_id == resource_ct.id
        }
        rp_ids = {r.object_id for r in roles if r.content_type_id == rp_ct.id}
        resources_by_id = (
            {r.id: r for r in live_resources.filter(id__in=resource_ids)}
            if resource_ids
            else {}
        )
        rps_by_id = (
            {
                rp.id: rp
                for rp in live_resource_projects.filter(id__in=rp_ids).select_related(
                    "resource"
                )
            }
            if rp_ids
            else {}
        )

        rows = []
        for user_role in roles:
            if user_role.content_type_id == rp_ct.id:
                rp = rps_by_id.get(user_role.object_id)
                resource = rp.resource if rp else None
                scope_type = "resource_project"
            else:
                rp = None
                resource = resources_by_id.get(user_role.object_id)
                scope_type = "resource"
            if resource is None:
                # The scope went away between the two queries.
                continue
            rows.append(
                {
                    "scope_type": scope_type,
                    "role_name": user_role.role.name,
                    "resource_uuid": resource.uuid.hex,
                    "resource_backend_id": resource.backend_id or "",
                    "resource_project_uuid": rp.uuid.hex if rp else None,
                    "resource_project_backend_id": rp.backend_id if rp else None,
                }
            )
        return Response(
            resources_serializers.UserResourceRoleSerializer(rows, many=True).data
        )

    user_resource_roles_permissions = [marketplace_permissions.is_offering_provider]

    @extend_schema(
        request=catalog_serializers.UpdateOfferingComponent,
        responses=None,
        summary="Update an offering component",
        description="Updates the properties of a specific component within an offering.",
    )
    @action(detail=True, methods=["post"])
    def update_offering_component(self, request, uuid=None):
        offering: models.Offering = self.get_object()

        component_to_update_uuid = request.data.get("uuid")

        if component_to_update_uuid:
            offering_component = offering.components.filter(
                uuid=component_to_update_uuid
            ).first()

            if offering_component:
                # Store original component type to detect changes
                original_type = offering_component.type
                new_type = request.data.get("type")

                serializer = self.get_serializer(
                    instance=offering_component, data=request.data, partial=True
                )
                serializer.is_valid(raise_exception=True)
                # Ask what is built on the component, as it would be after
                # the change.
                candidate = copy.copy(offering_component)
                for field, value in serializer.validated_data.items():
                    setattr(candidate, field, value)
                dependents.guard(
                    dependents.Changes.COMPONENT_CHANGED, candidate, request.user
                )

                # If component type is being changed, migrate connected objects
                if new_type and new_type != original_type:
                    logger.info(
                        f"Component type change detected: {original_type} -> {new_type}"
                    )

                    try:
                        with transaction.atomic():
                            # Save the component with new type first
                            serializer.save()

                            # Migrate connected objects
                            self._migrate_component_connected_objects(
                                offering=offering,
                                old_component_type=original_type,
                                new_component_type=new_type,
                                logger=logger,
                            )
                            dependents.component_renamed(
                                offering, original_type, new_type
                            )
                            site_agent_configuration.follow_component_changes(
                                offering, {original_type: new_type}
                            )

                            logger.info(
                                f"Successfully migrated component {original_type} -> {new_type}"
                            )
                    except Exception as e:
                        logger.error(f"Error during component migration: {e}")
                        return Response(
                            {
                                "details": _(
                                    "An error occurred during component migration."
                                )
                            },
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                        )

                else:
                    # Normal update without type change
                    serializer.save()

                return Response(status=status.HTTP_200_OK)
            else:
                return Response(status=status.HTTP_404_NOT_FOUND)
        else:
            return Response(
                {"details": _("UUID for offering component was not provided.")},
                status=status.HTTP_400_BAD_REQUEST,
            )

    def _migrate_component_connected_objects(
        self, offering, old_component_type, new_component_type, logger
    ):
        """
        Migrate connected objects when component type changes.
        Updates Resource limits and spending limits, and InvoiceItem details.
        """
        # 1. Update Resource limits for resources of this offering
        resources_updated = 0
        for resource in models.Resource.objects.filter(offering=offering):
            if old_component_type in resource.limits:
                old_value = resource.limits[old_component_type]
                resource.limits[new_component_type] = resource.limits.pop(
                    old_component_type
                )
                resource.save(update_fields=["limits"])
                resources_updated += 1
                logger.info(
                    f"Updated Resource {resource.uuid}: {old_component_type}={old_value} -> {new_component_type}={old_value}"
                )
            # Spending limits are keyed by type too; left behind, they would
            # silently stop being enforced.
            if old_component_type in (resource.spending_limits or {}):
                resource.spending_limits[new_component_type] = (
                    resource.spending_limits.pop(old_component_type)
                )
                resource.save(update_fields=["spending_limits"])
                logger.info(
                    f"Updated Resource {resource.uuid}: spending limits of "
                    f"{old_component_type} moved to {new_component_type}"
                )
        api_key_spending_limits.rename_component_type(
            offering, old_component_type, new_component_type
        )

        # 2. Update InvoiceItem details for historical billing data
        updated_item_uuids = hooks.rename_offering_component_in_invoice_items(
            offering, old_component_type, new_component_type
        )
        for item_uuid in updated_item_uuids:
            logger.info(
                f"Updated InvoiceItem {item_uuid}: offering_component_type {old_component_type} -> {new_component_type}"
            )
        invoice_items_updated = len(updated_item_uuids)

        logger.info(
            f"Migration summary: Updated {resources_updated} resource limits, {invoice_items_updated} invoice items"
        )

    update_offering_component_serializer_class = (
        catalog_serializers.UpdateOfferingComponent
    )
    update_offering_component_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_COMPONENTS,
            ["*", "customer", "customer.serviceprovider"],
            binding_on_path=True,
        )
    ]
    update_offering_component_validators = [
        *update_validators,
        validate_offering_owns_components,
    ]

    @extend_schema(
        summary="Remove an offering component",
        description="Removes a custom component from an offering. Built-in components cannot be removed.",
        request=catalog_serializers.RemoveOfferingComponentSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def remove_offering_component(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        resources_exist = models.Resource.objects.filter(offering=offering).exists()

        component_to_remove_uuid = request.data.get("uuid")
        if not component_to_remove_uuid:
            return Response(
                {
                    "details": _(
                        "UUID for offering component to remove was not provided."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        offering_component = offering.components.filter(
            uuid=component_to_remove_uuid
        ).first()

        if not offering_component:
            return Response(status=status.HTTP_404_NOT_FOUND)
        dependents.guard(
            dependents.Changes.COMPONENT_REMOVED, offering_component, request.user
        )

        if resources_exist:
            return Response(
                {
                    "details": _(
                        "The component %s cannot be removed because it is already used"
                    )
                    % offering_component.name
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # The stored flag also covers components a plugin creates rather than
        # declares, such as the OpenStack per-volume-type quotas.
        if (
            offering_component.is_builtin
            or offering_component.type
            in plugins.manager.get_component_types(offering.type)
        ):
            return Response(
                {
                    "details": _(
                        "The component %s cannot be removed because it is builtin"
                    )
                    % offering_component.type
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        option = derived_limits.referenced_components(
            (offering.options or {}).get("options")
        ).get(offering_component.type)
        if option:
            return Response(
                {
                    "details": _(
                        "The component %(component)s is used by order option "
                        "%(option)s; change or remove that option first."
                    )
                    % {"component": offering_component.type, "option": option}
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        option = display_limits.display_limit_options(offering.resource_options).get(
            offering_component.type
        )
        if option:
            return Response(
                {
                    "details": _(
                        "The component %(component)s is used by resource option "
                        "%(option)s; change or remove that option first."
                    )
                    % {"component": offering_component.type, "option": option}
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            site_agent_configuration.follow_component_changes(
                offering, {offering_component.type: None}
            )
            offering_component.delete()
        return Response(status=status.HTTP_200_OK)

    remove_offering_component_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_COMPONENTS,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
    remove_offering_component_validators = [
        *update_validators,
        validate_offering_owns_components,
    ]

    @extend_schema(
        request=resources_serializers.SwitchBillingModeSerializer,
        responses={200: None},
        summary="Switch billing mode for builtin components",
        description="Switches all builtin components between monthly (LIMIT), "
        "prepaid (ONE_TIME + is_prepaid), and usage-based billing modes. "
        "Works for any offering type that has registered builtin components.",
    )
    @action(detail=True, methods=["post"])
    def switch_billing_mode(self, request, uuid=None):
        offering: models.Offering = self.get_object()

        if not offering.components.exists():
            return Response(
                {
                    "detail": _(
                        "Billing mode switching requires at least one component."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Prevent switching billing mode when active resources exist
        # to avoid billing inconsistencies
        active_resources = models.Resource.objects.filter(
            offering=offering,
        ).exclude(state__in=[ResourceStates.CREATING, ResourceStates.TERMINATED])
        if active_resources.exists():
            return Response(
                {
                    "detail": _(
                        "Cannot switch billing mode while there are active resources. "
                        "All resources must be terminated first."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = resources_serializers.SwitchBillingModeSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)

        mode = serializer.validated_data["billing_mode"]
        plans_follow = billing_mode.offering_has_builtin_components(offering)

        # Switch the components that defer to the plan -- for OpenStack that is
        # cores, ram, storage and the per-volume-type quotas. An offering whose
        # components all carry their own accounting type, such as a site agent
        # offering, has none, and there every component is switched.
        target_components = offering.components.filter(billed_per_plan=True)
        if not target_components.exists() and not plugins.manager.get_component_types(
            offering.type
        ):
            # A generic offering, such as a site agent one, provides no
            # components of its own, so the switch acts on all of them. An
            # offering type that does provide them but has none marked is not
            # such a case, and sweeping in the provider's own components there
            # would rewrite accounting the plan was never meant to govern.
            target_components = offering.components.all()

        if mode == "prepaid":
            target_components.update(
                billing_type=BillingTypes.ONE_TIME,
                is_prepaid=True,
            )
            offering.plugin_options["is_resource_termination_date_required"] = True
            offering.save(update_fields=["plugin_options"])
            if offering.type == OPENSTACK_TENANT_OFFERING:
                self._restore_openstack_measured_units(target_components)
        elif mode == "usage":
            target_components.update(
                billing_type=BillingTypes.USAGE,
                is_prepaid=False,
            )
            # For OpenStack, clear the termination date requirement
            # that was set by prepaid mode. For generic offerings,
            # the provider may have set it independently — don't touch it.
            if offering.type == OPENSTACK_TENANT_OFFERING:
                offering.plugin_options.pop(
                    "is_resource_termination_date_required", None
                )
                offering.save(update_fields=["plugin_options"])
                self._set_openstack_usage_measured_units(target_components)
        else:
            target_components.update(
                billing_type=BillingTypes.LIMIT,
                is_prepaid=False,
                limit_period=LimitPeriods.MONTH,
            )
            if offering.type == OPENSTACK_TENANT_OFFERING:
                offering.plugin_options.pop(
                    "is_resource_termination_date_required", None
                )
                offering.save(update_fields=["plugin_options"])
                self._restore_openstack_measured_units(target_components)

        # A plan carrying an explicit mode overrides the components, so changing
        # only the components would leave the switch doing nothing to what is
        # billed. The mode goes to the plans as well, decided against the
        # components as they now are: a switch to prepaid leaves them on inherit,
        # because prepaid lives on the component and inherit is what defers to it.
        if plans_follow:
            plan_mode = PLAN_MODE_BY_SWITCH_MODE[mode]
            if billing_mode.check_plan_billing_mode(offering, plan_mode):
                plan_mode = BillingModes.INHERIT
            offering.plans.update(billing_mode=plan_mode)

        return Response(status=status.HTTP_200_OK)

    # Deterministic measured_unit mappings for OpenStack billing modes.
    # Usage mode tracks component-hours; limit/prepaid uses raw units.
    OPENSTACK_USAGE_UNITS = {"cores": "core-hours"}
    OPENSTACK_LIMIT_UNITS = {"cores": "cores"}
    # RAM, storage, and volume types all use GB / GB-hours.
    OPENSTACK_USAGE_DEFAULT_UNIT = "GB-hours"
    OPENSTACK_LIMIT_DEFAULT_UNIT = "GB"

    @classmethod
    def _set_openstack_usage_measured_units(cls, target_components):
        for comp in target_components:
            comp.measured_unit = cls.OPENSTACK_USAGE_UNITS.get(
                comp.type, cls.OPENSTACK_USAGE_DEFAULT_UNIT
            )
            comp.save(update_fields=["measured_unit"])

    @classmethod
    def _restore_openstack_measured_units(cls, target_components):
        for comp in target_components:
            comp.measured_unit = cls.OPENSTACK_LIMIT_UNITS.get(
                comp.type, cls.OPENSTACK_LIMIT_DEFAULT_UNIT
            )
            comp.save(update_fields=["measured_unit"])

    switch_billing_mode_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_COMPONENTS,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
    switch_billing_mode_validators = [
        *update_validators,
        validate_offering_owns_components,
    ]

    @extend_schema(
        request=catalog_serializers.OfferingComponentSerializer,
        responses={status.HTTP_201_CREATED: None},
        summary="Create an offering component",
        description="Adds a new custom component to an offering.",
    )
    @action(detail=True, methods=["post"])
    def create_offering_component(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        component_data = request.data
        serializer: catalog_serializers.OfferingComponentSerializer = (
            self.get_serializer(data=component_data)
        )
        serializer.is_valid(raise_exception=True)
        utils.validate_component_precision_is_supported(
            offering.type, serializer.validated_data.get("limit_decimal_places")
        )
        serializer.save(offering=offering)
        return Response(status=status.HTTP_201_CREATED)

    create_offering_component_serializer_class = (
        catalog_serializers.OfferingComponentSerializer
    )
    create_offering_component_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_COMPONENTS,
            ["*", "customer", "customer.serviceprovider"],
            binding_on_path=True,
        )
    ]
    create_offering_component_validators = [
        *update_validators,
        validate_offering_owns_components,
    ]

    @extend_schema(
        summary="Synchronize offering service settings",
        description="Schedules a synchronization task to pull the latest data for the offering's service settings from the backend.",
        responses={202: None},
        request=None,
    )
    @action(detail=True, methods=["post"])
    def sync(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        if not offering.scope or not isinstance(
            offering.scope, structure_models.ServiceSettings
        ):
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data="Offering does not have service settings.",
            )
        if not SupportedServices.has_service_type(offering.scope.type):
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data="Plugin does not support this operation.",
            )
        if offering.scope.state not in (
            CoreStates.OK,
            CoreStates.ERRED,
        ):
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data="Offering service should be in OK or ERRED state.",
            )
        transaction.on_commit(
            lambda: ServiceSettingsPullExecutor.execute(offering.scope)
        )
        return Response(
            status=status.HTTP_202_ACCEPTED, data="Offering sync has been scheduled."
        )

    sync_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_COMPONENTS,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    @extend_schema(
        request=catalog_serializers.OfferingBackendMetadataSerializer,
        responses=None,
        summary="Set offering backend metadata",
        description="Updates the backend-specific metadata for an offering.",
    )
    @action(detail=True, methods=["POST"])
    def set_backend_metadata(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        offering_data = request.data
        serializer = self.get_serializer(offering, data=offering_data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(
            status=status.HTTP_200_OK,
            data="Offering backend metadata has been updated.",
        )

    set_backend_metadata_serializer_class = (
        catalog_serializers.OfferingBackendMetadataSerializer
    )

    # The site agent calls this; its token carries OFFERING.MANAGE_AGENT, not
    # OFFERING.UPDATE.
    set_backend_metadata_permissions = [
        any_permission(
            permission_factory(
                PermissionEnum.UPDATE_OFFERING,
                ["*", "customer", "customer.serviceprovider"],
            ),
            permission_factory(
                PermissionEnum.MANAGE_OFFERING_AGENT,
                ["*", "customer"],
                binding_on_path=True,
            ),
        )
    ]

    @extend_schema(
        request=None,
        responses=structure_serializers.ProjectSerializer(many=True),
        filters=False,
        summary="List customer projects for an offering",
        description="Returns a paginated list of projects that have consumed resources of this offering.",
    )
    @action(detail=True, methods=["GET"])
    def list_customer_projects(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        project_ids = (
            models.Resource.objects.filter(offering=offering)
            .exclude(state=ResourceStates.TERMINATED)
            .values_list("project_id", flat=True)
        )
        projects = structure_models.Project.objects.filter(id__in=project_ids)
        projects = structure_serializers.ProjectSerializer.eager_load(projects, request)
        page = self.paginate_queryset(projects)

        serializer = structure_serializers.ProjectSerializer(
            instance=page,
            many=True,
            context={"request": request},
        )
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        responses=structure_serializers.UserSerializer(many=True),
        request=None,
        filters=False,
        summary="List customer users for an offering",
        description="Returns a paginated list of users who have access to resources of this offering.",
    )
    @action(detail=True, methods=["GET"])
    def list_customer_users(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        project_ids = (
            models.Resource.objects.filter(offering=offering)
            .exclude(state=ResourceStates.TERMINATED)
            .values_list("project_id", flat=True)
        )
        ctype = ContentType.objects.get_for_model(structure_models.Project)
        user_ids = get_user_ids(ctype, project_ids)

        # Filter users based on consent if enforcement is enabled globally and offering requires consent
        users = core_models.User.objects.filter(id__in=user_ids)

        if (
            config.ENFORCE_USER_CONSENT_FOR_OFFERINGS
            and offering.has_terms_of_service()
        ):
            users = users.filter(
                offering_consents__offering=offering,
                offering_consents__revocation_date__isnull=True,
            )

        page = self.paginate_queryset(users)
        serializer = structure_serializers.UserSerializer(
            instance=page,
            many=True,
            context={"request": request, "view": self},
        )
        result = self.get_paginated_response(serializer.data)
        # Flush buffered GDPR data access logs as a single bulk INSERT
        entries = getattr(self, "_data_access_log_entries", None)
        if entries:
            bulk_log_user_data_access(entries, request.user, request)
            del self._data_access_log_entries
        return result

    list_customer_projects_permissions = list_customer_users_permissions = [
        structure_permissions.is_owner
    ]

    @extend_schema(
        responses={status.HTTP_200_OK: StatusSerializer},
        request=None,
        summary="Refresh offering user usernames",
        description="Triggers a refresh of usernames for all non-restricted users associated with this offering, based on the current username generation policy.",
    )
    @action(detail=True, methods=["post"])
    def refresh_offering_usernames(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        offering_users = models.OfferingUser.objects.filter(
            is_restricted=False,
            offering=offering,
            # A backed account's username is owned by its provider account and
            # refreshed by propagation; writing it here is refused.
            service_provider_account__isnull=True,
        )

        for offering_user in offering_users:
            new_username = accounts_utils.generate_username(
                offering_user.user, offering_user.offering, offering_user
            )
            if new_username != offering_user.username:
                logger.info("Updating %s username to %s", offering_user, new_username)
                offering_user.username = new_username
                # Call save() without update_fields to trigger state transition logic
                # This ensures state is updated from CREATION_REQUESTED to OK when username becomes available
                offering_user.save()

        return Response(
            status=status.HTTP_200_OK,
            data={"status": _("Offering user usernames have been changed.")},
        )

    refresh_offering_usernames_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_INTEGRATION,
            marketplace_permissions.OFFERING_ADMIN_SOURCES,
        )
    ]
    refresh_offering_usernames_validators = [
        core_validators.StateValidator(OfferingStates.ACTIVE),
        validate_offering_username_generation_policy,
    ]

    @extend_schema(
        summary="Synchronize offering resources",
        description="Requests connected site agents to run a full reconciliation "
        "of all resources belonging to this offering: recreate missing backend "
        "accounts, restore user associations and re-apply resource limits. "
        "Useful when the provider backend has lost state, e.g. a wiped SLURM database.",
        request=None,
        responses={status.HTTP_202_ACCEPTED: StatusSerializer},
    )
    @action(detail=True, methods=["post"])
    def sync_resources(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        if offering.type != SITE_AGENT_OFFERING:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data="Only site-agent based offerings support resource synchronization.",
            )
        if not site_agent_utils.publish_offering_resources_sync_request(
            offering, request.user
        ):
            return Response(
                status=status.HTTP_409_CONFLICT,
                data="No site agent is subscribed to resource synchronization "
                "events for this offering.",
            )
        return Response(
            status=status.HTTP_202_ACCEPTED,
            data={"status": _("Resource synchronization has been requested.")},
        )

    sync_resources_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_INTEGRATION,
            marketplace_permissions.OFFERING_ADMIN_SOURCES,
        )
    ]
    sync_resources_validators = [
        core_validators.StateValidator(OfferingStates.ACTIVE, OfferingStates.PAUSED),
    ]

    @extend_schema(
        summary="List customer service accounts for an offering",
        description="Returns a paginated list of customer-level service accounts for customers who have resources of this offering.",
        responses=accounts_serializers.CustomerServiceAccountSerializer(many=True),
    )
    @action(detail=True, methods=["get"])
    def list_customer_service_accounts(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        project_ids = (
            models.Resource.objects.filter(
                offering=offering,
            )
            .exclude(state=models.Resource.States.TERMINATED)
            .values_list("project_id", flat=True)
            .distinct()
        )
        customer_ids = (
            structure_models.Project.objects.filter(
                id__in=project_ids,
            )
            .values_list("customer_id", flat=True)
            .distinct()
        )
        service_accounts = models.CustomerServiceAccount.objects.filter(
            customer_id__in=customer_ids,
        )
        page = self.paginate_queryset(service_accounts)
        serializer = accounts_serializers.CustomerServiceAccountSerializer(
            instance=page,
            many=True,
            context={"request": request},
        )
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        summary="List project service accounts for an offering",
        description="Returns a paginated list of project-level service accounts for projects that have resources of this offering.",
        responses=accounts_serializers.ProjectServiceAccountSerializer(many=True),
    )
    @action(detail=True, methods=["get"])
    def list_project_service_accounts(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        project_ids = (
            models.Resource.objects.filter(
                offering=offering,
            )
            .exclude(state=models.Resource.States.TERMINATED)
            .values_list("project_id", flat=True)
            .distinct()
        )
        service_accounts = models.ProjectServiceAccount.objects.filter(
            project_id__in=project_ids,
        )
        page = self.paginate_queryset(service_accounts)
        serializer = accounts_serializers.ProjectServiceAccountSerializer(
            instance=page,
            many=True,
            context={"request": request},
        )
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        summary="List course accounts for an offering",
        description="Returns a paginated list of course accounts for projects that have resources of this offering.",
        responses=accounts_serializers.CourseAccountSerializer(many=True),
    )
    @action(detail=True, methods=["get"])
    def list_course_accounts(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        project_ids = (
            models.Resource.objects.filter(
                offering=offering,
            )
            .exclude(state=models.Resource.States.TERMINATED)
            .values_list("project_id", flat=True)
            .distinct()
        )
        course_accounts = models.CourseAccount.objects.filter(
            project_id__in=project_ids,
        ).select_related("project__customer", "user")
        page = self.paginate_queryset(course_accounts)
        serializer = accounts_serializers.CourseAccountSerializer(
            instance=page,
            many=True,
            context={"request": request},
        )
        return self.get_paginated_response(serializer.data)

    @extend_schema(
        summary="Move an offering",
        description="Moves an offering to a different service provider. Requires staff permissions.",
        request=catalog_serializers.MoveOfferingSerializer,
        responses=catalog_serializers.PublicOfferingDetailsSerializer,
    )
    @action(detail=True, methods=["post"])
    def move_offering(self, request, uuid=None):
        offering = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        target_customer = serializer.validated_data["customer"]
        preserve_permissions = serializer.validated_data["preserve_permissions"]
        if not preserve_permissions:
            dependents.guard(
                dependents.Changes.OFFERING_TEAM_DROPPED, offering, request.user
            )

        catalog_utils.move_offering(
            offering, target_customer, request.user, preserve_permissions
        )
        serialized_offering = catalog_serializers.PublicOfferingDetailsSerializer(
            offering, context={"view": self, "request": request}
        )

        return Response(serialized_offering.data, status=status.HTTP_200_OK)

    move_offering_serializer_class = catalog_serializers.MoveOfferingSerializer
    move_offering_permissions = [structure_permissions.is_staff]

    @extend_schema(
        summary="Get Terms of Service consent statistics",
        description="Returns comprehensive Terms of Service consent statistics for this offering, including user counts, consent rates, and historical data.",
        responses={200: catalog_serializers.ToSConsentDashboardSerializer},
        filters=False,
    )
    @action(detail=True, methods=["get"])
    def tos_stats(self, request, uuid=None):
        """Return comprehensive ToS consent statistics for this offering."""

        offering = self.get_object()

        active_users_count = offering.get_quota_usage("active_users_count")
        total_users_count = offering.get_quota_usage("total_users_count")
        accepted_consents_count = offering.get_quota_usage("accepted_consents_count")
        revoked_consents_count = offering.get_quota_usage("revoked_consents_count")
        total_consents_count = offering.get_quota_usage("total_consents_count")

        active_users_percentage = 0.0
        if total_users_count > 0:
            active_users_percentage = round(
                (active_users_count / total_users_count) * 100, 2
            )

        revoked_consents_over_time = hooks.get_daily_quota_history(
            offering, "revoked_consents_count"
        )

        tos_version_adoption = list(
            models.UserOfferingConsent.objects.filter(
                offering=offering, revocation_date__isnull=True
            )
            .values("version")
            .annotate(users_count=Count("user", distinct=True))
            .order_by("-users_count")
        )
        active_users_over_time = hooks.get_daily_quota_history(
            offering, "active_users_count"
        )
        accepted_consents_over_time = hooks.get_daily_quota_history(
            offering, "accepted_consents_count"
        )
        dashboard_data = {
            "active_users_count": active_users_count,
            "total_users_count": total_users_count,
            "active_users_percentage": active_users_percentage,
            "accepted_consents_count": accepted_consents_count,
            "revoked_consents_count": revoked_consents_count,
            "total_consents_count": total_consents_count,
            "revoked_consents_over_time": [
                {"date": record["date"].isoformat(), "count": record["usage"]}
                for record in revoked_consents_over_time
            ],
            "tos_version_adoption": [
                {
                    "version": stat["version"] or "Unknown",
                    "users_count": stat["users_count"],
                }
                for stat in tos_version_adoption
            ],
            "active_users_over_time": [
                {"date": record["date"].isoformat(), "count": record["usage"]}
                for record in active_users_over_time
            ],
            "accepted_consents_over_time": [
                {"date": record["date"].isoformat(), "count": record["usage"]}
                for record in accepted_consents_over_time
            ],
        }

        serializer = catalog_serializers.ToSConsentDashboardSerializer(dashboard_data)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Add a software catalog to an offering",
        description="Associates a software catalog with an offering and configures enabled CPU architectures.",
        request=software_catalog_serializers.OfferingSoftwareCatalogSerializer,
        responses={201: software_catalog_serializers.SoftwareCatalogUUIDSerializer},
    )
    @action(detail=True, methods=["post"])
    def add_software_catalog(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        data = request.data.copy()
        data["offering"] = offering.uuid.hex
        serializer = software_catalog_serializers.OfferingSoftwareCatalogSerializer(
            data=data
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(
            {"uuid": serializer.instance.uuid},
            status=status.HTTP_201_CREATED,
        )

    add_software_catalog_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
    add_software_catalog_serializer_class = (
        software_catalog_serializers.OfferingSoftwareCatalogSerializer
    )

    @extend_schema(
        summary="Update software catalog configuration",
        description="Updates the configuration of a software catalog associated with an offering, such as enabled architectures or partition.",
        request=software_catalog_serializers.OfferingSoftwareCatalogUpdateSerializer,
        responses={200: software_catalog_serializers.OfferingSoftwareCatalogSerializer},
    )
    @action(
        detail=True,
        methods=["patch"],
    )
    def update_software_catalog(self, request, uuid=None):
        offering = self.get_object()
        offering_catalog_uuid = request.data.get("offering_catalog_uuid")
        try:
            offering_catalog = models.OfferingSoftwareCatalog.objects.get(
                uuid=offering_catalog_uuid, offering=offering
            )
        except models.OfferingSoftwareCatalog.DoesNotExist:
            return Response(
                {"error": "Software catalog association not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = (
            software_catalog_serializers.OfferingSoftwareCatalogUpdateSerializer(
                offering_catalog, data=request.data, partial=True
            )
        )
        serializer.is_valid(raise_exception=True)
        updated_catalog = serializer.save()

        response_serializer = (
            software_catalog_serializers.OfferingSoftwareCatalogSerializer(
                updated_catalog, context=self.get_serializer_context()
            )
        )
        return Response(response_serializer.data)

    update_software_catalog_serializer_class = (
        software_catalog_serializers.OfferingSoftwareCatalogUpdateSerializer
    )

    update_software_catalog_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    @extend_schema(
        summary="Remove a software catalog from an offering",
        description="Disassociates a software catalog from an offering.",
        request=software_catalog_serializers.RemoveSoftwareCatalogSerializer,
        responses={204: None},
    )
    @action(
        detail=True,
        methods=["post"],
    )
    def remove_software_catalog(self, request, uuid=None):
        offering = self.get_object()
        offering_catalog_uuid = request.data.get("offering_catalog_uuid")
        try:
            offering_catalog = models.OfferingSoftwareCatalog.objects.get(
                uuid=offering_catalog_uuid, offering=offering
            )
        except models.OfferingSoftwareCatalog.DoesNotExist:
            return Response(
                {"error": "Software catalog association not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        offering_catalog.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    remove_software_catalog_serializer_class = (
        software_catalog_serializers.RemoveSoftwareCatalogSerializer
    )

    remove_software_catalog_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    @extend_schema(
        summary="Add a partition to an offering",
        description="Adds a new partition configuration to an offering.",
        request=slurm_qos_serializers.OfferingPartitionSerializer,
        responses={201: slurm_qos_serializers.OfferingPartitionSerializer},
    )
    @action(detail=True, methods=["post"])
    def add_partition(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        data = request.data.copy()
        data["offering"] = offering.uuid.hex
        serializer = slurm_qos_serializers.OfferingPartitionSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(
            {"uuid": serializer.instance.uuid},
            status=status.HTTP_201_CREATED,
        )

    add_partition_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
    add_partition_serializer_class = slurm_qos_serializers.OfferingPartitionSerializer

    @extend_schema(
        summary="Update a partition of an offering",
        description="Updates the configuration of an existing partition associated with an offering.",
        request=slurm_qos_serializers.OfferingPartitionUpdateSerializer,
        responses={200: slurm_qos_serializers.OfferingPartitionSerializer},
    )
    @action(
        detail=True,
        methods=["patch"],
    )
    def update_partition(self, request, uuid=None):
        offering = self.get_object()
        partition_uuid = request.data.get("partition_uuid")
        try:
            partition = models.OfferingPartition.objects.get(
                uuid=partition_uuid, offering=offering
            )
        except models.OfferingPartition.DoesNotExist:
            return Response(
                {"error": "Partition not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        serializer = slurm_qos_serializers.OfferingPartitionUpdateSerializer(
            partition, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        updated_partition = serializer.save()
        response_serializer = slurm_qos_serializers.OfferingPartitionSerializer(
            updated_partition, context=self.get_serializer_context()
        )
        return Response(response_serializer.data)

    update_partition_serializer_class = (
        slurm_qos_serializers.OfferingPartitionUpdateSerializer
    )

    update_partition_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    @extend_schema(
        summary="Remove a partition from an offering",
        description="Removes a partition configuration from an offering.",
        request=slurm_qos_serializers.RemovePartitionSerializer,
        responses={204: None},
    )
    @action(
        detail=True,
        methods=["post"],
    )
    def remove_partition(self, request, uuid=None):
        offering = self.get_object()
        partition_uuid = request.data.get("partition_uuid")
        try:
            partition = models.OfferingPartition.objects.get(
                uuid=partition_uuid, offering=offering
            )
        except models.OfferingPartition.DoesNotExist:
            return Response(
                {"error": "Partition not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        partition.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    remove_partition_serializer_class = slurm_qos_serializers.RemovePartitionSerializer

    remove_partition_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    @extend_schema(
        summary="Add a QoS profile to an offering",
        description="Adds a new Quality of Service profile to an offering.",
        request=slurm_qos_serializers.OfferingQoSSerializer,
        responses={201: slurm_qos_serializers.OfferingQoSSerializer},
    )
    @action(detail=True, methods=["post"])
    def add_qos(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        data = request.data.copy()
        data["offering"] = offering.uuid.hex
        serializer = slurm_qos_serializers.OfferingQoSSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(
            {"uuid": serializer.instance.uuid},
            status=status.HTTP_201_CREATED,
        )

    add_qos_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
    add_qos_serializer_class = slurm_qos_serializers.OfferingQoSSerializer

    @extend_schema(
        summary="Update a QoS profile of an offering",
        description="Updates an existing Quality of Service profile of an offering.",
        request=slurm_qos_serializers.OfferingQoSUpdateSerializer,
        responses={200: slurm_qos_serializers.OfferingQoSSerializer},
    )
    @action(detail=True, methods=["patch"])
    def update_qos(self, request, uuid=None):
        offering = self.get_object()
        qos_uuid = request.data.get("qos_uuid")
        try:
            qos = models.SlurmOfferingQoS.objects.get(uuid=qos_uuid, offering=offering)
        except models.SlurmOfferingQoS.DoesNotExist:
            return Response(
                {"error": "QoS profile not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        serializer = slurm_qos_serializers.OfferingQoSUpdateSerializer(
            qos, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        updated_qos = serializer.save()
        response_serializer = slurm_qos_serializers.OfferingQoSSerializer(
            updated_qos, context=self.get_serializer_context()
        )
        return Response(response_serializer.data)

    update_qos_serializer_class = slurm_qos_serializers.OfferingQoSUpdateSerializer

    update_qos_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    @extend_schema(
        summary="Remove a QoS profile from an offering",
        description="Removes a Quality of Service profile from an offering.",
        request=slurm_qos_serializers.RemoveQoSSerializer,
        responses={204: None},
    )
    @action(detail=True, methods=["post"])
    def remove_qos(self, request, uuid=None):
        offering = self.get_object()
        qos_uuid = request.data.get("qos_uuid")
        try:
            qos = models.SlurmOfferingQoS.objects.get(uuid=qos_uuid, offering=offering)
        except models.SlurmOfferingQoS.DoesNotExist:
            return Response(
                {"error": "QoS profile not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        qos.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    remove_qos_serializer_class = slurm_qos_serializers.RemoveQoSSerializer

    remove_qos_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    @extend_schema(
        summary="Set the QoS allow-list of a partition",
        description="Replaces the QoS allow-list (SLURM AllowQos gate) of a "
        "partition. An empty list permits all of the offering's QoS.",
        request=slurm_qos_serializers.SetPartitionQoSSerializer,
        responses={200: slurm_qos_serializers.OfferingPartitionSerializer},
    )
    @action(detail=True, methods=["post"])
    def set_partition_qos(self, request, uuid=None):
        offering = self.get_object()
        serializer = slurm_qos_serializers.SetPartitionQoSSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        partition = serializer.validated_data["partition_uuid"]
        qos_options = serializer.validated_data["qos_options"]
        if partition.offering_id != offering.id:
            return Response(
                {"error": "Partition does not belong to this offering"},
                status=status.HTTP_404_NOT_FOUND,
            )
        for item in qos_options:
            if item["qos_uuid"].offering_id != offering.id:
                return Response(
                    {"error": "QoS profile does not belong to this offering"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        with transaction.atomic():
            partition.qos_options.all().delete()
            for item in qos_options:
                models.SlurmPartitionQoS.objects.create(
                    partition=partition,
                    qos=item["qos_uuid"],
                    is_default=item["is_default"],
                )
        response_serializer = slurm_qos_serializers.OfferingPartitionSerializer(
            partition, context=self.get_serializer_context()
        )
        return Response(response_serializer.data)

    set_partition_qos_serializer_class = slurm_qos_serializers.SetPartitionQoSSerializer

    set_partition_qos_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    @extend_schema(
        summary="Check if backend_id is unique",
        description="Checks if the provided backend_id has been used in resources of this offering or all offerings of the same customer. Returns true if unique, false if already used.",
        request=catalog_serializers.CheckUniqueBackendIDSerializer,
        responses={200: catalog_serializers.CheckUniqueBackendIDResponseSerializer},
    )
    @action(detail=True, methods=["post"])
    def check_unique_backend_id(self, request, uuid=None):
        offering = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        backend_id = serializer.validated_data["backend_id"]
        check_all_offerings = serializer.validated_data.get(
            "check_all_offerings", False
        )
        use_offering_rules = serializer.validated_data.get("use_offering_rules", False)

        if use_offering_rules and backend_id:
            errors = []
            is_valid_format = None

            rules = offering.backend_id_rules or {}

            # Check format if rules are configured
            if rules.get("format", {}).get("regex"):
                try:
                    catalog_utils.validate_backend_id_format(backend_id, offering)
                    is_valid_format = True
                except rf_exceptions.ValidationError as e:
                    is_valid_format = False
                    errors.extend(self._extract_validation_errors(e))

            # Check uniqueness: use offering's scope if configured,
            # otherwise fall back to check_all_offerings toggle
            uniqueness_scope = rules.get("uniqueness", {}).get("scope")
            if uniqueness_scope:
                is_unique = True
                try:
                    catalog_utils.validate_backend_id_uniqueness(backend_id, offering)
                except rf_exceptions.ValidationError as e:
                    is_unique = False
                    errors.extend(self._extract_validation_errors(e))
            else:
                if check_all_offerings:
                    resources_query = models.Resource.objects.filter(
                        offering__customer=offering.customer,
                        backend_id=backend_id,
                    )
                else:
                    resources_query = models.Resource.objects.filter(
                        offering=offering, backend_id=backend_id
                    )
                is_unique = not resources_query.exists()

            return Response(
                {
                    "is_unique": is_unique,
                    "is_valid_format": is_valid_format,
                    "errors": errors,
                }
            )

        # Original behavior (use_offering_rules=False)
        if check_all_offerings:
            resources_query = models.Resource.objects.filter(
                offering__customer=offering.customer, backend_id=backend_id
            )
        else:
            resources_query = models.Resource.objects.filter(
                offering=offering, backend_id=backend_id
            )

        # Include all resources regardless of state (including terminated)
        is_unique = not resources_query.exists()

        return Response({"is_unique": is_unique})

    check_unique_backend_id_serializer_class = (
        catalog_serializers.CheckUniqueBackendIDSerializer
    )

    # The site agent calls this; its token carries OFFERING.MANAGE_AGENT, not
    # OFFERING.UPDATE.
    check_unique_backend_id_permissions = [
        any_permission(
            permission_factory(
                PermissionEnum.UPDATE_OFFERING,
                ["*", "customer", "customer.serviceprovider"],
            ),
            permission_factory(
                PermissionEnum.MANAGE_OFFERING_AGENT,
                ["*", "customer"],
                binding_on_path=True,
            ),
        )
    ]

    @extend_schema(
        summary="Update offering backend_id rules",
        description="Configure validation rules for resource backend_id: format regex and uniqueness scope.",
        request=catalog_serializers.OfferingBackendIdRulesUpdateSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_backend_id_rules(self, request, uuid=None):
        return self._update_action(request)

    update_backend_id_rules_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_OPTIONS,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
    update_backend_id_rules_validators = update_validators
    update_backend_id_rules_serializer_class = (
        catalog_serializers.OfferingBackendIdRulesUpdateSerializer
    )

    @extend_schema(
        summary="Export offering data",
        description="Exports an offering and all its connected parts to YAML format. Allows configuration of which components to include in the export.",
        request=catalog_serializers.OfferingExportParametersSerializer,
        responses=catalog_serializers.OfferingExportResponseSerializer,
    )
    @action(detail=True, methods=["post"])
    def export_offering(self, request, uuid=None):
        """Export offering data with configurable parameters."""

        offering: models.Offering = self.get_object()
        serializer = catalog_serializers.OfferingExportParametersSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        params = serializer.validated_data

        # Build export data based on parameters
        export_data = self._build_offering_export_data(offering, params)
        exported_components = self._get_exported_components_list(offering, params)

        response_data = {
            "offering_uuid": offering.uuid,
            "offering_name": offering.name,
            "export_data": export_data,
            "exported_components": exported_components,
            "export_timestamp": timezone.now(),
        }

        return response.Response(
            catalog_serializers.OfferingExportResponseSerializer(response_data).data,
            status=status.HTTP_200_OK,
        )

    def _build_offering_export_data(self, offering, params):
        """Build export data based on configuration parameters."""
        # Start with core offering data
        export_data = {
            "offering": {
                "name": offering.name,
                "description": offering.description,
                "full_description": offering.full_description,
                "vendor_details": offering.vendor_details,
                "getting_started": offering.getting_started,
                "integration_guide": offering.integration_guide,
                "type": offering.type,
                "shared": offering.shared,
                "billable": offering.billable,
                "state": offering.get_state_display(),
                "category_name": offering.category.title if offering.category else None,
                "country": offering.country,
                "latitude": float(offering.latitude) if offering.latitude else None,
                "longitude": float(offering.longitude) if offering.longitude else None,
                "access_url": offering.access_url,
                "paused_reason": offering.paused_reason,
            }
        }

        # Not in an export: imported elsewhere, it would name the same backend
        # as this offering.
        if params.get("include_backend_id", False):
            export_data["offering"]["backend_id"] = offering.backend_id

        # Conditionally add offering fields based on parameters
        if params.get("include_attributes", True):
            export_data["offering"]["attributes"] = offering.attributes

        if params.get("include_options", True):
            export_data["offering"]["options"] = offering.options

        if params.get("include_resource_options", True):
            export_data["resource_options"] = offering.resource_options

        if params.get("include_plugin_options", True):
            export_data["plugin_options"] = offering.plugin_options
            if (
                offering.type == SITE_AGENT_OFFERING
                and offering.agent_configuration
                and marketplace_permissions.can_see_secret_options(
                    self.request, offering
                )
            ):
                # Holds no secrets, as the serializer refuses them, but it is
                # still shown only to who may see the integration settings.
                export_data["agent_configuration"] = offering.agent_configuration

        if params.get("include_secret_options", False):
            export_data["secret_options"] = offering.secret_options

        # Add related entities based on parameters
        if params.get("include_components", True):
            export_data["components"] = self._export_offering_components(offering)

        if params.get("include_plans", True):
            export_data["plans"] = self._export_offering_plans(offering)

        if params.get("include_screenshots", True):
            export_data["screenshots"] = self._export_offering_screenshots(offering)

        if params.get("include_files", True):
            export_data["files"] = self._export_offering_files(offering)

        if params.get("include_endpoints", True):
            export_data["endpoints"] = self._export_offering_endpoints(offering)

        if params.get("include_organization_groups", True):
            export_data["organization_groups"] = self._export_organization_groups(
                offering
            )

        if params.get("include_terms_of_service", True):
            export_data["terms_of_service"] = self._export_terms_of_service(offering)

        return export_data

    def _export_offering_components(self, offering):
        """Export offering components."""
        components = []
        for component in offering.components.all():
            components.append(
                {
                    "type": component.type,
                    "name": component.name,
                    "description": component.description,
                    "billing_type": component.billing_type,
                    "measured_unit": component.measured_unit,
                    "unit_factor": float(component.unit_factor)
                    if component.unit_factor
                    else None,
                    "limit_period": component.limit_period,
                    "limit_amount": component.limit_amount,
                    "limit_increase_only": component.limit_increase_only,
                    "article_code": component.article_code,
                    "backend_id": component.backend_id,
                    "min_value": _export_decimal(component.min_value),
                    "max_value": _export_decimal(component.max_value),
                    "max_available_limit": _export_decimal(
                        component.max_available_limit
                    ),
                    "default_limit": _export_decimal(component.default_limit),
                    "spending_limit_periods": component.spending_limit_periods or {},
                }
            )
        return components

    def _export_offering_plans(self, offering):
        """Export offering plans."""
        plans = []
        for plan in offering.plans.all():
            plan_data = {
                "name": plan.name,
                "description": plan.description,
                "unit_price": float(plan.unit_price) if plan.unit_price else 0,
                "unit": plan.unit,
                "archived": plan.archived,
                "max_amount": plan.max_amount,
                "article_code": plan.article_code,
                "backend_id": plan.backend_id,
                "components": [],
            }

            # Add plan components
            for plan_component in plan.components.all():
                plan_data["components"].append(
                    {
                        "component_type": plan_component.component.type
                        if plan_component.component
                        else None,
                        "amount": plan_component.amount,
                        "price": float(plan_component.price)
                        if plan_component.price is not None
                        else 0,
                        "future_price": float(plan_component.future_price)
                        if plan_component.future_price is not None
                        else None,
                    }
                )

            plans.append(plan_data)
        return plans

    def _export_offering_screenshots(self, offering):
        """Export offering screenshots."""
        screenshots = []
        for screenshot in offering.screenshots.all():
            screenshot_data = {
                "name": screenshot.name,
                "description": screenshot.description,
            }

            # Include base64 encoded image content
            if screenshot.image:
                try:
                    with screenshot.image.open("rb") as image_file:
                        image_content = image_file.read()
                        screenshot_data["image_content"] = base64.b64encode(
                            image_content
                        ).decode("utf-8")
                        screenshot_data["image_filename"] = screenshot.image.name.split(
                            "/"
                        )[-1]
                        # Try to determine content type from file extension
                        if screenshot.image.name.lower().endswith(".png"):
                            screenshot_data["content_type"] = "image/png"
                        elif screenshot.image.name.lower().endswith((".jpg", ".jpeg")):
                            screenshot_data["content_type"] = "image/jpeg"
                        elif screenshot.image.name.lower().endswith(".gif"):
                            screenshot_data["content_type"] = "image/gif"
                        elif screenshot.image.name.lower().endswith(".svg"):
                            screenshot_data["content_type"] = "image/svg+xml"
                        elif screenshot.image.name.lower().endswith(".webp"):
                            screenshot_data["content_type"] = "image/webp"
                        else:
                            screenshot_data["content_type"] = "image/png"  # Default
                except Exception:
                    # If file access fails, fall back to URL
                    screenshot_data["image_url"] = screenshot.image.url

            screenshots.append(screenshot_data)
        return screenshots

    def _export_offering_files(self, offering):
        """Export offering files."""
        files = []
        for file_obj in offering.files.all():
            file_data = {
                "name": file_obj.name,
            }

            # Include base64 encoded file content
            if file_obj.file:
                try:
                    with file_obj.file.open("rb") as file_content:
                        content = file_content.read()
                        file_data["file_content"] = base64.b64encode(content).decode(
                            "utf-8"
                        )
                        file_data["filename"] = file_obj.file.name.split("/")[-1]
                        # Try to determine content type from file extension
                        filename_lower = file_obj.file.name.lower()
                        if filename_lower.endswith(".pdf"):
                            file_data["content_type"] = "application/pdf"
                        elif filename_lower.endswith((".txt", ".md")):
                            file_data["content_type"] = "text/plain"
                        elif filename_lower.endswith(".json"):
                            file_data["content_type"] = "application/json"
                        elif filename_lower.endswith((".yml", ".yaml")):
                            file_data["content_type"] = "application/x-yaml"
                        else:
                            file_data["content_type"] = (
                                "application/octet-stream"  # Default binary
                            )
                except Exception:
                    # If file access fails, fall back to URL
                    file_data["file_url"] = file_obj.file.url

            files.append(file_data)
        return files

    def _export_offering_endpoints(self, offering):
        """Export offering access endpoints."""
        endpoints = []
        for endpoint in offering.endpoints.all():
            endpoints.append(
                {
                    "name": endpoint.name,
                    "url": endpoint.url,
                }
            )
        return endpoints

    def _export_organization_groups(self, offering):
        """Export organization groups associations."""
        groups = []
        for group in offering.organization_groups.all():
            groups.append(
                {
                    "name": group.name,
                    "parent_name": group.parent.name if group.parent else None,
                }
            )
        return groups

    def _export_terms_of_service(self, offering):
        """Export terms of service configurations."""
        terms_configs = []
        for terms_config in offering.terms_of_service_configs.all():
            terms_configs.append(
                {
                    "terms_of_service": terms_config.terms_of_service,
                    "terms_of_service_link": terms_config.terms_of_service_link,
                    "version": terms_config.version,
                    "is_active": terms_config.is_active,
                    "requires_reconsent": terms_config.requires_reconsent,
                    "grace_period_days": terms_config.grace_period_days,
                }
            )
        return terms_configs

    def _get_exported_components_list(self, offering, params):
        """Get list of exported component names."""
        exported_components = []

        if params.get("include_components", True):
            exported_components.extend([c.type for c in offering.components.all()])

        if params.get("include_plans", True):
            exported_components.append("plans")

        if params.get("include_screenshots", True):
            exported_components.append("screenshots")

        if params.get("include_files", True):
            exported_components.append("files")

        if params.get("include_endpoints", True):
            exported_components.append("endpoints")

        if params.get("include_organization_groups", True):
            exported_components.append("organization_groups")

        if params.get("include_terms_of_service", True):
            exported_components.append("terms_of_service")

        return exported_components

    export_offering_serializer_class = (
        catalog_serializers.OfferingExportParametersSerializer
    )
    export_offering_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    @extend_schema(
        summary="Save the offering as an offering template",
        description=(
            "Save the offering's setup -- options, plugin options, agent "
            "configuration, components, plans, endpoints and terms of service "
            "-- as a new, unpublished offering template. Secrets, organization "
            "groups, screenshots and files are left out. The values that tie "
            "the offering to its site (its backend ID, access and endpoint "
            "URLs, the cluster name, account prefixes and service URLs in the "
            "agent configuration) are removed and declared as required "
            "parameters. Staff only."
        ),
        request=offering_templates_serializers.OfferingSaveAsTemplateSerializer,
        responses={201: offering_templates_serializers.OfferingTemplateSerializer},
    )
    @action(detail=True, methods=["post"])
    def save_as_template(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        params = offering_templates_serializers.OfferingSaveAsTemplateSerializer(
            data=request.data
        )
        params.is_valid(raise_exception=True)
        offering_type = normalize_offering_type(offering.type)
        if offering_type not in offering_templates.OFFERING_TYPES:
            raise rf_exceptions.ValidationError(
                _("Offering templates support these offering types: %s.")
                % ", ".join(offering_templates.OFFERING_TYPES)
            )
        export_data = self._build_offering_export_data(
            offering,
            {
                "include_secret_options": False,
                "include_screenshots": False,
                "include_files": False,
                "include_organization_groups": False,
            },
        )
        template = offering_templates_serializers.OfferingTemplateSerializer(
            data={
                "name": params.validated_data.get("name") or offering.name,
                "description": params.validated_data.get(
                    "description", offering.description
                ),
                "offering_type": offering_type,
                "document": offering_templates.template_document(export_data),
            },
            context=self.get_serializer_context(),
        )
        template.is_valid(raise_exception=True)
        offering_templates.save_unique(lambda: template.save(created_by=request.user))
        return response.Response(template.data, status=status.HTTP_201_CREATED)

    save_as_template_permissions = [structure_permissions.is_staff]
    save_as_template_serializer_class = (
        offering_templates_serializers.OfferingSaveAsTemplateSerializer
    )

    @extend_schema(
        summary="Compare the offering with its offering template",
        description=(
            "Where the offering differs from the offering template it was "
            "created from: from the version it was created from, and from the "
            "template's latest version, both filled in with the parameter "
            "values the offering was created with (a parameter added since "
            "takes its default). The latest version is left out, as null, for "
            "who may not see the template: it is unpublished. Only what the "
            "template sets is compared, "
            "and the offering's name is not. The agent configuration is "
            "compared only for who may see the integration settings. Refused "
            "for an offering not created from a template, or whose template "
            "was deleted."
        ),
        responses={200: offering_templates_serializers.OfferingTemplateDiffSerializer},
    )
    @action(detail=True, methods=["get"])
    def template_diff(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        template = offering.template
        created_version = (
            template.versions.filter(number=offering.template_version).first()
            if template is not None
            else None
        )
        if created_version is None:
            raise rf_exceptions.ValidationError(
                _(
                    "The offering was not created from an offering template, or "
                    "its template was deleted."
                )
            )
        actual = self._build_offering_export_data(offering, TEMPLATE_DIFF_EXPORT)
        values = offering.template_parameters or {}
        # Who may not see the template now sees no comparison with it.
        latest_visible = template.is_published or has_staff_access(request)
        return response.Response(
            offering_templates_serializers.OfferingTemplateDiffSerializer(
                {
                    "template_uuid": template.uuid,
                    "template_name": template.name,
                    "template_version": created_version.number,
                    "latest_version": template.version if latest_visible else None,
                    "created_version_differences": offering_templates.document_diff(
                        _filled_with(created_version.document, values), actual
                    ),
                    "latest_version_differences": (
                        offering_templates.document_diff(
                            _filled_with(template.document, values), actual
                        )
                        if latest_visible
                        else None
                    ),
                }
            ).data
        )

    template_diff_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    @extend_schema(
        summary="Import offering data",
        description="Imports an offering and all its connected parts from YAML format. Allows configuration of which components to import and how to handle conflicts. Imported offerings are always created in DRAFT state for security.",
        request=catalog_serializers.OfferingImportParametersSerializer,
        responses=catalog_serializers.OfferingImportResponseSerializer,
    )
    def check_import_offering_permissions(request, view, obj=None):
        """Check if user has permission to create offerings via import."""
        serializer = catalog_serializers.OfferingImportParametersSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        params = serializer.validated_data

        # Determine target customer
        customer = params.get("customer")
        if not customer:
            try:
                customer = request.user.customer_permissions.first().customer
            except (AttributeError, IndexError):
                raise rf_exceptions.ValidationError(
                    "No target customer specified or found"
                )

        # Check if user has permission to create offerings for this customer
        if not has_permission(request, PermissionEnum.CREATE_OFFERING, customer):
            raise rf_exceptions.PermissionDenied(
                "You do not have permission to create offerings for this customer."
            )

        # Import offerings are always created in DRAFT state for security

    import_offering_permissions = [check_import_offering_permissions]

    @extend_schema(
        summary="Import offering data",
        description="Imports an offering and all its connected parts from YAML format. Allows configuration of which components to import and how to handle conflicts. Imported offerings are always created in DRAFT state for security.",
        request=catalog_serializers.OfferingImportParametersSerializer,
        responses=catalog_serializers.OfferingImportResponseSerializer,
    )
    @action(detail=False, methods=["post"])
    def import_offering(self, request):
        """Import offering data with configurable parameters."""
        serializer = catalog_serializers.OfferingImportParametersSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        params = serializer.validated_data

        # Anchors and aliases are refused: they would expand on save.
        try:
            import_data = yaml_utils.load_document(params["offering_data"])
            _check_import_size(import_data)
        except rf_exceptions.ValidationError as e:
            raise rf_exceptions.ValidationError({"offering_data": e.detail})

        # Any validation error below rolls back everything imported so far.
        with transaction.atomic():
            offering, created, imported_components, warnings = self._import_document(
                import_data, params, request.user
            )

        response_data = {
            "imported_offering_uuid": offering.uuid,
            "imported_offering_name": offering.name,
            "imported_components": imported_components,
            "warnings": warnings,
            "import_timestamp": timezone.now(),
        }

        return response.Response(
            catalog_serializers.OfferingImportResponseSerializer(response_data).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    def _import_document(self, import_data, params, user):
        """Import a loaded offering document; return the offering, whether it
        was created, the sections imported and the warnings.

        Callers run it in a transaction: any validation error rolls back
        everything imported so far.
        """
        warnings = []
        # Create or update offering
        offering, created, offering_warnings = self._import_offering_data(
            import_data, params, user
        )
        warnings.extend(offering_warnings)

        # Import related components based on parameters
        imported_components = []

        if params.get("import_components", True) and "components" in import_data:
            components_data = _import_list(import_data, "components")
            component_warnings = self._import_offering_components(
                offering, components_data
            )
            warnings.extend(component_warnings)
            imported_components.extend([str(c["type"]) for c in components_data])

        if params.get("import_plans", True) and "plans" in import_data:
            plan_warnings = self._import_offering_plans(
                offering, _import_list(import_data, "plans")
            )
            warnings.extend(plan_warnings)
            imported_components.append("plans")

        if params.get("import_screenshots", True) and "screenshots" in import_data:
            screenshot_warnings = self._import_offering_screenshots(
                offering, _import_list(import_data, "screenshots")
            )
            warnings.extend(screenshot_warnings)
            imported_components.append("screenshots")

        if params.get("import_files", True) and "files" in import_data:
            file_warnings = self._import_offering_files(
                offering, _import_list(import_data, "files")
            )
            warnings.extend(file_warnings)
            imported_components.append("files")

        if params.get("import_endpoints", True) and "endpoints" in import_data:
            endpoint_warnings = self._import_offering_endpoints(
                offering, _import_list(import_data, "endpoints")
            )
            warnings.extend(endpoint_warnings)
            imported_components.append("endpoints")

        if (
            params.get("import_organization_groups", True)
            and "organization_groups" in import_data
        ):
            group_warnings = self._import_organization_groups(
                offering, _import_list(import_data, "organization_groups")
            )
            warnings.extend(group_warnings)
            imported_components.append("organization_groups")

        if (
            params.get("import_terms_of_service", True)
            and "terms_of_service" in import_data
        ):
            terms_warnings = self._import_terms_of_service(
                offering, _import_list(import_data, "terms_of_service")
            )
            warnings.extend(terms_warnings)
            imported_components.append("terms_of_service")

        return offering, created, imported_components, warnings

    def _import_offering_data(self, import_data, params, user):
        """Import core offering data."""
        offering_data = _import_mapping(import_data.get("offering"), "offering")
        offering_values = _import_fields(
            models.Offering, offering_data, OFFERING_IMPORT_FIELDS, "offering"
        )
        # An export from an earlier release may carry a legacy type name.
        if "type" in offering_values:
            offering_values["type"] = normalize_offering_type(offering_values["type"])
        # The name identifies the offering, both for the user and for the
        # lookup of the offering an overwriting import updates.
        offering_values["name"] = _import_lookup(
            models.Offering, offering_data, "name", "offering"
        )
        warnings = []
        created = False

        # Determine target customer
        customer = params.get("customer")
        if not customer:
            try:
                customer = user.customer_permissions.first().customer
            except (AttributeError, IndexError):
                raise rf_exceptions.ValidationError(
                    "No target customer specified or found"
                )

        # Determine target category - prioritize explicit parameter over export data
        category = params.get("category")  # This gets the explicitly provided category

        if not category:
            # If no explicit category provided, try to use category from export data
            category_name = offering_data.get("category_name")
            if category_name:
                try:
                    category = models.Category.objects.get(title=category_name)
                except models.Category.DoesNotExist:
                    warnings.append(
                        f"Category with name '{category_name}' not found, using first available category"
                    )
                    category = models.Category.objects.first()
                except models.Category.MultipleObjectsReturned:
                    raise rf_exceptions.ValidationError(
                        f"Multiple categories match title '{category_name}'. Resolve "
                        "the duplicate category titles, or specify the target category "
                        "explicitly via the 'category' parameter."
                    )

        # If we still don't have a category, try to get the first available one
        if not category:
            category = models.Category.objects.first()
            if category:
                warnings.append(
                    "No category specified or found in export data, using first available category"
                )

        if not category:
            raise rf_exceptions.ValidationError("No target category specified or found")

        # Check if offering exists
        offering_name = offering_values["name"]
        # Locked for the rest of the import, which runs in one transaction and
        # saves the whole row: what it keeps of the offering must be what is
        # stored now, or it would undo a change made meanwhile.
        existing_offering = (
            models.Offering.objects.select_for_update(of=("self",))
            .filter(name=offering_name, customer=customer)
            .first()
        )

        if existing_offering:
            if not params.get("overwrite_existing", False):
                raise rf_exceptions.ValidationError(
                    f"Offering '{offering_name}' already exists. Set overwrite_existing=True to update it."
                )
            # Overwriting changes the offering, so it takes what update_overview
            # takes, not only CREATE_OFFERING.
            can_update_offering(self.request, self, existing_offering)
            # The backend ID ties the offering to its backend, which may be
            # using it already: change it with update_overview. Only a new
            # offering takes it from an import, as one created from an
            # offering template does.
            backend_id = offering_values.pop("backend_id", None)
            if backend_id is not None and backend_id != existing_offering.backend_id:
                warnings.append(
                    _(
                        "The backend ID was not imported: an import does not "
                        "change the backend ID of an existing offering."
                    )
                )
            offering = existing_offering
        else:
            # As the offering create API: only a service provider offers.
            if not models.ServiceProvider.objects.filter(customer=customer).exists():
                raise rf_exceptions.ValidationError(
                    {"customer": [_("Customer should be a service provider.")]}
                )
            offering = models.Offering(customer=customer, category=category)
            created = True

        # Update offering fields
        for name, value in offering_values.items():
            setattr(offering, name, value)

        # Always set imported offerings to DRAFT state for security
        # Users must use proper state transition actions (activate, pause, etc.) after import
        offering.state = models.Offering.States.DRAFT

        # Set optional project
        project = params.get("project")
        if project:
            offering.project = project

        # Update JSON fields based on import parameters
        # Note: plugin_options, secret_options, and resource_options are exported
        # at the import_data level (sibling to "offering"), not inside offering_data
        # A null JSON section keeps the current value: the columns are not nullable.
        # Imported options go through the same serializers as create and
        # update_integration, so an import cannot store what the API refuses.
        if params.get("import_plugin_options", True):
            self._import_plugin_options(offering, import_data, params, user, warnings)

        if (
            params.get("import_secret_options", False)
            and import_data.get("secret_options") is not None
        ):
            if offering.pk:
                self._check_integration_import(offering, {}, user)
            secret_options = self._validated_import_options(
                catalog_serializers.MergedSecretOptionsSerializer,
                import_data["secret_options"],
                "secret_options",
                warnings,
            )
            certificate = secret_options.get("openstack_api_tls_certificate")
            if certificate:
                try:
                    core_validators.validate_x509_certificate(certificate)
                except DjangoValidationError as e:
                    raise rf_exceptions.ValidationError(
                        {
                            "secret_options": {
                                "openstack_api_tls_certificate": e.messages
                            }
                        }
                    )
            offering.secret_options = secret_options

        if offering_data.get("attributes") is not None:
            offering.attributes = offering_data["attributes"]

        if offering_data.get("options") is not None:
            offering.options = offering_data["options"]

        if import_data.get("resource_options") is not None:
            offering.resource_options = import_data["resource_options"]

        # Imported options are stored as given; at least a Kubernetes option's
        # sites must be the provider's own, as when they are saved directly.
        for key in ("options", "resource_options"):
            try:
                k8s_sites.check_offering_sites(
                    getattr(offering, key), offering.customer
                )
            except ValidationError as e:
                raise ValidationError({key: e.detail})

        # The row is locked since it was read above, so this is what is stored
        # now; the import's own changes are on the instance.
        stored = (
            models.Offering.objects.filter(pk=offering.pk)
            .values_list("agent_configuration", flat=True)
            .first()
            if offering.pk
            else None
        )
        site_agent_serializers.validate_agent_configuration_trust(
            self.request,
            offering if offering.pk else None,
            offering.customer,
            stored or {},
            offering.agent_configuration,
        )
        offering.save()
        if (offering.agent_configuration or {}) != (stored or {}):
            site_agent_configuration.record_change(offering, user)
        return offering, created, warnings

    def _import_plugin_options(self, offering, import_data, params, user, warnings):
        plugin_options = import_data.get("plugin_options")
        agent_configuration = import_data.get("agent_configuration")
        # Checked before anything reads them: the legacy settings move below
        # treats both as mappings.
        for section, value in (
            ("plugin_options", plugin_options),
            ("agent_configuration", agent_configuration),
        ):
            if value is not None and not isinstance(value, dict):
                raise rf_exceptions.ValidationError({section: _("Expected a mapping.")})
        if offering.pk and (
            plugin_options is not None or agent_configuration is not None
        ):
            self._check_integration_import(offering, plugin_options or {}, user)
        if agent_configuration is not None and offering.type != SITE_AGENT_OFFERING:
            warnings.append(
                _(
                    "The agent configuration was not imported: %(type)s offerings have none."
                )
                % {"type": offering.type}
            )
            agent_configuration = None
        if offering.type == SITE_AGENT_OFFERING and plugin_options is not None:
            # An export made before the settings moved still carries them here.
            # With no configuration of its own, the export's legacy settings are
            # merged into the offering's current one rather than replacing it.
            base = agent_configuration
            if base is None:
                base = offering.agent_configuration if offering.pk else {}
            legacy = [
                key
                for key in site_agent_configuration.LEGACY_PLUGIN_OPTIONS_SETTINGS
                if key in plugin_options
            ]
            plugin_options, moved = site_agent_configuration.move_legacy_plugin_options(
                plugin_options, base or {}
            )
            if moved != (base or {}):
                agent_configuration = moved
            if legacy and not site_agent_configuration.takes_legacy_settings(
                base or {}
            ):
                warnings.append(
                    _(
                        "SLURM settings were not imported, as the agent "
                        "configuration uses another backend: %(keys)s"
                    )
                    % {"keys": ", ".join(legacy)}
                )

        if plugin_options is not None:
            plugin_options = self._validated_import_options(
                catalog_serializers.MergedPluginOptionsSerializer,
                plugin_options,
                "plugin_options",
                warnings,
            )
            existing = offering if offering.pk else None
            # As in update_integration: a staff user's token without the staff
            # scope acts without staff (#980).
            if existing and not has_staff_access(self.request):
                # An import replaces plugin_options as a whole, so leaving a
                # staff-only option out would clear it; keep the current value.
                for key in self.STAFF_ONLY_PLUGIN_OPTIONS:
                    if key in existing.plugin_options and key not in plugin_options:
                        plugin_options[key] = existing.plugin_options[key]
            catalog_serializers.validate_staff_only_plugin_options(
                self.request, existing, plugin_options, replace=True
            )
            catalog_serializers.validate_uses_robot_accounts(existing, plugin_options)
            api_keys_serializers.validate_api_key_options(existing, plugin_options)
            offering.plugin_options = plugin_options

        if agent_configuration is not None:
            configuration_serializer = (
                site_agent_configuration.AgentConfigurationSerializer(
                    data=agent_configuration
                )
            )
            if not configuration_serializer.is_valid():
                raise rf_exceptions.ValidationError(
                    {"agent_configuration": configuration_serializer.errors}
                )
            # The file's components count only when they are imported with it;
            # otherwise the configuration could name a component never created.
            imported_components = (
                import_data.get("components") or []
                if params.get("import_components", True)
                else []
            )
            component_types = {
                component.get("type")
                for component in imported_components
                if isinstance(component, dict)
            }
            if offering.pk:
                component_types.update(
                    offering.components.values_list("type", flat=True)
                )
            site_agent_serializers.validate_agent_configuration_scope(
                offering.type, configuration_serializer.validated_data, component_types
            )
            offering.agent_configuration = configuration_serializer.validated_data

    # Plugin options only staff may set or change, also by import.
    STAFF_ONLY_PLUGIN_OPTIONS = (
        "disabled_resource_actions",
        "auto_approve_for_roles",
        "disable_grace_period",
        "grace_period_days",
        "resource_expiration_reminders",
        "include_purchase_orders_in_operator_report",
        "limit_decrease_policy",
    )

    def _check_integration_import(self, offering, plugin_options, user):
        """Hold an overwriting import to what update_integration allows.

        Creating an offering only needs CREATE_OFFERING, but replacing the
        options of an existing one is an integration change.
        """
        if not marketplace_permissions.can_see_secret_options(self.request, offering):
            raise rf_exceptions.PermissionDenied(
                _(
                    "You do not have permission to change the integration "
                    "settings of this offering."
                )
            )
        current_disabled = offering.plugin_options.get("disabled_resource_actions", [])
        if (
            not has_staff_access(self.request)
            and "disabled_resource_actions" in plugin_options
            and plugin_options["disabled_resource_actions"] != current_disabled
        ):
            raise rf_exceptions.ValidationError(
                {"plugin_options": _("Only staff can change list of disabled actions.")}
            )
        if "account_scope" in plugin_options and plugin_options[
            "account_scope"
        ] != offering.plugin_options.get("account_scope", ""):
            # Switching account scope may have to back existing accounts with
            # the provider's; update_integration does that, an import does not.
            raise rf_exceptions.ValidationError(
                {
                    "plugin_options": _(
                        "Change account_scope with update_integration, not by "
                        "importing over the offering."
                    )
                }
            )

    @staticmethod
    def _validated_import_options(serializer_class, options, section, warnings):
        """Validate one imported options section, keeping only the keys it names.

        A key no serializer declares is dropped, as an update through the API
        would drop it, and reported as a warning.
        """
        if not isinstance(options, dict):
            raise rf_exceptions.ValidationError({section: _("Expected a mapping.")})
        serializer = serializer_class(data=options)
        if not serializer.is_valid():
            raise rf_exceptions.ValidationError({section: serializer.errors})
        dropped = sorted(set(options) - set(serializer.fields))
        if dropped:
            warnings.append(
                _("Unknown %(section)s were not imported: %(keys)s")
                % {"section": section.replace("_", " "), "keys": ", ".join(dropped)}
            )
        validated = {}
        for key, value in serializer.validated_data.items():
            # Unnamed keys would arrive as the serializer's defaults.
            if key not in options:
                continue
            if isinstance(value, datetime.date | datetime.datetime):
                value = value.isoformat()
            validated[key] = value
        return validated

    def _import_offering_components(self, offering, components_data):
        """Import offering components."""
        warnings = []
        shown = display_limits.display_limit_options(offering.resource_options)

        for index, component_data in enumerate(components_data):
            path = f"components[{index}]"
            component_type = _import_lookup(
                models.OfferingComponent, component_data, "type", path
            )
            values = _import_fields(
                models.OfferingComponent,
                component_data,
                COMPONENT_IMPORT_FIELDS,
                path,
            )
            component, created = models.OfferingComponent.objects.get_or_create(
                offering=offering,
                type=component_type,
                defaults=values,
            )

            option = shown.get(component_type)
            billing_type = values.get("billing_type", component.billing_type)
            if "spending_limit_periods" in component_data:
                # Checked as the component API checks it: periods suit only a
                # usage-billed component, and not one a resource option
                # already shows the limit of.
                try:
                    periods = spending_limits.validate_component_periods(
                        component_data["spending_limit_periods"], billing_type
                    )
                except rf_exceptions.ValidationError as error:
                    raise rf_exceptions.ValidationError(
                        {f"{path}.spending_limit_periods": error.detail}
                    )
                if periods and option:
                    raise _import_error(
                        f"{path}.spending_limit_periods",
                        _(
                            "Resource option %s is shown as the limit of this "
                            "component, so it cannot take spending limits."
                        )
                        % option,
                    )
                values["spending_limit_periods"] = periods
                if created:
                    component.spending_limit_periods = periods
                    component.save(update_fields=["spending_limit_periods"])
            if option and billing_type != BillingTypes.USAGE:
                raise _import_error(
                    f"{path}.billing_type",
                    _(
                        "Component %(component)s is used by resource option "
                        "%(option)s; change or remove that option first."
                    )
                    % {"component": component_type, "option": option},
                )
            # The import does not carry is_prepaid, so the only way it makes a
            # component prepaid without one-time billing is by moving a prepaid
            # component to another type; see _validate_prepaid_billing_type.
            if (
                not created
                and component.is_prepaid
                and billing_type != component.billing_type
                and billing_type != BillingTypes.ONE_TIME
            ):
                raise _import_error(
                    f"{path}.billing_type",
                    _("Only one-time components can be prepaid."),
                )

            if not created:
                # Update existing component
                for name, value in values.items():
                    setattr(component, name, value)
                component.save()

        return warnings

    def _import_offering_plans(self, offering, plans_data):
        """Import offering plans."""
        warnings = []

        for index, plan_data in enumerate(plans_data):
            path = f"plans[{index}]"
            plan_name = _import_lookup(models.Plan, plan_data, "name", path)
            values = _import_fields(models.Plan, plan_data, PLAN_IMPORT_FIELDS, path)
            plan, created = models.Plan.objects.get_or_create(
                offering=offering,
                name=plan_name,
                defaults=values,
            )

            if not created:
                # Update existing plan
                for name, value in values.items():
                    setattr(plan, name, value)
                plan.save()

            # Import plan components
            components_path = f"{path}.components"
            plan_components_data = _import_list(
                plan_data, "components", components_path
            )
            for component_index, component_data in enumerate(plan_components_data):
                component_path = f"{components_path}[{component_index}]"
                component_type = component_data.get("component_type")
                if component_type is None or component_type == "":
                    continue
                component_type = _import_value(
                    models.OfferingComponent._meta.get_field("type"),
                    component_type,
                    f"{component_path}.component_type",
                )
                component_values = _import_fields(
                    models.PlanComponent,
                    component_data,
                    PLAN_COMPONENT_IMPORT_FIELDS,
                    component_path,
                )
                try:
                    component = offering.components.get(type=component_type)
                except models.OfferingComponent.DoesNotExist:
                    warnings.append(
                        f"Component type '{component_type}' not found for plan '{plan.name}'"
                    )
                    continue

                plan_component, created = models.PlanComponent.objects.get_or_create(
                    plan=plan,
                    component=component,
                    defaults=component_values,
                )

                if not created:
                    for name, value in component_values.items():
                        setattr(plan_component, name, value)
                    plan_component.save()

        return warnings

    def _import_offering_screenshots(self, offering, screenshots_data):
        """Import offering screenshots."""
        warnings = []

        for index, screenshot_data in enumerate(screenshots_data):
            path = f"screenshots[{index}]"
            # The name identifies the screenshot within the offering.
            screenshot_name = _import_lookup(
                models.Screenshot, screenshot_data, "name", path
            )
            values = _import_fields(
                models.Screenshot, screenshot_data, ("description",), path
            )
            description = values.get("description", "")

            # Check if we have base64 content to import
            if screenshot_data.get("image_content"):
                try:
                    # Decode base64 content
                    image_content = base64.b64decode(screenshot_data["image_content"])
                    filename = (
                        screenshot_data.get("image_filename")
                        or f"{screenshot_name}.png"
                    )

                    # Create screenshot with content
                    screenshot, created = models.Screenshot.objects.get_or_create(
                        offering=offering,
                        name=screenshot_name,
                        defaults={"description": description},
                    )

                    # Save the image content
                    screenshot.image.save(
                        filename, ContentFile(image_content), save=True
                    )

                    if not created and "description" in values:
                        screenshot.description = description
                        screenshot.save()

                except Exception as e:
                    warnings.append(
                        f"Failed to import screenshot '{screenshot_name}': {str(e)}"
                    )
            else:
                # No base64 content, just create metadata entry
                screenshot, created = models.Screenshot.objects.get_or_create(
                    offering=offering,
                    name=screenshot_name,
                    defaults={"description": description},
                )
                if not created and "description" in values:
                    screenshot.description = description
                    screenshot.save()

                if "image_url" in screenshot_data:
                    warnings.append(
                        f"Screenshot '{screenshot_name}' imported without content (URL reference only)"
                    )

        return warnings

    def _import_offering_files(self, offering, files_data):
        """Import offering files."""
        warnings = []

        for index, file_data in enumerate(files_data):
            # The name identifies the file within the offering.
            file_name = _import_lookup(
                models.OfferingFile, file_data, "name", f"files[{index}]"
            )

            # Check if we have base64 content to import
            if file_data.get("file_content"):
                try:
                    # Decode base64 content
                    content = base64.b64decode(file_data["file_content"])
                    filename = file_data.get("filename") or file_name

                    # Create or update file with content
                    offering_file, created = models.OfferingFile.objects.get_or_create(
                        offering=offering, name=file_name, defaults={}
                    )

                    # Save the file content
                    offering_file.file.save(filename, ContentFile(content), save=True)

                except Exception as e:
                    warnings.append(f"Failed to import file '{file_name}': {str(e)}")
            else:
                # No base64 content, just create metadata entry
                offering_file, created = models.OfferingFile.objects.get_or_create(
                    offering=offering, name=file_name, defaults={}
                )

                if "file_url" in file_data:
                    warnings.append(
                        f"File '{file_name}' imported without content (URL reference only)"
                    )

        return warnings

    def _import_offering_endpoints(self, offering, endpoints_data):
        """Import offering access endpoints."""
        warnings = []

        for index, endpoint_data in enumerate(endpoints_data):
            path = f"endpoints[{index}]"
            endpoint_name = _import_lookup(
                models.OfferingAccessEndpoint, endpoint_data, "name", path
            )
            values = _import_fields(
                models.OfferingAccessEndpoint,
                endpoint_data,
                ENDPOINT_IMPORT_FIELDS,
                path,
            )
            endpoint, created = models.OfferingAccessEndpoint.objects.get_or_create(
                offering=offering,
                name=endpoint_name,
                defaults=values,
            )

            if not created and "url" in values:
                endpoint.url = values["url"]
                endpoint.save()

        return warnings

    def _import_organization_groups(self, offering, groups_data):
        """Import organization groups associations."""
        warnings = []

        for index, group_data in enumerate(groups_data):
            # A group is referenced by name, so an entry without one is unusable.
            group_name = _import_lookup(
                structure_models.OrganizationGroup,
                group_data,
                "name",
                f"organization_groups[{index}]",
            )
            try:
                group = structure_models.OrganizationGroup.objects.get(name=group_name)
                offering.organization_groups.add(group)
            except structure_models.OrganizationGroup.DoesNotExist:
                warnings.append(
                    f"Organization group with name '{group_name}' not found"
                )

        return warnings

    def _import_terms_of_service(self, offering, terms_data):
        """Import terms of service configurations."""
        warnings = []

        for index, terms_config_data in enumerate(terms_data):
            values = _import_fields(
                models.OfferingTermsOfService,
                terms_config_data,
                TERMS_OF_SERVICE_IMPORT_FIELDS,
                f"terms_of_service[{index}]",
            )
            # Deactivate existing active terms if we're importing a new active one
            if values.get("is_active", False):
                offering.terms_of_service_configs.filter(is_active=True).update(
                    is_active=False
                )

            models.OfferingTermsOfService.objects.create(offering=offering, **values)

        return warnings

    import_offering_serializer_class = (
        catalog_serializers.OfferingImportParametersSerializer
    )

    # User attribute config actions
    @extend_schema(
        summary="Get user attribute config",
        description="Returns the user attribute configuration for this offering, "
        "which determines which user attributes are exposed to the service provider.",
        responses={200: catalog_serializers.OfferingUserAttributeConfigSerializer},
    )
    @action(detail=True, methods=["get"], url_path="user-attribute-config")
    def user_attribute_config(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        try:
            config = offering.user_attribute_config
        except models.OfferingUserAttributeConfig.DoesNotExist:
            # Return default config (unsaved instance with model defaults)
            config = models.OfferingUserAttributeConfig(offering=offering)

        serializer = catalog_serializers.OfferingUserAttributeConfigSerializer(
            config, context=self.get_serializer_context()
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    user_attribute_config_permissions = [
        marketplace_permissions.can_view_offering_user_attribute_config
    ]

    @extend_schema(
        summary="Update user attribute config",
        description="Creates or updates the user attribute configuration for this offering. "
        "This determines which user attributes are shared with the service provider.",
        request=catalog_serializers.OfferingUserAttributeConfigSerializer,
        responses={200: catalog_serializers.OfferingUserAttributeConfigSerializer},
    )
    @action(
        detail=True,
        methods=["post", "put", "patch"],
        url_path="update-user-attribute-config",
    )
    def update_user_attribute_config(self, request, uuid=None):
        offering: models.Offering = self.get_object()

        try:
            config = offering.user_attribute_config
            serializer = catalog_serializers.OfferingUserAttributeConfigSerializer(
                config,
                data=request.data,
                partial=request.method == "PATCH",
                context=self.get_serializer_context(),
            )
        except models.OfferingUserAttributeConfig.DoesNotExist:
            # Create new config
            data = {**request.data, "offering": str(offering.uuid)}
            serializer = catalog_serializers.OfferingUserAttributeConfigSerializer(
                data=data,
                context=self.get_serializer_context(),
            )

        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)

    update_user_attribute_config_permissions = [structure_permissions.is_owner]
    update_user_attribute_config_validators = update_validators

    @extend_schema(
        request=None,
        summary="Delete user attribute config",
        description="Deletes the user attribute configuration for this offering. "
        "The offering will fall back to system defaults.",
        responses={204: None},
    )
    @action(detail=True, methods=["delete"], url_path="delete-user-attribute-config")
    def delete_user_attribute_config(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        try:
            offering.user_attribute_config.delete()
        except models.OfferingUserAttributeConfig.DoesNotExist:
            pass  # Already deleted or never existed
        return Response(status=status.HTTP_204_NO_CONTENT)

    delete_user_attribute_config_permissions = [structure_permissions.is_owner]
    delete_user_attribute_config_validators = update_validators


@extend_schema_view(
    list=extend_schema(
        summary="List public offerings",
        description="Returns a paginated list of public offerings. The list is filtered to show only offerings that are active or paused and available for ordering by the current user. If anonymous access is enabled, it shows shared offerings available to unauthenticated users.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a public offering",
        description="Returns the details of a specific public offering. Access is granted if the offering is available for ordering by the current user or if anonymous access is enabled.",
    ),
)
class PublicOfferingViewSet(FacetsMixin, rf_viewsets.ReadOnlyModelViewSet):
    queryset = models.Offering.objects.filter()
    lookup_field = "uuid"
    serializer_class = catalog_serializers.PublicOfferingDetailsSerializer
    filterset_class = catalog_filters.OfferingFilter
    facet_fields = catalog_filters.OFFERING_FACETS
    permission_classes = []

    # Read actions that look the offering up as retrieve does; they show only
    # the plans the caller may order.
    access_filtered_actions = ("plans", "plan_detail", "k8s_sites")

    @access.shows(OfferingQuerySet.ORDERING_AVAILABILITY)
    def get_queryset(self):
        user = self.request.user
        queryset = hooks.annotate_offerings_open_for_proposals(
            self.queryset.filter_by_ordering_availability_for_user(user).select_related(
                # get_filtered_plans reads offering.parent; the details serializer
                # walks customer and category, and account_settings the provider.
                "parent",
                "customer__serviceprovider",
                "category",
            )
        )
        if self.detail:
            queryset = resources_utils.annotate_scope_resource(queryset)
        return queryset

    @extend_schema(
        summary="List plans for an offering",
        description="Returns a list of plans available for a specific offering. The plans are filtered based on the current user's permissions and organization group memberships.",
        responses=catalog_serializers.BasePublicPlanSerializer(many=True),
        filters=False,
    )
    @action(detail=True, methods=["get"], filter_backends=[], pagination_class=None)
    def plans(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        return Response(
            catalog_serializers.PublicOfferingDetailsSerializer(
                context=self.get_serializer_context()
            ).get_filtered_plans(offering),
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        summary="List the sites and common flavors of a Kubernetes option",
        description="For a k8s_cluster_config order option whose provider "
        "fixed the OpenStack sites (infrastructure_mode provider_fixed): the "
        "sites of a topology, in order, and the flavors every site has under "
        "one name with the same vCPUs and RAM. Each flavor lists every site's "
        "own flavor UUID. Works for any caller who can see the offering, "
        "whether or not they can see the OpenStack offerings.",
        parameters=[catalog_serializers.K8sSitesQuerySerializer],
        responses={200: catalog_serializers.K8sSitesSerializer},
    )
    @action(detail=True, methods=["get"], filter_backends=[], pagination_class=None)
    def k8s_sites(self, request, uuid=None):
        offering: models.Offering = self.get_object()
        query = catalog_serializers.K8sSitesQuerySerializer(data=request.query_params)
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
            catalog_serializers.K8sSitesSerializer(
                {
                    "sites": [
                        {"uuid": site.uuid.hex, "name": site.name} for site in sites
                    ],
                    "flavors": k8s_sites.common_flavors(sites),
                }
            ).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        summary="Retrieve a specific plan for an offering",
        description="Returns the details of a specific plan if it is available to the current user for the given offering.",
        responses=catalog_serializers.BasePublicPlanSerializer,
    )
    def plan_detail(self, request, uuid=None, plan_uuid=None):
        offering: models.Offering = self.get_object()

        try:
            plan = catalog_utils.get_plans_available_for_user(
                offering=offering,
                user=request.user,
            ).get(uuid=plan_uuid)
            serializer = catalog_serializers.BasePublicPlanSerializer(
                plan, context=self.get_serializer_context()
            )
            return Response(serializer.data, status=status.HTTP_200_OK)
        except models.Plan.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)


class VisibleOfferings:
    """The offerings a caller sees as provider (provider offerings) or as
    consumer (offerings of the resources they see), as subqueries."""

    def __init__(self, user):
        self.provided = models.Offering.objects.all().filter_for_user(user).values("id")
        self.consumed = (
            models.Resource.objects.all().filter_for_user(user).values("offering_id")
        )

    def on(self, field):
        """A filter matching ``field`` against these offerings' ids."""
        return Q(**{f"{field}__in": self.provided}) | Q(
            **{f"{field}__in": self.consumed}
        )


def visible_offering_ids(user):
    """VisibleOfferings for ``user``, or None for staff and support, who see
    every offering."""
    if not user.is_anonymous and (user.is_staff or user.is_support):
        return None
    return VisibleOfferings(user)


class OfferingRoleViewSet(core_views.ActionsViewSet):
    """
    Manage roles available for an offering's resources and resource projects.

    Service providers create custom roles (e.g., "Cluster Admin", "Project Member")
    that can be assigned to users of their offering's resources.
    """

    queryset = permission_models.Role.objects.filter(
        is_system_role=False,
    ).select_related("content_type")
    serializer_class = catalog_serializers.OfferingRoleSerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = catalog_filters.OfferingRoleFilter

    # The provider manages an offering's roles, and the consumers of its
    # resources pick one when they add or invite a user to a resource, so a
    # role shows where either side sees the offering.
    @access.shows(
        "Roles available on an offering, directly or through its service "
        "profile, that the caller sees as its provider or as a consumer: "
        "offerings of organizations, service providers and projects where the "
        "caller holds a role, offerings they hold a role on, and offerings of "
        "resources in projects and organizations where they hold a role or of "
        "resources they hold a role on, directly or on one of their resource "
        "projects. Staff, support and holders of "
        f"{PermissionEnum.LIST_OFFERINGS.value} or "
        f"{PermissionEnum.LIST_RESOURCES.value} site-wide see all."
    )
    def get_queryset(self):
        qs = super().get_queryset()
        offering_ct = ContentType.objects.get_for_model(models.Offering)
        on_offerings = permission_models.RoleAvailability.objects.filter(
            content_type=offering_ct
        )
        qs = qs.filter(id__in=on_offerings.values("role_id"))
        visible = visible_offering_ids(self.request.user)
        if visible is None:
            return qs
        # Subqueries rather than joins: a profile role spans many offerings,
        # and joining availabilities and profile offerings multiplies rows.
        return qs.filter(
            Q(id__in=on_offerings.filter(visible.on("object_id")).values("role_id"))
            | Q(
                id__in=models.OfferingProfile.roles.through.objects.filter(
                    visible.on("offeringprofile__offerings__id")
                ).values("role_id")
            )
        )

    def get_serializer_context(self):
        context = super().get_serializer_context()
        # The serializer names an offering the role is available on; only one
        # the caller sees may be named.
        context["visible_offering_ids"] = visible_offering_ids(self.request.user)
        return context

    @access.describes(
        access.custom(
            f"Staff, or who holds {PermissionEnum.UPDATE_OFFERING.value} on the "
            "organization of every offering the role is available on; staff "
            "alone for a role available on no existing offering."
        ),
        needs_object=True,
    )
    @staticmethod
    def can_change_role(request, view, obj=None):
        if obj is None:
            return
        offering_ct = ContentType.objects.get_for_model(models.Offering)
        availabilities = obj.availability.filter(content_type=offering_ct)
        offering_ids = availabilities.values_list("object_id", flat=True)
        # Availabilities are a generic relation: those of a deleted offering
        # point at nothing, and must not leave the role open to everyone.
        offerings = list(models.Offering.objects.filter(id__in=offering_ids))
        if not offerings:
            if not has_staff_access(request):
                raise PermissionDenied()
            return
        for offering in offerings:
            if not has_permission(
                request,
                PermissionEnum.UPDATE_OFFERING,
                offering.customer,
            ):
                raise PermissionDenied()

    update_permissions = partial_update_permissions = destroy_permissions = [
        can_change_role
    ]

    # Checked by perform_create, which needs the offering named in the request.
    access_declarations = {
        "create": [
            access.custom(
                f"Staff, or who holds {PermissionEnum.UPDATE_OFFERING.value} on "
                "the organization of the offering named in the request."
            )
        ],
    }

    @staticmethod
    def _reject_if_profile_bound(offering, action: str):
        if offering.profile_id is None:
            return
        raise rf_exceptions.ValidationError(
            f"Cannot {action} role for offering {offering.name}: its role catalog "
            f"is managed by service profile '{offering.profile.name}'."
        )

    def perform_create(self, serializer):
        offering = serializer.validated_data.pop("offering")
        if not has_permission(
            self.request,
            PermissionEnum.UPDATE_OFFERING,
            offering.customer,
        ):
            raise PermissionDenied()
        self._reject_if_profile_bound(offering, "create")
        role = serializer.save()
        offering_ct = ContentType.objects.get_for_model(models.Offering)
        permission_models.RoleAvailability.objects.get_or_create(
            role=role,
            content_type=offering_ct,
            object_id=offering.id,
        )

    def perform_update(self, serializer):
        offering_ct = ContentType.objects.get_for_model(models.Offering)
        for ra in serializer.instance.availability.filter(content_type=offering_ct):
            offering = models.Offering.objects.filter(id=ra.object_id).first()
            if offering:
                self._reject_if_profile_bound(offering, "update")
        serializer.save()

    def perform_destroy(self, instance):
        offering_ct = ContentType.objects.get_for_model(models.Offering)
        availabilities = instance.availability.filter(content_type=offering_ct)
        offering_ids = availabilities.values_list("object_id", flat=True)
        for offering in models.Offering.objects.filter(id__in=offering_ids):
            self._reject_if_profile_bound(offering, "delete")
        instance.delete()


class OfferingProfileViewSet(core_views.ActionsViewSet):
    """Service profile = logical grouping of offerings sharing a role catalog.

    Maintained by staff. Read-open to authenticated users (so service
    providers can pick a profile when configuring an offering). Adding or
    removing roles triggers async reconciliation of RoleAvailability rows
    on every offering bound to the profile.
    """

    queryset = models.OfferingProfile.objects.prefetch_related("roles", "offerings")
    serializer_class = catalog_serializers.OfferingProfileSerializer
    lookup_field = "uuid"

    create_permissions = update_permissions = partial_update_permissions = (
        destroy_permissions
    ) = add_role_permissions = remove_role_permissions = [
        structure_permissions.is_staff
    ]

    access_declarations = {
        "list": [access.authenticated()],
        "retrieve": [access.authenticated()],
    }

    @extend_schema(
        responses={status.HTTP_200_OK: catalog_serializers.OfferingProfileSerializer}
    )
    @action(detail=True, methods=["post"])
    def add_role(self, request, uuid=None):
        profile = self.get_object()
        ser = catalog_serializers.OfferingProfileRoleAssignSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            role = permission_models.Role.objects.get(uuid=ser.validated_data["role"])
        except permission_models.Role.DoesNotExist:
            raise rf_exceptions.NotFound("Role not found.")
        profile.roles.add(role)
        return Response(
            catalog_serializers.OfferingProfileSerializer(
                profile, context={"request": request}
            ).data
        )

    add_role_serializer_class = catalog_serializers.OfferingProfileRoleAssignSerializer

    @extend_schema(
        responses={status.HTTP_200_OK: catalog_serializers.OfferingProfileSerializer}
    )
    @action(detail=True, methods=["post"])
    def remove_role(self, request, uuid=None):
        profile = self.get_object()
        ser = catalog_serializers.OfferingProfileRoleAssignSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            role = permission_models.Role.objects.get(uuid=ser.validated_data["role"])
        except permission_models.Role.DoesNotExist:
            raise rf_exceptions.NotFound("Role not found.")
        profile.roles.remove(role)
        return Response(
            catalog_serializers.OfferingProfileSerializer(
                profile, context={"request": request}
            ).data
        )

    remove_role_serializer_class = (
        catalog_serializers.OfferingProfileRoleAssignSerializer
    )


class OfferingPermissionViewSet(rf_viewsets.ReadOnlyModelViewSet):
    serializer_class = catalog_serializers.OfferingPermissionSerializer
    filterset_class = catalog_filters.OfferingPermissionFilter

    @access.shows(f"Active {OFFERING_PERMISSIONS_VISIBILITY}")
    def get_queryset(self):
        return filter_offering_permissions(self.request.user)


class OfferingPermissionLogViewSet(rf_viewsets.ReadOnlyModelViewSet):
    serializer_class = catalog_serializers.OfferingPermissionSerializer
    filterset_class = catalog_filters.OfferingPermissionFilter

    @access.shows(f"Revoked {OFFERING_PERMISSIONS_VISIBILITY}")
    def get_queryset(self):
        return filter_offering_permissions(self.request.user, is_active=False)


def can_manage_plan(plan):
    if not plugins.manager.can_manage_plans(plan.offering.type):
        raise rf_exceptions.ValidationError(
            _("It is not possible to update plan for this offering type.")
        )


def validate_plan_pricing_is_owned(plan):
    if not catalog_utils.offering_owns_pricing(plan.offering):
        raise rf_exceptions.ValidationError(
            _(
                "This offering is a child offering, so its pricing belongs to the parent."
            )
        )


def validate_plan_archive(plan):
    if plan.archived:
        raise rf_exceptions.ValidationError(_("Plan is already archived."))


@extend_schema_view(
    list=extend_schema(
        summary="List provider plans",
        description="Returns a paginated list of plans managed by the provider. The list is filtered based on the current user's access to the offering's customer.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a provider plan",
        description="Returns details of a specific plan.",
    ),
    create=extend_schema(
        summary="Create a provider plan",
        description="Creates a new billing plan for an offering.",
        request=catalog_serializers.ProviderPlanDetailsSerializer,
        responses={201: catalog_serializers.ProviderPlanDetailsSerializer},
    ),
    update=extend_schema(
        summary="Update a provider plan",
        description="Updates an existing plan. Note: while resources use the plan, its unit and billing mode cannot be changed; prices change through update_prices.",
    ),
    partial_update=extend_schema(
        summary="Partially update a provider plan",
        description="Partially updates an existing plan. Note: while resources use the plan, its unit and billing mode cannot be changed; prices change through update_prices.",
    ),
    destroy=extend_schema(
        summary="Delete a provider plan",
        description="Deletes a plan. This is a hard delete and should be used with caution.",
    ),
)
class ProviderPlanViewSet(
    core_views.HistoryViewSetMixin,
    core_views.UpdateReversionMixin,
    core_views.ActionsViewSet,
):
    lookup_field = "uuid"
    queryset = models.Plan.objects.all()
    serializer_class = catalog_serializers.ProviderPlanDetailsSerializer
    filterset_class = catalog_filters.PlanFilter
    filter_backends = (DjangoFilterBackend, catalog_filters.ProviderPlanFilterBackend)

    destroy_permissions = [structure_permissions.is_staff]

    access_declarations = {"create": [catalog_serializers.PLAN_CREATE_ACCESS]}

    # usage_stats reports on filter_queryset(get_queryset()), with backends of
    # its own: those of the provider offerings its callers come from.
    access_filtered_actions = ("usage_stats",)

    update_permissions = partial_update_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_PLAN,
            ["offering.customer"],
        )
    ]

    def perform_destroy(self, instance):
        user = self.request.user
        dependents.guard(dependents.Changes.PLAN_DELETED, instance, user)
        logger.info(
            f"Plan {instance.name} from {instance.offering.name} deleted by user {user}."
        )
        event_logger.emit(
            f"Plan {event_logger.literal(instance.name)} from "
            f"{event_logger.literal(instance.offering.name)} deleted by user "
            f"{event_logger.literal(user)}.",
            event_type=EventType.MARKETPLACE_PLAN_DELETED,
            event_context={
                "plan": instance,
            },
            scopes=get_plan_scopes(instance),
        )
        super().perform_destroy(instance)

    @extend_schema(
        summary="Update plan component prices",
        description="Updates the prices for one or more components of a specific plan. If the plan is already in use by resources, this action updates the `future_price`, which will be applied from the next billing period. Otherwise, the current `price` is updated directly.",
        request=catalog_serializers.PricesUpdateSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_prices(self, request, uuid):
        plan: models.Plan = self.get_object()
        serializer = catalog_serializers.PricesUpdateSerializer(
            data=request.data, instance=plan
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(status=status.HTTP_200_OK)

    update_prices_permissions = update_permissions
    update_prices_validators = [can_manage_plan, validate_plan_pricing_is_owned]

    @extend_schema(
        summary="Update plan component quotas",
        description="Updates the quotas (fixed amounts) for one or more components of a specific plan. This is only applicable for components with a 'fixed-price' billing type.",
        request=catalog_serializers.QuotasUpdateSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_quotas(self, request, uuid):
        plan: models.Plan = self.get_object()
        serializer = catalog_serializers.QuotasUpdateSerializer(
            data=request.data, instance=plan
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(status=status.HTTP_200_OK)

    update_quotas_permissions = update_permissions
    update_quotas_validators = [can_manage_plan, validate_plan_pricing_is_owned]

    @extend_schema(
        summary="Update plan component discounts",
        description="""
        Update volume discount configuration for plan components.

        This endpoint allows updating discount thresholds and rates for multiple
        plan components in a single request. Discounts are applied automatically
        when limit quantities meet or exceed the threshold.

        The discount configuration affects future billing:
        - Creates separate invoice items showing the discount.
        - Can be enabled or disabled per component.
        """,
        request=catalog_serializers.DiscountsUpdateSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_discounts(self, request, uuid):
        plan: models.Plan = self.get_object()
        serializer = catalog_serializers.DiscountsUpdateSerializer(
            data=request.data, instance=plan
        )
        serializer.is_valid(raise_exception=True)
        updated_components = serializer.save()

        # Log the discount update
        logger.info(
            f"Discounts updated for plan {plan.name} (UUID: {plan.uuid}) "
            f"by user {request.user.username}. "
            f"Updated {len(updated_components)} component(s)."
        )

        return Response(status=status.HTTP_200_OK)

    update_discounts_permissions = update_permissions
    update_discounts_validators = [can_manage_plan, validate_plan_pricing_is_owned]

    archive_permissions = [
        permission_factory(
            PermissionEnum.ARCHIVE_OFFERING_PLAN,
            ["offering.customer"],
        )
    ]

    archive_validators = [validate_plan_archive]

    @extend_schema(
        summary="Archive a plan",
        description="Marks a plan as archived. Archived plans cannot be used for provisioning new resources, but existing resources will continue to be billed according to this plan.",
        request=None,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def archive(self, request, uuid=None):
        plan: models.Plan = self.get_object()
        dependents.guard(dependents.Changes.PLAN_ARCHIVED, plan, request.user)
        with reversion.create_revision():
            plan.archived = True
            plan.save(update_fields=["archived"])
            reversion.set_user(self.request.user)
            reversion.set_comment("Plan has been archived.")
        return Response(
            {"detail": _("Plan has been archived.")}, status=status.HTTP_200_OK
        )

    @extend_schema(
        summary="Get plan usage statistics",
        description="Returns aggregated statistics on how many resources are currently using each plan. Can be filtered by offering or service provider.",
        parameters=[
            OpenApiParameter(
                name="offering_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter by offering UUID.",
            ),
            OpenApiParameter(
                name="customer_provider_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter by offering customer provider UUID.",
                extensions={"x-waldur-operation-id": "customers_retrieve"},
            ),
            OpenApiParameter(
                name="o",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Ordering field. Available options: `usage`, `limit`, `remaining`, and their descending counterparts (e.g., `-usage`).",
            ),
        ],
        responses=usage_serializers.PlanUsageResponseSerializer(many=True),
    )
    @action(
        detail=False,
        filter_backends=(
            DjangoFilterBackend,
            catalog_filters.ProviderOfferingPlanFilterBackend,
        ),
    )
    def usage_stats(self, request):
        return PlanUsageReporter(self, request).get_report()

    @extend_schema(
        summary="Update organization groups for a plan",
        description="Sets the list of organization groups that are allowed to access this plan. If the list is empty, the plan is accessible to all.",
        request=structure_serializers.OrganizationGroupsSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def update_organization_groups(self, request, uuid):
        plan: models.Plan = self.get_object()
        serializer = structure_serializers.OrganizationGroupsSerializer(
            instance=plan, context={"request": request}, data=request.data
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(status=status.HTTP_200_OK)

    update_organization_groups_permissions = update_permissions

    @extend_schema(
        summary="Remove all organization groups from a plan",
        description="Removes all organization group associations from this plan, making it accessible to all users (subject to offering-level restrictions).",
        request=None,
        responses={204: None},
    )
    @action(detail=True, methods=["post"])
    def delete_organization_groups(self, request, uuid=None):
        plan: models.Plan = self.get_object()
        plan.organization_groups.clear()
        return Response(status=status.HTTP_204_NO_CONTENT)

    delete_organization_groups_permissions = update_organization_groups_permissions


# What PlanComponentViewSet.get_queryset leaves. Change the two together.
PLAN_COMPONENT_VISIBILITY = (
    "Components of plans of the offerings that public offerings or provider "
    "offerings show the caller, of plans with no organization groups or one of "
    "the caller's. Staff and support see all."
)


@extend_schema_view(
    list=extend_schema(
        summary="List plan components",
        description="Returns a paginated list of plan components. A plan component defines the pricing and quotas for an offering component within a billing plan. The list shows the components of plans of offerings the caller sees in public or provider offerings, narrowed by the plans' organization groups.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a plan component",
        description="Returns the details of a specific plan component, including its pricing, quotas, and associated offering and plan information.",
    ),
)
class PlanComponentViewSet(PublicViewsetMixin, rf_viewsets.ReadOnlyModelViewSet):
    """
    Provides read-only access to plan components.

    A plan component links an offering component (e.g., CPU, RAM) to a specific plan,
    defining its price and fixed quota (if applicable). This endpoint allows users to
    view the component details for available plans.
    """

    queryset = models.PlanComponent.objects.filter()
    serializer_class = catalog_serializers.PlanComponentSerializer
    filterset_class = catalog_filters.PlanComponentFilter
    lookup_field = "pk"

    access_declarations = {
        "list": [PUBLIC_CATALOG_ACCESS],
        "retrieve": [PUBLIC_CATALOG_ACCESS],
    }

    @access.shows(PLAN_COMPONENT_VISIBILITY)
    def get_queryset(self):
        queryset = super().get_queryset()
        user = self.request.user

        if not user.is_anonymous and (user.is_staff or user.is_support):
            return queryset

        # Consumers see what they may order; providers, their own offerings
        # in any state.
        offerings = models.Offering.objects.all()
        public = offerings.filter_by_ordering_availability_for_user(user)
        provided = offerings.filter_for_user(user)
        queryset = queryset.filter(
            Q(plan__offering__in=public) | Q(plan__offering__in=provided)
        )

        if user.is_anonymous:
            return queryset.filter(plan__organization_groups__isnull=True)
        # Through a plan subquery: a plan in several of the caller's
        # organization groups would otherwise be joined, and listed, once each.
        plans = models.Plan.objects.filter(
            Q(organization_groups__isnull=True)
            | Q(organization_groups__in=get_organization_groups(user))
        )
        return queryset.filter(plan__in=plans)


class ScreenshotViewSet(
    core_views.CreateReversionMixin,
    core_views.UpdateReversionMixin,
    core_views.ActionsViewSet,
):
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    queryset = models.Screenshot.objects.all().order_by("offering__name")
    serializer_class = catalog_serializers.ScreenshotSerializer
    filterset_class = catalog_filters.ScreenshotFilter

    destroy_permissions = [
        permission_factory(
            PermissionEnum.DELETE_OFFERING_SCREENSHOT,
            ["offering.customer"],
        )
    ]
    update_permissions = partial_update_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_SCREENSHOT,
            ["offering.customer"],
        )
    ]

    access_declarations = {
        "create": [catalog_serializers.SCREENSHOT_CREATE_ACCESS],
        "list": [access.authenticated()],
        "retrieve": [access.authenticated()],
    }


class PluginViewSet(views.APIView):
    permission_classes = ()
    authentication_classes = ()
    access_declarations = {"get": [access.public()]}

    @extend_schema(
        summary="List available marketplace plugins and their components",
        description="""
        Returns a list of all registered marketplace plugins (offering types) and the components
        associated with each. This endpoint is public and does not require authentication.

        Each plugin entry includes:
        - `offering_type`: A unique identifier for the plugin.
        - `components`: A list of components provided by the plugin, each with its `type`, `name`, `measured_unit`, and `billing_type`.
        - `available_limits`: A list of component types that support user-defined limits for this plugin.
        """,
        responses={
            200: catalog_serializers.PluginOfferingTypeSerializer(many=True),
        },
        examples=[
            OpenApiExample(
                name="Example Response for Marketplace Plugins",
                value=[
                    {
                        "offering_type": "Marketplace.SiteAgent",
                        "components": [
                            {
                                "type": "cpu",
                                "name": "CPU",
                                "measured_unit": "hours",
                                "billing_type": "usage",
                            },
                            {
                                "type": "gpu",
                                "name": "GPU",
                                "measured_unit": "hours",
                                "billing_type": "usage",
                            },
                            {
                                "type": "ram",
                                "name": "RAM",
                                "measured_unit": "GB-hours",
                                "billing_type": "usage",
                            },
                        ],
                        "available_limits": [],
                    },
                ],
            )
        ],
    )
    def get(self, request):
        offering_types = plugins.manager.get_offering_types()
        payload = []
        for offering_type in offering_types:
            components = [
                dict(
                    type=component.type,
                    name=component.name,
                    measured_unit=component.measured_unit,
                    billing_type=component.billing_type,
                )
                for component in plugins.manager.get_components(offering_type)
            ]
            payload.append(
                dict(
                    offering_type=offering_type,
                    components=components,
                    available_limits=plugins.manager.get_available_limits(
                        offering_type
                    ),
                )
            )
        return Response(payload, status=status.HTTP_200_OK)


@extend_schema_view(
    list=extend_schema(
        summary="List resources",
        description="Returns a paginated list of resources accessible to the current user.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a resource",
        description="Returns details of a specific resource.",
    ),
    update=extend_schema(
        summary="Update a resource",
        description="Updates the name, description, or end date of a resource. Requires appropriate permissions.",
    ),
    partial_update=extend_schema(
        summary="Partially update a resource",
        description="Partially updates the name, description, or end date of a resource. Requires appropriate permissions.",
    ),
)
class OfferingAccessSubnetViewSet(core_views.ActionsViewSet):
    queryset = models.OfferingAccessSubnet.objects.all().order_by("inet")
    serializer_class = catalog_serializers.OfferingAccessSubnetSerializer
    lookup_field = "uuid"
    filterset_class = catalog_filters.OfferingAccessSubnetFilter
    filter_backends = (DjangoFilterBackend,)
    destroy_permissions = [
        permission_factory(
            PermissionEnum.DELETE_OFFERING_ACCESS_SUBNET,
            ["offering", "offering.customer", "offering.customer.serviceprovider"],
        )
    ]
    update_permissions = partial_update_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_ACCESS_SUBNET,
            ["offering", "offering.customer", "offering.customer.serviceprovider"],
        )
    ]

    access_declarations = {
        "create": [catalog_serializers.OFFERING_ACCESS_SUBNET_CREATE_ACCESS],
    }

    @access.shows(
        "Default subnets of offerings of organizations where the caller holds a "
        "role, and of offerings they hold a role on. Staff and support see all."
    )
    def get_queryset(self):
        user = self.request.user
        qs = super().get_queryset()
        if user.is_staff or user.is_support:
            return qs
        connected_customers = get_connected_customers(user)
        connected_offerings = get_connected_offerings(user)
        return qs.filter(
            Q(offering__customer__in=connected_customers)
            | Q(offering__in=connected_offerings)
        )


@extend_schema_view(
    list=extend_schema(
        summary="List related customers for a service provider",
        description="""
        Returns a paginated list of customers who have consumed resources from a specific service provider.
        This endpoint helps a service provider identify all the organizations that are their clients within the platform.
        The service provider is identified by its own customer UUID.
        """,
        parameters=[
            OpenApiParameter(
                name="customer_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                required=True,
                description="The UUID of the service provider's customer profile.",
            ),
            OpenApiParameter(
                name="name",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Filter related customers by name (case-insensitive partial match).",
            ),
        ],
    )
)
class RelatedCustomersViewSet(ListAPIView):
    serializer_class = structure_serializers.BasicCustomerSerializer
    filter_backends = (DjangoFilterBackend,)
    filterset_class = structure_filters.NameFilterSet
    queryset = structure_models.Customer.objects.all()  # used by OpenAPI introspector

    # What get_customer and get_queryset allow. Change them together.
    access_declarations = {
        "get": [
            access.custom(
                "Any signed-in user, for an organization whose list shows it to "
                "them (404 otherwise). It lists the organizations consuming that "
                "organization's offerings through resources the provider "
                "resource view shows the caller."
            )
        ]
    }

    def get_customer(self):
        if "customer_uuid" not in self.kwargs:
            raise rf_exceptions.ValidationError("Customer UUID is required.")
        customer_uuid = self.kwargs["customer_uuid"]
        if not is_uuid_like(customer_uuid):
            raise rf_exceptions.ValidationError("Customer UUID is invalid.")
        qs = filter_queryset_for_user(
            structure_models.Customer.objects.all(), self.request.user
        )
        return get_object_or_404(qs, uuid=customer_uuid)

    def get_queryset(self):
        customer = self.get_customer()
        qs = models.Resource.objects.all()
        customer_ids = (
            qs.filter_for_service_provider(self.request.user)
            .filter(offering__customer=customer)
            .values_list("project__customer_id", flat=True)
            .distinct()
        )
        return structure_models.Customer.objects.filter(id__in=customer_ids)


@extend_schema_view(
    check_signature=extend_schema(
        summary="Check service provider signature",
        description="""
        Validates a signed payload from a service provider. The payload is a JWT token
        signed with the provider's API secret code. This endpoint is used to verify the
        authenticity of a request before processing it.

        The `data` field should contain the JWT token.
        """,
        request=catalog_serializers.ServiceProviderSignatureSerializer,
        responses={200: None},
        examples=[
            OpenApiExample(
                "Example signature check request",
                value={
                    "customer": "a1b2c3d4-e5f6-7890-1234-567890abcdef",
                    "data": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
                },
            )
        ],
    ),
    set_usage=extend_schema(
        summary="Set component usage with signature",
        description="""
        Allows a service provider to report usage for resource components using a signed JWT payload.
        This provides a secure way for external systems to submit billing data.

        The `data` field must contain a JWT token that, when decoded, matches the structure of the
        `ComponentUsageCreateSerializer`.
        """,
        request=catalog_serializers.ServiceProviderSignatureSerializer,
        responses={201: None},
    ),
)
class MarketplaceAPIViewSet(rf_viewsets.ViewSet):
    """
    Public API endpoints for marketplace interactions, typically used by service providers
    with signature-based authentication.

    Note: These endpoints are intended for backend integrations and are exempt from standard CSRF protection.
    """

    permission_classes = ()
    serializer_class = catalog_serializers.ServiceProviderSignatureSerializer

    access_declarations = {
        "check_signature": [
            access.custom(
                "Anyone; the request data must be signed with the API secret "
                "code of the service provider it names."
            )
        ],
        # Checked in get_validated_data. Change the two together.
        "set_usage": [
            access.custom(
                "Anyone; the request data must be signed with the API secret "
                "code of the service provider whose offering the reported "
                "resource belongs to."
            )
        ],
    }

    def get_validated_data(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data["data"]
        dry_run = serializer.validated_data["dry_run"]

        if self.action == "set_usage":
            customer = serializer.validated_data["customer"]
            data_serializer = usage_serializers.ComponentUsageCreateSerializer(
                data=data, context={"request": request}
            )
            # The signature proves who the provider is; it may report usage
            # only on resources of its own offerings, dry runs included. The
            # lookups are narrowed first, so that another provider's resource
            # reads as missing rather than being validated and described.
            data_serializer.fields[
                "resource"
            ].queryset = models.Resource.objects.filter(offering__customer=customer)
            data_serializer.fields[
                "plan_period"
            ].queryset = models.ResourcePlanPeriod.objects.filter(
                resource__offering__customer=customer
            )
            data_serializer.is_valid(raise_exception=True)
            validated = data_serializer.validated_data
            plan_period = validated.get("plan_period")
            resource = (
                plan_period.resource if plan_period else validated.get("resource")
            )
            if resource.offering.customer_id != customer.id:
                raise rf_exceptions.PermissionDenied(
                    _(
                        "The resource does not belong to an offering of this service provider."
                    )
                )
            if not dry_run:
                data_serializer.save()

        return serializer.validated_data, dry_run

    @extend_schema(responses={status.HTTP_200_OK: None})
    @action(detail=False, methods=["post"])
    @csrf_exempt
    def check_signature(self, request, *args, **kwargs):
        self.get_validated_data(request)
        return Response(status=status.HTTP_200_OK)

    @extend_schema(responses={status.HTTP_201_CREATED: None})
    @action(detail=False, methods=["post"])
    @csrf_exempt
    def set_usage(self, request, *args, **kwargs):
        self.get_validated_data(request)
        return Response(status=status.HTTP_201_CREATED)


class OfferingFileViewSet(core_views.ActionsViewSet):
    queryset = models.OfferingFile.objects.all().order_by("name")
    filterset_class = catalog_filters.OfferingFileFilter
    filter_backends = [DjangoFilterBackend]
    serializer_class = catalog_serializers.OfferingFileSerializer
    lookup_field = "uuid"
    disabled_actions = ["update", "partial_update"]

    access_declarations = {
        "list": [access.authenticated()],
        "retrieve": [access.authenticated()],
    }

    @access.describes(
        access.custom(
            "Staff, or an owner of the organization of the offering named in "
            "the request."
        )
    )
    def check_create_permissions(request, view, obj=None):
        serializer = view.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = request.user
        offering = serializer.validated_data["offering"]

        if has_staff_access(request) or (
            offering.customer and offering.customer.has_user(user, CustomerRole.OWNER)
        ):
            return

        raise rf_exceptions.PermissionDenied()

    create_permissions = [check_create_permissions]
    destroy_permissions = [structure_permissions.is_owner]


class StatsViewSet(EagerLoadMixin, rf_viewsets.GenericViewSet):
    filter_backends = []
    permission_classes = [rf_permissions.IsAuthenticated, core_permissions.IsSupport]
    serializer_class = EmptySerializer

    def get_queryset(self):
        return models.Resource.objects.none()

    @extend_schema(
        responses=catalog_serializers.MarketplaceCustomerStatsSerializer(many=True),
        description="Return project count per organization.",
    )
    @action(detail=False, methods=["get"])
    def organization_project_count(self, request, *args, **kwargs):
        data = structure_models.Project.available_objects.values(
            "customer__abbreviation", "customer__name", "customer__uuid"
        ).annotate(count=Count("customer__uuid"))
        serializer = catalog_serializers.MarketplaceCustomerStatsSerializer(
            data, many=True
        )
        return Response(status=status.HTTP_200_OK, data=serializer.data)

    @extend_schema(
        description="Return user count per nationality.",
        responses=catalog_serializers.UserNationalityStatsSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def user_nationality(self, request):
        stats = (
            core_models.User.objects.values("nationality")
            .annotate(count=Count("nationality"))
            .order_by("-count")
        )
        serializer = catalog_serializers.UserNationalityStatsSerializer(
            stats, many=True
        )
        return Response(status=status.HTTP_200_OK, data=serializer.data)

    @extend_schema(
        description="Return user count per residence country.",
        responses=catalog_serializers.UserResidenceCountryStatsSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def user_residence_country(self, request):
        stats = (
            core_models.User.objects.values("country_of_residence")
            .annotate(count=Count("country_of_residence"))
            .order_by("-count")
        )
        serializer = catalog_serializers.UserResidenceCountryStatsSerializer(
            stats, many=True
        )
        return Response(status=status.HTTP_200_OK, data=serializer.data)

    @extend_schema(
        description="Return project creation counts grouped by month.",
        responses=catalog_serializers.ProjectCreationTrendSerializer(many=True),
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
        serializer = catalog_serializers.ProjectCreationTrendSerializer(data, many=True)
        return Response(status=status.HTTP_200_OK, data=serializer.data)

    @extend_schema(
        description="Return resource creation counts grouped by month.",
        responses=catalog_serializers.ProjectCreationTrendSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def resource_creation_trend(self, request):
        monthly_counts = (
            models.Resource.objects.annotate(month=TruncMonth("created"))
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
        serializer = catalog_serializers.ProjectCreationTrendSerializer(data, many=True)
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
        responses=catalog_serializers.TopServiceProviderByResourcesSerializer(
            many=True
        ),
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
        serializer = catalog_serializers.TopServiceProviderByResourcesSerializer(
            result, many=True
        )
        return Response(status=status.HTTP_200_OK, data=serializer.data)

    @extend_schema(
        description="Retrieve statistics about the number of offerings, grouped by category and service provider.",
        responses=catalog_serializers.OfferingStatsCounterSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def offerings_counter_stats(self, request):
        excluded_states = (
            OfferingStates.ARCHIVED,
            OfferingStates.DRAFT,
        )
        try:
            offerings_stats = (
                models.Offering.objects.select_related("category", "customer")
                .exclude(state__in=excluded_states)
                .values(
                    category_uuid=F("category__uuid"),
                    category_title=F("category__title"),
                    service_provider_name=F("customer__name"),
                    service_provider_uuid=F("customer__uuid"),
                )
                .annotate(count=Count("uuid", distinct=True))
            )
            serialized_data = catalog_serializers.OfferingStatsCounterSerializer(
                offerings_stats, many=True
            ).data

            return Response(
                serialized_data,
                status=status.HTTP_200_OK,
            )
        except models.Offering.DoesNotExist as e:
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
        responses=catalog_serializers.MarketplaceCustomerStatsSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def organization_resource_count(self, request, *args, **kwargs):
        data = (
            models.Resource.objects.filter(state=ResourceStates.OK)
            .values(
                "project__customer__abbreviation",
                "project__customer__name",
                "project__customer__uuid",
            )
            .annotate(count=Count("project__customer__uuid"))
        )
        serializer = catalog_serializers.MarketplaceCustomerStatsSerializer(
            data, many=True
        )
        return Response(status=status.HTTP_200_OK, data=serializer.data)

    @extend_schema(
        description="Return count of customer members.",
        request=None,
        responses=catalog_serializers.CustomerMemberCountSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def customer_member_count(self, request, *args, **kwargs):
        # Pre-compute customer IDs that have active resources (single query)
        customers_with_resources = set(
            models.Resource.objects.filter(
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
        responses=resources_serializers.ResourcesLimitsSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def resources_limits(self, request, *args, **kwargs):
        data = []
        for resource in (
            models.Resource.objects.filter(state=ResourceStates.OK)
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
        responses=usage_serializers.ComponentUsagesStatsSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def component_usages(self, request, *args, **kwargs):
        now = timezone.now()
        data = (
            models.ComponentUsage.objects.filter(
                billing_period__year=now.year, billing_period__month=now.month
            )
            .values("resource__offering__uuid", "component__type")
            .annotate(usage=Sum("usage"))
        )
        serializer = usage_serializers.ComponentUsagesStatsSerializer(data, many=True)
        return Response(
            self._expand_result_with_information_of_organization_groups(
                serializer.data
            ),
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description="Return component usages per project.",
        responses=usage_serializers.ComponentUsagesPerProjectSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def component_usages_per_project(self, request, *args, **kwargs):
        now = timezone.now()
        data = (
            models.ComponentUsage.objects.filter(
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
        responses=usage_serializers.ComponentUsagesPerMonthStatsSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def component_usages_per_month(self, request, *args, **kwargs):
        start, end = catalog_utils.get_start_and_end_dates_from_request(self.request)
        usages = models.ComponentUsage.objects.filter(
            billing_period__gte=start, billing_period__lte=end
        )

        data = usages.values(
            "resource__offering__uuid",
            "component__type",
            "billing_period__year",
            "billing_period__month",
        ).annotate(usage=Sum("usage"))
        serializer = usage_serializers.ComponentUsagesPerMonthStatsSerializer(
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
            models.Offering.objects.filter(uuid__in=offering_uuids)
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
        responses=catalog_serializers.CountUsersOfServiceProvidersSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def count_users_of_service_providers(self, request, *args, **kwargs):
        result = []
        for sp in models.ServiceProvider.objects.all().prefetch_related(
            "customer__organization_groups"
        ):
            for group in sp.customer.organization_groups.all():
                # Get base user IDs from projects, we filter users by ToS consent for sp offerings
                user_ids = catalog_utils.get_service_provider_user_ids(
                    self.request.user, sp
                )

                sp_offerings = models.Offering.objects.filter(customer=sp.customer)
                if config.ENFORCE_USER_CONSENT_FOR_OFFERINGS:
                    consented_user_ids = (
                        models.UserOfferingConsent.objects.filter(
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
        responses=catalog_serializers.CountProjectsOfServiceProvidersSerializer(
            many=True
        ),
    )
    @action(detail=False, methods=["get"])
    def count_projects_of_service_providers(self, request, *args, **kwargs):
        result = []

        for sp in models.ServiceProvider.objects.all().prefetch_related(
            "customer__organization_groups"
        ):
            for group in sp.customer.organization_groups.all():
                data = {
                    "count": catalog_utils.get_service_provider_project_ids(sp).count(),
                    "customer_organization_group_uuid": group.uuid.hex,
                    "customer_organization_group_name": group.name,
                }
                data.update(self._get_service_provider_info(sp))
                result.append(data)
        return Response(result, status=status.HTTP_200_OK)

    @extend_schema(
        description="Count projects of service providers grouped by OECD.",
        responses=catalog_serializers.CountProjectsOfServiceProvidersGroupedByOecdSerializer(
            many=True
        ),
    )
    @action(detail=False, methods=["get"])
    def count_projects_of_service_providers_grouped_by_oecd(
        self, request, *args, **kwargs
    ):
        result = []

        for sp in models.ServiceProvider.objects.all().prefetch_related(
            "customer__organization_groups"
        ):
            for group in sp.customer.organization_groups.all():
                project_ids = catalog_utils.get_service_provider_project_ids(sp)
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
                models.ComponentUsage.objects.filter(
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
        responses=usage_serializers.ProjectsUsagesGroupedByOecdSerializer,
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
        responses=usage_serializers.ProjectsUsagesGroupedByIndustryFlagSerializer,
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
        responses=catalog_serializers.UserAuthMethodCountSerializer(many=True),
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
        responses=catalog_serializers.UserIdentitySourceCountSerializer(many=True),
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
        responses=catalog_serializers.UserOrganizationCountSerializer(many=True),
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
        responses=catalog_serializers.UserAffiliationCountSerializer(many=True),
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
        responses=catalog_serializers.UserAffiliationDetailSerializer(many=True),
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
        serializer = catalog_serializers.UserAffiliationDetailSerializer(
            page, many=True
        )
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
        responses=catalog_serializers.UserOrganizationTypeCountSerializer(many=True),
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
        responses=catalog_serializers.UserJobTitleCountSerializer(many=True),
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
        responses=resources_serializers.ResourceProvisioningStatsSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def resource_provisioning_stats(self, request, *args, **kwargs):
        try:
            last_minutes = int(request.query_params.get("last_minutes", 60))
        except ValueError:
            raise rf_exceptions.ValidationError("last_minutes must be an integer.")
        cutoff = timezone.now() - datetime.timedelta(minutes=last_minutes)

        # Get completed orders in the time window
        completed_orders = models.Order.objects.filter(
            type=OrderTypes.CREATE,
            state__in=(OrderStates.DONE, OrderStates.ERRED),
            completed_at__gte=cutoff,
        ).select_related("offering", "offering__customer")

        # Get in-progress orders (no time filter, or maybe apply cutoff to created?)
        # For "in progress count", we usually want current snapshot.
        in_progress_orders = models.Order.objects.filter(
            type=OrderTypes.CREATE,
            state__in=models.OrderStates.PENDING_STATES,
        ).select_related("offering", "offering__customer")

        stats = {}

        # Process completed orders
        completed_order_ids = [order.id for order in completed_orders]
        order_ct = ContentType.objects.get_for_model(models.Order)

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

        serializer = resources_serializers.ResourceProvisioningStatsSerializer(
            results, many=True
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    def _projects_limits_grouped_by_field(self, field_name):
        results = {}

        # Single query: join Resource → Project to avoid consecutive DB queries
        resources = (
            models.Resource.objects.filter(state=ResourceStates.OK)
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
        responses=catalog_serializers.ProjectsLimitsGroupedByOecdSerializer,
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
        responses=catalog_serializers.ProjectsLimitsGroupedByIndustryFlagSerializer,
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
        responses=catalog_serializers.OfferingCostSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def total_cost_of_active_resources_per_offering(self, request, *args, **kwargs):
        start, end = catalog_utils.get_start_and_end_dates_from_request(self.request)
        queryset = hooks.get_total_cost_of_active_resources_per_offering(start, end)

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = catalog_serializers.OfferingCostSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = catalog_serializers.OfferingCostSerializer(queryset, many=True)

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
        responses=catalog_serializers.CountUniqueUsersConnectedWithActiveResourcesOfServiceProviderSerializer(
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
        return models.Resource.objects.filter(
            state__in=(
                ResourceStates.OK,
                ResourceStates.UPDATING,
                ResourceStates.TERMINATING,
            )
        )

    @extend_schema(
        description="Count active resources grouped by offering.",
        responses=catalog_serializers.OfferingStatsSerializer(many=True),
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
            serializer = catalog_serializers.OfferingStatsSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = catalog_serializers.OfferingStatsSerializer(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(
        responses=catalog_serializers.OfferingCountryStatsSerializer(many=True),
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
            catalog_serializers.OfferingCountryStatsSerializer(result, many=True).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        responses=catalog_serializers.CountStatsSerializer(many=True),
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

        serialized_results = catalog_serializers.CountStatsSerializer(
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
        responses=catalog_serializers.CustomerOecdCodeStatsSerializer(many=True),
        description="Count projects grouped by provider and OECD code",
    )
    @action(detail=False, methods=["get"])
    def count_projects_grouped_by_provider_and_oecd(self, request, *args, **kwargs):
        result = self._get_count_projects_with_active_resources_grouped_by_provider_and_field(
            "oecd_fos_2007_code"
        )
        result = self._expand_result_with_oecd_name(result)
        return Response(
            catalog_serializers.CustomerOecdCodeStatsSerializer(result, many=True).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        responses=catalog_serializers.CustomerIndustryFlagStatsSerializer(many=True),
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
            catalog_serializers.CustomerIndustryFlagStatsSerializer(
                result, many=True
            ).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description="Return summary statistics for offering costs.",
        responses=catalog_serializers.OfferingCostsSummarySerializer,
    )
    @action(detail=False, methods=["get"])
    def offering_costs_summary(self, request, *args, **kwargs):
        """Return aggregated offering costs summary."""

        # Aggregate cost data directly in the database
        result = (
            models.Resource.objects.filter(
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
            catalog_serializers.OfferingCostsSummarySerializer(data).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description="Return summary statistics for resource geographic distribution.",
        responses=resources_serializers.ResourcesGeographySummarySerializer,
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
            resources_serializers.ResourcesGeographySummarySerializer(data).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description="Return summary statistics for customer members.",
        responses=catalog_serializers.CustomerMemberSummarySerializer,
    )
    @action(detail=False, methods=["get"])
    def customer_member_summary(self, request, *args, **kwargs):
        """Return aggregated customer member summary."""
        # Pre-compute customer IDs that have active resources
        customers_with_resources = set(
            models.Resource.objects.filter(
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
            catalog_serializers.CustomerMemberSummarySerializer(data).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description="Return summary statistics for project classification.",
        responses=catalog_serializers.ProjectClassificationSummarySerializer,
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
            catalog_serializers.ProjectClassificationSummarySerializer(data).data,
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
        responses=usage_serializers.ResourceMissingUsageSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def resources_missing_usage(self, request, *args, **kwargs):
        """Return usage-based resources with no usage reported for the billing period."""
        from django.db.models import Max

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
            models.Resource.objects.filter(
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

        queryset = usage_serializers.ResourceMissingUsageSerializer.eager_load(queryset)

        page = self.paginate_queryset(queryset)

        serializer = usage_serializers.ResourceMissingUsageSerializer(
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
        responses=orders_serializers.OrderStatsResponseSerializer,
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
        queryset = models.Order.objects.filter(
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

        serializer = orders_serializers.OrderStatsResponseSerializer(result)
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
        responses=catalog_serializers.ProviderResourceStatsSerializer,
    )
    @action(detail=False, methods=["get"])
    def provider_resources(self, request, *args, **kwargs):
        """Return resource statistics for a service provider."""
        from dateutil.relativedelta import relativedelta

        provider_uuid = request.query_params.get("provider_uuid")
        if not provider_uuid:
            raise rf_exceptions.ValidationError("provider_uuid is required")

        # Get provider
        try:
            provider = models.ServiceProvider.objects.get(uuid=provider_uuid)
        except models.ServiceProvider.DoesNotExist:
            raise rf_exceptions.NotFound("Service provider not found")

        # Base queryset for provider's resources
        queryset = models.Resource.objects.filter(offering__customer=provider.customer)

        # Total and by state
        total = queryset.exclude(state=ResourceStates.TERMINATED).count()
        state_names = dict(models.Resource.States.CHOICES)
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

        serializer = catalog_serializers.ProviderResourceStatsSerializer(result)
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
        responses=catalog_serializers.ProviderCustomerStatsSerializer,
    )
    @action(detail=False, methods=["get"])
    def provider_customers(self, request, *args, **kwargs):
        """Return customer statistics for a service provider."""
        from dateutil.relativedelta import relativedelta

        provider_uuid = request.query_params.get("provider_uuid")
        if not provider_uuid:
            raise rf_exceptions.ValidationError("provider_uuid is required")

        # Get provider
        try:
            provider = models.ServiceProvider.objects.get(uuid=provider_uuid)
        except models.ServiceProvider.DoesNotExist:
            raise rf_exceptions.NotFound("Service provider not found")

        # Get distinct customers with active resources
        active_resources = models.Resource.objects.filter(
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

        serializer = catalog_serializers.ProviderCustomerStatsSerializer(result)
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
        responses=catalog_serializers.ProviderOfferingStatsSerializer,
    )
    @action(detail=False, methods=["get"])
    def provider_offerings(self, request, *args, **kwargs):
        """Return offering performance statistics for a service provider."""
        from dateutil.relativedelta import relativedelta

        provider_uuid = request.query_params.get("provider_uuid")
        if not provider_uuid:
            raise rf_exceptions.ValidationError("provider_uuid is required")

        # Get provider
        try:
            provider = models.ServiceProvider.objects.get(uuid=provider_uuid)
        except models.ServiceProvider.DoesNotExist:
            raise rf_exceptions.NotFound("Service provider not found")

        # Get all active/paused offerings for the provider
        offerings = models.Offering.objects.filter(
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
            resources = models.Resource.objects.filter(offering=offering)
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
                    models.Resource.objects.filter(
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
        serializer = catalog_serializers.ProviderOfferingStatsSerializer(result)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        description="Return component usages grouped by project members' organization type.",
        responses=usage_serializers.ResourceUsageByOrgTypeSerializer(many=True),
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

        serializer = usage_serializers.ResourceUsageByOrgTypeSerializer(
            results, many=True
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        description="Return resource usage statistics grouped by customer.",
        responses=usage_serializers.ResourceUsageByCustomerSerializer(many=True),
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
            models.ComponentUsage.objects.filter(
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
            models.Resource.objects.filter(state=ResourceStates.OK)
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

        serializer = usage_serializers.ResourceUsageByCustomerSerializer(
            result, many=True
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        description="Return resource usage grouped by creator's affiliation.",
        responses=usage_serializers.ResourceUsageByAffiliationSerializer(many=True),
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

        serializer = usage_serializers.ResourceUsageByAffiliationSerializer(
            results, many=True
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        description="Return aggregated usage trends per month.",
        responses=usage_serializers.AggregatedUsageTrendSerializer(many=True),
    )
    @action(detail=False, methods=["get"])
    def aggregated_usage_trends(self, request, *args, **kwargs):
        """
        Aggregate component usages by year/month for trends reporting.
        Returns total usage, resource count, and component count per period.
        """
        usages = (
            models.ComponentUsage.objects.values(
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

        serializer = usage_serializers.AggregatedUsageTrendSerializer(result, many=True)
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
        responses={
            200: catalog_serializers.OpenStackInstanceReportSerializer(many=True)
        },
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
        serializer = catalog_serializers.OpenStackInstanceReportSerializer(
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
            200: catalog_serializers.OpenStackInstanceAggregateSerializer(many=True)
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
        serializer = catalog_serializers.OpenStackInstanceAggregateSerializer(
            data, many=True
        )
        return Response(serializer.data, status=status.HTTP_200_OK)


@extend_schema_view(
    list=extend_schema(
        summary="List sections",
        description="Returns a paginated list of all sections. Sections are used to group attributes within a category. Filter by category (URL or UUID).",
    ),
    retrieve=extend_schema(
        summary="Retrieve a section",
        description="Returns the details of a specific section, identified by its key.",
    ),
    create=extend_schema(
        summary="Create a section",
        description="Creates a new section within a category. The key is generated from the category and section titles when omitted, and cannot be changed afterwards. Requires staff permissions.",
        request=catalog_serializers.SectionCreateSerializer,
        responses={201: catalog_serializers.SectionSerializer},
    ),
    update=extend_schema(
        summary="Update a section",
        description="Updates an existing section. Requires staff permissions.",
    ),
    partial_update=extend_schema(
        summary="Partially update a section",
        description="Partially updates an existing section. Requires staff permissions.",
    ),
    destroy=extend_schema(
        summary="Delete a section",
        description="Deletes a section. Requires staff permissions.",
    ),
)
class SectionViewSet(rf_viewsets.ModelViewSet):
    """
    Manage sections for marketplace categories.

    Sections are used to organize attributes into logical groups within a category's
    offering configuration form. This endpoint is primarily for administrative purposes
    and requires staff permissions for modification.
    """

    queryset = models.Section.objects.all().select_related("category").order_by("title")
    lookup_field = "key"
    serializer_class = catalog_serializers.SectionSerializer
    filterset_class = catalog_filters.SectionFilter
    filter_backends = (DjangoFilterBackend,)
    permission_classes = [rf_permissions.IsAuthenticated, core_permissions.IsStaff]

    def get_serializer_class(self):
        if self.action == "create":
            return catalog_serializers.SectionCreateSerializer
        return super().get_serializer_class()


@extend_schema_view(
    list=extend_schema(
        summary="List attributes",
        description="Returns a paginated list of all attributes. Attributes define form fields within section. Filter by section (URL).",
    ),
    retrieve=extend_schema(
        summary="Retrieve an attribute",
        description="Returns the details of a specific attribute, identified by its UUID.",
    ),
    create=extend_schema(
        summary="Create an attribute",
        description="Creates a new attribute within a section, optionally with its options. The key is generated from the section key and title when omitted, and cannot be changed afterwards. Requires staff permissions.",
        request=catalog_serializers.AttributeCreateSerializer,
        responses={201: catalog_serializers.AttributeSerializer},
    ),
    update=extend_schema(
        summary="Update an attribute",
        description="Updates an existing attribute. When options are given, they replace the current ones: options are matched by key, new ones are created and missing ones deleted. Switching to a type without options deletes them. Requires staff permissions.",
    ),
    partial_update=extend_schema(
        summary="Partially update an attribute",
        description="Partially updates an existing attribute. When options are given, they replace the current ones: options are matched by key, new ones are created and missing ones deleted. Switching to a type without options deletes them. Requires staff permissions.",
    ),
    destroy=extend_schema(
        summary="Delete an attribute",
        description="Deletes an attribute. Requires staff permissions.",
    ),
)
class AttributeViewSet(rf_viewsets.ModelViewSet):
    """
    Manage attributes for marketplace sections.

    Attributes define form fields (string, integer, choice, etc.) within a section.
    This endpoint is primarily for administrative purposes and requires staff
    permissions for modification.
    """

    queryset = (
        models.Attribute.objects.all()
        .select_related("section")
        .prefetch_related("options")
        .order_by("title")
    )
    lookup_field = "uuid"
    serializer_class = catalog_serializers.AttributeSerializer
    filterset_class = catalog_filters.AttributeFilter
    filter_backends = (DjangoFilterBackend,)
    permission_classes = [rf_permissions.IsAuthenticated, core_permissions.IsStaff]

    def get_serializer_class(self):
        if self.action == "create":
            return catalog_serializers.AttributeCreateSerializer
        return super().get_serializer_class()


@extend_schema_view(
    list=extend_schema(
        summary="List attribute options",
        description="Returns a paginated list of options for choice-type attributes. Filter by attribute (URL). Default option is determined by attribute.default.",
    ),
    retrieve=extend_schema(
        summary="Retrieve an attribute option",
        description="Returns the details of a specific attribute option.",
    ),
    create=extend_schema(
        summary="Create an attribute option",
        description="Creates a new option for a choice or list attribute. Requires staff permissions.",
    ),
    update=extend_schema(
        summary="Update an attribute option",
        description="Updates an existing attribute option. Requires staff permissions.",
    ),
    partial_update=extend_schema(
        summary="Partially update an attribute option",
        description="Partially updates an existing attribute option. To set the default option, PATCH the attribute with default=<option_key>. Requires staff permissions.",
    ),
    destroy=extend_schema(
        summary="Delete an attribute option",
        description="Deletes an attribute option. Requires staff permissions.",
    ),
)
class AttributeOptionViewSet(rf_viewsets.ModelViewSet):
    """
    Manage options for choice-type attributes.

    Options can only be added to attributes of type 'choice'. The default
    option is stored in attribute.default. Use PATCH on the attribute to set
    the default option key.
    Requires staff permissions for modification.
    """

    queryset = models.AttributeOption.objects.all().order_by("title")
    lookup_field = "uuid"
    serializer_class = catalog_serializers.AttributeOptionSerializer
    filterset_class = catalog_filters.AttributeOptionFilter
    filter_backends = (DjangoFilterBackend,)
    permission_classes = [rf_permissions.IsAuthenticated, core_permissions.IsStaff]


@extend_schema_view(
    list=extend_schema(
        summary="List category help articles",
        description="Returns a paginated list of all help articles associated with marketplace categories.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a category help article",
        description="Returns the details of a specific help article, identified by its ID.",
    ),
    create=extend_schema(
        summary="Create a category help article",
        description="Creates a new help article and associates it with one or more categories. Requires staff permissions.",
    ),
    update=extend_schema(
        summary="Update a category help article",
        description="Updates an existing help article. Requires staff permissions.",
    ),
    partial_update=extend_schema(
        summary="Partially update a category help article",
        description="Partially updates an existing help article. Requires staff permissions.",
    ),
    destroy=extend_schema(
        summary="Delete a category help article",
        description="Deletes a help article. Requires staff permissions.",
    ),
)
class CategoryHelpArticleViewSet(rf_viewsets.ModelViewSet):
    """
    Manage help articles for marketplace categories.

    Help articles provide links to documentation or support resources related to a category.
    These are displayed on the offering details page to assist users. This endpoint is
    primarily for administrative purposes and requires staff permissions for modification.
    """

    queryset = models.CategoryHelpArticle.objects.all().order_by("title")
    serializer_class = catalog_serializers.CategoryHelpArticlesSerializer
    filter_backends = (DjangoFilterBackend,)
    permission_classes = [rf_permissions.IsAuthenticated, core_permissions.IsStaff]


@extend_schema_view(
    list=extend_schema(
        summary="List category components",
        description="Returns a paginated list of all components defined at the category level. These act as templates for components in offerings.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a category component",
        description="Returns the details of a specific category component, identified by its ID.",
    ),
    create=extend_schema(
        summary="Create a category component",
        description="Creates a new component for a category. Requires staff permissions.",
    ),
    update=extend_schema(
        summary="Update a category component",
        description="Updates an existing category component. Requires staff permissions.",
    ),
    partial_update=extend_schema(
        summary="Partially update a category component",
        description="Partially updates an existing category component. Requires staff permissions.",
    ),
    destroy=extend_schema(
        summary="Delete a category component",
        description="Deletes a category component. Requires staff permissions.",
    ),
)
class CategoryComponentViewSet(rf_viewsets.ModelViewSet):
    """
    Manage components for marketplace categories.

    Category components define the measurable units (e.g., CPU, RAM, storage) that can be
    included in offerings within a specific category. They serve as templates and are used
    for aggregated usage reporting. This endpoint is primarily for administrative purposes
    and requires staff permissions for modification.
    """

    queryset = models.CategoryComponent.objects.all().order_by("name")
    serializer_class = catalog_serializers.CategoryComponentsSerializer
    filter_backends = (DjangoFilterBackend,)
    permission_classes = [rf_permissions.IsAuthenticated, core_permissions.IsStaff]


class GlobalCategoriesViewSet(views.APIView):
    # get counts what filter_for_service_consumer and filter_queryset_by_user_ip
    # leave. Change the two together.
    access_declarations = {
        "get": [
            access.custom(
                "Any signed-in user. It counts the resources the caller may see "
                "as a consumer: " + resources_filters.CONSUMER_ACCESS_VISIBILITY
            )
        ],
    }

    @extend_schema(
        summary="Get resource counts by category",
        description="""
        Returns a dictionary mapping marketplace category UUIDs to the count of active (non-terminated)
        resources the current user has access to within that category. This is primarily used for UI
        dashboards or sidebars to display the number of resources in each category filter.

        The counts can be further filtered by providing a `project_uuid` or `customer_uuid`.
        """,
        parameters=[
            OpenApiParameter(
                name="project_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter counts by resources within a specific project.",
                extensions={"x-waldur-operation-id": "projects_retrieve"},
            ),
            OpenApiParameter(
                name="customer_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter counts by resources within a specific customer.",
                extensions={"x-waldur-operation-id": "customers_retrieve"},
            ),
        ],
        responses={200: OpenApiTypes.OBJECT},
        examples=[
            OpenApiExample(
                name="Example of Category Resource Counts",
                summary="A dictionary of category UUIDs and their corresponding resource counts.",
                description="The keys are the UUIDs of the categories (in hex format), and the values are the number of non-terminated resources the user can see in that category.",
                value={
                    "a1b2c3d4e5f678901234567890abcdef": 5,
                    "b2c3d4e5f678901234567890abcdef12": 2,
                    "c3d4e5f678901234567890abcdef1234": 10,
                },
            )
        ],
    )
    def get(self, request):
        # We need to reset ordering to avoid extra GROUP BY created field.
        qs: ResourceQuerySet = models.Resource.objects.all()
        resources = (
            qs.order_by()
            .filter_for_service_consumer(request.user)
            .exclude(state=ResourceStates.TERMINATED)
        )

        project_uuid = request.query_params.get("project_uuid")
        customer_uuid = request.query_params.get("customer_uuid")

        if project_uuid:
            resources = resources.filter(project__uuid=project_uuid)

        if customer_uuid:
            resources = resources.filter(project__customer__uuid=customer_uuid)

        resources = filter_queryset_by_user_ip(resources, request)

        qs = resources.values("offering__category__uuid").annotate(count=Count("*"))
        return Response(
            {row["offering__category__uuid"].hex: row["count"] for row in qs}
        )


@extend_schema_view(
    list=extend_schema(
        summary="List Terms of Service configurations",
        description="Returns a paginated list of Terms of Service configurations for offerings. Visibility depends on user permissions: staff/support see all; service providers see their own; regular users see ToS for offerings they have consented to or shared offerings.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a Terms of Service configuration",
        description="Returns the details of a specific Terms of Service configuration.",
    ),
    create=extend_schema(
        summary="Create a Terms of Service configuration",
        description="Creates a new Terms of Service configuration for an offering. Only one active ToS configuration is allowed per offering: creating an active one deactivates the currently active one.",
        examples=[
            OpenApiExample(
                "Create a new active ToS for an offering",
                value={
                    "offering": "http://testserver/api/marketplace-provider-offerings/a1b2c3d4-e5f6-7890-1234-567890abcdef/",
                    "terms_of_service": "<h1>New Terms</h1><p>Users must agree to these terms...</p>",
                    "version": "2.0",
                    "is_active": True,
                    "requires_reconsent": True,
                },
            )
        ],
    ),
    update=extend_schema(
        summary="Update a Terms of Service configuration",
        description="Updates an existing Terms of Service configuration. Note that some fields like `version` and `requires_reconsent` are protected and cannot be changed after creation. Activating a configuration deactivates the offering's currently active one.",
    ),
    partial_update=extend_schema(
        summary="Partially update a Terms of Service configuration",
        description="Partially updates an existing Terms of Service configuration. Activating a configuration deactivates the offering's currently active one.",
    ),
    destroy=extend_schema(
        summary="Delete a Terms of Service configuration",
        description="Deletes a Terms of Service configuration. This is a hard delete and should be used with caution.",
    ),
)
class ProviderOfferingToSManagementViewset(core_views.ActionsViewSet):
    """
    Manage Terms of Service (ToS) configurations for marketplace offerings.

    This viewset allows service providers to define and manage the Terms of Service
    that users must accept before consuming an offering. It supports versioning,
    activation, and requiring users to re-consent when terms are updated.
    """

    queryset = models.OfferingTermsOfService.objects.all()
    serializer_class = catalog_serializers.OfferingTermsOfServiceSerializer
    create_serializer_class = catalog_serializers.OfferingTermsOfServiceCreateSerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = catalog_filters.OfferingTermsOfServiceFilter

    @access.shows(
        "Terms of service of offerings of organizations where the caller holds "
        "a role and of offerings they hold an active consent to, and the active "
        "terms of shared offerings. Staff and support see all."
    )
    def get_queryset(self):
        """Filter queryset based on user permissions."""
        user = self.request.user
        if user.is_staff or user.is_support:
            return self.queryset
        consented_offerings = models.UserOfferingConsent.objects.filter(
            user=user, revocation_date__isnull=True
        ).values_list("offering_id", flat=True)
        customers = get_connected_customers(user)
        return self.queryset.filter(
            Q(offering__customer__in=customers)
            | Q(offering__id__in=consented_offerings)
            | Q(is_active=True, offering__shared=True)
        )

    @access.describes(
        access.custom(
            f"Staff, or who holds {PermissionEnum.UPDATE_OFFERING.value} on the "
            "offering named in the request or on its organization."
        )
    )
    def check_create_permissions(request, view, obj=None):
        serializer = view.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        offering = serializer.validated_data.get("offering")
        if not offering:
            raise PermissionDenied()
        if has_permission(
            request, PermissionEnum.UPDATE_OFFERING, offering
        ) or has_permission(request, PermissionEnum.UPDATE_OFFERING, offering.customer):
            return
        raise PermissionDenied()

    create_permissions = [check_create_permissions]
    update_permissions = partial_update_permissions = destroy_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["offering.customer"],
        )
    ]


@extend_schema_view(
    list=extend_schema(
        summary="List user offering consents",
        description="Returns a paginated list of Terms of Service consents for the current user. Staff and support users can see all consents.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a user offering consent",
        description="Returns the details of a specific consent record.",
    ),
    create=extend_schema(
        summary="Grant consent to an offering's Terms of Service",
        description="Creates a consent record for the current user and a specific offering. This indicates that the user has accepted the active Terms of Service for that offering. If a consent already exists (even if revoked), it will be reactivated and updated with the current ToS version.",
        examples=[
            OpenApiExample(
                "Grant consent to an offering",
                value={"offering": "a1b2c3d4-e5f6-7890-1234-567890abcdef"},
            )
        ],
    ),
)
class UserOfferingConsentViewSet(core_views.ActionsViewSet):
    """
    Manage user consent to Terms of Service for offerings.

    Provides endpoints for:
    - Granting consent to an offering's active Terms of Service.
    - Revoking previously granted consent.
    - Listing and filtering consent records for a user or offering.

    This is a critical component for ensuring compliance and tracking user agreements.
    """

    queryset = models.UserOfferingConsent.objects.all()
    serializer_class = catalog_serializers.UserOfferingConsentSerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = catalog_filters.UserOfferingConsentFilter

    @access.shows("The caller's own consents. Staff and support see all.")
    def get_queryset(self):
        """Filter queryset based on user permissions."""
        queryset = self.queryset.select_related(
            "user",
            "offering",
            "offering__user_attribute_config",
        ).prefetch_related("offering__terms_of_service_configs")
        user = self.request.user
        if user.is_staff or user.is_support:
            return queryset

        return queryset.filter(user=user)

    create_serializer_class = catalog_serializers.UserOfferingConsentCreateSerializer

    access_declarations = {"create": [catalog_serializers.CONSENT_CREATE_ACCESS]}
    # A consent is given with create and withdrawn with revoke. Rewriting its
    # version would sidestep re-consent, and deleting it would erase the
    # record.
    disabled_actions = ["update", "partial_update", "destroy"]

    @access.describes(
        access.any_of(access.staff(), access.owned("The consent's user.")),
        needs_object=True,
    )
    @staticmethod
    def is_consent_user_or_staff(request, view, obj=None):
        if obj is not None and not (
            has_staff_access(request) or obj.user == request.user
        ):
            raise PermissionDenied("You don't have permission to revoke this consent.")

    revoke_permissions = [is_consent_user_or_staff]

    @extend_schema(
        summary="Revoke consent to Terms of Service",
        description="Revokes a user's consent to the Terms of Service for an offering. The consent record is marked with a revocation date, and the user may lose access to related resources if consent is required.",
        request=None,
        responses={
            status.HTTP_200_OK: catalog_serializers.UserOfferingConsentSerializer
        },
    )
    @action(detail=True, methods=["post"])
    def revoke(self, request, uuid=None):
        """Revoke consent to Terms of Service."""
        consent = self.get_object()
        consent.revoke()
        serializer = self.get_serializer(consent)
        return Response(serializer.data, status=status.HTTP_200_OK)


class ArticleCodeUpdateViewSet(rf_viewsets.GenericViewSet):
    permission_classes = [rf_permissions.IsAuthenticated, core_permissions.IsStaff]
    serializer_class = catalog_serializers.ArticleCodeUpdatePreviewSerializer
    queryset = models.OfferingComponent.objects.none()

    def _get_filtered_components(self, validated_data):
        qs = models.OfferingComponent.objects.filter(
            article_code__contains=validated_data["search"]
        ).select_related("offering", "offering__customer", "offering__category")

        if "offering_category_uuid" in validated_data:
            qs = qs.filter(
                offering__category__uuid=validated_data["offering_category_uuid"]
            )
        if "offering_customer_uuid" in validated_data:
            qs = qs.filter(
                offering__customer__uuid=validated_data["offering_customer_uuid"]
            )
        if "offering_state" in validated_data:
            qs = qs.filter(offering__state=validated_data["offering_state"])
        if "offering_name" in validated_data:
            qs = qs.filter(offering__name__icontains=validated_data["offering_name"])
        return qs

    @extend_schema(
        summary="Preview article code replacements",
        responses={
            200: catalog_serializers.ArticleCodeUpdatePreviewItemSerializer(many=True)
        },
    )
    @action(detail=False, methods=["post"])
    def preview(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        components = self._get_filtered_components(serializer.validated_data)
        search = serializer.validated_data["search"]
        replace = serializer.validated_data.get("replace", "")

        items = []
        for comp in components:
            new_code = comp.article_code.replace(search, replace)
            if len(new_code) > 30:
                continue  # Skip components where replacement exceeds max length
            items.append(
                {
                    "component_uuid": comp.uuid,
                    "component_type": comp.type,
                    "component_name": comp.name,
                    "offering_uuid": comp.offering.uuid,
                    "offering_name": comp.offering.name,
                    "offering_customer_name": comp.offering.customer.name,
                    "old_article_code": comp.article_code,
                    "new_article_code": new_code,
                }
            )
        response_serializer = (
            catalog_serializers.ArticleCodeUpdatePreviewItemSerializer(items, many=True)
        )
        return Response(response_serializer.data)

    @extend_schema(
        summary="Apply article code replacements",
        request=catalog_serializers.ArticleCodeUpdateApplySerializer,
        responses={200: catalog_serializers.ArticleCodeUpdateApplyResponseSerializer},
    )
    @action(detail=False, methods=["post"])
    def apply(self, request):
        serializer = catalog_serializers.ArticleCodeUpdateApplySerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        search = serializer.validated_data["search"]
        replace = serializer.validated_data.get("replace", "")
        component_uuids = serializer.validated_data["component_uuids"]

        with transaction.atomic():
            components = list(
                models.OfferingComponent.objects.select_for_update().filter(
                    uuid__in=component_uuids, article_code__contains=search
                )
            )
            if len(components) != len(component_uuids):
                raise ValidationError(
                    _(
                        "Some components no longer match the search string. "
                        "Please refresh the preview."
                    )
                )
            for comp in components:
                new_code = comp.article_code.replace(search, replace)
                if len(new_code) > 30:
                    raise ValidationError(
                        _(
                            "Replacement would exceed maximum article code length "
                            "for component '%(name)s' (%(type)s)."
                        )
                        % {"name": comp.name, "type": comp.type}
                    )
                comp.article_code = new_code
            models.OfferingComponent.objects.bulk_update(components, ["article_code"])

        return Response({"updated_count": len(components)})
