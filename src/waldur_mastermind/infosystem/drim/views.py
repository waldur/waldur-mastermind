"""DRIM routes: the DR actions of an infosystem, the operation queue a DR
service talks to (spec §9), the packages it reported, and the organization's
package stores and target profiles."""

from django.db.models import Prefetch, Q
from django.http import Http404
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import exceptions, status
from rest_framework.decorators import action
from rest_framework.filters import BaseFilterBackend
from rest_framework.response import Response

from waldur_core.core import access, features
from waldur_core.core import views as core_views
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import get_scope_ids, permission_factory

from .. import enums, filters, models
from .. import permissions as infosystem_permissions
from . import filters as dr_filters
from . import manifest as manifest_module
from . import preflight, protocol, service
from . import serializers as dr_serializers

# The manifest, the preflight report, an operation's command and timeline and
# a package's detail describe the system's addresses, rules and layout: only
# those who may change the infosystem, request its DR operations or run them
# read them, holding the permission on the infosystem or its organization.
DETAIL_PERMISSIONS = (
    PermissionEnum.UPDATE_INFOSYSTEM,
    PermissionEnum.REQUEST_DR_OPERATION,
    PermissionEnum.EXECUTE_DR_OPERATION,
)


def _reads_details(path: str):
    prefix = f"{path}." if path else ""

    @access.describes(
        access.any_of(
            *(
                access.permission(permission, [path or "*", f"{prefix}customer"])
                for permission in DETAIL_PERMISSIONS
            )
        ),
        needs_object=True,
    )
    def check(request, view, obj=None):
        if obj is None:
            return
        infosystem = obj if not path else obj.infosystem
        if not any(
            infosystem_permissions.can(request, permission, infosystem)
            for permission in DETAIL_PERMISSIONS
        ):
            raise exceptions.PermissionDenied()

    return check


READS_INFOSYSTEM_DETAILS = _reads_details("")
READS_CHILD_DETAILS = _reads_details("infosystem")


DR_ACTIONS = (
    "dr_policy",
    "update_dr_policy",
    "dr_manifest",
    "dr_preflight",
    "dr_operation",
)


class InfosystemDRMixin:
    """The DR actions of InfosystemViewSet. Reading them needs only to see the
    infosystem; changing the policy needs the permission to change it, and
    starting an operation the permission to request one."""

    @extend_schema(responses={200: dr_serializers.DRPolicySerializer})
    @action(detail=True, methods=["get"])
    def dr_policy(self, request, uuid=None):
        """How the infosystem is protected; defaults until a policy is saved."""
        infosystem = self.get_object()
        policy = models.DRPolicy.objects.filter(infosystem=infosystem).first()
        if policy is None:
            policy = models.DRPolicy(infosystem=infosystem)
        return Response(
            dr_serializers.DRPolicySerializer(
                policy, context={"request": request, "infosystem": infosystem}
            ).data
        )

    @extend_schema(
        request=dr_serializers.DRPolicySerializer,
        responses={200: dr_serializers.DRPolicySerializer},
    )
    @dr_policy.mapping.put
    def update_dr_policy(self, request, uuid=None):
        infosystem = self.get_object()
        policy = models.DRPolicy.objects.filter(infosystem=infosystem).first()
        serializer = dr_serializers.DRPolicySerializer(
            policy,
            data=request.data,
            partial=policy is not None,
            context={"request": request, "infosystem": infosystem},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save(infosystem=infosystem)
        return Response(serializer.data)

    update_dr_policy_permissions = infosystem_permissions.on_infosystem(
        PermissionEnum.UPDATE_INFOSYSTEM
    )

    @extend_schema(responses={200: dr_serializers.DRManifestSerializer})
    @action(detail=True, methods=["get"])
    def dr_manifest(self, request, uuid=None):
        """The DRIM manifest a backup would freeze now, and why one cannot be
        written if it cannot."""
        infosystem = self.get_object()
        try:
            manifest = manifest_module.build(infosystem)
            errors = preflight.schema_errors(manifest)
        except manifest_module.ManifestError as e:
            manifest, errors = None, e.problems
        return Response({"manifest": manifest, "errors": errors})

    dr_manifest_permissions = [READS_INFOSYSTEM_DETAILS]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "profile_uuid",
                str,
                description="The DR profile whose target to check against; the "
                "policy's first profile by default.",
            )
        ],
        responses={200: dr_serializers.DRPreflightSerializer},
    )
    @action(detail=True, methods=["get"])
    def dr_preflight(self, request, uuid=None):
        """What the target can honour of the manifest (DRIM §10.5)."""
        infosystem = self.get_object()
        try:
            manifest = manifest_module.build(infosystem)
        except manifest_module.ManifestError as e:
            return Response(
                {
                    "target": "",
                    "rows": [
                        {
                            "area": "manifest",
                            "item": "infosystem",
                            "support": "unsupported",
                            "why": problem,
                            "status": "verified",
                            "evidence": "",
                        }
                        for problem in e.problems
                    ],
                    "blocking": len(e.problems),
                    "degraded": 0,
                    "dropped": 0,
                    "unknown": 0,
                    "unverified": 0,
                }
            )
        profiles = models.DRProfile.objects.filter(customer=infosystem.customer)
        profile_uuid = request.query_params.get("profile_uuid")
        if profile_uuid:
            profile = profiles.filter(uuid=profile_uuid).first()
        else:
            policy = models.DRPolicy.objects.filter(infosystem=infosystem).first()
            profile = policy.profiles.first() if policy else None
        descriptor = profile.capability if profile and profile.capability else None
        policy = models.DRPolicy.objects.filter(infosystem=infosystem).first()
        extra_rows = []
        if policy and policy.executor == enums.DRExecutors.AGENT:
            extra_rows.append(service.dr_service_row(infosystem))
        return Response(
            preflight.run(
                manifest,
                descriptor,
                rto_seconds=policy.rto_seconds if policy else None,
                extra_rows=extra_rows,
            )
        )

    dr_preflight_permissions = [READS_INFOSYSTEM_DETAILS]

    @extend_schema(
        request=dr_serializers.DRRequestSerializer,
        responses={201: dr_serializers.DROperationSerializer},
    )
    @action(detail=True, methods=["post"])
    def dr_operation(self, request, uuid=None):
        """Start a DR operation; the policy's DR service picks it up."""
        infosystem = self.get_object()
        serializer = dr_serializers.DRRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        operation = service.enqueue(
            infosystem, serializer.validated_data["operation"], request.user
        )
        return Response(
            dr_serializers.DROperationSerializer(
                operation, context={"request": request}
            ).data,
            status=status.HTTP_201_CREATED,
        )

    dr_operation_permissions = infosystem_permissions.on_infosystem(
        PermissionEnum.REQUEST_DR_OPERATION
    )


class DRGatedMixin:
    """Every route 404s unless infosystems and their DR module are enabled."""

    def initial(self, request, *args, **kwargs):
        if not (
            features.is_enabled(enums.FEATURE)
            and features.is_enabled(enums.DISASTER_RECOVERY)
        ):
            raise Http404
        super().initial(request, *args, **kwargs)


class OperationFilterBackend(BaseFilterBackend):
    """The operations of the infosystems the caller sees, and the external
    ones of the infosystems where the caller is a DR service: a role on the
    infosystem granting EXECUTE_DR_OPERATION."""

    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        user = request.user
        if not user.is_authenticated:
            return queryset.none()
        seen = filters.visible_to(queryset, user, "infosystem").values("pk")
        served = get_scope_ids(
            user,
            infosystem_permissions.infosystem_content_type(),
            permission=PermissionEnum.EXECUTE_DR_OPERATION,
        )
        return queryset.filter(
            Q(pk__in=seen)
            | Q(executor=enums.DRExecutors.AGENT, infosystem_id__in=served)
        )


@access.describes(
    access.custom(
        "The DR service that fetched the operation, as itself, while its role "
        "on the infosystem (and its token, if any) still grants "
        f"{PermissionEnum.EXECUTE_DR_OPERATION.value}."
    ),
    needs_object=True,
)
def is_claimant(request, view, operation=None):
    if operation is None:
        return
    # protocol.apply_event checks the claimant again with the operation
    # locked.
    if operation.claimed_by_id != request.user.pk or not (
        infosystem_permissions.is_dr_service(request, operation.infosystem)
    ):
        raise exceptions.PermissionDenied(
            "Only the DR service that fetched the operation may report on it."
        )


class DROperationViewSet(DRGatedMixin, core_views.ReadOnlyActionsViewSet):
    queryset = (
        models.DROperation.objects.all()
        .select_related(
            "infosystem",
            "infosystem__customer",
            "infosystem__dr_policy",
            "requested_by",
        )
        .prefetch_related(
            Prefetch("events", queryset=models.DREvent.objects.order_by("seq"))
        )
    )
    serializer_class = dr_serializers.DROperationSerializer
    filter_backends = (DjangoFilterBackend, OperationFilterBackend)
    filterset_class = dr_filters.DROperationFilter
    lookup_field = "uuid"
    # The command is read as retrieve reads the operation.
    access_filtered_actions = ("command", "timeline")

    def _claim_for_executor(self, operations):
        """Fetching an operation acknowledges it for a DR service of its
        infosystem (§9.2); anyone else only reads it."""
        request = self.request
        served = {}
        for operation in operations:
            if (
                operation.executor != enums.DRExecutors.AGENT
                or operation.claimed_by_id is not None
                or operation.state != enums.DRStates.PENDING
            ):
                continue
            infosystem_id = operation.infosystem_id
            if infosystem_id not in served:
                served[infosystem_id] = infosystem_permissions.is_dr_service(
                    request, operation.infosystem
                )
            if served[infosystem_id]:
                protocol.claim(operation, request.user)

    def paginate_queryset(self, queryset):
        page = super().paginate_queryset(queryset)
        self._claim_for_executor(page if page is not None else queryset)
        return page

    @extend_schema(responses={200: dr_serializers.DRCommandSerializer})
    @action(detail=True, methods=["get"])
    def command(self, request, uuid=None):
        """The operation as a DR service executes it (DRIM §9.2), with the
        manifest of a backup."""
        operation = self.get_object()
        self._claim_for_executor([operation])
        return Response(protocol.command(operation))

    command_permissions = [READS_CHILD_DETAILS]

    @extend_schema(
        request=dr_serializers.DREventRequestSerializer,
        responses={200: dr_serializers.DREventResultSerializer},
    )
    @action(detail=True, methods=["post"])
    def events(self, request, uuid=None):
        """An event from the DR service executing the operation (DRIM §9.3)."""
        operation = self.get_object()
        serializer = dr_serializers.DREventRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        applied = protocol.apply_event(
            operation, request.user, serializer.validated_data
        )
        return Response({"applied": applied, "state": operation.state})

    events_permissions = [is_claimant]

    @extend_schema(responses={200: dr_serializers.DREventSerializer(many=True)})
    @action(detail=True, methods=["get"])
    def timeline(self, request, uuid=None):
        """The events the DR service reported, in order: what it did, and
        where it is."""
        operation = self.get_object()
        events = operation.events.order_by("seq")
        return Response(dr_serializers.DREventSerializer(events, many=True).data)

    timeline_permissions = [READS_CHILD_DETAILS]

    @extend_schema(request=None, responses={200: dr_serializers.DROperationSerializer})
    @action(detail=True, methods=["post"])
    def abort(self, request, uuid=None):
        operation = self.get_object()
        protocol.abort(operation, request.user)
        return Response(
            dr_serializers.DROperationSerializer(
                operation, context={"request": request}
            ).data
        )

    abort_permissions = infosystem_permissions.on_parent_infosystem(
        PermissionEnum.REQUEST_DR_OPERATION
    )


class DRPackageViewSet(DRGatedMixin, core_views.ReadOnlyActionsViewSet):
    queryset = models.DRPackage.objects.all().select_related(
        "infosystem", "infosystem__customer", "store", "operation"
    )
    serializer_class = dr_serializers.DRPackageSerializer
    filter_backends = (DjangoFilterBackend, filters.OrganizationMemberFilterBackend)
    filterset_class = dr_filters.DRPackageFilter
    infosystem_path = "infosystem"
    lookup_field = "uuid"

    def get_serializer_class(self):
        if self.action == "retrieve":
            return dr_serializers.DRPackageDetailSerializer
        return super().get_serializer_class()

    retrieve_permissions = [READS_CHILD_DETAILS]


class CustomerSettingFilterBackend(BaseFilterBackend):
    """Stores and profiles of the organizations the caller holds a role in."""

    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        return filters.visible_to(queryset, request.user, teams=False)


class DRStoreViewSet(DRGatedMixin, core_views.ActionsViewSet):
    queryset = models.DRStore.objects.all().select_related("customer")
    serializer_class = dr_serializers.DRStoreSerializer
    filter_backends = (DjangoFilterBackend, CustomerSettingFilterBackend)
    filterset_class = dr_filters.CustomerSettingFilter
    lookup_field = "uuid"
    access_declarations = {"create": [dr_serializers.CREATES_DR_SETTING]}
    update_permissions = partial_update_permissions = destroy_permissions = [
        permission_factory(PermissionEnum.UPDATE_INFOSYSTEM, ["customer"])
    ]


class DRProfileViewSet(DRGatedMixin, core_views.ActionsViewSet):
    queryset = models.DRProfile.objects.all().select_related(
        "customer", "target_offering", "target_project"
    )
    serializer_class = dr_serializers.DRProfileSerializer
    filter_backends = (DjangoFilterBackend, CustomerSettingFilterBackend)
    filterset_class = dr_filters.CustomerSettingFilter
    lookup_field = "uuid"
    access_declarations = {"create": [dr_serializers.CREATES_DR_SETTING]}
    update_permissions = partial_update_permissions = destroy_permissions = [
        permission_factory(PermissionEnum.UPDATE_INFOSYSTEM, ["customer"])
    ]
