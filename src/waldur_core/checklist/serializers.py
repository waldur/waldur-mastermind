import math
from decimal import Decimal
from fractions import Fraction
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from django.db.models import prefetch_related_objects
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from waldur_core.core import serializers as core_serializers
from waldur_core.core.openapi_extensions import AnyJSONField
from waldur_core.structure import models as structure_models

from . import answered_changes, enums, hidden_answers, models, sums, utils

if TYPE_CHECKING:
    from django.db.models import Field, QuerySet

    # The related field ``_EditableOnly`` is added to.
    _RelatedFieldBase = serializers.RelatedField
    _SerializerHost = serializers.Serializer
else:
    _RelatedFieldBase = object
    _SerializerHost = object


class _EditableOnly(_RelatedFieldBase):
    """A related field that takes only what lies in the checklists the caller
    may edit: the ``editable_checklists`` the checklist administration puts
    in the context, None when they may edit any."""

    # The lookup from the field's model to its checklist.
    checklist_lookup = "checklist"

    def get_queryset(self):
        queryset = cast("QuerySet", super().get_queryset())
        editable = self.context.get("editable_checklists")
        if editable is None:
            return queryset
        return queryset.filter(**{f"{self.checklist_lookup}__in": editable})


class EditableChecklistField(_EditableOnly, serializers.HyperlinkedRelatedField):
    checklist_lookup = "pk"


class EditableQuestionField(_EditableOnly, serializers.HyperlinkedRelatedField):
    pass


class EditableQuestionSlugField(_EditableOnly, serializers.SlugRelatedField):
    pass


class ChecklistSerializer(
    core_serializers.AugmentedSerializerMixin, serializers.HyperlinkedModelSerializer
):
    questions_count = serializers.IntegerField(
        source="answerable_questions.count", read_only=True
    )
    customer = serializers.SlugRelatedField(
        source="organization",
        slug_field="uuid",
        queryset=structure_models.Customer.objects.all(),
        required=False,
        allow_null=True,
        help_text=(
            "Organization the checklist belongs to; only its calls use it. "
            "Empty for a checklist the whole portal shares."
        ),
    )
    customer_name = serializers.ReadOnlyField(
        source="organization.name", allow_null=True
    )
    can_edit = serializers.SerializerMethodField(
        help_text=(
            "Whether the user may change the checklist here; false for one "
            "they may only read, such as a form other calls use too."
        )
    )
    answered_completions_count = serializers.SerializerMethodField(
        help_text=(
            "How many completions of the checklist have answers; null when "
            "the user may not edit it. Once it is above zero, only staff may "
            "change its questions freely."
        )
    )

    class Meta:
        model = models.Checklist
        view_name = "checklists-admin-detail"
        fields = [
            "uuid",
            "url",
            "name",
            "description",
            "checklist_type",
            "questions_count",
            "customer",
            "customer_name",
            "can_edit",
            "answered_completions_count",
        ]

        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
            },
        }

    def get_can_edit(self, checklist) -> bool:
        # The admin views annotate it, so a list asks once.
        can_edit = getattr(checklist, "can_edit", None)
        if can_edit is None:
            editable = self.context.get("editable_checklists")
            can_edit = editable is None or editable.filter(pk=checklist.pk).exists()
        return can_edit

    def get_answered_completions_count(self, checklist) -> int | None:
        # A form someone may only read can count other calls' applicants.
        if not self.get_can_edit(checklist):
            return None
        count = getattr(checklist, "answered_completions_count", None)
        if count is None:
            count = answered_changes.answered_completions_count(checklist)
        return count

    def validate_checklist_type(self, value):
        """
        Validate that only one checklist of type ONBOARDING_CUSTOMER_DATA or
        ONBOARDING_INTENT_DATA can exist in the database.
        """
        # Only validate for onboarding checklist types
        if value in [
            enums.ChecklistTypes.ONBOARDING_CUSTOMER_DATA,
            enums.ChecklistTypes.ONBOARDING_INTENT_DATA,
        ]:
            queryset = models.Checklist.objects.filter(checklist_type=value)

            if not self.instance and queryset.exists():
                raise serializers.ValidationError(
                    f"'{value}' type checklist already exists. "
                    f"Please either update the existing checklist or remove to create a new one."
                )

        if (
            self.instance
            and value not in enums.CALL_FORM_TYPES
            and self.instance.questions.filter(
                question_type__in=enums.DISPLAY_ONLY_TYPES
            ).exists()
        ):
            raise serializers.ValidationError(
                "The checklist has titles, instructions or sections, which can "
                "only be used in the forms of a call: delete them before "
                "changing its type."
            )

        if (
            self.instance
            and value not in enums.CALL_FORM_TYPES
            and self.instance.questions.filter(sum_of__isnull=False).exists()
        ):
            raise serializers.ValidationError(
                "The checklist has questions that hold the sum of others, which "
                "only the forms of a call can have: clear them before changing "
                "its type."
            )

        if (
            self.instance
            and value != enums.ChecklistTypes.WORKFLOW_STEP
            and self.instance.questions.filter(hidden_from_applicant=True).exists()
        ):
            raise serializers.ValidationError(
                "The checklist has questions hidden from the applicant, which "
                "only a workflow step form can have: clear the setting before "
                "changing its type."
            )

        return value


class QuestionOptionsSerializer(
    core_serializers.AugmentedSerializerMixin, serializers.HyperlinkedModelSerializer
):
    class Meta:
        model = models.QuestionOption
        fields = ("uuid", "label", "order")


class QuestionOptionsAdminSerializer(QuestionOptionsSerializer):
    question = EditableQuestionField(
        queryset=models.Question.objects.all(),
        required=True,
        view_name="checklists-admin-questions-detail",
        lookup_field="uuid",
    )
    question_uuid = serializers.UUIDField(source="question.uuid", read_only=True)

    def validate(self, attrs):
        question = _effective(attrs, self.instance, "question")
        label = _effective(attrs, self.instance, "label")
        if (
            question is not None
            and question.sums.exists()
            and sums.option_number(label) is None
        ):
            raise serializers.ValidationError(
                {
                    "label": (
                        "The question is part of a sum, so each of its "
                        "options must be a number."
                    )
                }
            )
        return attrs

    class Meta(QuestionOptionsSerializer.Meta):
        view_name = "checklists-admin-question-options-detail"
        fields = QuestionOptionsSerializer.Meta.fields + (
            "url",
            "question",
            "question_uuid",
        )
        protected_fields = ("question",)
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
            },
        }


_OWN_GROUP = object()


def group_dependency_error(
    parent_id, checklist_id, depends_on_question, depends_on_parent_id=_OWN_GROUP
):
    """Why a question placed in group ``parent_id`` of checklist
    ``checklist_id`` (no group for a top-level question) cannot depend on
    ``depends_on_question``, or None when it can. ``depends_on_parent_id`` is
    the group ``depends_on_question`` is being placed in, when it is moved.

    A question of a group may depend on a top-level question of its checklist:
    the answer shows or hides it in every row. It may also depend on another
    question of its own group: each row's answer shows or hides it in that
    row. A question inside a group takes part in no other dependency: its
    answers are given row by row, so a question outside the group has no
    single answer of it to depend on.
    """
    if depends_on_parent_id is _OWN_GROUP:
        depends_on_parent_id = depends_on_question.parent_id
    if depends_on_parent_id:
        if depends_on_parent_id == parent_id:
            return None
        return (
            "Only a question of the same repeating group can depend on a "
            "question inside the group: its answers are given row by row."
        )
    if not parent_id:
        return None
    if depends_on_question.checklist_id != checklist_id:
        return (
            "A question inside a repeating group can only depend on a question "
            "of its own checklist."
        )
    if depends_on_question.pk == parent_id:
        return "A question inside a repeating group cannot depend on its own group."
    return None


def dependency_error(question, depends_on_question, operator, required_answer_value):
    """Why ``question`` cannot depend on ``depends_on_question`` with
    ``operator`` and ``required_answer_value``, or None when it can.

    Every writer of a dependency asks it, so the API and an import store
    only what the other can read back.
    """
    error = group_dependency_error(
        question.parent_id, question.checklist_id, depends_on_question
    )
    if error:
        return error
    if depends_on_question.is_display_only:
        return (
            "A title, instructions or section takes no answer, so no "
            "question can depend on it."
        )
    if question.is_section and depends_on_question.section_id == question.pk:
        return "A section cannot depend on a question inside it."
    if models.QuestionDependency.is_circular(question, depends_on_question):
        return "Question cannot depend on itself"
    # Only a loop through a section: forms that loop otherwise exist, and
    # refusing them here would stop their calls from being copied.
    if depends_on_question.is_shown_only_with(question, through_section=True):
        return "The question would depend on itself through a section."
    return condition_value_error(depends_on_question, operator, required_answer_value)


def condition_value_error(depends_on_question, operator, required_answer_value):
    """Why no answer to ``depends_on_question`` can be compared with
    ``required_answer_value`` by ``operator``, or None when it can."""
    question_type = depends_on_question.question_type
    if operator != enums.ConditionOperators.NOT_EMPTY:
        if required_answer_value is None:
            return (
                "A required answer value is needed unless the operator is 'not_empty'."
            )
        if not utils.is_valid_condition_value(
            required_answer_value, question_type, operator
        ):
            return (
                f"Required answer value '{required_answer_value}' is not valid for "
                f"the question '{depends_on_question}' (type: {question_type})."
            )
        step_error = off_step_value_error(depends_on_question, required_answer_value)
        if step_error:
            return step_error
    if not utils.is_valid_operator_for_question_type(question_type, operator):
        return (
            f"Invalid operator '{operator}' for the question "
            f"'{depends_on_question}' (type: {question_type})."
        )
    return None


def off_step_value_error(question, value) -> str | None:
    """Why ``value``, compared with the answers to a NUMBER or RATING
    ``question`` that sets a step, can never match one: it lies between two
    of its steps. None when it can, or the question sets no step."""
    if question.step_value is None:
        return None
    items = value if isinstance(value, list) else [value]
    if not any(question.is_off_step(item) for item in items):
        return None
    return (
        f"Value '{value}' lies between two steps of the question "
        f"'{question}': its answers go in steps of "
        f"{utils.plain_number(question.step_value)}."
    )


def required_when_error(
    question, depends_on_question, operator, required_answer_value, parent_id=_OWN_GROUP
):
    """Why ``question`` cannot be required only while the answer to
    ``depends_on_question`` meets ``operator`` and ``required_answer_value``,
    or None when it can. ``question`` is None for one not created yet, and
    ``parent_id`` the group it is being placed in, by default its own.

    Every writer of such a condition asks it. Unlike a dependency it decides
    nothing about what is shown, so two questions may each be required by the
    other's answer.
    """
    if question is not None and depends_on_question.pk == question.pk:
        return "A question cannot be required by its own answer."
    if depends_on_question.is_display_only:
        return (
            "A title, instructions or section takes no answer, so it cannot "
            "make a question required."
        )
    if parent_id is _OWN_GROUP:
        parent_id = question.parent_id if question is not None else None
    error = group_dependency_error(
        parent_id, depends_on_question.checklist_id, depends_on_question
    )
    if error:
        return error
    if not operator:
        return "required_when_operator is needed with required_when_question."
    return condition_value_error(depends_on_question, operator, required_answer_value)


class QuestionDependencySerializer(
    core_serializers.AugmentedSerializerMixin, serializers.HyperlinkedModelSerializer
):
    required_answer_value = AnyJSONField(required=False)
    question = EditableQuestionField(
        queryset=models.Question.objects.all(),
        required=True,
        view_name="checklists-admin-questions-detail",
        lookup_field="uuid",
    )
    question_name = serializers.CharField(source="question.description", read_only=True)
    depends_on_question = EditableQuestionField(
        queryset=models.Question.objects.all(),
        required=True,
        view_name="checklists-admin-questions-detail",
        lookup_field="uuid",
    )
    depends_on_question_name = serializers.CharField(
        source="depends_on_question.description", read_only=True
    )

    def validate(self, attrs):
        # A partial update may leave any of the four as it is: the condition
        # is checked as the write leaves it.
        question = _effective(attrs, self.instance, "question")
        depends_on_question = _effective(attrs, self.instance, "depends_on_question")
        required_answer_value = _effective(
            attrs, self.instance, "required_answer_value"
        )
        operator = _effective(attrs, self.instance, "operator")

        if question.checklist_id != depends_on_question.checklist_id:
            outside_error = utils.outside_source_error(
                question.checklist,
                depends_on_question,
                limited=self.context.get("editable_checklists") is not None,
            )
            if outside_error:
                raise serializers.ValidationError(outside_error)
        error = dependency_error(
            question, depends_on_question, operator, required_answer_value
        ) or hidden_answers.condition_error(question, depends_on_question)
        if error:
            raise serializers.ValidationError(error)
        if operator == enums.ConditionOperators.NOT_EMPTY:
            # The column is not nullable; the value means nothing here.
            attrs["required_answer_value"] = []

        return attrs

    class Meta:
        model = models.QuestionDependency
        view_name = "checklists-admin-question-dependencies-detail"
        fields = (
            "uuid",
            "url",
            "question",
            "question_name",
            "depends_on_question",
            "depends_on_question_name",
            "required_answer_value",
            "operator",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
            },
        }


class ColumnTotalSerializer(serializers.Serializer):
    question = serializers.CharField(
        help_text="UUID of a NUMBER question of the repeating group."
    )
    max = serializers.FloatField(
        min_value=0, help_text="Most the rows may add up to in the column."
    )
    exact = serializers.BooleanField(
        default=False,
        help_text=(
            "The rows must add up to max exactly for the group to count as "
            "answered; a draft may fall short."
        ),
    )


COLUMN_TOTALS_HELP = "Limits on the sum of a number column of a REPEATING_GROUP."
UNIQUE_COLUMNS_HELP = (
    "UUIDs of questions of a REPEATING_GROUP whose answers must differ from row to row."
)


SUM_OF_HELP = (
    "Questions of the same checklist whose answers this NUMBER question adds "
    "up: NUMBER, RATING, or SINGLE_SELECT questions whose options are all "
    "numbers. Its answer is worked out whenever one of them is saved, and "
    "cannot be given directly. Empty for a question answered as usual."
)
REQUIRED_WHEN_HELP = (
    "Question whose answer makes this one required, while it meets "
    "required_when_operator and required_when_value. Null when no answer does. "
    "The question is shown either way."
)


class QuestionSerializer(
    core_serializers.AugmentedSerializerMixin, serializers.HyperlinkedModelSerializer
):
    review_answer_value = AnyJSONField(required=False)
    column_totals = ColumnTotalSerializer(
        many=True, required=False, help_text=COLUMN_TOTALS_HELP
    )
    unique_columns = serializers.ListField(
        child=serializers.CharField(), required=False, help_text=UNIQUE_COLUMNS_HELP
    )
    allowed_file_types = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    allowed_mime_types = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    question_options = QuestionOptionsSerializer(many=True, read_only=True)
    required_when_question = EditableQuestionSlugField(
        slug_field="uuid",
        queryset=models.Question.objects.all(),
        required=False,
        allow_null=True,
        help_text=REQUIRED_WHEN_HELP,
    )
    required_when_value = AnyJSONField(
        required=False,
        help_text=(
            "Answer value(s) to required_when_question that make this question "
            "required. Not used by the not_empty operator."
        ),
    )
    sum_of = EditableQuestionSlugField(
        slug_field="uuid",
        queryset=models.Question.objects.all(),
        many=True,
        required=False,
        help_text=SUM_OF_HELP,
    )
    prefill_from = EditableQuestionSlugField(
        slug_field="uuid",
        queryset=models.Question.objects.all(),
        required=False,
        allow_null=True,
        help_text=(
            "Question of an earlier step's form whose answer this question "
            "starts from while it has none. The step must be among the inputs "
            "of the step this question is asked at."
        ),
    )
    # The field shares its name with ``Field.parent``.
    parent = EditableQuestionSlugField(  # ty: ignore[invalid-assignment]
        slug_field="uuid",
        queryset=models.Question.objects.all(),
        required=False,
        allow_null=True,
        help_text=(
            "Repeating group the question belongs to; its answers are kept "
            "per row in the group's answer."
        ),
    )
    section = EditableQuestionSlugField(
        slug_field="uuid",
        queryset=models.Question.objects.all(),
        required=False,
        allow_null=True,
        help_text=(
            "SECTION type question the question is shown under. Hiding the "
            "section hides it."
        ),
    )

    class Meta:
        model = models.Question
        fields = [
            "uuid",
            "required",
            "required_when_question",
            "required_when_operator",
            "required_when_value",
            "sum_of",
            "prefill_from",
            "description",
            "user_guidance",
            "question_options",
            "question_type",
            "order",
            "parent",
            "section",
            "min_items",
            "max_items",
            "column_totals",
            "unique_columns",
            "min_value",
            "max_value",
            "step_value",
            "integer_only",
            "min_length",
            "max_length",
            "allowed_file_types",
            "allowed_mime_types",
            "max_file_size_mb",
            "max_files_count",
            "max_pdf_pages",
            "min_files_count",
            "min_selections",
            "max_selections",
            "likert_scale_length",
            "likert_low_label",
            "likert_high_label",
            "likert_allow_na",
            "rich_text_char_limit",
            "rich_text_toolbar_level",
            "export_alias",
            "autofill_source",
            "hidden_from_applicant",
            "operator",
            "review_answer_value",
            "always_requires_review",
            "guidance_answer_value",
            "guidance_operator",
            "always_show_guidance",
            "dependency_logic_operator",
        ]


class AnswerSerializer(serializers.ModelSerializer):
    """Comprehensive serializer for checklist answers with question details."""

    question_uuid = serializers.UUIDField(write_only=True)
    question_description = serializers.CharField(
        source="question.description", read_only=True
    )
    question_type = serializers.CharField(
        source="question.question_type", read_only=True
    )
    question_required = serializers.BooleanField(
        source="question.required", read_only=True
    )
    question_export_alias = serializers.CharField(
        source="question.export_alias", read_only=True
    )
    user_name = serializers.CharField(source="user.full_name", read_only=True)

    class Meta:
        model = models.Answer
        fields = (
            "uuid",
            "question_uuid",
            "question_description",
            "question_type",
            "question_required",
            "question_export_alias",
            "answer_data",
            "requires_review",
            "user",
            "user_name",
            "created",
            "modified",
        )
        read_only_fields = (
            "uuid",
            "question_description",
            "question_type",
            "question_required",
            "question_export_alias",
            "requires_review",
            "user",
            "user_name",
            "created",
            "modified",
        )


class QuestionConditionSerializer(serializers.Serializer):
    question_uuid = serializers.UUIDField(
        format="hex",
        help_text=(
            "UUID (hex) of the question this condition depends on. Match the "
            "parent by it: descriptions need not be unique."
        ),
    )
    question_description = serializers.CharField(
        help_text=(
            "Description of the question this condition depends on, for "
            "display. Empty for a question of another form."
        )
    )
    operator = serializers.CharField(
        help_text="Empty for a condition on a question of another form."
    )
    required_value = serializers.JSONField(
        help_text="Null for a condition on a question of another form."
    )
    is_met = serializers.BooleanField(
        allow_null=True,
        help_text=(
            "Whether a condition on a question of another form, an earlier "
            "step's, is met: that form's answers are not in this response. "
            "Null for a question of this form, whose answers decide."
        ),
    )


class QuestionDependencyInfoSerializer(serializers.Serializer):
    logic = serializers.CharField()
    conditions = QuestionConditionSerializer(many=True)


class DependenciesInfoMixin(_SerializerHost):
    """Serves a question's ``dependencies_info``: the conditions on other
    questions' answers that show it. Declare the field as a
    ``SerializerMethodField``."""

    @extend_schema_field(QuestionDependencyInfoSerializer(allow_null=True))
    def get_dependencies_info(self, obj):
        """Return dependency information for conditional questions."""
        # all() rather than exists(): it is served from a prefetch.
        dependencies = obj.dependencies.all()
        if not dependencies:
            return None

        return {
            "logic": obj.dependency_logic_operator,
            "conditions": [self._condition_info(obj, dep) for dep in dependencies],
        }

    def _condition_info(self, question, dependency):
        other = dependency.depends_on_question
        if other.checklist_id == question.checklist_id:
            return {
                "question_uuid": other.uuid.hex,
                "question_description": other.description,
                "operator": dependency.operator,
                "required_value": dependency.required_answer_value,
                "is_met": None,
            }
        # The reader may not be one to read that form: whether the condition
        # is met is all they learn, not what was asked or answered there.
        completion = self.context.get("completion")
        return {
            "question_uuid": other.uuid.hex,
            "question_description": "",
            "operator": "",
            "required_value": None,
            "is_met": (
                completion is not None and completion.outside_condition_met(dependency)
            ),
        }


class RepeatingGroupChildSerializer(DependenciesInfoMixin, serializers.ModelSerializer):
    """A question of a repeating group, as one column of its rows. Its answers
    are the cells of the group's answer, keyed by its UUID in hex.

    Its ``dependencies_info`` names top-level questions, whose answers show
    or hide the column in every row, and other questions of its group, whose
    answer in a row shows or hides its cell in that row."""

    question_options = QuestionOptionsSerializer(many=True, read_only=True)
    dependencies_info = serializers.SerializerMethodField()
    required_when_question = serializers.SlugRelatedField(
        slug_field="uuid",
        read_only=True,
        allow_null=True,
        help_text=(
            f"{REQUIRED_WHEN_HELP} One of the same group is read in each row, "
            "a top-level one for every row."
        ),
    )
    required_when_value = AnyJSONField(read_only=True)

    class Meta:
        model = models.Question
        fields = (
            "uuid",
            "description",
            "user_guidance",
            "question_type",
            "required",
            "required_when_question",
            "required_when_operator",
            "required_when_value",
            "order",
            "question_options",
            "min_value",
            "max_value",
            "step_value",
            "integer_only",
            "min_length",
            "max_length",
            "min_selections",
            "max_selections",
            "rich_text_char_limit",
            "rich_text_toolbar_level",
            "dependencies_info",
        )
        read_only_fields = fields


class QuestionPrefillSerializer(serializers.Serializer):
    answer_data = serializers.JSONField(
        help_text="The answer to start from, as the question's own answer is stored."
    )
    step_name = serializers.CharField(
        help_text="Name of the earlier step the answer was given at."
    )


class QuestionWithAnswerSerializer(DependenciesInfoMixin, serializers.ModelSerializer):
    """Generic serializer for questions with existing answer context (basic view - no review logic)."""

    column_totals = ColumnTotalSerializer(
        many=True, read_only=True, help_text=COLUMN_TOTALS_HELP
    )
    unique_columns = serializers.ListField(
        child=serializers.CharField(), read_only=True, help_text=UNIQUE_COLUMNS_HELP
    )

    existing_answer = serializers.SerializerMethodField()
    autofill_value = serializers.SerializerMethodField(
        help_text=(
            "The requesting user's profile value the question's autofill "
            "source names, to suggest as the answer. Null when the question "
            "has no autofill source or an answer, or the value is empty."
        )
    )
    prefill = serializers.SerializerMethodField(
        help_text=(
            "The answer an earlier step gave, to start this question from. "
            "Null unless an earlier answer is set to start the question, it has "
            "no answer yet and the requesting user fills in the form."
        )
    )
    question_options = serializers.SerializerMethodField()
    user_guidance = serializers.SerializerMethodField()
    dependencies_info = serializers.SerializerMethodField()
    children = RepeatingGroupChildSerializer(
        source="get_children",
        many=True,
        read_only=True,
        help_text=(
            "The questions of a repeating group, one column each. "
            "Empty for any other question."
        ),
    )
    section = serializers.SlugRelatedField(
        slug_field="uuid",
        read_only=True,
        allow_null=True,
        help_text="SECTION type question the question is shown under.",
    )
    required_when_question = serializers.SlugRelatedField(
        slug_field="uuid",
        read_only=True,
        allow_null=True,
        help_text=REQUIRED_WHEN_HELP,
    )
    required_when_value = AnyJSONField(read_only=True)
    sum_of = serializers.SlugRelatedField(
        slug_field="uuid", many=True, read_only=True, help_text=SUM_OF_HELP
    )

    class Meta:
        model = models.Question
        fields = (
            "uuid",
            "description",
            "user_guidance",
            "question_type",
            "required",
            "required_when_question",
            "required_when_operator",
            "required_when_value",
            "sum_of",
            "order",
            "existing_answer",
            "question_options",
            "min_items",
            "max_items",
            "column_totals",
            "unique_columns",
            "children",
            "section",
            "min_value",
            "max_value",
            "step_value",
            "integer_only",
            "min_length",
            "max_length",
            "allowed_file_types",
            "allowed_mime_types",
            "max_file_size_mb",
            "max_files_count",
            "max_pdf_pages",
            "min_files_count",
            "min_selections",
            "max_selections",
            "likert_scale_length",
            "likert_low_label",
            "likert_high_label",
            "likert_allow_na",
            "rich_text_char_limit",
            "rich_text_toolbar_level",
            "export_alias",
            "autofill_source",
            "autofill_value",
            "prefill",
            "hidden_from_applicant",
            "dependencies_info",
        )
        read_only_fields = (
            "uuid",
            "description",
            "user_guidance",
            "question_type",
            "required",
            "required_when_question",
            "required_when_operator",
            "required_when_value",
            "sum_of",
            "order",
            "existing_answer",
            "question_options",
            "min_items",
            "max_items",
            "column_totals",
            "unique_columns",
            "children",
            "section",
            "min_value",
            "max_value",
            "step_value",
            "integer_only",
            "min_length",
            "max_length",
            "allowed_file_types",
            "allowed_mime_types",
            "max_file_size_mb",
            "max_files_count",
            "max_pdf_pages",
            "min_files_count",
            "min_selections",
            "max_selections",
            "likert_scale_length",
            "likert_low_label",
            "likert_high_label",
            "likert_allow_na",
            "rich_text_char_limit",
            "rich_text_toolbar_level",
            "export_alias",
            "autofill_source",
            "autofill_value",
            "prefill",
            "hidden_from_applicant",
            "dependencies_info",
        )

    def _answers_by_question(self):
        """The answer that stands for each question, loaded once per response.

        The context dict is shared by every child of a ``many=True`` serializer, so
        the map is cached there. It holds the latest answer per question (answers
        are per-user rows). For multi-writer completions (e.g. a workflow step
        answered by several reviewers) callers pass ``answer_user`` so each user
        only sees/edits their OWN answer rather than an arbitrary peer's.
        """
        completion = self.context["completion"]
        answer_user = self.context.get("answer_user")
        key = ("_answers_by_question", completion.pk, getattr(answer_user, "pk", None))
        cache = cast("dict[Any, Any]", self.context)
        if key not in cache:
            cache[key] = (
                completion.get_latest_answers(user=answer_user) if completion.pk else {}
            )
        return cache[key]

    def _left_blank(self):
        """Ids of the questions saved blank, loaded once per response."""
        completion = self.context["completion"]
        key = ("_left_blank", completion.pk)
        cache = cast("dict[Any, Any]", self.context)
        if key not in cache:
            cache[key] = (
                set(completion.left_blank.values_list("pk", flat=True))
                if completion.pk
                else set()
            )
        return cache[key]

    @extend_schema_field(AnswerSerializer(allow_null=True))
    def get_existing_answer(self, obj):
        """Get existing answer for this question in the current completion context."""
        request = self.context.get("request")
        completion = self.context.get("completion")

        if not request or not completion:
            return None

        # If user has permission to view the completion, they should see all answers
        # The permission check is done at the viewset level, so if we're here, user is authorized.
        answer = self._answers_by_question().get(obj.id)
        if not answer:
            return None

        # For basic view, hide review flag from answer
        answer_data = AnswerSerializer(answer, context=self.context).data
        if hasattr(self, "_hide_review_flags") or not isinstance(
            self, QuestionWithAnswerReviewerSerializer
        ):
            answer_data.pop("requires_review", None)
        return answer_data

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_autofill_value(self, obj):
        """The answering user's value for the question's autofill source,
        while the question has no answer in the current completion and was not
        saved blank.

        Only for the user the view names in ``autofill_user``: the one who
        answers the form for themselves. Anyone else reading it, such as a
        reviewer or a call manager, gets none, so their own details never
        land in another person's form.
        """
        user = self.context.get("autofill_user")
        if not obj.autofill_source or user is None:
            return None
        if not getattr(user, "is_authenticated", False):
            return None
        if self.context.get("completion") and (
            self._answers_by_question().get(obj.id) or obj.id in self._left_blank()
        ):
            return None
        return utils.autofill_value(obj.autofill_source, user) or None

    @extend_schema_field(QuestionPrefillSerializer(allow_null=True))
    def get_prefill(self, obj):
        """What the view's ``prefill`` callable gives for the question, while
        it has no answer and was not saved blank. The view sets it for whoever
        fills in the form, and for nobody else."""
        prefill = self.context.get("prefill")
        if prefill is None:
            return None
        if self.context.get("completion") and (
            self._answers_by_question().get(obj.id) or obj.id in self._left_blank()
        ):
            return None
        return prefill(obj)

    @extend_schema_field(serializers.ListField(allow_null=True))
    def get_question_options(self, obj):
        """Get question options for select-type questions."""
        if obj.question_type in [
            enums.QuestionTypes.SINGLE_SELECT,
            enums.QuestionTypes.MULTI_SELECT,
        ]:
            return [
                {
                    "uuid": str(option.uuid),
                    "label": option.label,
                    "order": option.order,
                }
                # QuestionOption.Meta orders by order; all() keeps a prefetch usable.
                for option in obj.question_options.all()
            ]
        return []

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_user_guidance(self, obj):
        """Get conditional user guidance based on existing answer."""
        request = self.context.get("request")
        completion = self.context.get("completion")

        if not request or not completion:
            # No answer context, show guidance only if always_show_guidance is True
            if obj.always_show_guidance:
                return obj.user_guidance if obj.user_guidance.strip() else None
            return None

        # Guidance follows the same answer existing_answer shows.
        answer = self._answers_by_question().get(obj.id)
        if answer is None:
            # No answer yet, show guidance only if always_show_guidance is True
            if obj.always_show_guidance:
                return obj.user_guidance if obj.user_guidance.strip() else None
            return None

        # Check if guidance should be shown for this answer
        if obj.should_show_guidance(answer.answer_data):
            return obj.user_guidance if obj.user_guidance.strip() else None
        return None


class QuestionWithAnswerReviewerSerializer(QuestionWithAnswerSerializer):
    """Extended serializer for questions with review logic (reviewer view)."""

    review_answer_value = AnyJSONField(required=False)

    class Meta(QuestionWithAnswerSerializer.Meta):
        fields = QuestionWithAnswerSerializer.Meta.fields + (
            "operator",
            "review_answer_value",
            "always_requires_review",
        )


class QuestionAdminSerializer(QuestionSerializer):
    question_options = QuestionOptionsAdminSerializer(many=True, read_only=True)
    checklist = EditableChecklistField(
        queryset=models.Checklist.objects.all(),
        required=True,
        view_name="checklists-admin-detail",
        lookup_field="uuid",
    )
    checklist_name = serializers.CharField(read_only=True, source="checklist.name")
    checklist_uuid = serializers.UUIDField(read_only=True, source="checklist.uuid")
    checklist_type = serializers.CharField(
        read_only=True, source="checklist.checklist_type"
    )
    has_answers = serializers.SerializerMethodField(
        help_text=(
            "Whether the question, or the repeating group holding it, has "
            "answers. Its answer type, limits and conditions then stay as they "
            "are, unless staff change them."
        )
    )

    def get_has_answers(self, question) -> bool:
        # The admin views annotate it, so a list asks once.
        answered = getattr(question, "has_answers", None)
        if answered is None:
            answered = answered_changes.has_answers(question)
        return answered

    def validate(self, attrs):
        operator = attrs.get("operator")
        review_answer_value = attrs.get("review_answer_value")
        guidance_operator = attrs.get("guidance_operator")
        guidance_answer_value = attrs.get("guidance_answer_value")
        always_show_guidance = attrs.get("always_show_guidance")
        question_type = attrs.get("question_type")
        min_value = attrs.get("min_value")
        max_value = attrs.get("max_value")
        dependency_logic_operator = attrs.get("dependency_logic_operator")
        allowed_file_types = attrs.get("allowed_file_types")
        allowed_mime_types = attrs.get("allowed_mime_types")
        max_file_size_mb = attrs.get("max_file_size_mb")
        max_files_count = attrs.get("max_files_count")
        likert_scale_length = attrs.get("likert_scale_length")
        likert_low_label = attrs.get("likert_low_label")
        likert_high_label = attrs.get("likert_high_label")
        likert_allow_na = attrs.get("likert_allow_na")
        rich_text_char_limit = attrs.get("rich_text_char_limit")
        rich_text_toolbar_level = attrs.get("rich_text_toolbar_level")

        # For PATCH, question_type may be absent from payload — fall back to the
        # currently-persisted value so per-type whitelists still apply.
        effective_question_type = question_type or (
            self.instance.question_type if self.instance else None
        )

        # Review triggers and guidance need a value to compare against.
        if enums.ConditionOperators.NOT_EMPTY in (operator, guidance_operator):
            raise serializers.ValidationError(
                "The 'not_empty' operator is only for question dependencies."
            )

        # Validate review trigger configuration
        # Check if both operator and review_answer_value are set together or both empty
        if bool(operator) != bool(review_answer_value):
            raise serializers.ValidationError(
                "Both 'operator' and 'review_answer_value' must be set together or both must be empty."
            )

        # Validate operator for question type
        if (
            operator
            and effective_question_type
            and not utils.is_valid_operator_for_question_type(
                effective_question_type, operator
            )
        ):
            raise serializers.ValidationError(
                f"Operator '{operator}' is not valid for question type '{effective_question_type}'."
            )

        # Validate review answer value for question type
        if (
            review_answer_value
            and effective_question_type
            and not utils.is_valid_condition_value(
                review_answer_value, effective_question_type, operator
            )
        ):
            raise serializers.ValidationError(
                f"Review answer value '{review_answer_value}' is not valid for question type '{effective_question_type}'."
            )

        # Validate guidance configuration
        # If always_show_guidance is False, then guidance_operator and guidance_answer_value must be set
        if always_show_guidance is False:  # explicitly check for False, not just falsy
            if not guidance_operator or guidance_answer_value is None:
                raise serializers.ValidationError(
                    "When 'always_show_guidance' is False, both 'guidance_operator' and 'guidance_answer_value' must be set."
                )

        # Always shown, guidance has no condition in use, and one put in use later
        # is sent whole: without the type sent, what is left of it is not checked.
        guidance_question_type = question_type
        if _effective(attrs, self.instance, "always_show_guidance") is False:
            guidance_question_type = effective_question_type

        # Validate guidance operator for question type
        if (
            guidance_operator
            and guidance_question_type
            and not utils.is_valid_operator_for_question_type(
                guidance_question_type, guidance_operator
            )
        ):
            raise serializers.ValidationError(
                f"Guidance operator '{guidance_operator}' is not valid for question type '{guidance_question_type}'."
            )

        # Validate guidance answer value for question type
        if (
            guidance_answer_value
            and guidance_question_type
            and not utils.is_valid_condition_value(
                guidance_answer_value,
                guidance_question_type,
                # A PATCH may send the value alone.
                _effective(attrs, self.instance, "guidance_operator"),
            )
        ):
            raise serializers.ValidationError(
                f"Guidance answer value '{guidance_answer_value}' is not valid for question type '{guidance_question_type}'."
            )

        # The checks above skip False, a value to match for Yes/No questions only.
        if effective_question_type == enums.QuestionTypes.CONFIRMATION and (
            review_answer_value is False or guidance_answer_value is False
        ):
            raise serializers.ValidationError(
                "A review trigger or guidance on a confirmation can only ask "
                "whether it is ticked: use the value true."
            )

        # A trigger or guidance value on a stepped question is one of its steps.
        stepped = models.Question(
            question_type=effective_question_type or "",
            min_value=_effective(attrs, self.instance, "min_value"),
            step_value=_effective(attrs, self.instance, "step_value"),
        )
        for value in (review_answer_value, guidance_answer_value):
            if value not in (None, "", []):
                step_error = off_step_value_error(stepped, value)
                if step_error:
                    raise serializers.ValidationError(step_error)

        # Validate min/max values for NUMBER, YEAR, and RATING questions only
        numeric_types = ["number", "year", "rating"]
        if effective_question_type and effective_question_type not in numeric_types:
            if min_value is not None or max_value is not None:
                raise serializers.ValidationError(
                    "Min and max values can only be set for NUMBER, YEAR, and RATING type questions."
                )

        # Validate that min_value is not greater than max_value
        if min_value is not None and max_value is not None and min_value > max_value:
            raise serializers.ValidationError(
                "Minimum value cannot be greater than maximum value."
            )

        # Validate dependency_logic_operator
        if dependency_logic_operator and dependency_logic_operator not in (
            enums.DependencyLogicOperators.values
        ):
            raise serializers.ValidationError(
                f"Invalid dependency logic operator: {dependency_logic_operator}. "
                f"Must be one of: {enums.DependencyLogicOperators.values}"
            )

        # Validate file-specific fields for FILE and MULTIPLE_FILES questions only
        if effective_question_type and effective_question_type not in [
            "file",
            "multiple_files",
        ]:
            if (
                allowed_file_types
                or allowed_mime_types
                or max_file_size_mb is not None
                or max_files_count is not None
            ):
                raise serializers.ValidationError(
                    "File validation fields (allowed_file_types, allowed_mime_types, max_file_size_mb, max_files_count) "
                    "can only be set for FILE or MULTIPLE_FILES type questions."
                )

        # Validate allowed_file_types format
        if allowed_file_types is not None:
            if not isinstance(allowed_file_types, list):
                raise serializers.ValidationError(
                    "allowed_file_types must be a list of file extensions."
                )

            for file_type in allowed_file_types:
                if not isinstance(file_type, str) or not file_type.startswith("."):
                    raise serializers.ValidationError(
                        f"Invalid file type '{file_type}'. File types must be strings starting with '.' (e.g., '.pdf', '.doc')."
                    )

        # Validate allowed_mime_types format
        if allowed_mime_types is not None:
            if not isinstance(allowed_mime_types, list):
                raise serializers.ValidationError(
                    "allowed_mime_types must be a list of MIME types."
                )

            for mime_type in allowed_mime_types:
                if not isinstance(mime_type, str):
                    raise serializers.ValidationError(
                        f"Invalid MIME type '{mime_type}'. MIME types must be strings."
                    )

                # Basic MIME type format validation
                if "/" not in mime_type and not mime_type.endswith("/*"):
                    raise serializers.ValidationError(
                        f"Invalid MIME type '{mime_type}'. MIME types must be in format 'type/subtype' or 'type/*' (e.g., 'application/pdf', 'image/*')."
                    )

        # Validate max_file_size_mb
        if max_file_size_mb is not None and max_file_size_mb <= 0:
            raise serializers.ValidationError(
                "max_file_size_mb must be a positive number."
            )

        # Validate max_files_count
        if max_files_count is not None:
            if max_files_count <= 0:
                raise serializers.ValidationError(
                    "max_files_count must be a positive number."
                )
            if effective_question_type == enums.QuestionTypes.FILE:
                raise serializers.ValidationError(
                    "max_files_count can only be set for MULTIPLE_FILES type questions, not FILE type."
                )

        # Validate Likert-specific fields are only set for LIKERT questions
        if (
            effective_question_type
            and effective_question_type != enums.QuestionTypes.LIKERT
        ):
            if (
                likert_scale_length is not None
                or likert_low_label
                or likert_high_label
                or likert_allow_na
            ):
                raise serializers.ValidationError(
                    "Likert fields (likert_scale_length, likert_low_label, likert_high_label, "
                    "likert_allow_na) can only be set for LIKERT type questions."
                )

        # When question_type is LIKERT, scale length must be one of the allowed values
        if question_type == enums.QuestionTypes.LIKERT and likert_scale_length is None:
            raise serializers.ValidationError(
                "likert_scale_length is required for LIKERT type questions."
            )

        # Validate rich-text-specific fields are only set for RICH_TEXT questions
        if (
            effective_question_type
            and effective_question_type != enums.QuestionTypes.RICH_TEXT
        ):
            if rich_text_char_limit is not None or rich_text_toolbar_level:
                raise serializers.ValidationError(
                    "Rich text fields (rich_text_char_limit, rich_text_toolbar_level) "
                    "can only be set for RICH_TEXT type questions."
                )

        if rich_text_char_limit is not None and rich_text_char_limit <= 0:
            raise serializers.ValidationError(
                "rich_text_char_limit must be a positive number."
            )

        # The checks above saw only what the request sent.
        if (
            self.instance is not None
            and question_type
            and question_type != self.instance.question_type
        ):
            reset_for_new_type(attrs, self.instance, question_type)

        validate_repeating_group(attrs, self.instance)
        validate_display_only(attrs, self.instance)
        validate_required_when(attrs, self.instance)
        validate_sum_of(attrs, self.instance)
        validate_text_length(attrs, self.instance)
        validate_integer_only(attrs, self.instance)
        validate_step_value(attrs, self.instance)
        validate_section(attrs, self.instance)
        validate_pdf_page_limit(attrs, self.instance)
        validate_count_limits(attrs, self.instance)
        validate_column_rules(attrs, self.instance)
        validate_export_alias(attrs, self.instance)
        validate_autofill_source(attrs, self.instance)
        validate_prefill_from(
            attrs,
            self.instance,
            limited=self.context.get("editable_checklists") is not None,
        )
        validate_hidden_from_applicant(attrs, self.instance)
        # A call import runs these rules on a question it has already saved,
        # with no data bound; the model's own constraint check covers it there.
        if hasattr(self, "initial_data"):
            self._validate_export_alias_is_free(attrs)

        return attrs

    def _validate_export_alias_is_free(self, attrs):
        alias = _effective(attrs, self.instance, "export_alias", "")
        checklist = _effective(attrs, self.instance, "checklist")
        if not alias or checklist is None:
            return
        taken = models.Question.objects.filter(checklist=checklist, export_alias=alias)
        if self.instance is not None:
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise serializers.ValidationError(
                {"export_alias": "Another question of the checklist has this alias."}
            )

    class Meta(QuestionSerializer.Meta):
        view_name = "checklists-admin-questions-detail"
        fields = QuestionSerializer.Meta.fields + [
            "url",
            "checklist_name",
            "checklist_uuid",
            "checklist_type",
            "checklist",
            "has_answers",
        ]
        # validate_export_alias refuses a taken alias with a message on the
        # field, in place of DRF's generic one for the unique constraint.
        validators = []
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
            },
            "min_selections": {"min_value": 1},
            "max_selections": {"min_value": 1},
            "min_files_count": {"min_value": 1},
            "min_length": {"min_value": 1},
            "max_length": {"min_value": 1},
        }


def _effective(attrs, instance, field, default=None):
    """A field as the write leaves it: sent, else as stored."""
    if field in attrs:
        return attrs[field]
    return getattr(instance, field) if instance is not None else default


def validate_required_when(attrs, instance=None):
    """A question is required always, never, or while the answer to another
    question of its checklist meets a condition (``required_when_error``).

    Clearing the question clears the operator and value with it.
    """
    depends_on = _effective(attrs, instance, "required_when_question")
    if depends_on is None:
        if attrs.get("required_when_operator") or _holds_answer_value(
            attrs.get("required_when_value")
        ):
            raise serializers.ValidationError(
                "required_when_operator and required_when_value need a "
                "required_when_question."
            )
        if instance is not None:
            # Left behind when the question it named was deleted or cleared.
            if instance.required_when_operator:
                attrs["required_when_operator"] = ""
            if instance.required_when_value:
                attrs["required_when_value"] = []
        return
    if _effective(attrs, instance, "question_type") in enums.DISPLAY_ONLY_TYPES:
        raise serializers.ValidationError(
            "A title, instructions or section takes no answer, so it cannot "
            "be required."
        )
    if _effective(attrs, instance, "required"):
        raise serializers.ValidationError(
            "A question is required either always or only under a condition: "
            "clear required or required_when_question."
        )
    checklist = _effective(attrs, instance, "checklist")
    if checklist is not None and depends_on.checklist_id != checklist.pk:
        raise serializers.ValidationError(
            "A question can only be required by an answer to a question of its "
            "own checklist."
        )
    operator = _effective(attrs, instance, "required_when_operator", "")
    error = required_when_error(
        instance,
        depends_on,
        operator,
        _effective(attrs, instance, "required_when_value"),
        parent_id=getattr(_effective(attrs, instance, "parent"), "pk", None),
    )
    if error:
        raise serializers.ValidationError(error)
    if operator == enums.ConditionOperators.NOT_EMPTY:
        attrs["required_when_value"] = []


def sum_of_error(
    question, inputs, question_type, parent, checklist, required=False
) -> str | None:
    """Why ``question`` cannot hold the sum of ``inputs``, or None when it
    can. ``question`` is None for one not created yet; ``question_type``,
    ``parent``, ``checklist`` and ``required`` are its own as the write
    leaves them."""
    if question_type not in sums.SUM_TYPES:
        return "Only a NUMBER question can hold the sum of other questions."
    if checklist is not None and (
        checklist.checklist_type not in enums.CALL_FORM_TYPES
    ):
        return (
            "Only a form of a call (an application, workflow step or resource "
            "request form) can hold a sum."
        )
    if parent is not None:
        return "A question of a repeating group cannot hold a sum."
    if required:
        return (
            "A sum is worked out from its inputs, so it cannot be required, "
            "always or under a condition: make its inputs required instead."
        )
    for item in inputs:
        if question is not None and item.pk == question.pk:
            return "A question cannot be part of its own sum."
        if checklist is None or item.checklist_id != checklist.pk:
            return (
                f"'{item}' is in another checklist: a sum adds up questions "
                "of its own checklist."
            )
        if item.parent_id is not None:
            return (
                f"'{item}' belongs to a repeating group: a sum adds up "
                "questions outside repeating groups."
            )
        if item.question_type not in sums.INPUT_TYPES:
            return (
                f"'{item}' is a {item.question_type} question: a sum adds up "
                "NUMBER, RATING and SINGLE_SELECT questions."
            )
        if item.question_type == enums.QuestionTypes.SINGLE_SELECT:
            for option in item.question_options.all():
                if sums.option_number(option.label) is None:
                    return (
                        f"Option '{option.label}' of '{item}' is not a "
                        "number, so it cannot be added up."
                    )
    if question is not None and question.pk is not None:
        # Each input's own inputs, and theirs, must not lead back here.
        through = models.QuestionSumInput
        seen = set()
        frontier = {item.pk for item in inputs}
        while frontier:
            if question.pk in frontier:
                return "The sum would depend on itself through another sum."
            seen |= frontier
            frontier = (
                set(
                    through.objects.filter(sum_question_id__in=frontier).values_list(
                        "input_question_id", flat=True
                    )
                )
                - seen
            )
    return None


def validate_sum_of(attrs, instance=None):
    """A sum adds up NUMBER, RATING and numeric SINGLE_SELECT questions of its
    own checklist, outside repeating groups, without a cycle
    (``sum_of_error``). A question that is the input of a sum keeps to what a
    sum takes."""
    question_type = _effective(attrs, instance, "question_type")
    parent = _effective(attrs, instance, "parent")
    checklist = _effective(attrs, instance, "checklist")
    # Required always or under a condition.
    required = bool(_effective(attrs, instance, "required")) or (
        _effective(attrs, instance, "required_when_question") is not None
    )
    if "sum_of" in attrs:
        inputs = list(attrs["sum_of"])
    elif instance is not None and instance.pk is not None:
        inputs = list(instance.sum_of.all())
    else:
        inputs = []
    if inputs:
        error = sum_of_error(
            instance, inputs, question_type, parent, checklist, required
        )
        if error:
            raise serializers.ValidationError({"sum_of": error})
    if instance is None or instance.pk is None or not instance.sums.exists():
        return
    if question_type not in sums.INPUT_TYPES:
        raise serializers.ValidationError(
            {
                "question_type": (
                    "The question is part of a sum, which adds up NUMBER, "
                    "RATING and SINGLE_SELECT questions."
                )
            }
        )
    if parent is not None:
        raise serializers.ValidationError(
            {
                "parent": (
                    "The question is part of a sum, so it cannot move into a "
                    "repeating group."
                )
            }
        )
    if checklist is not None and checklist.pk != instance.checklist_id:
        raise serializers.ValidationError(
            {
                "checklist": (
                    "The question is part of a sum of its form, so it cannot "
                    "move to another form."
                )
            }
        )


def validate_text_length(attrs, instance=None):
    """A minimum and maximum length are set only on a text question, and the
    minimum is no greater than the maximum."""
    min_length = _effective(attrs, instance, "min_length")
    max_length = _effective(attrs, instance, "max_length")
    if min_length is None and max_length is None:
        return
    if _effective(attrs, instance, "question_type") not in models.TEXT_LENGTH_TYPES:
        raise serializers.ValidationError(
            "min_length and max_length can only be set for TEXT_INPUT and "
            "TEXT_AREA type questions."
        )
    for name, value in (("min_length", min_length), ("max_length", max_length)):
        if value is not None and value < 1:
            raise serializers.ValidationError(f"{name} must be at least 1.")
    if min_length is not None and max_length is not None and min_length > max_length:
        raise serializers.ValidationError(
            "min_length cannot be greater than max_length."
        )


def validate_step_value(attrs, instance=None):
    """A step is taken by a NUMBER or RATING question, and divides its range
    where it sets one: from 0 to 5, a step of 2 would never reach 5."""
    step = _effective(attrs, instance, "step_value")
    if step is None:
        return
    if _effective(attrs, instance, "question_type") not in models.STEP_TYPES:
        raise serializers.ValidationError(
            "step_value can only be set for NUMBER and RATING type questions."
        )
    min_value = _effective(attrs, instance, "min_value")
    max_value = _effective(attrs, instance, "max_value")
    if _effective(attrs, instance, "integer_only", False):
        whole = _first_whole_step(min_value, step)
        if whole is None or (
            max_value is not None and whole > Fraction(Decimal(max_value))
        ):
            raise serializers.ValidationError(
                "No whole number lies on the steps of step_value"
                + (
                    " between min_value and max_value."
                    if max_value is not None
                    else " from min_value."
                )
            )
    if min_value is None or max_value is None:
        return
    if (Decimal(max_value) - Decimal(min_value)) % Decimal(step):
        raise serializers.ValidationError(
            "step_value must divide the range from min_value to max_value: "
            f"{utils.plain_number(Decimal(max_value) - Decimal(min_value))} is "
            f"not a multiple of {utils.plain_number(step)}."
        )


def _first_whole_step(min_value, step) -> Fraction | None:
    """The lowest whole number on the steps of ``step`` from ``min_value``,
    not below it; None when none is. Without a minimum the steps run from 0,
    which is whole."""
    if min_value is None:
        return Fraction(0)
    start, step = Fraction(Decimal(min_value)), Fraction(Decimal(step))
    # The steps meet whole numbers, if at all, once every so many of them.
    for count in range(step.denominator):
        value = start + count * step
        if value.denominator == 1:
            return value
    return None


def validate_integer_only(attrs, instance=None):
    """Whole numbers only are taken by a NUMBER question whose range holds
    one, and whose column total, if exact, is one."""
    if not _effective(attrs, instance, "integer_only", False):
        return
    if _effective(attrs, instance, "question_type") != enums.QuestionTypes.NUMBER:
        raise serializers.ValidationError(
            "integer_only can only be set for NUMBER type questions."
        )
    min_value = _effective(attrs, instance, "min_value")
    max_value = _effective(attrs, instance, "max_value")
    if (
        min_value is not None
        and max_value is not None
        and math.ceil(min_value) > math.floor(max_value)
    ):
        raise serializers.ValidationError(
            "No whole number lies between min_value and max_value."
        )
    group = getattr(instance, "parent", None)
    if instance is None or group is None:
        return
    for child, maximum, exact in group.column_rules()[0]:
        if child.pk == instance.pk and exact and maximum != int(maximum):
            raise serializers.ValidationError(
                f"Whole numbers cannot add up to the exact column total {maximum}."
            )


PDF_MIME_TYPE = "application/pdf"


def validate_pdf_page_limit(attrs, instance=None):
    """A page limit is set only on a FILE or MULTIPLE_FILES question that
    accepts PDF files alone: it restricts extensions or MIME types, and to
    ``.pdf`` and ``application/pdf`` only."""
    max_pdf_pages = _effective(attrs, instance, "max_pdf_pages")
    if max_pdf_pages is None:
        return
    if max_pdf_pages < 1:
        raise serializers.ValidationError("max_pdf_pages must be at least 1.")
    question_type = _effective(attrs, instance, "question_type")
    if question_type not in (
        enums.QuestionTypes.FILE,
        enums.QuestionTypes.MULTIPLE_FILES,
    ):
        raise serializers.ValidationError(
            "max_pdf_pages can only be set for FILE or MULTIPLE_FILES type questions."
        )
    file_types = _effective(attrs, instance, "allowed_file_types") or []
    mime_types = _effective(attrs, instance, "allowed_mime_types") or []
    if (
        not (file_types or mime_types)
        or any(str(file_type).lower() != ".pdf" for file_type in file_types)
        or any(mime_type != PDF_MIME_TYPE for mime_type in mime_types)
    ):
        raise serializers.ValidationError(
            "max_pdf_pages can only be set for a question that accepts PDF files "
            "alone: allowed_file_types ['.pdf'] or allowed_mime_types "
            "['application/pdf']."
        )


def validate_count_limits(attrs, instance=None):
    """The counts a MULTI_SELECT or MULTIPLE_FILES answer is held to: a
    minimum and maximum of options, a minimum of files. Each is set only on
    its own question type, and a minimum is no greater than its maximum."""
    question_type = _effective(attrs, instance, "question_type")
    min_selections = _effective(attrs, instance, "min_selections")
    max_selections = _effective(attrs, instance, "max_selections")
    min_files_count = _effective(attrs, instance, "min_files_count")
    max_files_count = _effective(attrs, instance, "max_files_count")

    if question_type != enums.QuestionTypes.MULTI_SELECT and (
        min_selections is not None or max_selections is not None
    ):
        raise serializers.ValidationError(
            "min_selections and max_selections can only be set for MULTI_SELECT "
            "type questions."
        )
    if (
        question_type != enums.QuestionTypes.MULTIPLE_FILES
        and min_files_count is not None
    ):
        raise serializers.ValidationError(
            "min_files_count can only be set for MULTIPLE_FILES type questions."
        )
    for name, value in (
        ("min_selections", min_selections),
        ("max_selections", max_selections),
        ("min_files_count", min_files_count),
    ):
        if value is not None and value < 1:
            raise serializers.ValidationError(f"{name} must be at least 1.")
    if (
        min_selections is not None
        and max_selections is not None
        and min_selections > max_selections
    ):
        raise serializers.ValidationError(
            "min_selections cannot be greater than max_selections."
        )
    if (
        min_files_count is not None
        and max_files_count is not None
        and min_files_count > max_files_count
    ):
        raise serializers.ValidationError(
            "min_files_count cannot be greater than max_files_count."
        )
    if (min_selections is not None or min_files_count is not None) and not (
        _effective(attrs, instance, "required")
        or _effective(attrs, instance, "required_when_question")
    ):
        # An optional question may be left unanswered, so a minimum would
        # hold nothing: it only decides when a required one is answered.
        raise serializers.ValidationError(
            "min_selections and min_files_count can only be set for a required "
            "question."
        )
    if min_selections is not None and instance is not None:
        options = instance.question_options.count()
        if options and min_selections > options:
            raise serializers.ValidationError(
                f"min_selections is {min_selections}, but the question has only "
                f"{options} options."
            )


def validate_column_rules(attrs, instance=None, children=None):
    """The rules a repeating group holds its rows to across rows.

    ``column_totals`` limits the sum of a number question of the group, and
    ``unique_columns`` names questions of the group whose answers differ from
    row to row; both name the group's own questions by UUID, so they are set
    once the questions exist. ``children`` are the group's questions, by
    default those stored. The UUIDs are stored in hex.
    """
    question_type = _effective(attrs, instance, "question_type")
    totals = attrs.get("column_totals")
    unique = attrs.get("unique_columns")
    if question_type != enums.QuestionTypes.REPEATING_GROUP:
        if _effective(attrs, instance, "column_totals") or _effective(
            attrs, instance, "unique_columns"
        ):
            raise serializers.ValidationError(
                "column_totals and unique_columns can only be set for "
                "REPEATING_GROUP type questions."
            )
        return
    if totals is None and unique is None:
        return
    if children is None:
        children = list(instance.children.all()) if instance is not None else []
    by_uuid = {child.uuid.hex: child for child in children}

    def child_of_group(reference, field):
        child = by_uuid.get(utils.uuid_hex_or_none(reference))
        if child is None:
            raise serializers.ValidationError(
                f"{field} names {reference!r}, which is not a question of this "
                "repeating group."
                + ("" if by_uuid else " Create the group's questions first.")
            )
        return child

    if totals is not None:
        if not isinstance(totals, list):
            raise serializers.ValidationError(
                "column_totals must be a list of {question, max, exact} objects."
            )
        normalized = []
        for rule in totals:
            if not isinstance(rule, dict) or set(rule) - {"question", "max", "exact"}:
                raise serializers.ValidationError(
                    "Each column total is an object with 'question', 'max' and, "
                    "optionally, 'exact'."
                )
            child = child_of_group(rule.get("question"), "column_totals")
            if child.question_type != enums.QuestionTypes.NUMBER:
                raise serializers.ValidationError(
                    f"A column total needs a NUMBER question; “{child.description}” "
                    f"is {child.question_type}."
                )
            if child.min_value is None or child.min_value < 0:
                # A negative cell would take back what another row adds.
                raise serializers.ValidationError(
                    f"A column total needs a question whose answers are at least "
                    f"0: set min_value of “{child.description}” first."
                )
            maximum = rule.get("max")
            try:
                finite = math.isfinite(maximum)
            except (TypeError, OverflowError):
                finite = False
            if isinstance(maximum, bool) or not finite or maximum < 0:
                raise serializers.ValidationError(
                    "A column total's 'max' must be a number of at least 0."
                )
            exact = rule.get("exact", False)
            if not isinstance(exact, bool):
                raise serializers.ValidationError(
                    "A column total's 'exact' must be true or false."
                )
            if exact and child.integer_only and maximum != int(maximum):
                raise serializers.ValidationError(
                    f"“{child.description}” takes whole numbers only, which "
                    f"cannot add up to the exact total {maximum}."
                )
            if any(r["question"] == child.uuid.hex for r in normalized):
                raise serializers.ValidationError(
                    f"“{child.description}” has more than one column total."
                )
            normalized.append(
                {"question": child.uuid.hex, "max": maximum, "exact": exact}
            )
        attrs["column_totals"] = normalized

    if unique is not None:
        if not isinstance(unique, list):
            raise serializers.ValidationError(
                "unique_columns must be a list of question UUIDs."
            )
        normalized = []
        for reference in unique:
            child = child_of_group(reference, "unique_columns")
            if child.question_type not in models.UNIQUE_COLUMN_TYPES:
                raise serializers.ValidationError(
                    f"Answers to “{child.description}” ({child.question_type}) "
                    "cannot be held to differ from row to row."
                )
            if child.uuid.hex not in normalized:
                normalized.append(child.uuid.hex)
        attrs["unique_columns"] = normalized


def validate_repeating_group(attrs, instance=None):
    """The rules a repeating group and its questions keep.

    A group holds only plain-value questions, one level deep, of its own
    checklist; its rows are bounded by ``min_items`` and ``max_items``. A
    question inside a group has no review trigger of its own: the group's
    answer is reviewed as a whole.
    """
    question_type = _effective(attrs, instance, "question_type")
    parent = _effective(attrs, instance, "parent")
    min_items = _effective(attrs, instance, "min_items")
    max_items = _effective(attrs, instance, "max_items")
    group_type = enums.QuestionTypes.REPEATING_GROUP

    if question_type != group_type:
        if min_items is not None or max_items is not None:
            raise serializers.ValidationError(
                "min_items and max_items can only be set for REPEATING_GROUP "
                "type questions."
            )
        if instance is not None and instance.children.exists():
            raise serializers.ValidationError(
                "The question holds the questions of a repeating group: "
                "move or delete them before changing its type."
            )
    else:
        if parent is not None:
            raise serializers.ValidationError(
                "A repeating group cannot be placed inside another one."
            )
        if max_items is not None and max_items < 1:
            raise serializers.ValidationError("max_items must be at least 1.")
        if min_items is not None and max_items is not None and min_items > max_items:
            raise serializers.ValidationError(
                "min_items cannot be greater than max_items."
            )

    checklist = _effective(attrs, instance, "checklist")
    if (
        instance is not None
        and checklist is not None
        and checklist.pk != instance.checklist_id
        and instance.dependent_questions.filter(question__parent__isnull=False).exists()
    ):
        raise serializers.ValidationError(
            "Questions inside a repeating group depend on the question: it "
            "cannot be moved to another checklist."
        )

    if (
        instance is not None
        and checklist is not None
        and checklist.pk != instance.checklist_id
        and instance.conditionally_required_questions.exists()
    ):
        raise serializers.ValidationError(
            "Other questions are required by the answer to the question: it "
            "cannot be moved to another checklist."
        )

    if instance is not None and getattr(parent, "pk", None) != instance.parent_id:
        validate_group_move(
            instance, parent, checklist.pk if checklist else instance.checklist_id
        )
    if parent is None:
        return
    if parent.question_type != group_type:
        raise serializers.ValidationError(
            "A question can only be placed inside a REPEATING_GROUP type question."
        )
    if instance is not None and parent.pk == instance.pk:
        raise serializers.ValidationError("A question cannot contain itself.")
    if checklist is not None and parent.checklist_id != checklist.pk:
        raise serializers.ValidationError(
            "A question and its repeating group must belong to the same checklist."
        )
    if question_type not in enums.REPEATING_GROUP_CHILD_TYPES:
        raise serializers.ValidationError(
            f"A question of type '{question_type}' cannot be placed inside a "
            "repeating group."
        )
    if _effective(attrs, instance, "review_answer_value") or _effective(
        attrs, instance, "always_requires_review"
    ):
        raise serializers.ValidationError(
            "A question inside a repeating group cannot trigger a review: "
            "set the review on the group instead."
        )


def validate_group_move(question, parent, checklist_id):
    """Refuse to move ``question`` into ``parent`` (out of any group for
    None) when a condition it has, or one on it, would then not be one a
    question may have (``group_dependency_error``)."""
    parent_id = parent.pk if parent is not None else None
    for dependency in question.dependencies.select_related("depends_on_question"):
        error = group_dependency_error(
            parent_id, checklist_id, dependency.depends_on_question
        )
        if error:
            raise serializers.ValidationError(
                "The question cannot be moved there with its dependency on "
                f"'{dependency.depends_on_question}': {error}"
            )
    for dependency in question.dependent_questions.select_related("question"):
        error = group_dependency_error(
            dependency.question.parent_id,
            dependency.question.checklist_id,
            question,
            depends_on_parent_id=parent_id,
        )
        if error:
            raise serializers.ValidationError(
                f"The question cannot be moved there: '{dependency.question}' "
                f"depends on it. {error}"
            )
    # Its own condition is checked with the rest of the write
    # (validate_required_when).
    for other in question.conditionally_required_questions.all():
        error = group_dependency_error(
            other.parent_id,
            other.checklist_id,
            question,
            depends_on_parent_id=parent_id,
        )
        if error:
            raise serializers.ValidationError(
                f"The question cannot be moved there: its answer makes "
                f"'{other}' required. {error}"
            )


def validate_export_alias(attrs, instance=None):
    """An export alias heads a column of its own, so it is set only on a
    question with answers of its own. Its uniqueness within the checklist is
    checked by the serializer and the model's constraint."""
    alias = _effective(attrs, instance, "export_alias", "")
    if not alias:
        return
    if _effective(attrs, instance, "question_type") in enums.DISPLAY_ONLY_TYPES:
        raise serializers.ValidationError(
            {
                "export_alias": "A title, instructions or section takes no "
                "answer, so it has no export alias."
            }
        )
    if _effective(attrs, instance, "parent") is not None:
        raise serializers.ValidationError(
            {
                "export_alias": "A question inside a repeating group is exported "
                "in the group's column, so it has no export alias."
            }
        )


def validate_autofill_source(attrs, instance=None):
    """An autofill source suggests one line of text for a top-level question."""
    if not _effective(attrs, instance, "autofill_source", ""):
        return
    if (
        _effective(attrs, instance, "question_type")
        not in enums.AUTOFILL_QUESTION_TYPES
    ):
        raise serializers.ValidationError(
            {
                "autofill_source": "An autofill source can only be set for text "
                "input, text area, email and phone number questions."
            }
        )
    if _effective(attrs, instance, "parent") is not None:
        raise serializers.ValidationError(
            {
                "autofill_source": "A question inside a repeating group cannot "
                "be filled in from the profile."
            }
        )


def prefill_type_error(question_type, source_type) -> str | None:
    """Why a question of ``question_type`` cannot start from the answer to one
    of ``source_type``, or None when it can."""
    if question_type not in enums.PREFILL_QUESTION_TYPES:
        return "A question of this type cannot be pre-filled."
    if question_type != source_type and not (
        {question_type, source_type} <= enums.PREFILL_NUMBER_TYPES
    ):
        return "A question is pre-filled only from a question of the same type."
    return None


# What decides whether a question can be pre-filled; an edit of anything else
# is not held to a source that changed since.
_PREFILL_FIELDS = frozenset(
    {
        "prefill_from",
        "question_type",
        "parent",
        "sum_of",
        "autofill_source",
        "checklist",
    }
)


def validate_prefill_from(attrs, instance=None, limited=False, check_steps=True):
    """A question starts from the answer to a question of another form, an
    earlier step's, that its own answer could equal. Without ``check_steps``
    the workflows using the forms are not looked at: a site import sets them
    up only later."""
    source = _effective(attrs, instance, "prefill_from")
    if source is None or attrs.keys().isdisjoint(_PREFILL_FIELDS):
        return
    checklist = _effective(attrs, instance, "checklist")
    error = prefill_type_error(
        _effective(attrs, instance, "question_type"), source.question_type
    )
    if error is None and (
        _effective(attrs, instance, "parent") is not None
        or source.parent_id is not None
    ):
        error = "A question inside a repeating group takes no part in pre-filling."
    sum_of = (
        attrs["sum_of"]
        if "sum_of" in attrs
        else (instance.sum_of.all() if instance is not None and instance.pk else [])
    )
    if error is None and sum_of:
        error = "The answer of a sum is worked out, so it cannot be pre-filled."
    if error is None and _effective(attrs, instance, "autofill_source", ""):
        error = "A question is pre-filled from the profile or from a step, not both."
    if error is None and checklist is not None:
        if source.checklist_id == checklist.pk:
            error = "A question is pre-filled only from the form of an earlier step."
        elif check_steps and ("prefill_from" in attrs or "checklist" in attrs):
            error = utils.outside_source_error(
                checklist, source, limited=limited, for_prefill=True
            )
    if error:
        raise serializers.ValidationError({"prefill_from": error})


def validate_hidden_from_applicant(attrs, instance=None):
    """Answers are kept from the applicant only in the forms evaluators fill
    in; the applicant reads their own. A section keeps the answers of its
    questions, a repeating group those of its rows."""
    if not _effective(attrs, instance, "hidden_from_applicant", False):
        return
    checklist = _effective(attrs, instance, "checklist")
    if (
        checklist is not None
        and checklist.checklist_type != enums.ChecklistTypes.WORKFLOW_STEP
    ):
        raise serializers.ValidationError(
            {
                "hidden_from_applicant": "Only a question of a workflow step "
                "form can be hidden from the applicant."
            }
        )
    if _effective(attrs, instance, "question_type") in (
        enums.QuestionTypes.TITLE,
        enums.QuestionTypes.INSTRUCTIONS,
    ):
        raise serializers.ValidationError(
            {
                "hidden_from_applicant": "A title or instructions takes no "
                "answer, so there is nothing to hide."
            }
        )
    if _effective(attrs, instance, "parent") is not None:
        raise serializers.ValidationError(
            {
                "hidden_from_applicant": "A question inside a repeating group is "
                "answered in the group's answer: hide the group instead."
            }
        )


def _holds_answer_value(value) -> bool:
    # False and 0 are answers a trigger can match, so they count as set.
    return value not in (None, [], "")


# A review or guidance trigger: its name, operator and value, and what else
# the request may send to change it.
_TRIGGERS = (
    ("review trigger", "operator", "review_answer_value", ()),
    (
        "guidance trigger",
        "guidance_operator",
        "guidance_answer_value",
        ("always_show_guidance",),
    ),
)


def _fits(question_type, operator, value) -> bool:
    """Whether an answer of ``question_type`` can match ``operator`` and
    ``value``."""
    if not utils.is_valid_operator_for_question_type(question_type, operator):
        return False
    if operator == enums.ConditionOperators.NOT_EMPTY:
        return True
    if value is None:
        return False
    # The number checks take True and False for 1 and 0.
    items = value if isinstance(value, list) else [value]
    if question_type not in (
        enums.QuestionTypes.BOOLEAN,
        enums.QuestionTypes.CONFIRMATION,
    ) and any(isinstance(item, bool) for item in items):
        return False
    return utils.is_valid_condition_value(value, question_type, operator)


def _trigger_fits(question_type, operator, value) -> bool:
    # With no value, only the operator is checked, as the call import does.
    if _holds_answer_value(value):
        return _fits(question_type, operator, value)
    return utils.is_valid_operator_for_question_type(question_type, operator)


def reset_for_new_type(attrs, question, question_type):
    """Fit ``question`` to ``question_type``, the type a write gives it.

    The settings of the old type that the new one doesn't use, and a review
    or guidance trigger no answer of the new type can match, go back to their
    defaults, unless the write sends them. A trigger the write sends part of
    is checked whole, as it would be stored. A condition of another question
    on this one isn't this question's to drop, so a type it doesn't fit is
    refused."""

    def default(name):
        return cast("Field", models.Question._meta.get_field(name)).get_default()

    for name in utils.unused_type_fields(question_type):
        attrs.setdefault(name, default(name))
    if question_type not in enums.AUTOFILL_QUESTION_TYPES:
        attrs.setdefault("autofill_source", default("autofill_source"))
    if (
        question.prefill_from is not None
        and prefill_type_error(question_type, question.prefill_from.question_type)
        is not None
    ):
        attrs.setdefault("prefill_from", None)
    if question_type in enums.DISPLAY_ONLY_TYPES:
        # validate_display_only refuses its triggers and conditions.
        return

    for label, operator, value, others in _TRIGGERS:
        names = (operator, value, *others)
        sent = set(names) & set(attrs)
        trigger = {
            name: attrs[name] if name in attrs else getattr(question, name)
            for name in names
        }
        # A review trigger acts on a value; guidance acts unless always shown.
        if others:
            active = trigger["always_show_guidance"] is False
        else:
            active = _holds_answer_value(trigger[value])
        if sent:
            if active and not _trigger_fits(
                question_type, trigger[operator], trigger[value]
            ):
                raise serializers.ValidationError(
                    f"The {label} can't match an answer of the new type: send "
                    "its operator and value together, or clear it."
                )
            continue
        is_set = active or trigger[operator] not in ("", default(operator))
        if is_set and not _trigger_fits(
            question_type, trigger[operator], trigger[value]
        ):
            for name in names:
                attrs[name] = default(name)

    conditions = [
        dependency.question
        for dependency in question.dependent_questions.select_related("question")
        if not _fits(
            question_type, dependency.operator, dependency.required_answer_value
        )
    ] + [
        other
        for other in question.conditionally_required_questions.all()
        if not _fits(
            question_type, other.required_when_operator, other.required_when_value
        )
    ]
    if conditions:
        names = ", ".join(f'"{other.description}"' for other in conditions)
        raise serializers.ValidationError(
            f"The conditions of {names} on this question can't match an answer "
            "of the new type: change or remove them before changing its type."
        )


def validate_display_only(attrs, instance=None):
    """A title, instructions or section is shown, never answered: it is not
    required, triggers no review, shows no guidance for an answer, and no
    question depends on it. Only the forms of a call have them."""
    if _effective(attrs, instance, "question_type") not in enums.DISPLAY_ONLY_TYPES:
        return
    checklist = _effective(attrs, instance, "checklist")
    if checklist is not None and checklist.checklist_type not in enums.CALL_FORM_TYPES:
        raise serializers.ValidationError(
            "A title, instructions or section can only be used in the forms of "
            "a call: a proposal compliance, workflow step or resource request "
            "checklist."
        )
    if _effective(attrs, instance, "required"):
        raise serializers.ValidationError(
            "A title, instructions or section takes no answer, so it cannot "
            "be required."
        )
    if _holds_answer_value(
        _effective(attrs, instance, "review_answer_value")
    ) or _effective(attrs, instance, "always_requires_review"):
        raise serializers.ValidationError(
            "A title, instructions or section takes no answer, so it cannot "
            "trigger a review."
        )
    if _effective(attrs, instance, "always_show_guidance", True) is False or (
        _holds_answer_value(_effective(attrs, instance, "guidance_answer_value"))
    ):
        raise serializers.ValidationError(
            "A title, instructions or section takes no answer, so its guidance "
            "cannot depend on one."
        )
    if instance is None or instance.is_display_only:
        return
    if (
        instance.dependent_questions.exists()
        or instance.conditionally_required_questions.exists()
    ):
        raise serializers.ValidationError(
            "Other questions depend on this question's answer: remove those "
            "conditions before making it a title, instructions or section."
        )
    if instance.answer_set.exists():
        raise serializers.ValidationError(
            "The question has answers, so it cannot become a title, "
            "instructions or section."
        )


def validate_section(attrs, instance=None):
    """The rules a section and its questions keep.

    A section holds top-level questions of its own checklist, one level deep.
    A repeating group may be in a section; its own questions follow it there.
    """
    question_type = _effective(attrs, instance, "question_type")
    section = _effective(attrs, instance, "section")
    section_type = enums.QuestionTypes.SECTION

    if (
        instance is not None
        and instance.is_section
        and instance.section_questions.exists()
    ):
        if question_type != section_type:
            raise serializers.ValidationError(
                "The section holds questions: move or delete them before "
                "changing its type."
            )
        if _effective(attrs, instance, "checklist").pk != instance.checklist_id:
            raise serializers.ValidationError(
                "The section holds questions: move or delete them before "
                "moving it to another checklist."
            )
    if section is None:
        return
    if section.question_type != section_type:
        raise serializers.ValidationError(
            "A question can only be placed in a SECTION type question."
        )
    if instance is not None and section.pk == instance.pk:
        raise serializers.ValidationError("A section cannot contain itself.")
    if question_type == section_type:
        raise serializers.ValidationError(
            "A section cannot be placed inside another section."
        )
    checklist = _effective(attrs, instance, "checklist")
    if checklist is not None and section.checklist_id != checklist.pk:
        raise serializers.ValidationError(
            "A question and its section must belong to the same checklist."
        )
    if _effective(attrs, instance, "parent") is not None:
        raise serializers.ValidationError(
            "A question inside a repeating group is shown in its group's "
            "section: place the group in the section instead."
        )
    if instance is not None and section.is_shown_only_with(instance):
        raise serializers.ValidationError(
            "The section depends on this question's answer, so the question "
            "cannot be inside it."
        )


FILE_QUESTION_TYPES = (enums.QuestionTypes.FILE, enums.QuestionTypes.MULTIPLE_FILES)


def stored_file_ids(question, answer_data) -> set[str]:
    """The ids of the already-stored files an answer names, as strings.

    With a question, only a file question's answer is read; without one, the
    answer is read as either file shape.
    """
    if question is not None and question.question_type not in FILE_QUESTION_TYPES:
        return set()
    entries = answer_data if isinstance(answer_data, list) else [answer_data]
    return {
        str(entry["stored_file_id"])
        for entry in entries
        if isinstance(entry, dict)
        and "stored_file_id" in entry
        and "content" not in entry
    }


# What an answer keeps of an already-stored file: the entry the upload
# returns, as files sent inline are stored.
STORED_FILE_ENTRY_KEYS = ("name", "size", "mime_type", "stored_file_id")


def trim_stored_file_entries(question, answer_data):
    """A file answer with only the entry keys in each already-stored file,
    so that whatever else a client sends with it, such as the rest of the
    upload's response, is not saved. Files sent inline are kept as sent."""
    if question.question_type not in FILE_QUESTION_TYPES:
        return answer_data

    def trim(entry):
        if (
            isinstance(entry, dict)
            and "stored_file_id" in entry
            and "content" not in entry
        ):
            return {key: entry[key] for key in STORED_FILE_ENTRY_KEYS if key in entry}
        return entry

    if isinstance(answer_data, list):
        return [trim(entry) for entry in answer_data]
    return trim(answer_data)


class AnswerSubmitSerializer(serializers.Serializer):
    """Generic serializer for submitting checklist answers.

    The context gives the ``completion`` answered and, optionally, an
    ``effective_question`` callable that takes each answered question and
    returns the one to hold its answer to: an app that owns the checklist
    sets limits of its own there, on a copy, never saved. It also says with
    ``answers_are_shared`` that saving no answer deletes everyone's, not only
    the sender's own."""

    question_uuid = serializers.UUIDField()
    answer_data = AnyJSONField(allow_null=True)

    def validate(self, attrs):
        """Validate answer data using the same logic as model's clean method"""
        question_uuid = attrs.get("question_uuid")
        answer_data = attrs.get("answer_data")

        # Get question instance for validation
        try:
            question = models.Question.objects.get(uuid=question_uuid)
        except models.Question.DoesNotExist:
            raise serializers.ValidationError(
                f"Question with UUID {question_uuid} does not exist"
            )

        # Get completion from context
        completion = self.context.get("completion")
        if not completion:
            raise serializers.ValidationError("Completion context is required")

        # Validate question belongs to the completion's checklist
        if question.checklist != completion.checklist:
            raise serializers.ValidationError(
                f"Question {question_uuid} does not belong to this checklist"
            )

        if question.parent_id:
            raise serializers.ValidationError(
                f"Question {question_uuid} belongs to a repeating group: "
                "answer it in a row of the group's answer."
            )

        if question.is_display_only:
            raise serializers.ValidationError(
                f"Question {question_uuid} is a title, instructions or section "
                "and takes no answer."
            )

        if question.sum_of.exists():
            self._validate_unchanged_sum(question, completion, answer_data)
            # The value is the server's own: limits set on the question do
            # not apply to it, and it is stored as the server stores it.
            if answer_data is not None:
                attrs["answer_data"] = sums.as_answer(
                    # _validate_unchanged_sum refuses what is not a number.
                    cast("Decimal", sums.answer_number(question, answer_data))
                )
            attrs["question"] = question
            return attrs

        # The app that owns the checklist may hold the answer to limits of
        # its own: a call scores a step's rating questions on its scale.
        effective_question = self.context.get("effective_question")
        if effective_question is not None:
            question = effective_question(question)

        if question.is_repeating_group:
            prefetch_related_objects([question], "children__dependencies")
        answer_data = question.normalize_answer(answer_data)
        attrs["answer_data"] = answer_data

        # An answer saved before a stricter check was added may be sent again
        # unchanged; only a new or changed answer is held to it.
        previous = None
        if answer_data is not None and (
            question.is_repeating_group
            or question.question_type == enums.QuestionTypes.PHONE_NUMBER
        ):
            stored = list(
                completion.answers.filter(question=question).values_list(
                    "answer_data", flat=True
                )
            )
            if question.is_repeating_group:
                previous = [
                    row for rows in stored if isinstance(rows, list) for row in rows
                ]
            elif answer_data in stored:
                previous = answer_data

        # Validate answer data for question type (skip validation for null
        # values - they indicate removal). A repeating group says which row and
        # question are wrong, and leaves the cells of a question its checklist's
        # answers hide unchecked.
        if answer_data is not None and question.is_repeating_group:
            hidden = question.hidden_cells(
                self._answers_shown_with(completion),
                outside_form=completion.outside_condition_met,
            )
            errors = question.group_answer_errors(answer_data, previous, hidden=hidden)
            if errors:
                raise serializers.ValidationError(
                    [f"{question.description}: {error}" for error in errors]
                )
        elif answer_data is not None and question.question_type in (
            enums.QuestionTypes.FILE,
            enums.QuestionTypes.MULTIPLE_FILES,
        ):
            # The answer holds the files' content: name the file and the
            # reason instead of repeating it. Each file is read once.
            if not utils.is_valid_answer(answer_data, question.question_type):
                raise serializers.ValidationError(
                    f"{question.description}: "
                    + str(_("The answer is not a valid file answer."))
                )
            # The count first: it reads no file, while the file checks
            # decode each one and may count its pages in a child process.
            error = question.answer_limit_error(
                answer_data
            ) or question.file_answer_error(answer_data)
            if error:
                raise serializers.ValidationError(f"{question.description}: {error}")
        elif answer_data is not None and not question.is_valid_answer(
            answer_data, previous
        ):
            limit_error = utils.is_valid_answer(
                answer_data, question.question_type
            ) and (
                question.answer_limit_error(answer_data)
                or question.number_range_error(answer_data)
            )
            if limit_error:
                raise serializers.ValidationError(
                    f"{question.description}: {limit_error}"
                )
            if question.question_type == enums.QuestionTypes.PHONE_NUMBER:
                raise serializers.ValidationError(
                    _(
                        "'%(answer)s' is not a valid answer to the question '%(question)s'."
                    )
                    % {"answer": answer_data, "question": question}
                    + " "
                    + str(utils.PHONE_NUMBER_FORMAT_HINT)
                )
            raise serializers.ValidationError(
                f"Answer value '{answer_data}' is not valid for the question '{question}' (type: {question.question_type})."
            )
        if answer_data is not None:
            self._refuse_files_from_elsewhere(question, completion, answer_data)
            self._refuse_repeated_files(question, answer_data)
            attrs["answer_data"] = trim_stored_file_entries(question, answer_data)

        errors = self._rows_broken_by_shown_columns(completion).get(question.id)
        if errors:
            raise serializers.ValidationError(errors)

        attrs["question"] = question
        return attrs

    def _sent_answers(self):
        """The answers of the request, as question UUID (hex) to answer, in
        the order they are sent."""
        if isinstance(self.parent, serializers.ListSerializer):
            sent = getattr(self.parent, "initial_data", [])
        else:
            sent = [getattr(self, "initial_data", None)]
        sent_values = {
            utils.uuid_hex_or_none(item.get("question_uuid")): item.get("answer_data")
            for item in sent
            if isinstance(item, dict)
        }
        sent_values.pop(None, None)
        return sent_values

    def _rows_broken_by_shown_columns(self, completion):
        """Messages on stored repeating-group rows that the request lets
        stand unchecked, by the id of the sent question they are reported on.

        The cells of a column that the checklist's answers hide are kept
        unchecked (``Question.group_answer_errors``), and so are all of a
        hidden group's. Once the request shows such a column, or the group,
        the rows already stored are held to its rules. They are refused on
        the sent answer that shows them, one the column depends on even
        through other questions, else the first answer sent. Sending the
        group's corrected rows in the same request lets it through.

        A group sent with no answer deletes only the sender's rows, unless
        the form's answers are shared: if another user's rows then stand,
        they are checked in every column shown, and refused on that answer.

        Only what the columns now shown add is reported: an error the rows
        already have with the cells shown before (a stale question, more rows
        than allowed) is not this request's doing. A phone number is not held to
        E.164 form here, as rows sent again unchanged are not.
        """
        key = ("_rows_broken_by_shown_columns", completion.pk)
        cache = cast("dict[Any, Any]", self.context)
        if key in cache:
            return cache[key]
        broken = {}
        cache[key] = broken
        if not completion.pk:
            return broken
        sent_values = self._sent_answers()
        position = {uuid_hex: index for index, uuid_hex in enumerate(sent_values)}
        sent = sorted(
            completion.checklist.questions.filter(
                parent__isnull=True, uuid__in=list(sent_values)
            ).prefetch_related("children"),
            key=lambda question: position[question.uuid.hex],
        )
        if not sent:
            return broken
        sent_with_rows, cleared = set(), set()
        for question in sent:
            if question.is_repeating_group:
                value = question.normalize_answer(sent_values[question.uuid.hex])
                (cleared if value is None else sent_with_rows).add(question.id)
        if not cleared and not (
            models.QuestionDependency.objects.filter(
                question__checklist_id=completion.checklist_id,
                depends_on_question_id__in=[question.id for question in sent],
            ).exists()
        ):
            # No answer sent decides what is shown.
            return broken

        groups = (
            completion.checklist.questions.filter(
                parent__isnull=True, question_type=enums.QuestionTypes.REPEATING_GROUP
            )
            .exclude(id__in=sent_with_rows)
            .prefetch_related("children__dependencies", "children__question_options")
        )
        if not groups:
            return broken
        stored = self._stored_answers(completion)
        answers = self._answers_shown_with(completion)
        questions = list(completion.checklist.get_visibility_questions())
        by_id = {question.id: question for question in questions}
        visible_before = utils.visible_question_ids(
            questions, stored, completion.outside_condition_met
        )
        visible_after = utils.visible_question_ids(
            questions, answers, completion.outside_condition_met
        )

        def hidden_columns(group, children, shown_answers, visible):
            if group.id not in visible:
                return frozenset(child.id for child in children)
            return group.hidden_cells(
                shown_answers, questions, completion.outside_condition_met
            )

        def deciding(question_ids):
            """The questions whose answers show ``question_ids``, through
            dependencies and sections."""
            seen, stack = set(), list(question_ids)
            while stack:
                question_id = stack.pop()
                if question_id in seen:
                    continue
                seen.add(question_id)
                question = by_id.get(question_id)
                if question is not None:
                    stack.extend(
                        dependency.depends_on_question_id
                        for dependency in question.dependencies.all()
                    )
                    if question.section_id:
                        stack.append(question.section_id)
            return seen

        for group in groups:
            standing = answers.get(group.id)
            rows = getattr(standing, "answer_data", None)
            if not rows or group.id not in visible_after:
                continue
            children = group.get_children()
            every_column = frozenset(child.id for child in children)
            hidden_after = hidden_columns(group, children, answers, visible_after)
            before = stored.get(group.id)
            if group.id in cleared and getattr(before, "pk", None) != getattr(
                standing, "pk", None
            ):
                check_hidden, baseline_hidden = hidden_after, every_column
                target = group.id
                lead = _(
                    "%(group)s: without your rows, rows saved by someone else "
                    "stand, and they do not meet the rules of the questions "
                    "shown. Keep your rows, or send corrected ones."
                )
            else:
                hidden_before = hidden_columns(group, children, stored, visible_before)

                def shown_in(row, before=hidden_before, after=hidden_after):
                    """The cells of ``row`` the request shows."""
                    return models.hidden_in(before, row) - models.hidden_in(after, row)

                shown = set().union(*(shown_in(row) for row in rows))
                if not shown:
                    continue
                # The rows as shown after the request, against the rows as
                # shown before it: a column already shown in some rows still
                # counts there towards its total, and against its repeats.
                check_hidden, baseline_hidden = hidden_after, hidden_before

                depends = deciding(
                    [group.id]
                    + [
                        dependency.depends_on_question_id
                        for child in children
                        if child.id in shown
                        for dependency in child.dependencies.all()
                    ]
                )
                target = next(
                    (question.id for question in sent if question.id in depends),
                    sent[0].id,
                )
                lead = _(
                    "%(group)s: the rows saved do not meet the rules of the "
                    "questions this change shows. Correct the rows, or remove "
                    "them, together with this change."
                )
            # Every error, so one the rows already had, which a respondent
            # cannot have made, hides none of those the columns shown add.
            baseline = group.group_answer_errors(
                rows, rows, hidden=baseline_hidden, every_error=True
            )
            errors = [
                error
                for error in group.group_answer_errors(
                    rows, rows, hidden=check_hidden, every_error=True
                )
                if error not in baseline
            ]
            if errors:
                broken.setdefault(target, []).extend(
                    [lead % {"group": group.description}, *map(str, errors)]
                )
        return broken

    def _stored_answers(self, completion):
        """The latest stored answer to each question, read once per request."""
        key = ("_stored_answers", completion.pk)
        cache = cast("dict[Any, Any]", self.context)
        if key not in cache:
            cache[key] = dict(completion.get_latest_answers()) if completion.pk else {}
        return cache[key]

    @staticmethod
    def _validate_unchanged_sum(question, completion, answer_data):
        """A sum is worked out from its inputs and never answered directly.
        Its stored value sent back unchanged, as a form that sends every
        answer it shows does, is let through."""
        stored = utils.latest_answers_by_question(
            completion.answers.filter(question=question)
        ).get(question.id)
        stored_value = (
            sums.answer_number(question, stored.answer_data) if stored else None
        )
        sent_value = sums.answer_number(question, answer_data)
        if answer_data is None and stored is None:
            return
        if sent_value is not None and sent_value == stored_value:
            return
        raise serializers.ValidationError(
            f"Question {question.uuid} is the sum of other questions: its "
            "answer is worked out from theirs and cannot be given directly."
        )

    def _answers_shown_with(self, completion):
        """The answers that decide which questions are shown, as visibility
        reads them: those stored, with the answers sent in the same request in
        their place. A question of a repeating group that an answer sent with
        the rows shows or hides is judged by that answer."""
        key = ("_answers_shown_with", completion.pk)
        cache = cast("dict[Any, Any]", self.context)
        if key in cache:
            return cache[key]
        answers = dict(self._stored_answers(completion))
        sent_values = self._sent_answers()
        for question in completion.checklist.questions.filter(
            parent__isnull=True, uuid__in=list(sent_values)
        ).prefetch_related("children"):
            value = question.normalize_answer(sent_values[question.uuid.hex])
            if value is None:
                # Saving no answer deletes the sender's own: another user's
                # latest answer, if any, stands for the question after it.
                answers.pop(question.id, None)
                if self.context.get("answers_are_shared"):
                    continue
                request = self.context.get("request")
                others = completion.answers.filter(question=question)
                if request is not None:
                    others = others.exclude(user=request.user)
                other = utils.latest_answers_by_question(others).get(question.id)
                if other is not None:
                    answers[question.id] = other
            else:
                answers[question.id] = SimpleNamespace(answer_data=value)
        cache[key] = answers
        return answers

    @staticmethod
    def _refuse_repeated_files(question, answer_data):
        """Refuse a stored file named twice in one answer: it would count
        twice towards the number of files the question needs."""
        if not isinstance(answer_data, list):
            return
        ids = [
            str(entry["stored_file_id"])
            for entry in answer_data
            if isinstance(entry, dict) and entry.get("stored_file_id")
        ]
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError(
                f"{question.description}: "
                + str(_("The answer names the same file more than once."))
            )

    def _refuse_files_from_elsewhere(self, question, completion, answer_data):
        """Refuse an already-stored file that this question's answers in the
        completion do not hold.

        A file entry without content is kept as it is sent, unchecked, and
        whoever wrote an answer naming a file may download it. A file uploaded
        elsewhere -- another completion, or another question with other
        limits -- is therefore refused: only one this question already holds
        may be sent again, which is what a client resaving the answers it
        loaded does, or one the sender uploaded to this question of this
        completion with ``upload_answer_file``.
        """
        sent = stored_file_ids(question, answer_data)
        if not sent:
            return
        # Only this question's own answers: a file held by another question
        # was checked against that question's types, size and page limit,
        # not this one's.
        held = set()
        for data in completion.answers.filter(question=question).values_list(
            "answer_data", flat=True
        ):
            held |= stored_file_ids(None, data)
        if sent - held:
            held |= self._uploaded_here(question, completion, sent - held)
        if sent - held:
            self._refuse_discarded_uploads(question, completion, sent - held)
            raise serializers.ValidationError(
                f"Answer to the question '{question}' names a stored file that "
                "was not uploaded to this question. Upload the file instead."
            )

    def _uploaded_here(self, question, completion, ids):
        """Those of ``ids`` that name a file the sender uploaded to this
        question of this completion."""
        by_hex = {utils.uuid_hex_or_none(file_id): file_id for file_id in ids}
        by_hex.pop(None, None)
        uploaded = self._uploads(question, completion, by_hex).filter(
            discarded_at__isnull=True, file__isnull=False
        )
        return {
            by_hex[file_uuid.hex]
            for file_uuid in uploaded.values_list("stored_file_id", flat=True)
        }

    def _refuse_discarded_uploads(self, question, completion, ids):
        """Refuse a file the sender uploaded to this question and that was
        discarded for newer uploads, saying so."""
        by_hex = {utils.uuid_hex_or_none(file_id): file_id for file_id in ids}
        by_hex.pop(None, None)
        discarded = list(
            self._uploads(question, completion, by_hex)
            .filter(discarded_at__isnull=False)
            .values_list("name", flat=True)
        )
        if not discarded:
            return
        limit = models.UploadedAnswerFile.limit_for(question)
        raise serializers.ValidationError(
            _(
                "%(files)s: replaced by a newer upload to the question "
                "'%(question)s', which keeps at most %(limit)s unsaved "
                "file(s). Send the newer upload, or upload this file again."
            )
            % {
                "files": ", ".join(f"“{name}”" for name in sorted(discarded)),
                "question": question,
                "limit": limit,
            }
        )

    def _uploads(self, question, completion, by_hex):
        """The sender's uploads to this question of this completion among
        the file ids ``by_hex`` holds."""
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if not by_hex or not completion.pk or user is None or user.is_anonymous:
            return models.UploadedAnswerFile.objects.none()
        return models.UploadedAnswerFile.objects.filter(
            completion=completion,
            question=question,
            user=user,
            stored_file_id__in=list(by_hex),
        )


class AnswerFileUploadSerializer(serializers.Serializer):
    """One file for a file question, sent apart from the answers."""

    question_uuid = serializers.UUIDField(
        help_text=_("The FILE or MULTIPLE_FILES question the file answers.")
    )
    file = serializers.FileField(allow_empty_file=True)

    def validate(self, attrs):
        completion = self.context["completion"]
        question = completion.checklist.questions.filter(
            uuid=attrs["question_uuid"]
        ).first()
        if question is None:
            raise serializers.ValidationError(
                {"question_uuid": _("The question does not belong to this checklist.")}
            )
        if question.question_type not in FILE_QUESTION_TYPES:
            raise serializers.ValidationError(
                {"question_uuid": _("The question does not take files.")}
            )
        upload = attrs["file"]
        name = upload.name or ""
        # The size first: it reads nothing, while the other checks read the
        # file and may count its pages in a child process.
        error = question.file_size_error(name, upload.size)
        if error is not None:
            raise serializers.ValidationError(
                {"file": f"{question.description}: {error}"}
            )
        content = upload.read()
        try:
            attrs["mime_type"] = question.check_file_content(name, content)
        except ValueError as e:
            error = str(e)
        except Exception:
            error = _("The file could not be read.")
        if error:
            raise serializers.ValidationError(
                {"file": f"{question.description}: {error}"}
            )
        attrs.update(question=question, name=name, content=content)
        return attrs


class DiscardedAnswerFileSerializer(serializers.Serializer):
    """An earlier upload deleted to make room for a newer one."""

    stored_file_id = serializers.CharField()
    name = serializers.CharField()


class AnswerFileUploadResponseSerializer(serializers.Serializer):
    """A file stored for a question: the entry an answer names it by, and
    the earlier uploads it replaced."""

    name = serializers.CharField()
    size = serializers.IntegerField()
    mime_type = serializers.CharField()
    stored_file_id = serializers.CharField()
    limit = serializers.IntegerField(
        allow_null=True,
        help_text=_(
            "How many of the caller's uploads to the question that no saved "
            "answer names are kept: the number of files one answer may hold "
            "(1 for a FILE question). Null if there is no limit."
        ),
    )
    discarded = DiscardedAnswerFileSerializer(
        many=True,
        help_text=_(
            "The caller's earlier uploads to the question, not yet named by a "
            "saved answer, that this upload pushed beyond the limit: their "
            "files are deleted, and submit_answers refuses their "
            "stored_file_id. Empty when none were."
        ),
    )


class ChecklistCompletionSerializer(serializers.ModelSerializer):
    """Generic serializer for checklist completion status (basic view - no review triggers)."""

    is_completed = serializers.SerializerMethodField()
    completion_percentage = serializers.SerializerMethodField()
    unanswered_required_questions = serializers.SerializerMethodField()
    checklist_name = serializers.CharField(source="checklist.name", read_only=True)
    checklist_description = serializers.CharField(
        source="checklist.description", read_only=True
    )

    class Meta:
        model = models.ChecklistCompletion
        fields = (
            "uuid",
            "is_completed",
            "completion_percentage",
            "unanswered_required_questions",
            "checklist_name",
            "checklist_description",
            "created",
            "modified",
        )
        read_only_fields = (
            "uuid",
            "is_completed",
            "completion_percentage",
            "unanswered_required_questions",
            "checklist_name",
            "checklist_description",
            "created",
            "modified",
        )

    def _get_progress(self, obj):
        """Worked out once per serialization; the completion may change between.

        The questions in the context's ``hidden_question_ids``, whose answers
        the reader may not see, are left out: no question shown depends on
        one of them, so the rest keep their visibility."""
        if getattr(self, "_progress_for", None) is not obj:
            self._progress_for = obj
            hidden = self.context.get("hidden_question_ids")
            questions = None
            if hidden:
                questions = [
                    question
                    for question in obj.checklist.get_visibility_questions()
                    if question.id not in hidden
                ]
            self._progress = obj.get_progress(questions=questions)
        return self._progress

    @extend_schema_field(serializers.BooleanField())
    def get_is_completed(self, obj):
        # Not the stored flag: a condition on an earlier step's answer may
        # show a question after this form was last saved.
        return not self._get_progress(obj).unanswered_required_question_ids

    @extend_schema_field(serializers.FloatField())
    def get_completion_percentage(self, obj):
        return self._get_progress(obj).percentage

    @extend_schema_field(serializers.ListField())
    def get_unanswered_required_questions(self, obj):
        unanswered = obj.checklist.questions.filter(
            id__in=self._get_progress(obj).unanswered_required_question_ids
        )
        return [
            {
                "uuid": str(q.uuid),
                "description": q.description,
                "question_type": q.question_type,
            }
            for q in unanswered
        ]


class ChecklistCompletionReviewerSerializer(ChecklistCompletionSerializer):
    """Extended serializer for checklist completion with review information (reviewer view)."""

    review_trigger_summary = serializers.SerializerMethodField()
    reviewed_by_name = serializers.CharField(
        source="reviewed_by.full_name", read_only=True
    )

    class Meta(ChecklistCompletionSerializer.Meta):
        fields = ChecklistCompletionSerializer.Meta.fields + (
            "requires_review",
            "reviewed_by",
            "reviewed_by_name",
            "reviewed_at",
            "review_notes",
            "review_trigger_summary",
        )
        read_only_fields = ChecklistCompletionSerializer.Meta.read_only_fields + (
            "requires_review",
            "review_trigger_summary",
        )

    @extend_schema_field(serializers.ListField())
    def get_review_trigger_summary(self, obj):
        return obj.get_review_trigger_summary()


class AnswerSubmitResponseSerializer(serializers.Serializer):
    """Generic response serializer for answer submission."""

    detail = serializers.CharField()
    completion = ChecklistCompletionSerializer()


class VersionedAnswerSubmitSerializer(AnswerSubmitSerializer):
    """An answer that may say which version of it the sender started from."""

    expected_modified = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text=_(
            "The modified time of the answer the sender started from, or null "
            "for a question that had none. If the answer was changed, cleared "
            "or first given since, nothing is saved and the request is refused "
            "with 409. Left out, the answer is replaced whatever it is."
        ),
    )


class SavedAnswerVersionSerializer(serializers.Serializer):
    question_uuid = serializers.UUIDField(format="hex")
    modified = serializers.DateTimeField(
        allow_null=True,
        help_text=_(
            "When the answer was saved, to send as expected_modified with the "
            "next change of it. Null for a cleared answer."
        ),
    )


class VersionedAnswerSubmitResponseSerializer(AnswerSubmitResponseSerializer):
    answers = SavedAnswerVersionSerializer(
        many=True, help_text=_("The version of each answer sent, now it is saved.")
    )


class AnswerConflictSerializer(serializers.Serializer):
    question_uuid = serializers.UUIDField(format="hex")
    existing_answer = AnswerSerializer(
        allow_null=True,
        help_text=_(
            "The answer as it is now, as the checklist shows it, with who "
            "saved it. Null when it was cleared."
        ),
    )


class AnswerConflictResponseSerializer(serializers.Serializer):
    detail = serializers.CharField()
    conflicts = AnswerConflictSerializer(many=True)


class QuestionPlacementSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(help_text=_("A top-level question of the form."))
    section = serializers.UUIDField(
        allow_null=True,
        required=False,
        default=None,
        help_text=_("The section to show it under, or null for none."),
    )


class ChecklistDuplicateSerializer(serializers.Serializer):
    name = serializers.CharField(
        max_length=cast("Field", models.Checklist._meta.get_field("name")).max_length,
        required=False,
        allow_blank=True,
        help_text=(
            "Name of the copy; '<name> (copy)' when left out. A name already "
            "in use gets the organization's name or a number added."
        ),
    )
    customer = serializers.SlugRelatedField(
        source="organization",
        slug_field="uuid",
        queryset=structure_models.Customer.objects.all(),
        required=False,
        allow_null=True,
        help_text=(
            "Organization the copy belongs to, empty for one the whole portal "
            "shares; the original's when left out."
        ),
    )


class ChecklistReorderSerializer(serializers.Serializer):
    questions = QuestionPlacementSerializer(
        many=True,
        help_text=_(
            "Every top-level question of the form, once each, in the new order."
        ),
    )


class ChecklistShortSerializer(serializers.Serializer):
    uuid = serializers.UUIDField()
    name = serializers.CharField()
    description = serializers.CharField()
    checklist_type = serializers.CharField()


class ChecklistResponseSerializer(serializers.Serializer):
    """Generic response serializer for checklist with questions and completion (basic view)."""

    checklist = serializers.SerializerMethodField()
    completion = ChecklistCompletionSerializer()
    questions = QuestionWithAnswerSerializer(many=True)

    @extend_schema_field(ChecklistShortSerializer)
    def get_checklist(self, obj):
        """Get checklist basic information."""
        return {
            "uuid": str(obj["checklist"].uuid),
            "name": obj["checklist"].name,
            "description": obj["checklist"].description,
            "checklist_type": obj["checklist"].checklist_type,
        }


class ChecklistReviewerResponseSerializer(serializers.Serializer):
    """Generic response serializer for checklist with full review information (reviewer view)."""

    checklist = serializers.SerializerMethodField()
    completion = ChecklistCompletionReviewerSerializer()
    questions = QuestionWithAnswerReviewerSerializer(many=True)

    @extend_schema_field(ChecklistShortSerializer)
    def get_checklist(self, obj):
        """Get checklist basic information."""
        return {
            "uuid": str(obj["checklist"].uuid),
            "name": obj["checklist"].name,
            "description": obj["checklist"].description,
            "checklist_type": obj["checklist"].checklist_type,
        }


class ChecklistTemplateSerializer(serializers.Serializer):
    """Serializer for checklist template used when creating new objects."""

    checklist = serializers.SerializerMethodField()
    questions = QuestionSerializer(many=True)
    initial_visible_questions = QuestionSerializer(many=True)

    @extend_schema_field(ChecklistShortSerializer)
    def get_checklist(self, obj):
        """Get checklist basic information."""
        return {
            "uuid": str(obj["checklist"].uuid),
            "name": obj["checklist"].name,
            "description": obj["checklist"].description,
            "checklist_type": obj["checklist"].checklist_type,
        }
