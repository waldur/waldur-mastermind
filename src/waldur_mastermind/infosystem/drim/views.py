"""DRIM routes: the DR actions of an infosystem, the operation queue a DR
service talks to (spec §9), the packages it reported, and the organization's
package stores and target profiles."""

from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING, cast

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Prefetch, Q
from django.http import Http404, HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.translation import gettext as _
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
from rest_framework.viewsets import GenericViewSet

from waldur_core.core import access
from waldur_core.core import views as core_views
from waldur_core.logging.enums import EventType
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import get_scope_ids, permission_factory
from waldur_core.structure import models as structure_models

from .. import enums, filters, gating, log, models
from .. import permissions as environment_permissions
from . import export, gates, preflight, protocol, recovery, service, validation
from . import filters as dr_filters
from . import manifest as manifest_module
from . import plan as dr_plan
from . import serializers as dr_serializers

if TYPE_CHECKING:
    # What the mixins below are added to.
    _ViewSetHost = GenericViewSet
    _ModelViewSetHost = core_views.ActionsViewSet
else:
    _ViewSetHost = object
    _ModelViewSetHost = object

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
        environment = obj if not path else obj.environment
        if not any(
            environment_permissions.can(request, permission, environment)
            for permission in DETAIL_PERMISSIONS
        ):
            raise exceptions.PermissionDenied()

    return check


READS_INFOSYSTEM_DETAILS = _reads_details("")
READS_CHILD_DETAILS = _reads_details("environment")


DR_ACTIONS = (
    "dr_policy",
    "update_dr_policy",
    "dr_manifest",
    "dr_preflight",
    "dr_recovery_plan",
    "dr_plan",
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


def _profile(request, environment):
    """The DR profile ``profile_uuid`` names among the organization's, else
    the policy's first. A uuid that names none is refused: answering for
    another target than the one asked about would mislead."""
    profile_uuid = request.query_params.get("profile_uuid")
    if profile_uuid:
        try:
            profile = models.DRProfile.objects.filter(
                customer=environment.customer, uuid=profile_uuid
            ).first()
        except DjangoValidationError:
            profile = None
        if profile is None:
            raise exceptions.ValidationError(
                {"profile_uuid": _("No DR profile of the organization has this uuid.")}
            )
        return profile
    policy = models.DRPolicy.objects.filter(environment=environment).first()
    return policy.profiles.first() if policy else None


# Who may read a recovery plan: it names the system's addresses and rules.
RECOVERY_PLAN_READERS = (
    PermissionEnum.UPDATE_INFOSYSTEM,
    PermissionEnum.REQUEST_DR_OPERATION,
    PermissionEnum.EXECUTE_DR_OPERATION,
)


@access.describes(
    access.custom(
        "Holders of any of "
        + ", ".join(p.value for p in RECOVERY_PLAN_READERS)
        + " on the infosystem or its organization: the plan names the "
        "system's addresses and rules."
    ),
    needs_object=True,
)
def may_read_recovery_plan(request, view, environment=None):
    if environment is None:
        return
    if not any(
        environment_permissions.can(request, permission, environment)
        for permission in RECOVERY_PLAN_READERS
    ):
        raise exceptions.PermissionDenied()


class InfosystemEnvironmentDRMixin(_ViewSetHost):
    """The DR actions of InfosystemViewSet. Reading them needs only to see the
    infosystem; changing the policy needs the permission to change it, and
    starting an operation the permission to request one."""

    @extend_schema(responses={200: dr_serializers.DRPolicySerializer})
    @action(detail=True, methods=["get"])
    def dr_policy(self, request, uuid=None):
        """How the infosystem is protected; defaults until a policy is saved."""
        environment = self.get_object()
        policy = models.DRPolicy.objects.filter(environment=environment).first()
        if policy is None:
            policy = models.DRPolicy(environment=environment)
        return Response(
            dr_serializers.DRPolicySerializer(
                policy, context={"request": request, "environment": environment}
            ).data
        )

    @extend_schema(
        request=dr_serializers.DRPolicySerializer,
        responses={200: dr_serializers.DRPolicySerializer},
    )
    @dr_policy.mapping.put
    def update_dr_policy(self, request, uuid=None):
        environment = self.get_object()
        policy = models.DRPolicy.objects.filter(environment=environment).first()
        serializer = dr_serializers.DRPolicySerializer(
            policy,
            data=request.data,
            partial=policy is not None,
            context={"request": request, "environment": environment},
        )
        serializer.is_valid(raise_exception=True)
        before = log.snapshot(policy, serializer.validated_data)
        serializer.save(environment=environment)
        changed = (
            sorted(serializer.validated_data)
            if policy is None
            else log.changes(serializer.instance, before)
        )
        if changed:
            log.emit(
                environment,
                EventType.DR_POLICY_UPDATED,
                "The DR policy of infosystem {infosystem_name} has been updated.",
                changes=changed,
            )
        return Response(serializer.data)

    update_dr_policy_permissions = environment_permissions.on_environment(
        PermissionEnum.UPDATE_INFOSYSTEM
    )

    @extend_schema(responses={200: dr_serializers.DRManifestSerializer})
    @action(detail=True, methods=["get"])
    def dr_manifest(self, request, uuid=None):
        """The DRIM manifest a backup would freeze now, and why one cannot be
        written if it cannot."""
        environment = self.get_object()
        try:
            manifest = manifest_module.build(environment)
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
        environment = self.get_object()
        try:
            manifest = manifest_module.build(environment)
        except manifest_module.ManifestError as e:
            return Response(
                {
                    "target": "",
                    "rows": [
                        {
                            "area": "manifest",
                            "item": _("infosystem"),
                            "support": enums.DRSupportLevels.UNSUPPORTED,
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
        profile = _profile(request, environment)
        descriptor = profile.capability if profile and profile.capability else None
        policy = models.DRPolicy.objects.filter(environment=environment).first()
        extra_rows = [service.dr_service_row(environment)] if policy else []
        return Response(
            preflight.run(
                manifest,
                descriptor,
                rto_seconds=policy.rto_seconds if policy else None,
                extra_rows=extra_rows,
                plan=recovery.plan_for(environment, profile),
            )
        )

    dr_preflight_permissions = [READS_INFOSYSTEM_DETAILS]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "profile_uuid",
                str,
                description="The DR profile whose target to plan for; the "
                "policy's first profile by default.",
            )
        ],
        responses={200: dr_serializers.DRRecoveryPlanSerializer},
    )
    @action(detail=True, methods=["get"])
    def dr_recovery_plan(self, request, uuid=None):
        """The stages a recovery would pass, with the gates between them, an
        estimate of each and its basis, the total against the RTO, and what
        the recovery would miss."""
        environment = self.get_object()
        plan = recovery.plan_for(environment, _profile(request, environment))
        return Response(dr_serializers.DRRecoveryPlanSerializer(plan).data)

    dr_recovery_plan_permissions = [may_read_recovery_plan]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "operation",
                {"type": "string", "enum": enums.DRGateOperations.values},
                description="The operation to plan; recover by default.",
            ),
            OpenApiParameter(
                "profile_uuid",
                str,
                description="The DR profile whose target to estimate on; the "
                "policy's first profile by default.",
            ),
        ],
        responses={200: dr_serializers.DRPlanSerializer},
    )
    @action(detail=True, methods=["get"])
    def dr_plan(self, request, uuid=None):
        """The steps a recover, validate or failback operation runs in
        order, with the policy's gates of that operation between them,
        where another gate may go, the estimates against the RTO, and what
        stands in the way of the operation or its gates."""
        environment = self.get_object()
        query = dr_serializers.DRPlanQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        result = dr_plan.plan_for(
            environment,
            query.validated_data["operation"],
            _profile(request, environment),
        )
        return Response(
            dr_serializers.DRPlanSerializer(
                result, context=self.get_serializer_context()
            ).data
        )

    dr_plan_permissions = [may_read_recovery_plan]

    @extend_schema(
        request=dr_serializers.DRRequestSerializer,
        responses={201: dr_serializers.DROperationSerializer},
    )
    @action(detail=True, methods=["post"])
    def dr_operation(self, request, uuid=None):
        """Start a DR operation; the policy's DR service picks it up."""
        environment = self.get_object()
        serializer = dr_serializers.DRRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        parameters = {}
        if serializer.validated_data.get("revision"):
            parameters["revision"] = serializer.validated_data["revision"]
        if serializer.validated_data.get("profile"):
            parameters["profile"] = serializer.validated_data["profile"].hex
        operation = service.enqueue(
            environment,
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

    dr_operation_permissions = environment_permissions.on_environment(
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
        environment = self.get_object()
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
                {"from": _("from and to are dates (2026-01-31) or ISO 8601 moments.")}
            )
        if period_from > period_to:
            raise exceptions.ValidationError(
                {"from": _("The period ends before it starts.")}
            )
        runs = (
            models.DRValidationRun.objects.filter(
                environment=environment,
                finished_at__gte=period_from,
                finished_at__lte=period_to,
            )
            .prefetch_related("levels")
            .order_by("-number")
        )
        page = export.report_html(environment, runs, period_from, period_to)
        response = HttpResponse(page, content_type="text/html; charset=utf-8")
        response["Content-Disposition"] = (
            f'inline; filename="dr-validations-{environment.uuid.hex}.html"'
        )
        return response


class DRGatedMixin(_ViewSetHost):
    """Every route 404s unless the infosystems and their DR module are on
    for the caller. A viewset that serves DR services also opens to the
    caller who is one somewhere while the module is on for anyone: a DR
    service's account is not among the users a feature rule selects."""

    serves_dr_services = False

    def initial(self, request, *args, **kwargs):
        if not (
            gating.is_on(enums.DISASTER_RECOVERY, request.user)
            or (
                self.serves_dr_services
                and gating.is_on_for_anyone(enums.DISASTER_RECOVERY)
                and is_any_dr_service(request.user)
            )
        ):
            raise Http404
        super().initial(request, *args, **kwargs)


def is_any_dr_service(user) -> bool:
    """Whether a role of the user on some infosystem grants
    EXECUTE_DR_OPERATION."""
    return user.is_authenticated and bool(
        get_scope_ids(
            user,
            environment_permissions.environment_content_type(),
            permission=PermissionEnum.EXECUTE_DR_OPERATION,
        )
    )


class OperationFilterBackend(BaseFilterBackend):
    """The operations of the infosystems the caller sees, and the external
    ones of the infosystems where the caller is a DR service: a role on the
    infosystem granting EXECUTE_DR_OPERATION. A caller the DR module is off
    for sees only the latter."""

    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        user = request.user
        if not user.is_authenticated:
            return queryset.none()
        served = get_scope_ids(
            user,
            environment_permissions.environment_content_type(),
            permission=PermissionEnum.EXECUTE_DR_OPERATION,
        )
        # A caller let in only as a DR service (the module is off for them)
        # sees what it serves, not what its other roles would show.
        if not gating.is_on(enums.DISASTER_RECOVERY, user):
            return queryset.filter(environment_id__in=served)
        seen = filters.visible_to(queryset, user, "environment").values("pk")
        return queryset.filter(Q(pk__in=seen) | Q(environment_id__in=served))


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
        environment_permissions.is_dr_service(request, operation.environment)
    ):
        raise exceptions.PermissionDenied(
            "Only the DR service that fetched the operation may report on it."
        )


@access.describes(
    access.custom(
        f"Holders of {PermissionEnum.APPROVE_DR_GATE.value} through their own "
        "role on the infosystem (the DR approver role), granted by someone "
        "else; staff and organization owners approve only through that role."
    ),
    needs_object=True,
)
def is_gate_approver(request, view, operation=None):
    if operation is None:
        return
    if not environment_permissions.is_gate_approver(request, operation.environment):
        raise exceptions.PermissionDenied(gates.APPROVERS_ONLY)


def _assert_may_complete(request, operation, run):
    role = run.spec.get("owner_role")
    environment = operation.environment
    if role:
        allowed = environment_permissions.holds_role(request.user, environment, role)
    else:
        allowed = environment_permissions.can(
            request, PermissionEnum.UPDATE_INFOSYSTEM, environment
        )
    if not allowed:
        raise exceptions.PermissionDenied(
            gates.OWNERS_ONLY if role else gates.MANAGERS_ONLY
        )


@access.describes(
    access.custom(
        "For the manual gate the recovery waits at: holders of the gate's "
        "owner role on the infosystem, its project or its organization; "
        f"without an owner role, holders of {PermissionEnum.UPDATE_INFOSYSTEM.value} "
        "on the infosystem or its organization."
    ),
    needs_object=True,
)
def may_complete_current_gate(request, view, operation=None):
    if operation is None:
        return
    ref = gates.referenced_gate(operation.instructions_ref)
    run = (
        models.DRGateRun.objects.filter(operation=operation, gate_ref=ref).first()
        if ref
        else None
    )
    if run is None:
        raise exceptions.ValidationError(
            {"gate": _("The recovery is not waiting at a gate.")}
        )
    _assert_may_complete(request, operation, run)


class DROperationViewSet(DRGatedMixin, core_views.ReadOnlyActionsViewSet):
    queryset = (
        models.DROperation.objects.all()
        .select_related(
            "environment",
            "environment__customer",
            "environment__dr_policy",
            "requested_by",
        )
        .prefetch_related(
            Prefetch("events", queryset=models.DREvent.objects.order_by("seq")),
            "gate_runs__actions",
        )
    )
    serializer_class = dr_serializers.DROperationSerializer
    filter_backends = (DjangoFilterBackend, OperationFilterBackend)
    serves_dr_services = True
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
                operation.claimed_by_id is not None
                or operation.state != enums.DRStates.PENDING
            ):
                continue
            environment_id = operation.environment_id
            if environment_id not in served:
                served[environment_id] = environment_permissions.is_dr_service(
                    request, operation.environment
                )
            if served[environment_id]:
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
        events = operation.events.select_related("user").order_by("seq")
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

    abort_permissions = environment_permissions.on_parent_environment(
        PermissionEnum.REQUEST_DR_OPERATION
    )

    def _gate_action(self, request, serializer_class, kind):
        operation = self.get_object()
        serializer = serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        ref = data["gate"].hex
        if kind == enums.DRGateActionKinds.COMPLETE:
            run = gates.pending_run(operation, ref)
            _assert_may_complete(request, operation, run)
        gates.act(
            operation,
            request.user,
            ref,
            kind,
            secret_name=data.get("secret_name", ""),
            comment=data.get("comment", ""),
        )
        return Response(
            dr_serializers.DROperationSerializer(
                operation, context=self.get_serializer_context()
            ).data
        )

    @extend_schema(
        request=dr_serializers.DRGateApproveSerializer,
        responses={200: dr_serializers.DROperationSerializer},
    )
    @action(detail=True, methods=["post"])
    def gate_approve(self, request, uuid=None):
        """Approve the recovery at an approval gate. Approvals count from
        distinct DR approvers, never from whoever requested the recovery."""
        return self._gate_action(
            request,
            dr_serializers.DRGateApproveSerializer,
            enums.DRGateActionKinds.APPROVE,
        )

    gate_approve_permissions = [is_gate_approver]

    @extend_schema(
        request=dr_serializers.DRGateConfirmSerializer,
        responses={200: dr_serializers.DROperationSerializer},
    )
    @action(detail=True, methods=["post"])
    def gate_confirm(self, request, uuid=None):
        """Confirm, as a custodian, that a secret the gate waits for was
        supplied on the target. Only the secret's name is sent: a request
        with any other field is refused."""
        return self._gate_action(
            request,
            dr_serializers.DRGateConfirmSerializer,
            enums.DRGateActionKinds.CONFIRM,
        )

    gate_confirm_permissions = [is_gate_approver]

    @extend_schema(
        request=dr_serializers.DRGateCompleteSerializer,
        responses={200: dr_serializers.DROperationSerializer},
    )
    @action(detail=True, methods=["post"])
    def gate_complete(self, request, uuid=None):
        """Mark a manual step done."""
        return self._gate_action(
            request,
            dr_serializers.DRGateCompleteSerializer,
            enums.DRGateActionKinds.COMPLETE,
        )

    gate_complete_permissions = [may_complete_current_gate]


class DRGateViewSet(DRGatedMixin, core_views.ActionsViewSet):
    """The gates of the infosystems' DR policies: whoever sees the
    infosystem reads them, whoever may change it edits them."""

    queryset = models.DRGate.objects.all().select_related(
        "policy", "policy__environment", "policy__environment__customer"
    )
    serializer_class = dr_serializers.DRGateSerializer
    filter_backends = (DjangoFilterBackend, filters.OrganizationMemberFilterBackend)
    filterset_class = dr_filters.DRGateFilter
    environment_path = "policy__environment"
    lookup_field = "uuid"
    access_declarations = {
        "create": [dr_serializers.CREATES_GATE],
        "reorder": [dr_serializers.REORDERS_GATES],
    }
    update_permissions = partial_update_permissions = destroy_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_INFOSYSTEM,
            ["policy.environment", "policy.environment.customer"],
        )
    ]

    def get_queryset(self):
        # In the order a recovery passes them.
        return super().get_queryset().order_by("policy", "order", "created", "pk")

    def perform_create(self, serializer):
        super().perform_create(serializer)
        gate = serializer.instance
        log.emit(
            gate.policy.environment,
            EventType.DR_GATE_CREATED,
            "Gate {gate_title} has been added to the DR policy of infosystem "
            "{infosystem_name}.",
            **log.gate_context(gate),
        )

    def perform_update(self, serializer):
        before = log.snapshot(serializer.instance, serializer.validated_data)
        super().perform_update(serializer)
        gate = serializer.instance
        changed = log.changes(gate, before)
        if changed:
            log.emit(
                gate.policy.environment,
                EventType.DR_GATE_UPDATED,
                "Gate {gate_title} of the DR policy of infosystem "
                "{infosystem_name} has been updated.",
                changes=changed,
                **log.gate_context(gate),
            )

    def perform_destroy(self, instance):
        environment = instance.policy.environment
        dr_serializers.refuse_gate_change_during_recovery(environment)
        dr_serializers.assert_may_change_gate_kinds(
            self.request, environment, {instance.kind}
        )
        # The event and the deletion stand or fall together.
        with transaction.atomic():
            log.emit(
                environment,
                EventType.DR_GATE_DELETED,
                "Gate {gate_title} has been removed from the DR policy of infosystem "
                "{infosystem_name}.",
                **log.gate_context(instance),
            )
            instance.delete()

    @extend_schema(
        request=dr_serializers.DRGateReorderSerializer,
        responses={200: dr_serializers.DRGateSerializer(many=True)},
    )
    @action(detail=False, methods=["post"])
    def reorder(self, request):
        """Set the order of an infosystem's gates; within a position a
        recovery passes them in this order."""
        serializer = dr_serializers.DRGateReorderSerializer(
            data=request.data, context=self.get_serializer_context()
        )
        serializer.is_valid(raise_exception=True)
        ordered = serializer.validated_data["ordered"]
        with transaction.atomic():
            for index, gate in enumerate(ordered):
                if gate.order != index:
                    gate.order = index
                    gate.save(update_fields=["order", "modified"])
        return Response(
            dr_serializers.DRGateSerializer(
                gates.ordered(ordered), many=True, context=self.get_serializer_context()
            ).data
        )

    reorder_permissions = []


class DRPackageViewSet(DRGatedMixin, core_views.ReadOnlyActionsViewSet):
    queryset = models.DRPackage.objects.all().select_related(
        "environment", "environment__customer", "store", "operation"
    )
    serializer_class = dr_serializers.DRPackageSerializer
    filter_backends = (DjangoFilterBackend, filters.OrganizationMemberFilterBackend)
    filterset_class = dr_filters.DRPackageFilter
    environment_path = "environment"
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


class DRSettingLogMixin(_ModelViewSetHost):
    """The audit events of an organization's DR stores and profiles: on its
    feed, and on the feeds of the infosystems whose policies use the store
    or profile."""

    # The noun in the messages, the event types, and how a row is described.
    log_noun = ""
    log_events: dict = {}
    # Context keys kept off the infosystems' feeds (see log.emit_for_customer).
    log_owners_only: tuple = ()

    def _log_context(self, instance) -> dict:
        raise NotImplementedError

    def _log_environments(self, instance) -> list:
        raise NotImplementedError

    def _log(self, instance, change, **extra):
        log.emit_for_customer(
            instance.customer,
            self.log_events[change],
            f"DR {self.log_noun} {{{self.log_noun}_name}} of organization "
            f"{{customer_name}} has been {change}.",
            environments=self._log_environments(instance),
            owners_only=self.log_owners_only,
            **self._log_context(instance),
            **extra,
        )

    def perform_create(self, serializer):
        super().perform_create(serializer)
        self._log(serializer.instance, "created")

    def perform_update(self, serializer):
        before = log.snapshot(serializer.instance, serializer.validated_data)
        super().perform_update(serializer)
        changed = log.changes(serializer.instance, before)
        if changed:
            self._log(serializer.instance, "updated", changes=changed)

    def perform_destroy(self, instance):
        # The event and the deletion stand or fall together.
        with transaction.atomic():
            self._log(instance, "deleted")
            super().perform_destroy(instance)


class DRStoreViewSet(DRGatedMixin, DRSettingLogMixin, core_views.ActionsViewSet):
    queryset = models.DRStore.objects.all().select_related("customer")
    serializer_class = dr_serializers.DRStoreSerializer
    filter_backends = (DjangoFilterBackend, CustomerSettingFilterBackend)
    filterset_class = dr_filters.CustomerSettingFilter
    lookup_field = "uuid"
    access_declarations = {"create": [dr_serializers.CREATES_DR_SETTING]}
    update_permissions = partial_update_permissions = destroy_permissions = [
        permission_factory(PermissionEnum.UPDATE_INFOSYSTEM, ["customer"])
    ]
    log_noun = "store"
    log_events = {
        "created": EventType.DR_STORE_CREATED,
        "updated": EventType.DR_STORE_UPDATED,
        "deleted": EventType.DR_STORE_DELETED,
    }
    log_owners_only = log.STORE_OWNERS_ONLY

    def _log_context(self, instance):
        return log.store_context(instance)

    def _log_environments(self, instance):
        return log.environments_using_store(instance)


class DRProfileViewSet(DRGatedMixin, DRSettingLogMixin, core_views.ActionsViewSet):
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
    log_noun = "profile"
    log_events = {
        "created": EventType.DR_PROFILE_CREATED,
        "updated": EventType.DR_PROFILE_UPDATED,
        "deleted": EventType.DR_PROFILE_DELETED,
    }

    def _log_context(self, instance):
        return log.profile_context(instance)

    def _log_environments(self, instance):
        return log.environments_using_profile(instance)


class DRValidationRunViewSet(DRGatedMixin, core_views.ReadOnlyActionsViewSet):
    """Validation runs of the infosystems the caller sees, with their levels;
    ``?format=csv`` exports the filtered list, unpaginated."""

    queryset = (
        models.DRValidationRun.objects.all()
        .select_related("environment", "environment__customer", "operation", "package")
        .prefetch_related("levels")
    )
    serializer_class = dr_serializers.DRValidationRunSerializer
    filter_backends = (DjangoFilterBackend, filters.OrganizationMemberFilterBackend)
    filterset_class = dr_filters.DRValidationRunFilter
    environment_path = "environment"
    lookup_field = "uuid"
    renderer_classes = [*api_settings.DEFAULT_RENDERER_CLASSES, export.CSVRenderer]

    def list(self, request, *args, **kwargs):
        if getattr(request.accepted_renderer, "format", None) == "csv":
            runs = self.filter_queryset(self.get_queryset()).order_by(
                "environment__name", "-number"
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
        environments = get_scope_ids(
            user,
            environment_permissions.environment_content_type(),
            permission=PermissionEnum.UPDATE_INFOSYSTEM,
        )
        customers = get_scope_ids(
            user,
            ContentType.objects.get_for_model(structure_models.Customer),
            permission=PermissionEnum.UPDATE_INFOSYSTEM,
        )
        return queryset.filter(
            Q(environment_id__in=environments)
            | Q(environment__customer_id__in=customers)
        )


class DRStatusLinkViewSet(DRGatedMixin, core_views.ActionsViewSet):
    """Revocable, expiring links to an infosystem's protection status, for
    someone outside the portal. The token is returned once, on create."""

    queryset = models.DRStatusLink.objects.all().select_related(
        "environment", "environment__customer", "created_by"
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
        log.emit(
            link.environment,
            EventType.DR_STATUS_LINK_CREATED,
            "A status link to infosystem {infosystem_name} has been created.",
            link_uuid=link.uuid.hex,
            expires_at=link.expires_at.isoformat(),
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
            log.emit(
                link.environment,
                EventType.DR_STATUS_LINK_REVOKED,
                "A status link to infosystem {infosystem_name} has been revoked.",
                link_uuid=link.uuid.hex,
            )
        return Response(
            dr_serializers.DRStatusLinkSerializer(
                link, context=self.get_serializer_context()
            ).data
        )

    revoke_permissions = environment_permissions.on_parent_environment(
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
        # A status link is for someone outside the portal: it works while
        # the module is on for the manager who shared it.
        if not gating.is_on_for_anyone(enums.DISASTER_RECOVERY):
            raise Http404
        # The route always names the token.
        link = validation.active_link(cast(str, token))
        if link is None:
            raise Http404
        return Response(
            dr_serializers.DRPublicStatusSerializer(
                validation.public_status(link.environment)
            ).data
        )
