"""DRIM routes: the DR actions of an infosystem, the operation queue a DR
service talks to (spec §9), the packages it reported, and the organization's
package stores and target profiles."""

from datetime import UTC, datetime, time, timedelta

from django.contrib.contenttypes.models import ContentType
from django.db.models import Prefetch, Q
from django.http import Http404, HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import exceptions, status
from rest_framework.decorators import action
from rest_framework.filters import BaseFilterBackend
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from waldur_core.core import access, features
from waldur_core.core import views as core_views
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import get_scope_ids, permission_factory
from waldur_core.structure import models as structure_models

from .. import enums, filters, models
from .. import permissions as infosystem_permissions
from . import export, preflight, protocol, service, validation
from . import filters as dr_filters
from . import manifest as manifest_module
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
    "dr_validation_report",
)

# The period a validation report covers when none is given.
REPORT_DAYS = 365


def _moment(value, end=False):
    """A query parameter as a moment: a date stands for its start, or its
    end for the end of a period."""
    moment = parse_datetime(value)
    if moment is None:
        day = parse_date(value)
        if day is None:
            raise ValueError(value)
        moment = datetime.combine(day, time.max if end else time.min)
    if timezone.is_naive(moment):
        moment = timezone.make_aware(moment, UTC)
    return moment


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
        parameters = {}
        if serializer.validated_data.get("revision"):
            parameters["revision"] = serializer.validated_data["revision"]
        operation = service.enqueue(
            infosystem,
            serializer.validated_data["operation"],
            request.user,
            parameters,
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

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "from",
                OpenApiTypes.STR,
                description="Start of the period, a date or a moment; a year "
                "before its end by default.",
            ),
            OpenApiParameter(
                "to",
                OpenApiTypes.STR,
                description="End of the period, a date or a moment; now by default.",
            ),
        ],
        responses={
            (200, "text/html"): OpenApiResponse(
                OpenApiTypes.STR,
                description="A self-contained HTML page of the validation runs "
                "that finished in the period.",
            )
        },
        filters=False,
    )
    @action(detail=True, methods=["get"])
    def dr_validation_report(self, request, uuid=None):
        """The validation history of a period, as a page to archive or print."""
        infosystem = self.get_object()
        try:
            period_to = (
                _moment(request.query_params["to"], end=True)
                if request.query_params.get("to")
                else timezone.now()
            )
            period_from = (
                _moment(request.query_params["from"])
                if request.query_params.get("from")
                else period_to - timedelta(days=REPORT_DAYS)
            )
        except ValueError:
            raise exceptions.ValidationError(
                {"from": "from and to are dates (2026-01-31) or ISO 8601 moments."}
            )
        if period_from > period_to:
            raise exceptions.ValidationError(
                {"from": "The period ends before it starts."}
            )
        runs = (
            models.DRValidationRun.objects.filter(
                infosystem=infosystem,
                finished_at__gte=period_from,
                finished_at__lte=period_to,
            )
            .prefetch_related("levels")
            .order_by("-number")
        )
        page = export.report_html(infosystem, runs, period_from, period_to)
        response = HttpResponse(page, content_type="text/html; charset=utf-8")
        response["Content-Disposition"] = (
            f'inline; filename="dr-validations-{infosystem.uuid.hex}.html"'
        )
        return response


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


class DRValidationRunViewSet(DRGatedMixin, core_views.ReadOnlyActionsViewSet):
    """Validation runs of the infosystems the caller sees, with their levels;
    ``?format=csv`` exports the filtered list, unpaginated."""

    queryset = (
        models.DRValidationRun.objects.all()
        .select_related("infosystem", "infosystem__customer", "operation", "package")
        .prefetch_related("levels")
    )
    serializer_class = dr_serializers.DRValidationRunSerializer
    filter_backends = (DjangoFilterBackend, filters.OrganizationMemberFilterBackend)
    filterset_class = dr_filters.DRValidationRunFilter
    infosystem_path = "infosystem"
    lookup_field = "uuid"
    renderer_classes = [*api_settings.DEFAULT_RENDERER_CLASSES, export.CSVRenderer]

    def list(self, request, *args, **kwargs):
        if getattr(request.accepted_renderer, "format", None) == "csv":
            runs = self.filter_queryset(self.get_queryset()).order_by(
                "infosystem__name", "-number"
            )
            response = Response(export.rows(runs))
            response["Content-Disposition"] = (
                'attachment; filename="dr-validations.csv"'
            )
            return response
        return super().list(request, *args, **kwargs)


class StatusLinkFilterBackend(BaseFilterBackend):
    """The status links of the infosystems the caller may change: holders of
    INFOSYSTEM.UPDATE on the infosystem or on its organization, and staff."""

    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        user = request.user
        if not user.is_authenticated:
            return queryset.none()
        if user.is_staff:
            return queryset
        infosystems = get_scope_ids(
            user,
            infosystem_permissions.infosystem_content_type(),
            permission=PermissionEnum.UPDATE_INFOSYSTEM,
        )
        customers = get_scope_ids(
            user,
            ContentType.objects.get_for_model(structure_models.Customer),
            permission=PermissionEnum.UPDATE_INFOSYSTEM,
        )
        return queryset.filter(
            Q(infosystem_id__in=infosystems) | Q(infosystem__customer_id__in=customers)
        )


class DRStatusLinkViewSet(DRGatedMixin, core_views.ActionsViewSet):
    """Revocable, expiring links to an infosystem's protection status, for
    someone outside the portal. The token is returned once, on create."""

    queryset = models.DRStatusLink.objects.all().select_related(
        "infosystem", "infosystem__customer", "created_by"
    )
    serializer_class = dr_serializers.DRStatusLinkSerializer
    filter_backends = (DjangoFilterBackend, StatusLinkFilterBackend)
    filterset_class = dr_filters.DRStatusLinkFilter
    lookup_field = "uuid"
    disabled_actions = ["update", "partial_update", "destroy"]
    access_declarations = {"create": [dr_serializers.CREATES_STATUS_LINK]}

    @extend_schema(
        request=dr_serializers.DRStatusLinkSerializer,
        responses={201: dr_serializers.DRStatusLinkCreatedSerializer},
    )
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        token = validation.new_token()
        link = serializer.save(
            created_by=request.user, token_hash=validation.token_hash(token)
        )
        link.token = token
        link.public_url = request.build_absolute_uri(f"/api/public/dr-status/{token}/")
        return Response(
            dr_serializers.DRStatusLinkCreatedSerializer(
                link, context=self.get_serializer_context()
            ).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(request=None, responses={200: dr_serializers.DRStatusLinkSerializer})
    @action(detail=True, methods=["post"])
    def revoke(self, request, uuid=None):
        """End the link now; whoever holds it sees nothing from then on."""
        link = self.get_object()
        if link.revoked_at is None:
            link.revoked_at = timezone.now()
            link.save(update_fields=["revoked_at", "modified"])
        return Response(
            dr_serializers.DRStatusLinkSerializer(
                link, context=self.get_serializer_context()
            ).data
        )

    revoke_permissions = infosystem_permissions.on_parent_infosystem(
        PermissionEnum.UPDATE_INFOSYSTEM
    )


class PublicDRStatusView(APIView):
    """An infosystem's protection status for whoever holds a status link:
    objectives, whether its packages keep to them, and its latest validation
    verdicts. An expired or revoked link is not found."""

    permission_classes = (AllowAny,)
    authentication_classes = ()
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "dr_status"

    @extend_schema(
        operation_id="public_dr_status_retrieve",
        responses={200: dr_serializers.DRPublicStatusSerializer},
    )
    def get(self, request, token=None):
        if not (
            features.is_enabled(enums.FEATURE)
            and features.is_enabled(enums.DISASTER_RECOVERY)
        ):
            raise Http404
        link = validation.active_link(token)
        if link is None:
            raise Http404
        return Response(
            dr_serializers.DRPublicStatusSerializer(
                validation.public_status(link.infosystem)
            ).data
        )
