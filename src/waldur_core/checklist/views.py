from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema
from rest_framework import exceptions as rf_exceptions
from rest_framework import permissions as rf_permissions
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response

from waldur_core.core import permissions as core_permissions
from waldur_core.core import views as core_views
from waldur_core.structure import filters as structure_filters

# Structure models imported dynamically to avoid circular dependencies
from . import filters, models, serializers, utils


def get_score(num, den):
    return round(100 * num / max(1, den), 2)


def validate_checklist_unanswered(checklist):
    """A form people have filled in keeps their answers: deleting it would
    delete those with it. Detach it from what uses it instead."""
    if models.Answer.objects.filter(question__checklist=checklist).exists():
        raise rf_exceptions.ValidationError(
            "The checklist has answers, which deleting it would delete too."
        )


def validate_question_unanswered(question):
    if models.Answer.objects.filter(question=question).exists():
        raise rf_exceptions.ValidationError(
            "The question has answers, which deleting it would delete too."
        )


class ChecklistEditGuardMixin:
    """Runs the checklist edit guards before a question, option or dependency
    is written, so a checklist an app has locked can't be changed from here."""

    # The field, on the model and its serializer, that leads to the checklist.
    checklist_field = "question"

    def _validate_editable(self, related):
        checklist = (
            related if isinstance(related, models.Checklist) else related.checklist
        )
        utils.validate_checklist_editable(checklist)

    def perform_create(self, serializer):
        self._validate_editable(serializer.validated_data[self.checklist_field])
        super().perform_create(serializer)

    def perform_update(self, serializer):
        # A move to another checklist changes both the old and the new one.
        self._validate_editable(getattr(serializer.instance, self.checklist_field))
        if self.checklist_field in serializer.validated_data:
            self._validate_editable(serializer.validated_data[self.checklist_field])
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        self._validate_editable(getattr(instance, self.checklist_field))
        super().perform_destroy(instance)


class ChecklistAdminView(core_views.ActionsViewSet):
    queryset = models.Checklist.objects.all().order_by("-created")
    serializer_class = serializers.ChecklistSerializer
    filter_backends = [
        DjangoFilterBackend,
        structure_filters.GenericRoleFilter,
    ]
    lookup_field = "uuid"
    permission_classes = [rf_permissions.IsAuthenticated, core_permissions.IsStaff]
    filterset_class = filters.ChecklistFilter
    destroy_validators = [validate_checklist_unanswered]

    def perform_update(self, serializer):
        utils.validate_checklist_editable(serializer.instance)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        utils.validate_checklist_editable(instance)
        super().perform_destroy(instance)

    @extend_schema(
        description="Return checklist questions.",
        request=None,
        responses=serializers.QuestionAdminSerializer(many=True),
        operation_id="checklists_admin_checklist_questions",
    )
    @action(detail=True, methods=["get"])
    def questions(self, request, uuid=None):
        checklist = self.get_object()
        questions = (
            checklist.questions.all()
            .order_by("order", "id")
            .select_related("section", "parent")
        )

        page = self.paginate_queryset(questions)
        if page is not None:
            serializer = serializers.QuestionAdminSerializer(
                page, context={"request": request}, many=True
            )
            return self.get_paginated_response(serializer.data)

        serializer = serializers.QuestionAdminSerializer(
            questions, context={"request": request}, many=True
        )
        return Response(serializer.data, status=status.HTTP_200_OK)


class QuestionsAdminView(ChecklistEditGuardMixin, core_views.ActionsViewSet):
    queryset = (
        models.Question.objects.all()
        .order_by("-checklist__created", "order", "id")
        .select_related("section", "parent")
    )
    serializer_class = serializers.QuestionAdminSerializer
    filter_backends = [
        DjangoFilterBackend,
        structure_filters.GenericRoleFilter,
    ]
    lookup_field = "uuid"
    permission_classes = [rf_permissions.IsAuthenticated, core_permissions.IsStaff]
    filterset_class = filters.QuestionFilter
    destroy_validators = [validate_question_unanswered]
    checklist_field = "checklist"


class QuestionOptionAdminViewSet(ChecklistEditGuardMixin, core_views.ActionsViewSet):
    queryset = models.QuestionOption.objects.select_related("question").order_by(
        "question__checklist", "question"
    )
    serializer_class = serializers.QuestionOptionsAdminSerializer
    filter_backends = [
        DjangoFilterBackend,
        structure_filters.GenericRoleFilter,
    ]
    permission_classes = [rf_permissions.IsAuthenticated, core_permissions.IsStaff]
    lookup_field = "uuid"
    filterset_class = filters.QuestionOptionFilter


class QuestionDependencyViewSet(ChecklistEditGuardMixin, core_views.ActionsViewSet):
    serializer_class = serializers.QuestionDependencySerializer
    permission_classes = [rf_permissions.IsAuthenticated, core_permissions.IsStaff]
    lookup_field = "uuid"
    queryset = models.QuestionDependency.objects.all()
    filterset_class = filters.QuestionDependencyFilter
