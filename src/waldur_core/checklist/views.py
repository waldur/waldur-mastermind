import contextlib
from typing import Any, cast

from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Value
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema
from rest_framework import exceptions as rf_exceptions
from rest_framework import permissions as rf_permissions
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from waldur_core.core import access
from waldur_core.core import permissions as core_permissions
from waldur_core.core import views as core_views
from waldur_core.structure import filters as structure_filters

# Structure models imported dynamically to avoid circular dependencies
from . import (
    answered_changes,
    copying,
    filters,
    hidden_answers,
    models,
    reordering,
    serializers,
    utils,
)
from .locks import lock_checklists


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
            f'Question "{question.description}" has answers, which deleting it '
            "would delete too."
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


def granted_deletable_checklists(request):
    """The checklists a request that does not act as staff may delete: those
    ``utils.CHECKLIST_DELETE_GRANTS`` grant it, of those it may edit."""
    return _granted(request, utils.CHECKLIST_DELETE_GRANTS) & granted_checklists(
        request
    )


def may_make_checklists(request) -> bool:
    """Whether a request that does not act as staff may make some checklist
    (``utils.CHECKLIST_CREATE_GRANTS``)."""
    return any(
        grant(request).organizations.exists() for grant in utils.CHECKLIST_CREATE_GRANTS
    )


def check_may_make_checklist(request, checklist_type, organization):
    """Refuses a request that does not act as staff to make a checklist of
    ``checklist_type`` for ``organization`` unless an app grants it."""
    for grant in utils.CHECKLIST_CREATE_GRANTS:
        allowed = grant(request)
        if (
            checklist_type in allowed.checklist_types
            and organization is not None
            and allowed.organizations.filter(pk=organization.pk).exists()
        ):
            return
    raise rf_exceptions.PermissionDenied(
        "You may not make a checklist of this type for this organization."
    )


EDITOR_ACCESS = access.custom(
    "Someone an app lets edit some checklists, on those alone: whoever may "
    "update a call (CALL.UPDATE), on the forms the call owns; whoever may "
    "create calls in an organization (CALL.CREATE), on its form templates."
)
READER_ACCESS = access.custom(
    "Someone an app lets read some checklists, on those alone: whoever may "
    "update a call (CALL.UPDATE), on the forms the call uses or owns; they, "
    "and whoever may create calls in an organization (CALL.CREATE), on the "
    "form templates of the organization and the portal."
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
        return view.editor_may_act()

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


class ChecklistEditorMixin(viewsets.ModelViewSet):
    """Staff reach every checklist. Anyone else reaches, through the view's
    ``editor_actions``, only the checklists an app lets them read, and changes
    only those it lets them edit; once people have answered one, only in the
    ways ``answered_changes`` allows."""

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

    def editor_may_act(self) -> bool:
        """Whether a request that does not act as staff may take the view's
        action at all: it reaches some checklist."""
        return self.reachable_checklists().exists()

    @access.shows(
        "All of it to staff. To anyone else, a read reaches only what belongs "
        "to the checklists an app lets them read, such as the forms a call "
        "uses to whoever may update the call; a change, only what belongs to "
        "those it lets them edit, such as the call's own forms."
    )
    def get_queryset(self):
        queryset = self.annotate_queryset(super().get_queryset())
        reachable = self.reachable_checklists()
        if reachable is None:
            return queryset
        for lookup in (self.checklist_lookup, *self.revealed_checklist_lookups):
            queryset = queryset.filter(**{f"{lookup}__in": reachable})
        return queryset

    def annotate_queryset(self, queryset):
        """What the view's serializer reads in one query for every row."""
        return queryset

    def get_serializer_context(self):
        context = cast("dict[str, Any]", super().get_serializer_context())
        context["editable_checklists"] = self.editable_checklists()
        return context

    def limits_answered_changes(self) -> bool:
        """Whether a form people have answered takes only the changes that
        keep their answers valid. Staff are not limited."""
        return self.editable_checklists() is not None


@contextlib.contextmanager
def deleted_meanwhile_not_found():
    """For reads before the lock: what they follow may be deleted, with its
    form, by a change that held it."""
    try:
        yield
    except ObjectDoesNotExist:
        raise rf_exceptions.NotFound()


class ChangedMeanwhile(rf_exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "It was moved to another form meanwhile: try again."
    default_code = "changed_meanwhile"


class ChecklistEditGuardMixin(ChecklistEditorMixin):
    """Runs the checklist edit guards before a question, option or dependency
    is written, so a checklist an app has locked can't be changed from here.

    Changes to one checklist take turns, as its copies and reorders do: each
    is checked, then saved, against what the one before it saved, so two can
    neither undo each other nor between them break a rule, such as a question
    inside a section that depends on it. A change works out every checklist
    it touches, locks them all at once in a transaction of its own, then reads
    and checks what it changes again.

    Conditions across forms, which only staff set, are locked at both ends,
    not along a chain of them: a loop through a section that spans three or
    more forms, made by two such changes at once, is not ruled out."""

    # The field, on the model and its serializer, that leads to the checklist.
    checklist_field = "question"
    checklist_lookup = "question__checklist"

    @staticmethod
    def _checklist_of(related):
        return related if isinstance(related, models.Checklist) else related.checklist

    def checklists_of(self, related, depends_on=None):
        """The checklists a change of ``related`` (and, for a condition, of
        the question it depends on) is checked against."""
        checklists = [self._checklist_of(related)]
        if depends_on is not None:
            checklists.append(depends_on.checklist)
        return checklists

    def _checklists_of_object(self, obj):
        return self.checklists_of(
            getattr(obj, self.checklist_field),
            getattr(obj, "depends_on_question", None),
        )

    def _checklists_of_attrs(self, attrs, instance=None):
        return self.checklists_of(
            attrs.get(self.checklist_field) or getattr(instance, self.checklist_field),
            attrs.get("depends_on_question")
            or getattr(instance, "depends_on_question", None),
        )

    def checklists_touched_by_destroy(self, obj):
        """The checklists deleting ``obj`` changes."""
        return self._checklists_of_object(obj)

    def _check_locked(self, checklists):
        # Named by the request, but moved meanwhile to a checklist this
        # request did not lock: it would be checked unguarded.
        if not {checklist.pk for checklist in checklists} <= getattr(
            self, "_locked_checklists", set()
        ):
            raise ChangedMeanwhile()

    def _locked_write(self, checklists, write):
        """``write()``, with ``checklists`` locked until it is saved."""
        with transaction.atomic():
            self._locked_checklists = set(lock_checklists(checklists))
            return write()

    def get_object(self):
        obj = super().get_object()
        locked = getattr(self, "_locked_checklists", None)
        # Read again under the lock: moved meanwhile to a checklist this
        # request did not lock, it would be changed unguarded.
        if (
            locked is not None
            and not {checklist.pk for checklist in self._checklists_of_object(obj)}
            <= locked
        ):
            raise ChangedMeanwhile()
        return obj

    def create(self, request, *args, **kwargs):
        # Validated once to tell which checklists it touches, and again,
        # in ``super().create``, once they are locked.
        with deleted_meanwhile_not_found():
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            checklists = self._checklists_of_attrs(serializer.validated_data)
        create = super().create
        return self._locked_write(checklists, lambda: create(request, *args, **kwargs))

    def update(self, request, *args, **kwargs):
        # The checklists it is in and those it would move to, or name.
        with deleted_meanwhile_not_found():
            instance = self.get_object()
            serializer = self.get_serializer(
                instance, data=request.data, partial=kwargs.get("partial", False)
            )
            serializer.is_valid(raise_exception=True)
            checklists = self._checklists_of_object(
                instance
            ) + self._checklists_of_attrs(serializer.validated_data, instance)
        update = super().update
        return self._locked_write(checklists, lambda: update(request, *args, **kwargs))

    def destroy(self, request, *args, **kwargs):
        with deleted_meanwhile_not_found():
            checklists = self.checklists_touched_by_destroy(self.get_object())
        destroy = super().destroy
        return self._locked_write(checklists, lambda: destroy(request, *args, **kwargs))

    def _validate_editable(self, related):
        utils.validate_checklist_editable(self._checklist_of(related))

    # Called for editors that ``limits_answered_changes``.
    def check_answered_create(self, attrs):
        pass

    def check_answered_update(self, instance, attrs):
        pass

    def check_answered_destroy(self, instance):
        pass

    def perform_create(self, serializer):
        self._check_locked(self._checklists_of_attrs(serializer.validated_data))
        self._validate_editable(serializer.validated_data[self.checklist_field])
        if self.limits_answered_changes():
            self.check_answered_create(serializer.validated_data)
        super().perform_create(serializer)

    def perform_update(self, serializer):
        self._check_locked(
            self._checklists_of_attrs(serializer.validated_data, serializer.instance)
        )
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
        if self.limits_answered_changes():
            self.check_answered_update(serializer.instance, serializer.validated_data)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        self._check_locked(self.checklists_touched_by_destroy(instance))
        self._validate_editable(getattr(instance, self.checklist_field))
        if self.limits_answered_changes():
            self.check_answered_destroy(instance)
        super().perform_destroy(instance)


class ChecklistAdminView(ChecklistEditorMixin, core_views.ActionsViewSet):
    queryset = models.Checklist.objects.select_related("organization").order_by(
        "-created"
    )
    serializer_class = serializers.ChecklistSerializer
    filter_backends = [
        DjangoFilterBackend,
        structure_filters.GenericRoleFilter,
    ]
    lookup_field = "uuid"
    filterset_class = filters.ChecklistFilter
    destroy_validators = [validate_checklist_unanswered]
    # Anyone else makes, copies and deletes only the checklists an app grants
    # them (``utils.CHECKLIST_CREATE_GRANTS``, ``utils.CHECKLIST_DELETE_GRANTS``).
    editor_actions = (
        "list",
        "retrieve",
        "questions",
        "reorder",
        "create",
        "update",
        "partial_update",
        "destroy",
        "duplicate",
    )
    checklist_lookup = "pk"

    def reachable_checklists(self):
        if self.editable_checklists() is None:
            return None
        if self.action == "destroy":
            return granted_deletable_checklists(self.request)
        # A copy is made of what the request reads, as the source of a new
        # checklist it may make.
        if self.action == "duplicate":
            return self.readable_checklists()
        return super().reachable_checklists()

    def editor_may_act(self) -> bool:
        if self.action == "create":
            return may_make_checklists(self.request)
        return super().editor_may_act()

    def perform_create(self, serializer):
        if self.editable_checklists() is not None:
            check_may_make_checklist(
                self.request,
                serializer.validated_data.get("checklist_type"),
                serializer.validated_data.get("organization"),
            )
            serializer.validated_data["name"] = copying.free_name(
                serializer.validated_data["name"],
                serializer.validated_data.get("organization"),
            )
        super().perform_create(serializer)

    def annotate_queryset(self, queryset):
        editable = self.editable_checklists()
        return answered_changes.with_answered_completions_count(queryset).annotate(
            can_edit=Value(True)
            if editable is None
            else Exists(editable.filter(pk=OuterRef("pk")))
        )

    def update(self, request, *args, **kwargs):
        # Takes turns with changes to its questions (see lock_checklists).
        with transaction.atomic():
            lock_checklists([self.get_object()])
            return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        # Waits for changes to its questions before deleting them with it.
        with transaction.atomic():
            lock_checklists([self.get_object()])
            return super().destroy(request, *args, **kwargs)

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
            self._check_new_name(checklist, serializer.validated_data.get("name"))
        utils.validate_checklist_editable(checklist)
        super().perform_update(serializer)

    def _check_new_name(self, checklist, name):
        """Refuse to rename a checklist to a name already in use, if it is one
        the request keeps, rather than one it only edits for its owner."""
        if (
            name not in (None, checklist.name)
            and granted_deletable_checklists(self.request)
            .filter(pk=checklist.pk)
            .exists()
            and copying.usable_names(checklist.organization_id)
            .exclude(pk=checklist.pk)
            .filter(name=name)
            .exists()
        ):
            raise rf_exceptions.ValidationError(
                {"name": ["Another form has this name. Choose a different one."]}
            )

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
        questions = answered_changes.with_has_answers(
            checklist.questions.all()
            .order_by("order", "id")
            .select_related(
                "section", "parent", "required_when_question", "prefill_from"
            )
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
            "Put the checklist's top-level questions in the given order, each "
            "in the given section or in none. Lists every top-level question "
            "once; a repeating group's questions keep their place in it. Saves "
            "all of it or, if one move is refused, none."
        ),
        request=serializers.ChecklistReorderSerializer,
        responses=serializers.QuestionAdminSerializer(many=True),
    )
    @action(detail=True, methods=["post"])
    def reorder(self, request, uuid=None):
        checklist = self.get_object()
        serializer = serializers.ChecklistReorderSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        reordering.reorder_questions(
            checklist,
            serializer.validated_data["questions"],
            self.limits_answered_changes(),
        )
        questions = answered_changes.with_has_answers(
            checklist.questions.all()
            .order_by("order", "id")
            .select_related(
                "section", "parent", "required_when_question", "prefill_from"
            )
        )
        return Response(
            serializers.QuestionAdminSerializer(
                questions, context={"request": request}, many=True
            ).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description=(
            "Copy the checklist, with its questions, their options and their "
            "conditions, as '<name> (copy)' or the name given, for the same "
            "organization or the one given. A name already in use gets the "
            "organization's name or a number added. Answers are not copied. "
            "Only staff can copy one with a condition on another checklist."
        ),
        request=serializers.ChecklistDuplicateSerializer,
        responses={201: serializers.ChecklistSerializer},
    )
    @action(detail=True, methods=["post"])
    def duplicate(self, request, uuid=None):
        checklist = self.get_object()
        options = serializers.ChecklistDuplicateSerializer(data=request.data)
        options.is_valid(raise_exception=True)
        organization = options.validated_data.get(
            "organization", checklist.organization
        )
        if self.editable_checklists() is not None:
            check_may_make_checklist(request, checklist.checklist_type, organization)
            # The copy would keep it, where they can neither see nor change it.
            if copying.depends_on_another_checklist(checklist):
                raise rf_exceptions.PermissionDenied(
                    "A condition of this form depends on another form: only "
                    "staff can copy it."
                )
        name = options.validated_data.get("name")
        if name:
            name = copying.free_name(name, organization)
        else:
            name = copying.labelled_name(
                checklist.name, "copy", getattr(organization, "pk", None)
            )
        copy = copying.copy_checklist(
            checklist, name, organization_id=getattr(organization, "pk", None)
        )
        serializer = serializers.ChecklistSerializer(copy, context={"request": request})
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class QuestionsAdminView(ChecklistEditGuardMixin, core_views.ActionsViewSet):
    queryset = (
        models.Question.objects.all()
        .order_by("-checklist__created", "order", "id")
        .select_related(
            "checklist", "section", "parent", "required_when_question", "prefill_from"
        )
        .prefetch_related("sum_of")
    )
    serializer_class = serializers.QuestionAdminSerializer
    filter_backends = [
        DjangoFilterBackend,
        structure_filters.GenericRoleFilter,
    ]
    lookup_field = "uuid"
    filterset_class = filters.QuestionFilter
    destroy_validators = [validate_question_unanswered]

    def annotate_queryset(self, queryset):
        return answered_changes.with_has_answers(queryset)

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
        if self.limits_answered_changes():
            answered_changes.check_question_copy(question)
            # The copy would keep it, as a condition of this form on another.
            if (
                models.QuestionDependency.objects.filter(
                    Q(question=question) | Q(question__parent=question)
                )
                .exclude(depends_on_question__checklist_id=question.checklist_id)
                .exclude(depends_on_question__checklist__in=self.editable_checklists())
                .exists()
            ):
                raise rf_exceptions.PermissionDenied(
                    "A condition of this question depends on another form: only "
                    "staff can copy it."
                )
        with transaction.atomic():
            lock_checklists([question.checklist])
            utils.validate_checklist_editable(question.checklist)
            copy = copying.copy_question(question)
        serializer = serializers.QuestionAdminSerializer(
            copy, context={"request": request}
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def check_answered_create(self, attrs):
        answered_changes.check_question_create(attrs["checklist"], attrs)

    def check_answered_update(self, instance, attrs):
        answered_changes.check_question_update(instance, attrs)

    def check_answered_destroy(self, instance):
        answered_changes.check_question_delete(instance)

    def checklists_touched_by_destroy(self, obj):
        # Conditions on it, or on a group's questions deleted with it, go
        # with it, in whichever form they are.
        dependents = models.QuestionDependency.objects.filter(
            Q(depends_on_question=obj) | Q(depends_on_question__parent=obj)
        ).values("question__checklist")
        return [
            *super().checklists_touched_by_destroy(obj),
            *models.Checklist.objects.filter(pk__in=dependents),
        ]

    def perform_destroy(self, instance):
        # Deleting it would delete that form's condition too.
        if (
            self.editable_checklists() is not None
            and models.QuestionDependency.objects.filter(depends_on_question=instance)
            .exclude(question__checklist_id=instance.checklist_id)
            .exclude(question__checklist__in=self.editable_checklists())
            .exists()
        ):
            raise rf_exceptions.PermissionDenied(
                "A question of another form depends on this one: only staff can "
                "delete it."
            )
        checklist = instance.checklist
        super().perform_destroy(instance)
        # A deleted section's questions are no longer hidden with it.
        hidden_answers.check_conditions(checklist)

    def perform_create(self, serializer):
        super().perform_create(serializer)
        # It may be required by an answer hidden from the applicant.
        hidden_answers.check_conditions(serializer.instance.checklist)

    def perform_update(self, serializer):
        checklist = serializer.instance.checklist
        super().perform_update(serializer)
        # Checked as saved, in the old form and the new: hiding a question,
        # or moving it, may leave a question shown on its answers.
        for touched in {checklist, serializer.instance.checklist}:
            hidden_answers.check_conditions(touched)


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

    # Adding, relabelling and reordering options keep answers valid; an option
    # cannot move to another question.
    def check_answered_destroy(self, instance):
        answered_changes.check_option_delete(instance)


class QuestionDependencyViewSet(ChecklistEditGuardMixin, core_views.ActionsViewSet):
    serializer_class = serializers.QuestionDependencySerializer
    lookup_field = "uuid"
    queryset = models.QuestionDependency.objects.select_related(
        "question", "depends_on_question"
    )
    filterset_class = filters.QuestionDependencyFilter
    # A condition names the question it depends on, which staff may have
    # picked in another form.
    revealed_checklist_lookups = ("depends_on_question__checklist",)

    def check_answered_create(self, attrs):
        answered_changes.check_condition_change(attrs["question"])

    def check_answered_update(self, instance, attrs):
        answered_changes.check_condition_change(
            instance.question, attrs.get("question", instance.question)
        )

    def check_answered_destroy(self, instance):
        answered_changes.check_condition_change(instance.question)
