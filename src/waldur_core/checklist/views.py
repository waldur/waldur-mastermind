from django.db.models import Q
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema
from rest_framework import exceptions as rf_exceptions
from rest_framework import permissions as rf_permissions
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response

from waldur_core.core import access
from waldur_core.core import permissions as core_permissions
from waldur_core.core import views as core_views
from waldur_core.structure import filters as structure_filters

# Structure models imported dynamically to avoid circular dependencies
from . import copying, filters, models, serializers, utils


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


def acts_as_staff(request) -> bool:
    return request.user.is_active and core_permissions.has_staff_access(request)


def _granted(request, grants):
    queryset = models.Checklist.objects.none()
    for grant in grants:
        queryset = queryset | grant(request)
    return queryset


def granted_checklists(request):
    """The checklists a request that does not act as staff may edit: those the
    apps registered in ``utils.CHECKLIST_EDIT_GRANTS`` grant it."""
    return _granted(request, utils.CHECKLIST_EDIT_GRANTS)


def granted_readable_checklists(request):
    """The checklists a request that does not act as staff may read: those it
    may edit, and those ``utils.CHECKLIST_READ_GRANTS`` grant it."""
    return _granted(
        request, [*utils.CHECKLIST_EDIT_GRANTS, *utils.CHECKLIST_READ_GRANTS]
    )


EDITOR_ACCESS = access.custom(
    "Someone an app lets edit some checklists, on those alone: whoever may "
    "update a call (CALL.UPDATE), on the forms the call owns."
)
READER_ACCESS = access.custom(
    "Someone an app lets read some checklists, on those alone: whoever may "
    "update a call (CALL.UPDATE), on the forms the call uses or owns."
)


class IsStaffOrChecklistEditor(rf_permissions.BasePermission):
    """Staff; or, on the view's ``editor_actions``, someone an app lets read
    or edit some checklists (``utils.CHECKLIST_READ_GRANTS``,
    ``utils.CHECKLIST_EDIT_GRANTS``)."""

    def has_permission(self, request, view):
        if acts_as_staff(request):
            return True
        if getattr(view, "action", None) not in view.editor_actions:
            return False
        return view.reachable_checklists().exists()

    @classmethod
    def describe_access(cls, view, method, requires_authentication):
        if getattr(view, "action", None) in getattr(view, "editor_actions", ()):
            granted = (
                READER_ACCESS
                if method in rf_permissions.SAFE_METHODS
                else EDITOR_ACCESS
            )
            return [access.any_of(access.staff(), granted)]
        return [access.staff()]


class ChecklistEditorMixin:
    """Staff reach every checklist. Anyone else reaches, through the view's
    ``editor_actions``, only the checklists an app lets them read, changes
    only those it lets them edit, and changes none that has answers."""

    permission_classes = [rf_permissions.IsAuthenticated, IsStaffOrChecklistEditor]
    editor_actions = (
        "list",
        "retrieve",
        "create",
        "update",
        "partial_update",
        "destroy",
    )
    # The lookup from the view's model to its checklist.
    checklist_lookup = "checklist"
    # Lookups to other checklists it reveals, which must be editable too.
    revealed_checklist_lookups = ()

    def editable_checklists(self):
        """The checklists the request may edit; None when it may edit any."""
        if not hasattr(self, "_editable_checklists"):
            # Schema generation has no user whose roles could be read.
            self._editable_checklists = (
                None
                if getattr(self, "swagger_fake_view", False)
                or acts_as_staff(self.request)
                else granted_checklists(self.request)
            )
        return self._editable_checklists

    def readable_checklists(self):
        """The checklists the request may read; None when it may read any."""
        if self.editable_checklists() is None:
            return None
        if not hasattr(self, "_readable_checklists"):
            self._readable_checklists = granted_readable_checklists(self.request)
        return self._readable_checklists

    def reachable_checklists(self):
        """Those the request may read when it reads, those it may edit
        otherwise; None when it reaches any."""
        if self.request.method in rf_permissions.SAFE_METHODS:
            return self.readable_checklists()
        return self.editable_checklists()

    @access.shows(
        "All of it to staff. To anyone else, a read reaches only what belongs "
        "to the checklists an app lets them read, such as the forms a call "
        "uses to whoever may update the call; a change, only what belongs to "
        "those it lets them edit, such as the call's own forms."
    )
    def get_queryset(self):
        queryset = super().get_queryset()
        reachable = self.reachable_checklists()
        if reachable is None:
            return queryset
        for lookup in (self.checklist_lookup, *self.revealed_checklist_lookups):
            queryset = queryset.filter(**{f"{lookup}__in": reachable})
        return queryset

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["editable_checklists"] = self.editable_checklists()
        return context

    def refuse_answered(self, checklist):
        # Until it is settled which changes an answered form can take
        # (waldur-mastermind#1586), only staff change one.
        if (
            self.editable_checklists() is not None
            and models.Answer.objects.filter(question__checklist=checklist).exists()
        ):
            raise rf_exceptions.PermissionDenied(
                "People have answered this form: only staff can change it."
            )


class ChecklistEditGuardMixin(ChecklistEditorMixin):
    """Runs the checklist edit guards before a question, option or dependency
    is written, so a checklist an app has locked can't be changed from here."""

    # The field, on the model and its serializer, that leads to the checklist.
    checklist_field = "question"
    checklist_lookup = "question__checklist"

    @staticmethod
    def _checklist_of(related):
        return related if isinstance(related, models.Checklist) else related.checklist

    def _validate_editable(self, related):
        checklist = self._checklist_of(related)
        self.refuse_answered(checklist)
        utils.validate_checklist_editable(checklist)

    def perform_create(self, serializer):
        self._validate_editable(serializer.validated_data[self.checklist_field])
        super().perform_create(serializer)

    def perform_update(self, serializer):
        # A move to another checklist changes both the old and the new one.
        current = self._checklist_of(getattr(serializer.instance, self.checklist_field))
        self._validate_editable(current)
        if self.checklist_field in serializer.validated_data:
            target = self._checklist_of(serializer.validated_data[self.checklist_field])
            if target != current and self.editable_checklists() is not None:
                # Its conditions, or a group's questions, would span two forms.
                raise rf_exceptions.PermissionDenied(
                    "Only staff can move it to another form."
                )
            self._validate_editable(target)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        self._validate_editable(getattr(instance, self.checklist_field))
        super().perform_destroy(instance)


class ChecklistAdminView(ChecklistEditorMixin, core_views.ActionsViewSet):
    queryset = models.Checklist.objects.all().order_by("-created")
    serializer_class = serializers.ChecklistSerializer
    filter_backends = [
        DjangoFilterBackend,
        structure_filters.GenericRoleFilter,
    ]
    lookup_field = "uuid"
    filterset_class = filters.ChecklistFilter
    destroy_validators = [validate_checklist_unanswered]
    # Creating and deleting a checklist stay with staff.
    editor_actions = ("list", "retrieve", "questions", "update", "partial_update")
    checklist_lookup = "pk"

    def perform_update(self, serializer):
        checklist = serializer.instance
        if self.editable_checklists() is not None:
            for field in ("checklist_type", "organization"):
                if field in serializer.validated_data and serializer.validated_data[
                    field
                ] != getattr(checklist, field):
                    raise rf_exceptions.PermissionDenied(
                        "Only staff can change a form's type or organization."
                    )
        self.refuse_answered(checklist)
        utils.validate_checklist_editable(checklist)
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

    @extend_schema(
        description=(
            "Copy the checklist, with its questions, their options and their "
            "conditions, as '<name> (copy)'. Answers are not copied."
        ),
        request=None,
        responses={201: serializers.ChecklistSerializer},
    )
    @action(detail=True, methods=["post"])
    def duplicate(self, request, uuid=None):
        checklist = self.get_object()
        suffix = " (copy)"
        max_length = models.Checklist._meta.get_field("name").max_length
        name = checklist.name[: max_length - len(suffix)] + suffix
        copy = copying.copy_checklist(checklist, name)
        serializer = serializers.ChecklistSerializer(copy, context={"request": request})
        return Response(serializer.data, status=status.HTTP_201_CREATED)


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
    filterset_class = filters.QuestionFilter
    destroy_validators = [validate_question_unanswered]
    checklist_field = "checklist"
    checklist_lookup = "checklist"
    # A question's copy stays in its checklist.
    editor_actions = (*ChecklistEditGuardMixin.editor_actions, "duplicate")

    @extend_schema(
        description=(
            "Copy the question right after it in its checklist, as "
            "'<text> (copy)', with its "
            "options and its own conditions; a repeating group is copied with "
            "its questions. Conditions of other questions on it are not copied."
        ),
        request=None,
        responses={201: serializers.QuestionAdminSerializer},
    )
    @action(detail=True, methods=["post"])
    def duplicate(self, request, uuid=None):
        question = self.get_object()
        if self.editable_checklists() is not None:
            self.refuse_answered(question.checklist)
            # The copy would keep it, as a condition of this form on another.
            if (
                models.QuestionDependency.objects.filter(
                    Q(question=question) | Q(question__parent=question)
                )
                .exclude(depends_on_question__checklist_id=question.checklist_id)
                .exists()
            ):
                raise rf_exceptions.PermissionDenied(
                    "A condition of this question depends on another form: only "
                    "staff can copy it."
                )
        utils.validate_checklist_editable(question.checklist)
        copy = copying.copy_question(question)
        serializer = serializers.QuestionAdminSerializer(
            copy, context={"request": request}
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def perform_destroy(self, instance):
        # Deleting it would delete that form's condition too.
        if (
            self.editable_checklists() is not None
            and models.QuestionDependency.objects.filter(depends_on_question=instance)
            .exclude(question__checklist_id=instance.checklist_id)
            .exists()
        ):
            raise rf_exceptions.PermissionDenied(
                "A question of another form depends on this one: only staff can "
                "delete it."
            )
        super().perform_destroy(instance)


class QuestionOptionAdminViewSet(ChecklistEditGuardMixin, core_views.ActionsViewSet):
    queryset = models.QuestionOption.objects.select_related("question").order_by(
        "question__checklist", "question"
    )
    serializer_class = serializers.QuestionOptionsAdminSerializer
    filter_backends = [
        DjangoFilterBackend,
        structure_filters.GenericRoleFilter,
    ]
    lookup_field = "uuid"
    filterset_class = filters.QuestionOptionFilter


class QuestionDependencyViewSet(ChecklistEditGuardMixin, core_views.ActionsViewSet):
    serializer_class = serializers.QuestionDependencySerializer
    lookup_field = "uuid"
    queryset = models.QuestionDependency.objects.all()
    filterset_class = filters.QuestionDependencyFilter
    # A condition names the question it depends on, which staff may have
    # picked in another form.
    revealed_checklist_lookups = ("depends_on_question__checklist",)
