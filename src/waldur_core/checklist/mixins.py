"""ViewSet mixins for checklist functionality.

Usage Examples:

# For apps that need both user and reviewer functionality (like proposals):
class ProposalViewSet(UserChecklistMixin, ReviewerChecklistMixin, ActionsViewSet):
    # User permissions (managers can fill checklists)
    checklist_permissions = [permission_factory(PermissionEnum.MANAGE_PROPOSAL)]
    submit_answers_permissions = [permission_factory(PermissionEnum.MANAGE_PROPOSAL)]

    # Reviewer permissions (reviewers can see review logic)
    checklist_review_permissions = [permission_factory(PermissionEnum.MANAGE_PROPOSAL_REVIEW, ["round.call"])]

# For apps that only need user functionality (like projects):
class ProjectViewSet(UserChecklistMixin, ActionsViewSet):
    checklist_permissions = [permission_factory(PermissionEnum.MANAGE_PROJECT)]
    submit_answers_permissions = [permission_factory(PermissionEnum.MANAGE_PROJECT)]

# For dedicated reviewer ViewSets:
class ReviewerDashboardViewSet(ReviewerChecklistMixin, ReadOnlyActionsViewSet):
    checklist_review_permissions = [permission_factory(PermissionEnum.REVIEW_PROPOSALS)]

# Both mixins inherit from BaseChecklistMixin which provides:
# - get_checklist_completion(obj) -> ChecklistCompletion or None
# - get_checklist_for_object(obj) -> Checklist or None
"""

from typing import TYPE_CHECKING

from django.db import transaction
from drf_spectacular.plumbing import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import decorators, parsers, response, status

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist import serializers as checklist_serializers
from waldur_core.core.exceptions import EditConflict
from waldur_core.core.permissions import PATScopeAwareIsAdminUser

if TYPE_CHECKING:
    from rest_framework.viewsets import GenericViewSet

    # The viewsets the mixins are added to.
    _ViewSetBase = GenericViewSet
else:
    _ViewSetBase = object


class BaseChecklistMixin(_ViewSetBase):
    """Base mixin providing common checklist functionality.

    Provides shared helper methods used by both UserChecklistMixin and ReviewerChecklistMixin.
    Should not be used directly - use UserChecklistMixin or ReviewerChecklistMixin instead.
    """

    def get_checklist_completion(self, obj):
        """Get checklist completion for the given object.

        Default implementation assumes obj.checklist_completion exists.
        Override this method if your model uses a different pattern.

        Returns:
            ChecklistCompletion instance or None
        """
        return getattr(obj, "checklist_completion", None)


class UserChecklistMixin(BaseChecklistMixin):
    """Mixin for ViewSets that provide checklist functionality to end users.

    Provides actions for users filling in checklists or viewing their answers:
    - checklist: Get checklist questions with existing answers (hides review logic)
    - completion_status: Get completion status (hides review triggers)
    - submit_answers: Submit answers to checklist questions
    - upload_answer_file: Upload one file for a file question, for
      submit_answers to name by its stored_file_id

    Security Design:
    This mixin hides all review logic information to prevent users from gaming
    the system by seeing which answers trigger reviews.

    Default permissions are IsAdminUser but should be overridden with app-specific permissions:
    - checklist_permissions = [permission_factory(...)]
    - completion_status_permissions = [permission_factory(...)]
    - submit_answers_permissions = [permission_factory(...)]

    upload_answer_file is held to the permissions and validators of
    submit_answers unless a viewset sets its own.
    """

    # Whether the people answering a checklist fill in one form together. Each
    # has a row per question and the latest one stands for it, so clearing an
    # answer then deletes everyone's: a colleague's would otherwise show again.
    answers_are_shared = False

    # Default permissions - should be overridden by inheriting viewsets
    checklist_permissions = [PATScopeAwareIsAdminUser]
    completion_status_permissions = [PATScopeAwareIsAdminUser]
    submit_answers_permissions = [PATScopeAwareIsAdminUser]

    @extend_schema(
        description="Get checklist with questions and existing answers.",
        parameters=[
            OpenApiParameter(
                name="include_all",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description="If true, returns all questions including hidden ones (for dynamic form visibility). Default: false.",
                required=False,
            ),
        ],
        responses={
            200: checklist_serializers.ChecklistResponseSerializer,
            400: {"description": "No checklist configured"},
            404: {"description": "Object not found"},
        },
    )
    @decorators.action(detail=True, methods=["get"])
    def checklist(self, request, uuid=None):
        """Get checklist questions with existing answers for the current user."""
        obj = self.get_object()
        return self.checklist_response(request, obj, self.get_checklist_completion(obj))

    def checklist_response(self, request, obj, completion):
        """The ``checklist`` answer for ``completion``, the answers kept for
        ``obj``: for an action serving the answers of something other than
        the viewset's own object, such as a row nested under it."""
        if not completion:
            return response.Response(
                {"detail": "No checklist configured for this object"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        checklist = completion.checklist

        # Check if client wants all questions (for dynamic form visibility)
        # Support both DRF Request (query_params) and Django WSGIRequest (GET)
        query_params = getattr(request, "query_params", request.GET)
        include_all = query_params.get("include_all", "false").lower() == "true"

        if include_all:
            # Return ALL questions - frontend handles visibility dynamically
            questions = checklist.get_questions()
        else:
            # Return only visible questions based on saved answers (default)
            questions = checklist.get_visible_questions(completion)

        effective_question = self.checklist_effective_question(completion)
        if effective_question is not None:
            questions = [effective_question(question) for question in questions]

        # Create response data
        response_data = {
            "checklist": checklist,
            "completion": completion,
            "questions": questions,
        }

        response_serializer = checklist_serializers.ChecklistResponseSerializer(
            response_data,
            context={
                "request": request,
                "completion": completion,
                "autofill_user": self.checklist_autofill_user(request, obj),
            },
        )
        return response.Response(
            self.filter_checklist_response(response_serializer.data, obj, request)
        )

    def checklist_effective_question(self, completion):
        """Hook: what each question of ``completion``'s form is shown and its
        answers are held to, as ``AnswerSubmitSerializer``'s
        ``effective_question``: an app that owns the form may give a question
        limits of its own. None by default: the question as it is."""
        return None

    def checklist_autofill_user(self, request, obj):
        """Hook: the user whose profile suggests answers to ``obj``'s form,
        when the caller answers it for themselves. None by default, so no
        answer is suggested."""
        return None

    def filter_checklist_response(self, data, obj, request):
        """Hook: adjust the serialized checklist before it is returned, e.g. to
        drop answer fields a particular viewer of ``obj`` may not see."""
        return data

    @extend_schema(
        description="Get checklist completion status.",
        responses={
            200: checklist_serializers.ChecklistCompletionSerializer,
            400: {"description": "No checklist configured"},
            404: {"description": "Object not found"},
        },
    )
    @decorators.action(detail=True, methods=["get"])
    def completion_status(self, request, uuid=None):
        """Get checklist completion status."""
        obj = self.get_object()
        return self.completion_status_response(
            request, self.get_checklist_completion(obj)
        )

    def completion_status_response(self, request, completion):
        """The ``completion_status`` answer for ``completion``."""
        if not completion:
            return response.Response(
                {"detail": "No checklist configured for this object"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        completion_data = checklist_serializers.ChecklistCompletionSerializer(
            completion, context={"request": request}
        ).data

        return response.Response(completion_data)

    @extend_schema(
        description=(
            "Submit checklist answers. An answer sent with expected_modified "
            "is saved only if nobody changed it since: otherwise nothing is "
            "saved, and the 409 names each such answer as it is now."
        ),
        request=checklist_serializers.VersionedAnswerSubmitSerializer(many=True),
        responses={
            200: checklist_serializers.VersionedAnswerSubmitResponseSerializer,
            400: {"description": "Validation error or no checklist configured"},
            404: {"description": "Object not found"},
            409: checklist_serializers.AnswerConflictResponseSerializer,
        },
    )
    @decorators.action(detail=True, methods=["post"])
    def submit_answers(self, request, uuid=None):
        """Submit checklist answers."""
        obj = self.get_object()
        return self.submit_answers_response(
            request, obj, self.get_checklist_completion(obj)
        )

    def submit_answers_response(
        self,
        request,
        obj,
        completion,
        response_serializer_class=(
            checklist_serializers.VersionedAnswerSubmitResponseSerializer
        ),
    ):
        """Save the answers ``request`` sends to ``completion``, the answers
        kept for ``obj``, and answer as ``submit_answers`` does."""
        if not completion:
            return response.Response(
                {"detail": "No checklist configured for this object"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            completion.lock()
            serializer = checklist_serializers.VersionedAnswerSubmitSerializer(
                data=request.data,
                many=True,
                context={
                    "completion": completion,
                    "request": request,
                    "effective_question": self.checklist_effective_question(completion),
                    "answers_are_shared": self.answers_are_shared,
                },
            )
            serializer.is_valid(raise_exception=True)
            self.refuse_changed_answers(
                request, obj, completion, serializer.validated_data
            )

            self.save_answers(completion, serializer.validated_data, request.user)
            saved = completion.get_latest_answers()

        # Return updated completion status
        completion.refresh_from_db()

        # Create response data
        response_data = {
            "detail": "Answers submitted successfully",
            "completion": completion,
            "answers": [
                {
                    "question_uuid": answer["question"].uuid,
                    "modified": getattr(
                        saved.get(answer["question"].pk), "modified", None
                    ),
                }
                for answer in serializer.validated_data
            ],
        }

        response_serializer = response_serializer_class(
            response_data, context={"request": request}
        )

        return response.Response(response_serializer.data)

    def refuse_changed_answers(self, request, obj, completion, validated_answers):
        """Refuse to replace an answer that is not the one its sender started
        from (``expected_modified``). Call it under the completion's lock.

        An answer that already holds what is sent is no conflict: nothing is
        lost, and a client that missed the reply to its save may send it
        again."""
        versioned = [
            answer for answer in validated_answers if "expected_modified" in answer
        ]
        if not versioned:
            return
        latest = completion.get_latest_answers()
        conflicts = []
        for answer in versioned:
            current = latest.get(answer["question"].pk)
            if getattr(current, "modified", None) == answer["expected_modified"]:
                continue
            if getattr(current, "answer_data", None) == answer["answer_data"]:
                continue
            existing = None
            if current is not None:
                existing = checklist_serializers.AnswerSerializer(
                    current, context={"request": request}
                ).data
                # Hidden here as in the checklist: it would tell people which
                # answers trigger a review.
                existing.pop("requires_review", None)
            conflicts.append(
                {
                    "question_uuid": answer["question"].uuid.hex,
                    "existing_answer": existing,
                }
            )
        if conflicts:
            # The viewer sees of them what the checklist would show.
            self.filter_checklist_response({"questions": conflicts}, obj, request)
            raise EditConflict(conflicts)

    @property
    def upload_answer_file_permissions(self):
        return self.submit_answers_permissions

    @property
    def upload_answer_file_validators(self):
        return getattr(self, "submit_answers_validators", [])

    @extend_schema(
        description=(
            "Upload one file for a FILE or MULTIPLE_FILES question, apart from "
            "the answers. The file is checked against the question's allowed "
            "types, MIME types, size and page limits. The entry returned "
            "(name, size, mime_type, stored_file_id) is sent in the answer to "
            "that question with submit_answers, by the same user, to this "
            "checklist. Of the caller's uploads to the question that no saved "
            "answer names, only as many as one answer may hold (limit) are "
            "kept, the newest: the earlier ones are deleted and listed in "
            "discarded, and submit_answers refuses them. A file no answer "
            "names is deleted after a few days."
        ),
        request={
            "multipart/form-data": checklist_serializers.AnswerFileUploadSerializer
        },
        responses={
            201: checklist_serializers.AnswerFileUploadResponseSerializer,
            400: {"description": "Validation error or no checklist configured"},
            404: {"description": "Object not found"},
        },
    )
    @decorators.action(
        detail=True,
        methods=["post"],
        parser_classes=[parsers.MultiPartParser, parsers.FormParser],
    )
    def upload_answer_file(self, request, uuid=None):
        """Upload a file for a checklist file question."""
        obj = self.get_object()
        return self.upload_answer_file_response(
            request, self.get_answer_file_completion(obj, request)
        )

    def get_answer_file_completion(self, obj, request):
        """The completion ``upload_answer_file`` stores the file for: the
        one ``submit_answers`` saves the answers of ``obj`` to."""
        return self.get_checklist_completion(obj)

    def upload_answer_file_response(self, request, completion):
        """Store the file ``request`` sends for a question of ``completion``,
        and answer as ``upload_answer_file`` does."""
        if not completion:
            return response.Response(
                {"detail": "No checklist configured for this object"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = checklist_serializers.AnswerFileUploadSerializer(
            data=request.data,
            context={"completion": completion, "request": request},
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with transaction.atomic():
            entry = checklist_models.UploadedAnswerFile.store(
                completion,
                data["question"],
                request.user,
                data["name"],
                data["content"],
                data["mime_type"],
            )
        return response.Response(
            checklist_serializers.AnswerFileUploadResponseSerializer(entry).data,
            status=status.HTTP_201_CREATED,
        )

    def save_answers(self, completion, validated_answers, user):
        """Save validated answers of ``AnswerSubmitSerializer``.

        A null answer deletes the user's own, or everyone's where
        ``answers_are_shared``."""
        for answer_data in validated_answers:
            question = answer_data["question"]
            answer_value = answer_data["answer_data"]
            completion.note_saved(question, answer_value)

            if answer_value is None:
                # Remove answer (hard delete)
                cleared = checklist_models.Answer.objects.filter(
                    completion=completion, question=question
                )
                if not self.answers_are_shared:
                    cleared = cleared.filter(user=user)
                cleared.delete()
            else:
                # Create or update answer using direct foreign key.
                # File processing (for file/multiple_files questions) is handled
                # inside Answer.save() via process_file_answer(), which is idempotent.
                checklist_models.Answer.objects.update_or_create(
                    completion=completion,
                    question=question,
                    user=user,
                    defaults={"answer_data": answer_value},
                )

        # Update completion status to reflect any changes from additions/removals
        completion.update_completion_status()

    def get_checklist_for_new_object(self, parent_obj):
        """Get checklist that will be used for new objects.

        Override this method to provide the checklist that will be applied
        to new objects created under the given parent.

        Args:
            parent_obj: The parent object (e.g., Customer for new Projects)

        Returns:
            Checklist instance or None
        """
        return None

    @extend_schema(
        description="Get checklist template for creating new objects.",
        parameters=[
            OpenApiParameter(
                name="parent_uuid",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                required=True,
                description="UUID of the parent object (e.g., customer UUID for new projects)",
            )
        ],
        responses={
            200: checklist_serializers.ChecklistTemplateSerializer,
            400: {"description": "No checklist configured"},
            404: {"description": "Parent object not found"},
        },
    )
    @decorators.action(detail=False, methods=["get"], url_path="checklist-template")
    def checklist_template(self, request):
        """Get checklist template with questions for creating new objects.

        This action provides the checklist questions and visibility rules that
        apply when creating new objects. The frontend can use this to display
        the correct questions dynamically based on user answers.

        Query Parameters:
            parent_uuid: UUID of the parent object (e.g., customer UUID for new projects)

        Returns:
            Checklist template with all questions and their visibility rules.
        """
        # Support both DRF Request (query_params) and Django WSGIRequest (GET)
        query_params = getattr(request, "query_params", request.GET)
        parent_uuid = query_params.get("parent_uuid")
        if not parent_uuid:
            return response.Response(
                {"detail": "parent_uuid query parameter is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Get parent object - this needs to be implemented by inheriting viewset
        parent_obj = self.get_parent_object_for_checklist(parent_uuid)
        if not parent_obj:
            return response.Response(
                {"detail": "Parent object not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Get the checklist for new objects
        checklist = self.get_checklist_for_new_object(parent_obj)
        if not checklist:
            return response.Response(
                {"detail": "No checklist configured for new objects"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Create a temporary completion for visibility calculation
        # This is not saved to database
        temp_completion = checklist_models.ChecklistCompletion(
            checklist=checklist,
            scope=None,  # No scope yet as object doesn't exist
        )

        # Get all questions (no filtering by visibility yet)
        questions = (
            checklist.questions.all()
            .order_by("order", "id")
            .select_related("section", "parent", "required_when_question")
        )

        # Create response data
        response_data = {
            "checklist": checklist,
            "questions": questions,
            "initial_visible_questions": checklist.get_visible_questions(
                temp_completion
            ),
        }

        response_serializer = checklist_serializers.ChecklistTemplateSerializer(
            response_data, context={"request": request}
        )
        return response.Response(response_serializer.data)

    def get_parent_object_for_checklist(self, parent_uuid):
        """Get parent object for checklist template lookup.

        Must be overridden by inheriting viewsets to provide the parent object
        lookup logic (e.g., Customer.objects.get(uuid=parent_uuid) for ProjectViewSet).

        Args:
            parent_uuid: UUID of the parent object

        Returns:
            Parent object instance or None
        """
        raise NotImplementedError(
            "Subclasses must implement get_parent_object_for_checklist()"
        )


class ReviewerChecklistMixin(BaseChecklistMixin):
    """Mixin for ViewSets that provide checklist review functionality to reviewers.

    Provides actions for designated reviewers to view full checklist information
    including sensitive review logic:
    - checklist_review: Get full checklist with review logic exposed
    - completion_review_status: Get full completion status with review triggers exposed

    Security Design:
    This mixin exposes privileged review information and should only be used with
    proper reviewer permission controls.

    IMPORTANT: Must override permissions with app-specific reviewer checks:
    - checklist_review_permissions = [permission_factory(...)]  # Reviewer permissions required
    - completion_review_status_permissions = [permission_factory(...)]  # Reviewer permissions required
    """

    # Default permissions - MUST be overridden by inheriting viewsets with reviewer permissions
    checklist_review_permissions = [PATScopeAwareIsAdminUser]
    completion_review_status_permissions = [PATScopeAwareIsAdminUser]

    @extend_schema(
        description="Get checklist with questions and existing answers including review logic (reviewers only).",
        responses={
            200: checklist_serializers.ChecklistReviewerResponseSerializer,
            400: {"description": "No checklist configured"},
            404: {"description": "Object not found"},
        },
    )
    @decorators.action(detail=True, methods=["get"])
    def checklist_review(self, request, uuid=None):
        """Get checklist questions with existing answers and review logic for reviewers."""
        obj = self.get_object()

        completion = self.get_checklist_completion(obj)
        if not completion:
            return response.Response(
                {"detail": "No checklist configured for this object"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        checklist = completion.checklist

        # Get visible questions using checklist module logic
        questions = checklist.get_visible_questions(completion)

        # Create response data
        response_data = {
            "checklist": checklist,
            "completion": completion,
            "questions": questions,
        }

        response_serializer = checklist_serializers.ChecklistReviewerResponseSerializer(
            response_data, context={"request": request, "completion": completion}
        )
        return response.Response(response_serializer.data)

    @extend_schema(
        description="Get checklist completion status with review triggers (reviewers only).",
        responses={
            200: checklist_serializers.ChecklistCompletionReviewerSerializer,
            400: {"description": "No checklist configured"},
            404: {"description": "Object not found"},
        },
    )
    @decorators.action(detail=True, methods=["get"])
    def completion_review_status(self, request, uuid=None):
        """Get checklist completion status with review information for reviewers."""
        obj = self.get_object()

        completion = self.get_checklist_completion(obj)
        if not completion:
            return response.Response(
                {"detail": "No checklist configured for this object"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        completion_data = checklist_serializers.ChecklistCompletionReviewerSerializer(
            completion, context={"request": request}
        ).data

        return response.Response(completion_data)


# TODO: Add mixins for aggregated views (i.e. customerviewset, protectedcallview, etc)
