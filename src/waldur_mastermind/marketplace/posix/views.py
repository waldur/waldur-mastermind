import logging

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import (
    Count,
    F,
    Q,
)
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema,
)
from rest_framework import exceptions as rf_exceptions
from rest_framework import status
from rest_framework import viewsets as rf_viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from waldur_core.core import access
from waldur_core.core import utils as core_utils
from waldur_core.core import views as core_views
from waldur_core.core.permissions import has_support_access
from waldur_core.core.renderers import PlainTextRenderer
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.utils import (
    get_scope_ids,
    permission_factory,
)
from waldur_core.structure import models as structure_models
from waldur_core.structure import permissions as structure_permissions
from waldur_core.structure.managers import (
    get_connected_customers,
    get_connected_projects,
)
from waldur_mastermind.marketplace import signals as marketplace_signals
from waldur_mastermind.marketplace.accounts import provider_accounts
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.catalog.permissions import OFFERING_SEEN_ACCESS
from waldur_mastermind.marketplace.posix import filters as posix_filters
from waldur_mastermind.marketplace.posix import glauth as posix_glauth
from waldur_mastermind.marketplace.posix import models as posix_models
from waldur_mastermind.marketplace.posix import serializers as posix_serializers
from waldur_mastermind.marketplace.resources import models as resources_models

from . import ids as posix_ids
from . import maintenance as posix_maintenance
from . import project_groups

# Where an offering's provider-side settings may be administered from
# (OFFERING_ADMIN_SOURCES, which can_see_secret_options reads), reached from
# one of its resources.
RESOURCE_OFFERING_ADMIN_SOURCES = [
    "offering" if source == "*" else f"offering.{source}"
    for source in catalog_utils.OFFERING_ADMIN_SOURCES
]


logger = logging.getLogger(__name__)


def posix_id_pool_is_offering_scoped(pool: posix_models.PosixIdPool):
    if pool.offering_id is None:
        raise rf_exceptions.ValidationError(
            _(
                "Re-pointing applies to an offering-level override pool; a "
                "provider pool is already the default for its offerings."
            )
        )


def posix_id_pool_has_no_active_identities(pool: posix_models.PosixIdPool):
    if pool.identities.filter(released_at__isnull=True).exists():
        raise rf_exceptions.ValidationError(
            _("Pool with active identities cannot be deleted.")
        )


class PosixIdPoolViewSet(core_views.ActionsViewSet):
    """Manage POSIX UID/GID pools of a service provider.

    Each provider has one default pool; an offering may carry an override pool.
    A pool reserves a UID range and a GID range and is the sole UID/GID
    allocation mechanism for offering users, robot accounts and groups.
    """

    queryset = (
        posix_models.PosixIdPool.objects.all()
        .order_by("id")
        .select_related("service_provider__customer", "offering__customer")
    )
    serializer_class = posix_serializers.PosixIdPoolSerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = posix_filters.PosixIdPoolFilter

    # Create permission checks happen in the serializer (the scope object is
    # only known after validation). GenericRoleFilter cannot span the two scope
    # paths, hence manual queryset scoping below.
    update_permissions = partial_update_permissions = destroy_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_POSIX_ID_POOL,
            ["customer", "customer.serviceprovider"],
        )
    ]
    destroy_validators = [posix_id_pool_has_no_active_identities]

    access_declarations = {"create": [posix_serializers.CREATES_POSIX_ID_POOL]}
    # Read actions that look the pool up as retrieve does.
    access_filtered_actions = ("stats",)

    @access.shows(
        "Pools of service providers, and of offerings, of organizations where "
        "the caller holds a role. Staff and support see all."
    )
    def get_queryset(self):
        # Annotate the per-namespace active-identity counts so the list can
        # render utilization without an N+1 stats query per row.
        queryset = (
            super()
            .get_queryset()
            .annotate(
                uid_used=Count(
                    "identities",
                    filter=Q(
                        identities__released_at__isnull=True,
                        identities__uid__isnull=False,
                    ),
                    distinct=True,
                ),
                # A GID counts against the range it lies in: project groups
                # against the group GID range when the pool has one.
                gid_used=Count(
                    "identities",
                    filter=Q(
                        identities__released_at__isnull=True,
                        identities__gid__gte=F("min_gid"),
                        identities__gid__lte=F("max_gid"),
                    ),
                    distinct=True,
                ),
                group_gid_used=Count(
                    "identities",
                    filter=Q(
                        identities__released_at__isnull=True,
                        identities__gid__gte=F("min_group_gid"),
                        identities__gid__lte=F("max_group_gid"),
                    ),
                    distinct=True,
                ),
            )
        )
        current_user = self.request.user
        if current_user.is_staff or current_user.is_support:
            return queryset

        customers = get_connected_customers(current_user)
        return queryset.filter(
            Q(service_provider__customer__in=customers)
            | Q(offering__customer__in=customers)
        )

    @extend_schema(
        summary="Pool utilization statistics",
        responses={200: posix_serializers.PosixIdPoolStatsSerializer},
    )
    @action(detail=True, methods=["get"])
    def stats(self, request, uuid=None):
        pool = self.get_object()
        serializer = posix_serializers.PosixIdPoolStatsSerializer(
            posix_ids.get_pool_stats(pool)
        )
        return Response(serializer.data)

    @extend_schema(
        summary="Preview re-pointing existing accounts onto this pool",
        description=(
            "Adding an override pool to an offering that already has accounts "
            "changes nothing by itself: accounts created afterwards draw from "
            "the override pool, while existing ones keep the values they were "
            "given by the previously resolved pool. This action reports which "
            "offering users would change and from which value to which, without "
            "writing anything. Offering-level pools only."
        ),
        responses={200: posix_serializers.PosixIdPoolRepointSerializer},
    )
    @action(detail=True, methods=["get"])
    def repoint_preview(self, request, uuid=None):
        pool = self.get_object()
        return Response(
            posix_serializers.PosixIdPoolRepointSerializer(
                posix_maintenance.plan_repoint(pool)
            ).data
        )

    repoint_preview_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_POSIX_ID_POOL,
            ["customer", "customer.serviceprovider"],
        )
    ]

    @extend_schema(
        summary="Re-point existing accounts onto this pool",
        description=(
            "Moves the offering's existing accounts onto this override pool and "
            "returns the identifiers that changed. Requires 'confirm': true - "
            "preview the impact with repoint_preview first, and reconcile the "
            "provider's filesystem afterwards, since the accounts' files still "
            "carry the old numbers. Values freed in the previously resolved pool "
            "are withheld from recycling until an operator returns them. "
            "Offering-level pools only."
        ),
        request=posix_serializers.PosixIdPoolRepointRequestSerializer,
        responses={200: posix_serializers.PosixIdPoolRepointSerializer},
    )
    @action(detail=True, methods=["post"])
    def repoint(self, request, uuid=None):
        pool = self.get_object()
        serializer = posix_serializers.PosixIdPoolRepointRequestSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        if not serializer.validated_data["confirm"]:
            raise rf_exceptions.ValidationError(
                {"confirm": _("Re-pointing must be confirmed explicitly.")}
            )
        return Response(
            posix_serializers.PosixIdPoolRepointSerializer(
                posix_maintenance.apply_repoint(pool)
            ).data
        )

    repoint_permissions = [
        permission_factory(
            PermissionEnum.MANAGE_POSIX_ID_POOL,
            ["customer", "customer.serviceprovider"],
        )
    ]
    repoint_serializer_class = posix_serializers.PosixIdPoolRepointRequestSerializer
    repoint_validators = repoint_preview_validators = [posix_id_pool_is_offering_scoped]


class PosixIdentityViewSet(core_views.ReadOnlyActionsViewSet):
    """Read-only audit view of allocated POSIX identities.

    An identity belongs to a principal: the Waldur user for offering accounts
    (shared across the offerings that resolve to one pool), the consumer row
    itself for robot accounts and groups. ``offering`` names the offering that
    first triggered the allocation, not the identity's owner.

    Released values are recycled automatically on the next allocation from the
    same pool and namespace, unless the row is flagged as not recyclable -
    the retrofit and the re-point action withhold values that are still stamped
    on files in the provider's filesystem. Released rows are retained here as an
    audit trail.

    A pool spans a whole numeric range, so this list is paginated: narrow it with
    the filters (``keyword``, ``uid``/``gid``, the ``uid_min``/``uid_max`` band,
    ``consumer_type``, ``is_released``, ``recyclable``) and order it with ``o``
    rather than paging through the range client-side.
    """

    queryset = (
        posix_models.PosixIdentity.objects.all()
        .order_by("id")
        .select_related("pool", "offering", "content_type", "user")
        .prefetch_related("consumer")
    )
    serializer_class = posix_serializers.PosixIdentitySerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = posix_filters.PosixIdentityFilter

    @access.shows(
        "Identities in pools of service providers, and of offerings, of "
        "organizations where the caller holds a role. Staff and support see all."
    )
    def get_queryset(self):
        queryset = super().get_queryset()
        current_user = self.request.user
        if current_user.is_staff or current_user.is_support:
            return queryset

        customers = get_connected_customers(current_user)
        return queryset.filter(
            Q(pool__service_provider__customer__in=customers)
            | Q(pool__offering__customer__in=customers)
        )


class ServiceProviderProjectGroupViewSet(core_views.ActionsViewSet):
    """One POSIX group per project using a service provider's services.

    Read by directory writers (the site agent's offering-manager token among
    them); written only to pin a GID, by the provider's owners.
    """

    queryset = posix_models.ServiceProviderProjectGroup.objects.select_related(
        "service_provider__customer", "project__customer"
    ).order_by(*posix_models.ServiceProviderProjectGroup._meta.ordering)
    serializer_class = posix_serializers.ServiceProviderProjectGroupSerializer
    create_serializer_class = (
        posix_serializers.ServiceProviderProjectGroupCreateSerializer
    )
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = posix_filters.ServiceProviderProjectGroupFilter
    disabled_actions = ["update", "partial_update", "destroy"]

    # create and import_groups check is_owner on the service provider the
    # request names; adoptable_projects asks project_groups.can_pin, the same
    # rule, of the one in its query. Change them together.
    access_declarations = {
        "create": [
            access.role(structure_permissions.OWNER_ROLES, via="service_provider")
        ],
        "import_groups": [
            access.role(structure_permissions.OWNER_ROLES, via="service_provider")
        ],
        "adoptable_projects": [
            access.role(structure_permissions.OWNER_ROLES, via="service_provider_uuid")
        ],
    }

    @access.shows(
        "Groups of service providers whose organization the caller owns, of "
        f"service providers where they hold {RoleEnum.CUSTOMER_MANAGER.value}, "
        "and of the providers of the offerings, other than archived ones, where "
        f"they hold {RoleEnum.OFFERING_MANAGER.value}. Staff and support see all."
    )
    def get_queryset(self):
        qs = project_groups.annotate_in_use(super().get_queryset())
        user = self.request.user
        if user.is_staff or user.is_support:
            return qs
        owned_customer_ids = get_scope_ids(
            user,
            ContentType.objects.get_for_model(structure_models.Customer),
            role=RoleEnum.CUSTOMER_OWNER,
        )
        # The service manager role (CUSTOMER.MANAGER) is scoped to the
        # ServiceProvider itself, not to its organization.
        provider_ids = get_scope_ids(
            user,
            ContentType.objects.get_for_model(catalog_models.ServiceProvider),
            role=RoleEnum.CUSTOMER_MANAGER,
        )
        # The site agent authenticates as a manager of one offering and needs
        # every group of that offering's provider.
        managed_offering_ids = get_scope_ids(
            user,
            ContentType.objects.get_for_model(catalog_models.Offering),
            role=RoleEnum.OFFERING_MANAGER,
        )
        offering_customer_ids = (
            catalog_models.Offering.objects.filter(id__in=managed_offering_ids)
            .exclude(state=catalog_models.Offering.States.ARCHIVED)
            .values("customer_id")
        )
        return qs.filter(
            Q(service_provider__customer_id__in=owned_customer_ids)
            | Q(service_provider_id__in=provider_ids)
            | Q(service_provider__customer_id__in=offering_customer_ids)
        )

    def _serialize(self, groups, many=False):
        context = self.get_serializer_context()
        context["group_details"] = project_groups.describe(groups if many else [groups])
        return posix_serializers.ServiceProviderProjectGroupSerializer(
            groups, many=many, context=context
        ).data

    def list(self, request, *args, **kwargs):
        # Offerings and members are computed for the whole page at once rather
        # than with several queries per group.
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        if page is not None:
            return self.get_paginated_response(self._serialize(page, many=True))
        return Response(self._serialize(list(queryset), many=True))

    def retrieve(self, request, *args, **kwargs):
        return Response(self._serialize(self.get_object()))

    def _lock_pool(self, provider):
        pool = posix_ids.provider_pool(provider)
        if pool is not None:
            posix_models.PosixIdPool.objects.select_for_update().get(pk=pool.pk)

    def _pin(self, group, gid, allow_outside_range):
        try:
            previous = posix_ids.set_project_group_gid(
                group, gid, allow_outside_range=allow_outside_range
            )
        except posix_ids.PosixIdValueConflict as exc:
            raise rf_exceptions.ValidationError({"gid": str(exc)})
        except DjangoValidationError as exc:
            raise rf_exceptions.ValidationError({"gid": exc.messages[0]})
        if previous != gid:
            # Emitted after commit so that a refused pin leaves no event.
            transaction.on_commit(lambda: self._log_gid_change(group, previous, gid))
        return previous

    def _log_gid_change(self, group, previous, gid):
        if previous is None:
            template = (
                "POSIX project group {group_name} of service provider "
                "{provider_name} has been pinned to GID {new_gid}."
            )
        else:
            template = (
                "GID of POSIX project group {group_name} of service provider "
                "{provider_name} has been changed from {old_gid} to {new_gid}. "
                "The previous GID is not reused."
            )
        event_logger.emit(
            template,
            event_type=EventType.MARKETPLACE_PROVIDER_PROJECT_GROUP_GID_UPDATED,
            event_context={
                "project": group.project,
                "group_name": group.name,
                "provider_name": group.service_provider.customer.name,
                "old_gid": previous,
                "new_gid": gid,
            },
            scopes=[group.service_provider.customer, group.project],
        )

    @extend_schema(
        summary="Adopt a POSIX project group with a given GID",
        description=(
            "Create the service provider's group for a project, pinned to a GID "
            "the directory already uses. Works for a project that has no "
            "resource at the provider yet; the allocator never hands the GID out "
            "afterwards. Refused with 400 when the project already has a group "
            "(use set_gid), when another consumer in the provider's pools holds "
            "the GID, or when the GID is outside the range project groups draw "
            "from and allow_outside_range is not set."
        ),
        request=posix_serializers.ServiceProviderProjectGroupCreateSerializer,
        responses={201: posix_serializers.ServiceProviderProjectGroupSerializer},
    )
    def create(self, request, *args, **kwargs):
        serializer = posix_serializers.ServiceProviderProjectGroupCreateSerializer(
            data=request.data, context=self.get_serializer_context()
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        provider = data["service_provider"]
        structure_permissions.is_owner(request, self, provider)
        with transaction.atomic():
            self._lock_pool(provider)
            group = self._adopt(
                provider,
                data["project"],
                data["gid"],
                data.get("name"),
                data["allow_outside_range"],
            )
        group = self.get_queryset().get(pk=group.pk)
        return Response(self._serialize(group), status=status.HTTP_201_CREATED)

    def _adopt(self, provider, project, gid, name, allow_outside_range):
        groups = posix_models.ServiceProviderProjectGroup.objects.filter(
            service_provider=provider
        )
        if groups.filter(project=project).exists():
            raise rf_exceptions.ValidationError(
                {
                    "project": _(
                        "The project already has a group at this service "
                        "provider; use Change GID to give it another GID."
                    )
                }
            )
        name_taken = rf_exceptions.ValidationError(
            {"name": _("The service provider already has a group of this name.")}
        )
        if name and groups.filter(name__iexact=name).exists():
            raise name_taken
        try:
            group, created = project_groups.get_or_create_group(
                provider, project, name=name
            )
        except project_groups.GroupNameTaken:
            raise name_taken
        if not created:
            # Created concurrently by the project's first resource.
            raise rf_exceptions.ValidationError(
                {
                    "project": _(
                        "The project already has a group at this service "
                        "provider; use Change GID to give it another GID."
                    )
                }
            )
        self._pin(group, gid, allow_outside_range)
        return group

    @extend_schema(
        summary="Set the GID of a POSIX project group",
        description=(
            "Move the group to another GID, e.g. one assigned outside Waldur. "
            "The previous GID is released but never handed out again "
            "automatically, since files may still carry it; renumbering them is "
            "the operator's job. Refused with 400 on the same conditions as "
            "adopting a group. Recorded as an event with both GIDs."
        ),
        request=posix_serializers.ProjectGroupGidSerializer,
        responses={200: posix_serializers.ServiceProviderProjectGroupSerializer},
    )
    @action(detail=True, methods=["post"])
    def set_gid(self, request, uuid=None):
        group = self.get_object()
        serializer = posix_serializers.ProjectGroupGidSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with transaction.atomic():
            # Pool before group, the order every pinning path takes.
            self._lock_pool(group.service_provider)
            group = posix_models.ServiceProviderProjectGroup.objects.select_for_update().get(
                pk=group.pk
            )
            self._pin(group, data["gid"], data["allow_outside_range"])
        group = self.get_queryset().get(pk=group.pk)
        return Response(self._serialize(group))

    set_gid_permissions = [structure_permissions.is_owner]
    set_gid_serializer_class = posix_serializers.ProjectGroupGidSerializer

    @extend_schema(
        summary="Adopt several POSIX project groups at once",
        description=(
            "Pin the groups of several projects in one step, e.g. the groups a "
            "directory held before Waldur managed it. A project without a group "
            "gets one; a project with a group has its GID set. All or nothing: "
            "any refused entry leaves every group unchanged."
        ),
        request=posix_serializers.ServiceProviderProjectGroupImportSerializer,
        responses={
            200: posix_serializers.ServiceProviderProjectGroupSerializer(many=True)
        },
    )
    @action(detail=False, methods=["post"])
    def import_groups(self, request):
        serializer = posix_serializers.ServiceProviderProjectGroupImportSerializer(
            data=request.data, context=self.get_serializer_context()
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        provider = data["service_provider"]
        structure_permissions.is_owner(request, self, provider)
        ids = []
        with transaction.atomic():
            self._lock_pool(provider)
            for index, entry in enumerate(data["groups"]):
                try:
                    group = posix_models.ServiceProviderProjectGroup.objects.filter(
                        service_provider=provider, project=entry["project"]
                    ).first()
                    if group is None:
                        group = self._adopt(
                            provider,
                            entry["project"],
                            entry["gid"],
                            entry.get("name"),
                            data["allow_outside_range"],
                        )
                    else:
                        self._pin(group, entry["gid"], data["allow_outside_range"])
                except rf_exceptions.ValidationError as exc:
                    raise rf_exceptions.ValidationError({"groups": {index: exc.detail}})
                ids.append(group.pk)
        groups = list(self.get_queryset().filter(pk__in=ids))
        return Response(self._serialize(groups, many=True))

    import_groups_serializer_class = (
        posix_serializers.ServiceProviderProjectGroupImportSerializer
    )

    @extend_schema(
        summary="Projects a group can be adopted for",
        description=(
            "Projects with a resource or an order, in any state, on an offering "
            "of the service provider: the projects its owners may adopt a group "
            "for. Staff may adopt for any project. Filter by name, slug or "
            "organization name with query."
        ),
        parameters=[
            OpenApiParameter(
                "service_provider_uuid",
                str,
                location=OpenApiParameter.QUERY,
                required=True,
            ),
            OpenApiParameter("query", str, location=OpenApiParameter.QUERY),
        ],
        responses={200: posix_serializers.AdoptableProjectSerializer(many=True)},
        filters=False,
    )
    @action(detail=False, methods=["get"])
    def adoptable_projects(self, request):
        provider_uuid = request.query_params.get("service_provider_uuid") or ""
        if not core_utils.is_uuid_like(provider_uuid):
            raise rf_exceptions.ValidationError(
                {"service_provider_uuid": _("Give a valid service provider UUID.")}
            )
        provider = get_object_or_404(catalog_models.ServiceProvider, uuid=provider_uuid)
        if not project_groups.can_pin(request.user, provider):
            raise PermissionDenied()
        projects = project_groups.adoptable_projects(provider).select_related(
            "customer"
        )
        query = (request.query_params.get("query") or "").strip()
        if query:
            projects = projects.filter(
                Q(name__icontains=query)
                | Q(slug__icontains=query)
                | Q(customer__name__icontains=query)
            )
        page = self.paginate_queryset(projects.order_by("name", "id"))
        names = dict(
            posix_models.ServiceProviderProjectGroup.objects.filter(
                service_provider=provider, project__in=page
            ).values_list("project_id", "name")
        )
        for project in page:
            project.group_name = names.get(project.id)
        return self.get_paginated_response(
            posix_serializers.AdoptableProjectSerializer(page, many=True).data
        )


class ProjectPosixGroupsViewSet(rf_viewsets.ViewSet):
    """Read-only rollup of POSIX group GIDs assigned to a project across all
    offerings — both project-mapped groups and resource/role groups."""

    # What list checks. Change the two together.
    access_declarations = {
        "list": [
            access.custom(
                "Staff, support, and who holds a role in the project the "
                "project_uuid query parameter names or in its organization."
            )
        ]
    }

    @extend_schema(
        summary="List POSIX group GIDs assigned to a project",
        description=(
            "Returns every POSIX group GID a project has been assigned, across "
            "all offerings: project-mapped groups (project_group_gid) and "
            "resource / resource-project role groups (role_group_gid). The "
            "project_uuid query parameter is required."
        ),
        parameters=[
            OpenApiParameter(
                "project_uuid",
                str,
                location=OpenApiParameter.QUERY,
                required=True,
            )
        ],
        responses={200: posix_serializers.ProjectPosixGroupSerializer(many=True)},
    )
    def list(self, request):
        project_uuid = request.query_params.get("project_uuid")
        if not project_uuid:
            raise rf_exceptions.ValidationError(
                {"project_uuid": "This query parameter is required."}
            )
        project = get_object_or_404(structure_models.Project, uuid=project_uuid)

        user = request.user
        if not (
            has_support_access(request)
            or project.id in get_connected_projects(user)
            or project.customer_id in get_connected_customers(user)
        ):
            raise rf_exceptions.PermissionDenied()

        rows = posix_glauth.get_project_posix_groups(project)
        serializer = posix_serializers.ProjectPosixGroupSerializer(rows, many=True)
        return Response(serializer.data)


class ProviderOfferingPosixMixin:
    """POSIX identities and the GLAuth directory of a provider offering.

    Its actions are served under /api/marketplace-provider-offerings/: the
    composition root, waldur_mastermind.marketplace.provider_offerings, mixes
    it into ProviderOfferingViewSet, so the offering is looked up, and its
    visibility applied, as for every other action there.
    """

    access_declarations = {
        # Looks the offering up as retrieve does; the pool it returns may be
        # the service provider's default.
        "effective_posix_id_pool": [OFFERING_SEEN_ACCESS],
    }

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
        offering: catalog_models.Offering = self.get_object()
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

        marketplace_signals.integration_polled.send(
            sender=self.__class__, request=request, endpoint="glauth", offering=offering
        )

        response_text = posix_glauth.render_glauth_toml(offering, resource_filter=None)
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
        responses={status.HTTP_200_OK: posix_serializers.GlauthTreeSerializer},
        parameters=[],
    )
    @action(detail=True, methods=["GET"])
    def glauth_tree(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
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
        marketplace_signals.integration_polled.send(
            sender=self.__class__, request=request, endpoint="glauth", offering=offering
        )
        tree = posix_glauth.build_glauth_tree(offering)
        serializer = posix_serializers.GlauthTreeSerializer(
            posix_glauth.strip_internal(tree)
        )
        return Response(serializer.data)

    glauth_tree_permissions = [structure_permissions.is_offering_manager]


class ServiceProviderPosixMixin:
    """The GLAuth directory of a service provider's shared accounts.

    Its actions are served under /api/marketplace-service-providers/: the
    composition root, waldur_mastermind.marketplace.service_providers, mixes
    it into ServiceProviderViewSet, so the service provider is looked up as
    for every other action there.
    """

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
        provider: catalog_models.ServiceProvider = self.get_object()
        directory = provider_accounts.build_provider_glauth(provider)
        header = "".join(f"# {warning}\n" for warning in directory["warnings"])
        return Response(
            header
            + posix_glauth.glauth_toml(
                directory["_toml_groups"], directory["_toml_users"]
            )
        )

    glauth_users_config_permissions = [structure_permissions.is_service_manager]

    @extend_schema(
        summary="Get the structured GLAuth tree of the provider's shared accounts",
        description=(
            "The same directory as the provider's `glauth_users_config`, as a "
            "structured JSON tree."
        ),
        request=None,
        responses={status.HTTP_200_OK: posix_serializers.ProviderGlauthTreeSerializer},
        parameters=[],
    )
    @action(detail=True, methods=["GET"])
    def glauth_tree(self, request, uuid=None):
        provider: catalog_models.ServiceProvider = self.get_object()
        directory = provider_accounts.build_provider_glauth(provider)
        serializer = posix_serializers.ProviderGlauthTreeSerializer(
            posix_glauth.strip_internal(directory)
        )
        return Response(serializer.data)

    glauth_tree_permissions = [structure_permissions.is_service_manager]


class ProviderResourcePosixMixin:
    """The GLAuth directory of one resource's project, for its provider.

    Its actions are served under /api/marketplace-provider-resources/: the
    composition root, waldur_mastermind.marketplace.provider_resources, mixes
    it into ProviderResourceViewSet, so the resource is looked up, and its
    visibility applied, as for every other action there.
    """

    @extend_schema(
        summary="Get GLauth user configuration for a resource",
        description="""
        This endpoint provides a GLauth configuration file for the users associated with the project of this resource.
        It is intended for use by an external agent to synchronize user data from Waldur to GLauth.
        """,
        request=None,
        responses={status.HTTP_200_OK: str},
        parameters=[],
    )
    @action(
        detail=True,
        methods=["get"],
        renderer_classes=[PlainTextRenderer],
    )
    def glauth_users_config(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()
        offering = resource.offering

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

        marketplace_signals.integration_polled.send(
            sender=self.__class__, request=request, endpoint="glauth", offering=offering
        )
        response_text = posix_glauth.render_glauth_toml(
            offering, resource_filter=resource
        )
        return Response(response_text)

    @extend_schema(
        summary="Get structured GLauth tree for a resource",
        description=(
            "Structured JSON tree (offering, groups, users, robot accounts) "
            "scoped to one resource's project. Source of truth for the "
            "`glauth_users_config` TOML on this viewset."
        ),
        request=None,
        responses={status.HTTP_200_OK: posix_serializers.GlauthTreeSerializer},
        parameters=[],
    )
    @action(detail=True, methods=["get"])
    def glauth_tree(self, request, uuid=None):
        resource: resources_models.Resource = self.get_object()
        offering = resource.offering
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
        marketplace_signals.integration_polled.send(
            sender=self.__class__, request=request, endpoint="glauth", offering=offering
        )
        tree = posix_glauth.build_glauth_tree(offering, resource_filter=resource)
        serializer = posix_serializers.GlauthTreeSerializer(
            posix_glauth.strip_internal(tree)
        )
        return Response(serializer.data)

    # Both exports carry a hash of the offering's shared password, a secret
    # option, and the project users' emails and SSH keys, and each call marks
    # the offering's GLauth integration as active. So they take what reading
    # the offering's secret options takes (can_see_secret_options): the
    # integration permission on the offering, its organization or its
    # ServiceProvider record. A check with sources resolves the resource
    # before the action runs, so a refused call never reaches the stamping.
    glauth_users_config_permissions = glauth_tree_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING_INTEGRATION,
            RESOURCE_OFFERING_ADMIN_SOURCES,
        )
    ]
