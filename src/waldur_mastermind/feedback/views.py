import datetime
import uuid
from dataclasses import asdict

from django.db import transaction
from django.db.models import Prefetch, ProtectedError
from django.http import FileResponse
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import decorators, exceptions, status
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from waldur_core.checklist import locks as checklist_locks
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist import serializers as checklist_serializers
from waldur_core.checklist.mixins import UserChecklistMixin
from waldur_core.core import access
from waldur_core.core import exceptions as core_exceptions
from waldur_core.core import validators as core_validators
from waldur_core.core.facets import FacetsMixin
from waldur_core.core.models import User
from waldur_core.core.views import ActionsViewSet
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.structure import permissions as structure_permissions
from waldur_mastermind.marketplace.settings_groups import ServiceDeskSettings

from . import audience, enums, exports, filters, models, serializers, tasks, utils


@access.describes(access.owned("The caller's own feedback request."), needs_object=True)
def is_request_owner(request, view, obj=None):
    if obj is not None and obj.user != request.user:
        raise exceptions.PermissionDenied()


def survey_is_open(feedback_request):
    if not feedback_request.survey.is_open:
        raise core_exceptions.IncorrectStateException("The survey is closed.")


def lock_pending(feedback_request):
    """Lock the request row and re-check it is still pending."""
    locked = models.FeedbackRequest.objects.select_for_update().get(
        pk=feedback_request.pk
    )
    if locked.state != models.FeedbackRequest.States.PENDING:
        raise core_exceptions.IncorrectStateException(
            "The request is no longer pending."
        )
    return locked


CHECK_USER_PARAMETER = OpenApiParameter(
    name="user_uuid",
    type=uuid.UUID,
    location=OpenApiParameter.QUERY,
    required=True,
    description="The user to check against the audience.",
    extensions={"x-waldur-operation-id": "users_retrieve"},
)


def get_check(owner, user):
    results = audience.check_user(owner, user)
    return {
        "matched": any(result.matched for result in results),
        "rules": [asdict(result) for result in results],
    }


def check_user_response(owner, request):
    query = serializers.FeedbackCheckUserQuerySerializer(data=request.query_params)
    query.is_valid(raise_exception=True)
    try:
        user = User.objects.get(uuid=query.validated_data["user_uuid"])
    except User.DoesNotExist:
        raise exceptions.ValidationError({"user_uuid": "Unknown user."})
    return Response(
        serializers.FeedbackAudienceCheckSerializer(get_check(owner, user)).data
    )


class FeedbackSurveyViewSet(ActionsViewSet):
    queryset = models.FeedbackSurvey.objects.select_related(
        "checklist"
    ).prefetch_related(
        "audience_rules__roles",
        "audience_rules__customers",
        "audience_rules__offerings",
        "audience_rules__users",
    )
    serializer_class = serializers.FeedbackSurveyDetailSerializer
    # The question set stays out of the list, to keep it light.
    list_serializer_class = serializers.FeedbackSurveySerializer
    filter_backends = [DjangoFilterBackend]
    filterset_class = filters.FeedbackSurveyFilterSet
    lookup_field = "uuid"
    safe_methods_permissions = [structure_permissions.is_staff_or_support]
    unsafe_methods_permissions = [structure_permissions.is_staff_or_support]

    @extend_schema(
        description="Return the survey to show the current user now, if any, "
        "and count it as a prompt.",
        request=None,
        responses={
            status.HTTP_200_OK: serializers.FeedbackPromptSerializer,
            status.HTTP_204_NO_CONTENT: None,
        },
    )
    @decorators.action(detail=False, methods=["post"])
    def prompt(self, request):
        feedback_request = utils.get_prompt(request.user)
        if not feedback_request:
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response(serializers.FeedbackPromptSerializer(feedback_request).data)

    prompt_permissions = []
    access_declarations = {
        "prompt": [access.owned("The caller's own pending feedback request, if any.")]
    }

    @transaction.atomic
    def perform_destroy(self, instance):
        checklist = instance.checklist
        # The form first, then the survey, as a change to the form locks them.
        checklist_locks.lock_checklists([checklist])
        instance.delete()
        # Something outside feedback, such as a proposal workflow step, may
        # still protect it; the savepoint keeps that refusal from undoing the
        # survey delete, and the checklist stays with its other user.
        try:
            with transaction.atomic():
                checklist.delete()
        except ProtectedError:
            pass

    @extend_schema(responses=serializers.FeedbackSurveySummarySerializer)
    @decorators.action(detail=True, methods=["get"])
    def summary(self, request, uuid=None):
        survey = self.get_object()
        return Response(
            serializers.FeedbackSurveySummarySerializer(
                utils.get_survey_summary(survey)
            ).data
        )

    @extend_schema(responses=serializers.FeedbackAudienceSizeSerializer)
    @decorators.action(detail=True, methods=["get"])
    def audience_size(self, request, uuid=None):
        return Response({"count": audience.get_audience_size(self.get_object())})

    @extend_schema(
        parameters=[CHECK_USER_PARAMETER],
        responses=serializers.FeedbackAudienceCheckSerializer,
    )
    @decorators.action(detail=True, methods=["get"])
    def check_user(self, request, uuid=None):
        return check_user_response(self.get_object(), request)


class FeedbackRequestViewSet(UserChecklistMixin, ActionsViewSet):
    queryset = models.FeedbackRequest.objects.all()
    serializer_class = serializers.FeedbackRequestSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_class = filters.FeedbackRequestFilterSet
    lookup_field = "uuid"
    disabled_actions = [
        "create",
        "update",
        "partial_update",
        "destroy",
        "checklist_template",
    ]

    checklist_permissions = [is_request_owner]
    completion_status_permissions = [is_request_owner]
    submit_answers_permissions = [is_request_owner]
    later_permissions = [is_request_owner]
    dismiss_permissions = [is_request_owner]

    pending_validators = [
        core_validators.StateValidator(models.FeedbackRequest.States.PENDING),
        survey_is_open,
    ]
    submit_answers_validators = later_validators = dismiss_validators = (
        pending_validators
    )

    def get_object(self):
        # The validators, the checklist mixin and the actions each ask for it.
        if not hasattr(self, "_object"):
            self._object = super().get_object()
        return self._object

    @access.shows("The caller's own feedback requests; staff and support see all.")
    def get_queryset(self):
        queryset = (
            super()
            .get_queryset()
            .select_related("survey", "user")
            .prefetch_related(
                Prefetch(
                    "checklist_completions",
                    queryset=checklist_models.ChecklistCompletion.objects.prefetch_related(
                        "answers__question__question_options",
                        "answers__question__children__dependencies",
                    ),
                )
            )
        )
        user = self.request.user
        if user.is_staff or user.is_support:
            return queryset
        return queryset.filter(user=user)

    @extend_schema(
        description="Submit answers. A complete submission marks the request answered.",
        request=checklist_serializers.AnswerSubmitSerializer(many=True),
        responses={200: checklist_serializers.AnswerSubmitResponseSerializer},
    )
    @decorators.action(detail=True, methods=["post"])
    @transaction.atomic
    def submit_answers(self, request, uuid=None):
        lock_pending(self.get_object())
        response = super().submit_answers(request, uuid)
        feedback_request = self.get_object()
        feedback_request.refresh_from_db()
        completion = feedback_request.checklist_completion
        if completion and utils.is_answered(completion):
            feedback_request.state = models.FeedbackRequest.States.ANSWERED
            feedback_request.answered_at = timezone.now()
            feedback_request.save(update_fields=["state", "answered_at", "modified"])
            event_logger.emit(
                "User {user_username} has answered feedback survey {survey_name}.",
                event_type=EventType.FEEDBACK_SURVEY_ANSWERED,
                event_context={
                    "user": request.user,
                    "survey_name": feedback_request.survey.name,
                    "survey_uuid": feedback_request.survey.uuid.hex,
                },
                scopes=[request.user],
            )
        return response

    @extend_schema(
        description="Postpone the prompt. Answers given so far are kept as a draft, "
        "leaving out any that are not valid; the request stays pending.",
        request=checklist_serializers.AnswerSubmitSerializer(many=True),
        responses={status.HTTP_200_OK: None},
    )
    @decorators.action(detail=True, methods=["post"])
    @transaction.atomic
    def later(self, request, uuid=None):
        feedback_request = lock_pending(self.get_object())
        completion = feedback_request.checklist_completion
        if completion and isinstance(request.data, list):
            # Leave out the invalid answers, so one doesn't lose the rest.
            # The rest are judged together, as they are saved together: an
            # answer may decide which of another's rules apply. Dropping one
            # may make another invalid, so this repeats until all stand.
            kept = list(request.data)
            draft = []
            while kept:
                serializer = checklist_serializers.AnswerSubmitSerializer(
                    data=kept,
                    many=True,
                    context={"completion": completion, "request": request},
                )
                if serializer.is_valid():
                    draft = serializer.validated_data
                    break
                errors = serializer.errors
                invalid = (
                    {index for index, error in enumerate(errors) if error}
                    if isinstance(errors, list)
                    else {int(index) for index in errors if str(index).isdigit()}
                )
                if not invalid:
                    break
                kept = [item for index, item in enumerate(kept) if index not in invalid]
            self.save_answers(completion, draft, request.user)
        feedback_request.snoozed_until = timezone.now() + datetime.timedelta(
            days=feedback_request.survey.snooze_days
        )
        feedback_request.save(update_fields=["snoozed_until", "modified"])
        return Response(status=status.HTTP_200_OK)

    @extend_schema(request=None, responses={status.HTTP_200_OK: None})
    @decorators.action(detail=True, methods=["post"])
    @transaction.atomic
    def dismiss(self, request, uuid=None):
        feedback_request = lock_pending(self.get_object())
        feedback_request.state = models.FeedbackRequest.States.DISMISSED
        feedback_request.save(update_fields=["state", "modified"])
        return Response(status=status.HTTP_200_OK)


class FeedbackCollectorViewSet(ActionsViewSet):
    queryset = models.FeedbackCollector.objects.prefetch_related(
        "audience_rules__roles",
        "audience_rules__customers",
        "audience_rules__offerings",
        "audience_rules__users",
    )
    serializer_class = serializers.FeedbackCollectorSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_class = filters.FeedbackCollectorFilterSet
    lookup_field = "uuid"
    safe_methods_permissions = [structure_permissions.is_staff_or_support]
    unsafe_methods_permissions = [structure_permissions.is_staff_or_support]

    @extend_schema(
        description="The collector the current user would send feedback to now, "
        "if any.",
        responses={
            status.HTTP_200_OK: serializers.FeedbackCollectorPublicSerializer,
            status.HTTP_204_NO_CONTENT: None,
        },
    )
    @decorators.action(detail=False, methods=["get"])
    def available(self, request):
        collector = utils.get_available_collector(request.user)
        if not collector:
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response(serializers.FeedbackCollectorPublicSerializer(collector).data)

    available_permissions = []
    access_declarations = {
        "available": [
            access.owned("The collector whose audience includes the caller, if any.")
        ]
    }

    @extend_schema(responses=serializers.FeedbackAudienceSizeSerializer)
    @decorators.action(detail=True, methods=["get"])
    def audience_size(self, request, uuid=None):
        return Response({"count": audience.get_audience_size(self.get_object())})

    @extend_schema(
        parameters=[CHECK_USER_PARAMETER],
        responses=serializers.FeedbackAudienceCheckSerializer,
    )
    @decorators.action(detail=True, methods=["get"])
    def check_user(self, request, uuid=None):
        return check_user_response(self.get_object(), request)

    @extend_schema(
        description="Who rules being edited would reach, for collectors and "
        "surveys alike, before they are saved.",
        request=serializers.FeedbackAudienceDraftSerializer,
        responses=serializers.FeedbackAudiencePreviewSerializer,
    )
    @decorators.action(detail=False, methods=["post"])
    def audience_preview(self, request):
        serializer = serializers.FeedbackAudienceDraftSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data.get("user")
        with transaction.atomic():
            # The matcher reads rules from the database, so they are saved
            # on a throwaway collector and rolled back.
            owner = models.FeedbackCollector.objects.create(
                name="Audience preview", is_active=False
            )
            serializers.AudienceRulesMixin().save_rules(
                owner, serializer.validated_data["audience_rules"]
            )
            data = {
                "count": audience.get_audience_size(owner),
                "check": get_check(owner, user) if user else None,
            }
            transaction.set_rollback(True)
        return Response(serializers.FeedbackAudiencePreviewSerializer(data).data)


def support_is_enabled(report):
    if not ServiceDeskSettings.load().enabled:
        raise exceptions.ValidationError("Support is disabled.")


def not_escalated(report):
    if report.issue_id:
        raise exceptions.ValidationError("The report is already escalated.")


class FeedbackReportViewSet(FacetsMixin, ActionsViewSet):
    queryset = models.FeedbackReport.objects.select_related(
        "user", "collector", "assignee", "issue"
    )
    filter_backends = [DjangoFilterBackend]
    filterset_class = filters.FeedbackReportFilterSet
    facet_fields = filters.FEEDBACK_REPORT_FACETS
    lookup_field = "uuid"
    disabled_actions = ["update"]
    throttle_scope = "feedback_report"

    create_permissions = []
    partial_update_permissions = [structure_permissions.is_staff_or_support]
    destroy_permissions = [structure_permissions.is_staff]
    escalate_permissions = [structure_permissions.is_staff_or_support]
    escalate_validators = [support_is_enabled, not_escalated]
    access_declarations = {
        "create": [
            access.custom(
                "Any user in the audience of an open collector; the serializer "
                "refuses everyone else."
            )
        ]
    }

    def get_throttles(self):
        # Only sending is throttled; triage and reading are not.
        if self.action == "create":
            return [ScopedRateThrottle()]
        # The default ScopedRateThrottle would read throttle_scope too.
        return [
            throttle
            for throttle in super().get_throttles()
            if not isinstance(throttle, ScopedRateThrottle)
        ]

    def get_serializer_class(self):
        user = self.request.user
        if self.action == "partial_update":
            return serializers.FeedbackReportTriageSerializer
        # Everyone sends a report the same way; triage fields come later.
        if self.action == "create":
            return serializers.FeedbackReportSerializer
        # The schema is generated without a user and shows every field.
        if getattr(self, "swagger_fake_view", False) or (
            user.is_staff or user.is_support
        ):
            return serializers.FeedbackReportStaffSerializer
        return serializers.FeedbackReportSerializer

    @access.shows("The caller's own reports; staff and support see all.")
    def get_queryset(self):
        queryset = super().get_queryset()
        user = self.request.user
        if user.is_staff or user.is_support:
            return queryset
        return queryset.filter(user=user)

    def perform_create(self, serializer):
        report = serializer.save()
        event_logger.emit(
            "User {user_username} has sent feedback.",
            event_type=EventType.FEEDBACK_REPORT_CREATED,
            event_context={
                "user": report.user,
                "report_uuid": report.uuid.hex,
                "sentiment": report.sentiment,
            },
            scopes=[report.user],
        )

    def perform_update(self, serializer):
        was_closed = serializer.instance.is_closed
        report = serializer.save()
        if report.is_closed and not was_closed and report.resolution_message:
            transaction.on_commit(
                lambda: tasks.notify_report_closed.delay(report.uuid.hex)
            )

    def perform_destroy(self, instance):
        utils.delete_reports([instance], self.request.user)

    @extend_schema(
        description="Delete every listed report, or none of them if any is unknown.",
        request=serializers.FeedbackReportBulkDeleteSerializer,
        responses={
            status.HTTP_200_OK: serializers.FeedbackReportBulkDeleteResultSerializer
        },
    )
    @decorators.action(detail=False, methods=["post"])
    def bulk_delete(self, request):
        serializer = serializers.FeedbackReportBulkDeleteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        uuids = set(serializer.validated_data["uuids"])
        reports = list(self.get_queryset().filter(uuid__in=uuids))
        unknown = uuids - {report.uuid for report in reports}
        if unknown:
            raise exceptions.ValidationError(
                {
                    "uuids": "Unknown reports: "
                    + ", ".join(sorted(item.hex for item in unknown))
                }
            )
        count = utils.delete_reports(reports, request.user)
        return Response(
            serializers.FeedbackReportBulkDeleteResultSerializer({"count": count}).data
        )

    bulk_delete_permissions = [structure_permissions.is_staff]

    @extend_schema(
        description="Set the id of the ticket a vendor opened for the report. "
        "A blank id clears it.",
        request=serializers.FeedbackReportBackendIdSerializer,
        responses={status.HTTP_200_OK: serializers.FeedbackReportStaffSerializer},
    )
    @decorators.action(detail=True, methods=["post"])
    @transaction.atomic
    def set_backend_id(self, request, uuid=None):
        serializer = serializers.FeedbackReportBackendIdSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        report = models.FeedbackReport.objects.select_for_update().get(
            pk=self.get_object().pk
        )
        utils.set_backend_id(
            report, serializer.validated_data["backend_id"], request.user
        )
        return Response(
            serializers.FeedbackReportStaffSerializer(
                report, context=self.get_serializer_context()
            ).data
        )

    set_backend_id_permissions = [structure_permissions.is_staff]

    @extend_schema(
        description="Set vendor ticket ids from a list of rows. Each row gets "
        "a status: set, unchanged, conflict (the report has a different id), "
        "unknown (no such report) or invalid. A dry run changes nothing; "
        "otherwise set rows, and conflict rows with overwrite, are applied "
        "together.",
        request=serializers.FeedbackReportBackendIdImportSerializer,
        responses={
            status.HTTP_200_OK: serializers.FeedbackReportBackendIdImportResultSerializer
        },
    )
    @decorators.action(detail=False, methods=["post"])
    def import_backend_ids(self, request):
        serializer = serializers.FeedbackReportBackendIdImportSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)
        dry_run = serializer.validated_data["dry_run"]
        rows = utils.import_backend_ids(
            serializer.validated_data["rows"],
            request.user,
            dry_run=dry_run,
            overwrite=serializer.validated_data["overwrite"],
        )
        counts = dict.fromkeys(enums.BackendIdImportStatuses.values, 0)
        for row in rows:
            counts[row.status] += 1
        result = {
            "dry_run": dry_run,
            "rows": [asdict(row) for row in rows],
            "counts": counts,
        }
        return Response(
            serializers.FeedbackReportBackendIdImportResultSerializer(result).data
        )

    import_backend_ids_permissions = [structure_permissions.is_staff]
    facets_permissions = [structure_permissions.is_staff_or_support]

    @extend_schema(
        description="Download an anonymised zip of the reports the list filters "
        "match, or of the listed ones, to share with vendors. Only screenshots "
        "flagged as shareable go into it.",
        request=serializers.FeedbackReportExportSerializer,
        responses={(200, "application/zip"): OpenApiTypes.BINARY},
        filters=True,
    )
    @decorators.action(detail=False, methods=["post"])
    def export(self, request):
        serializer = serializers.FeedbackReportExportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        options = dict(serializer.validated_data)
        uuids = options.pop("uuids", None)
        options["triage_fields"] = sorted(options["triage_fields"])

        reports = self.filter_queryset(self.get_queryset())
        if uuids is not None:
            uuids = set(uuids)
            reports = reports.filter(uuid__in=uuids)
            unknown = uuids - set(reports.values_list("uuid", flat=True))
            if unknown:
                raise exceptions.ValidationError(
                    {
                        "uuids": "Unknown reports, or ones the filters leave out: "
                        + ", ".join(sorted(item.hex for item in unknown))
                    }
                )
        count = reports.count()
        if not count:
            raise exceptions.ValidationError("No reports to export.")
        if count > exports.MAX_REPORTS:
            raise exceptions.ValidationError(
                f"{count} reports match; at most {exports.MAX_REPORTS} can be "
                "exported at once. Narrow the selection."
            )

        selection = {}
        if uuids is not None:
            selection["uuids"] = sorted(item.hex for item in uuids)
        filters_used = {
            key: values[0] if len(values) == 1 else values
            for key, values in request.query_params.lists()
        }
        if filters_used:
            selection["filters"] = filters_used
        output = exports.build_zip(reports, options, selection)
        try:
            # The event keeps the filter values the manifest withholds.
            event_logger.emit(
                "User {user_username} has exported {count} feedback report(s).",
                event_type=EventType.FEEDBACK_REPORTS_EXPORTED,
                event_context={
                    "user": request.user,
                    "count": count,
                    "options": options,
                    "selection": selection,
                },
                scopes=[request.user],
            )
            stamp = timezone.now().strftime("%Y%m%d-%H%M%S")
            # Closes the file once it has been sent.
            return FileResponse(
                output,
                as_attachment=True,
                filename=f"feedback-reports-{stamp}.zip",
                content_type="application/zip",
            )
        except BaseException:
            output.close()
            raise

    export_permissions = [structure_permissions.is_staff]

    @extend_schema(
        description="Create a support request from the report, with the author "
        "as caller and the screenshot attached, and link it to the report.",
        request=None,
        responses={status.HTTP_200_OK: serializers.FeedbackReportStaffSerializer},
    )
    @decorators.action(detail=True, methods=["post"])
    @transaction.atomic
    def escalate(self, request, uuid=None):
        report = models.FeedbackReport.objects.select_for_update().get(
            pk=self.get_object().pk
        )
        not_escalated(report)
        utils.escalate_report(report)
        return Response(serializers.FeedbackReportStaffSerializer(report).data)
