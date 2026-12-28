import json
from functools import cached_property
from io import BytesIO
from typing import cast

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from PIL import Image, UnidentifiedImageError
from rest_framework import exceptions, serializers

import waldur_core
from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import locks as checklist_locks
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.utils import serialize_completion_answers
from waldur_core.core import models as core_models
from waldur_core.core import serializers as core_serializers
from waldur_core.core.validators import validate_access_email_patterns
from waldur_core.permissions import models as permissions_models
from waldur_core.structure import models as structure_models
from waldur_core.structure.serializers import ProjectMetadataAnswerSerializer
from waldur_mastermind.marketplace.catalog import models as catalog_models

from . import audience, enums, exports, models, utils
from .questions import (
    SurveyQuestionSetField,
    create_question_set,
    replace_question_set,
    validate_question_set,
)
from .utils import QUESTIONNAIRE_LOCKED


class NamedUuidField(serializers.RelatedField):
    """A related object written as its UUID and read as {uuid, name}."""

    def __init__(self, label_attr="name", **kwargs):
        self.label_attr = label_attr
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        value = data.get("uuid") if isinstance(data, dict) else data
        # A field that is written to always has one.
        queryset = cast(QuerySet, self.get_queryset())
        try:
            return queryset.get(uuid=value)
        except (queryset.model.DoesNotExist, ValueError, TypeError):
            raise serializers.ValidationError(f"Unknown object: {value}.")

    def to_representation(self, value):
        return {"uuid": value.uuid.hex, "name": getattr(value, self.label_attr)}


class NamedUuidSerializer(serializers.Serializer):
    uuid = serializers.UUIDField()
    # Written as the UUID alone; the name only comes back.
    name = serializers.CharField(read_only=True)


@extend_schema_field(NamedUuidSerializer(many=True))
class NamedUuidListField(serializers.ManyRelatedField):
    pass


def named_list(queryset, label_attr="name"):
    return NamedUuidListField(
        # Without ``many`` the constructor makes a plain field.
        child_relation=cast(
            NamedUuidField, NamedUuidField(queryset=queryset, label_attr=label_attr)
        ),
        required=False,
    )


class FeedbackAudienceRuleSerializer(serializers.ModelSerializer):
    roles = named_list(permissions_models.Role.objects.all())
    customers = named_list(structure_models.Customer.objects.all())
    offerings = named_list(catalog_models.Offering.objects.all())
    users = named_list(core_models.User.objects.all(), label_attr="full_name")
    user_kinds = serializers.ListField(
        child=serializers.ChoiceField(
            choices=models.FeedbackAudienceRule.UserKinds.choices
        ),
        required=False,
    )
    user_email_patterns = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    user_affiliations = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    user_identity_sources = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    user_nationalities = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    user_organization_types = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    user_assurance_levels = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    user_claims = serializers.DictField(
        child=serializers.ListField(child=serializers.CharField()), required=False
    )

    class Meta:
        model = models.FeedbackAudienceRule
        fields = (
            "uuid",
            "roles",
            "customers",
            "offerings",
            "users",
            "user_kinds",
            "user_email_patterns",
            "user_affiliations",
            "user_identity_sources",
            "user_nationalities",
            "user_organization_types",
            "user_assurance_levels",
            "user_claims",
        )
        read_only_fields = ("uuid",)

    def validate_user_email_patterns(self, value):
        try:
            validate_access_email_patterns(value)
        except DjangoValidationError as error:
            raise serializers.ValidationError(error.messages)
        return value

    def validate(self, attrs):
        if not any(attrs.get(name) for name in self.Meta.fields if name != "uuid"):
            raise serializers.ValidationError(
                "A rule needs at least one condition. To mean everyone, list "
                "every user kind."
            )
        return attrs


class AudienceRulesMixin:
    """Writes nested audience rules: each save replaces the owner's rules."""

    def save_rules(self, owner, rules):
        owner.audience_rules.all().delete()
        owner_field = (
            "collector" if isinstance(owner, models.FeedbackCollector) else "survey"
        )
        for data in rules:
            data = dict(data)
            relations = {
                name: data.pop(name, [])
                for name in ("roles", "customers", "offerings", "users")
            }
            rule = models.FeedbackAudienceRule.objects.create(
                **{owner_field: owner}, **data
            )
            for name, items in relations.items():
                getattr(rule, name).set(items)


class FeedbackSurveySerializer(
    AudienceRulesMixin,
    core_serializers.AugmentedSerializerMixin,
    serializers.ModelSerializer,
):
    audience_rules = FeedbackAudienceRuleSerializer(many=True, required=False)
    is_open = serializers.ReadOnlyField()

    class Meta:
        model = models.FeedbackSurvey
        fields = (
            "uuid",
            "created",
            "name",
            "intro",
            "starts_at",
            "ends_at",
            "is_active",
            "is_open",
            "audience_rules",
            "max_prompts",
            "snooze_days",
        )
        read_only_fields = ("uuid", "created")

    def validate(self, attrs):
        starts_at = attrs.get("starts_at", getattr(self.instance, "starts_at", None))
        ends_at = attrs.get("ends_at", getattr(self.instance, "ends_at", None))
        if starts_at and ends_at and starts_at >= ends_at:
            raise serializers.ValidationError({"ends_at": "End must be after start."})
        return attrs


class FeedbackSurveyDetailSerializer(FeedbackSurveySerializer):
    questions = SurveyQuestionSetField(required=False)

    class Meta(FeedbackSurveySerializer.Meta):
        fields = FeedbackSurveySerializer.Meta.fields + ("questions",)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if self.instance:
            # Homeport leaves the questions out once the survey is locked, so
            # any value here is an attempt to change them.
            if "questions" in attrs and self.instance.requests.exists():
                raise serializers.ValidationError({"questions": [QUESTIONNAIRE_LOCKED]})
        elif "questions" not in attrs:
            # Required on create only: the field stays optional in the schema
            # because create and update share it, and an update may leave the
            # questions out.
            raise serializers.ValidationError(
                {"questions": [serializers.Field.default_error_messages["required"]]}
            )
        if "questions" in attrs:
            validate_question_set(attrs["questions"])
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        # Each survey owns its checklist, so editing its questions never
        # reaches another survey.
        validated_data["checklist"] = self._create_checklist(
            validated_data["name"], validated_data.pop("questions")
        )
        rules = validated_data.pop("audience_rules", [])
        survey = super().create(validated_data)
        self.save_rules(survey, rules)
        return survey

    @transaction.atomic
    def update(self, instance, validated_data):
        question_set = validated_data.pop("questions", None)
        if question_set is not None:
            # The form first, then the survey, as a change to the form locks
            # them. A prompt inserting a request must wait for the survey's
            # lock, so no one is prompted between the check and the new
            # questions.
            checklist_locks.lock_checklists([instance.checklist])
            locked = models.FeedbackSurvey.objects.select_for_update().get(
                pk=instance.pk
            )
            if models.FeedbackRequest.objects.filter(survey=locked).exists():
                raise serializers.ValidationError({"questions": [QUESTIONNAIRE_LOCKED]})
            replace_question_set(instance.checklist, question_set)
        rules = validated_data.pop("audience_rules", None)
        survey = super().update(instance, validated_data)
        if rules is not None:
            self.save_rules(survey, rules)
        return survey

    def _create_checklist(self, name, question_set):
        checklist = checklist_models.Checklist.objects.create(
            name=name, checklist_type=checklist_enums.ChecklistTypes.FEEDBACK
        )
        create_question_set(checklist, question_set)
        return checklist


class FeedbackSurveyPublicSerializer(serializers.ModelSerializer):
    """What a prompted user sees of a survey."""

    class Meta:
        model = models.FeedbackSurvey
        fields = ("uuid", "name", "intro", "ends_at")


class FeedbackPromptSerializer(serializers.Serializer):
    request_uuid = serializers.UUIDField(source="uuid")
    survey = FeedbackSurveyPublicSerializer()


class FeedbackRequestSerializer(serializers.ModelSerializer):
    survey_uuid = serializers.UUIDField(source="survey.uuid", read_only=True)
    survey_name = serializers.ReadOnlyField(source="survey.name")
    user_uuid = serializers.UUIDField(source="user.uuid", read_only=True)
    user_full_name = serializers.ReadOnlyField(source="user.full_name")
    user_username = serializers.ReadOnlyField(source="user.username")
    user_email = serializers.ReadOnlyField(source="user.email")
    organization_names = serializers.ListField(
        child=serializers.CharField(), read_only=True
    )
    answers = serializers.SerializerMethodField()

    class Meta:
        model = models.FeedbackRequest
        fields = (
            "uuid",
            "created",
            "survey_uuid",
            "survey_name",
            "user_uuid",
            "user_full_name",
            "user_username",
            "user_email",
            "organization_names",
            "state",
            "prompt_count",
            "snoozed_until",
            "answered_at",
            "answers",
        )
        read_only_fields = fields

    @extend_schema_field(ProjectMetadataAnswerSerializer(many=True))
    def get_answers(self, request) -> list[dict]:
        completion = request.checklist_completion
        if not completion:
            return []
        return serialize_completion_answers(completion, self._visibility_questions)

    @cached_property
    def _visibility_questions(self) -> dict:
        """The questions each survey's form reads, shared by a list of
        requests: a list serializes all of them with one child."""
        return {}


class FeedbackDistributionItemSerializer(serializers.Serializer):
    value = serializers.CharField()
    # Serializer field name shadows DRF Field attribute.
    label = serializers.CharField()  # ty: ignore[invalid-assignment]
    count = serializers.IntegerField()


class FeedbackQuestionSummarySerializer(serializers.Serializer):
    question_uuid = serializers.CharField()
    question = serializers.CharField()
    question_type = serializers.CharField()
    answer_count = serializers.IntegerField()
    mean = serializers.FloatField(allow_null=True)
    distribution = FeedbackDistributionItemSerializer(many=True)


class FeedbackSurveySummarySerializer(serializers.Serializer):
    prompted = serializers.IntegerField()
    answered = serializers.IntegerField()
    dismissed = serializers.IntegerField()
    pending = serializers.IntegerField()
    expired = serializers.IntegerField()
    questions = FeedbackQuestionSummarySerializer(many=True)


class FeedbackCollectorSerializer(
    AudienceRulesMixin,
    core_serializers.AugmentedSerializerMixin,
    serializers.ModelSerializer,
):
    audience_rules = FeedbackAudienceRuleSerializer(many=True, required=False)

    class Meta:
        model = models.FeedbackCollector
        fields = (
            "uuid",
            "created",
            "name",
            "description",
            "intro",
            "is_active",
            "starts_at",
            "ends_at",
            "allow_screenshots",
            "show_launcher",
            "priority",
            "audience_rules",
        )
        read_only_fields = ("uuid", "created")

    def validate(self, attrs):
        starts_at = attrs.get("starts_at", getattr(self.instance, "starts_at", None))
        ends_at = attrs.get("ends_at", getattr(self.instance, "ends_at", None))
        if starts_at and ends_at and starts_at >= ends_at:
            raise serializers.ValidationError({"ends_at": "End must be after start."})
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        rules = validated_data.pop("audience_rules", [])
        collector = super().create(validated_data)
        self.save_rules(collector, rules)
        return collector

    @transaction.atomic
    def update(self, instance, validated_data):
        rules = validated_data.pop("audience_rules", None)
        collector = super().update(instance, validated_data)
        if rules is not None:
            self.save_rules(collector, rules)
        return collector


class FeedbackCollectorPublicSerializer(serializers.ModelSerializer):
    """What a user who may send feedback sees of the collector."""

    class Meta:
        model = models.FeedbackCollector
        fields = ("uuid", "name", "intro", "allow_screenshots", "show_launcher")


class FeedbackAudienceSizeSerializer(serializers.Serializer):
    count = serializers.IntegerField()


class FeedbackConditionCheckSerializer(serializers.Serializer):
    condition = serializers.CharField()
    matched = serializers.BooleanField()
    reason = serializers.CharField()


class FeedbackRuleCheckSerializer(serializers.Serializer):
    rule_uuid = serializers.CharField()
    matched = serializers.BooleanField()
    conditions = FeedbackConditionCheckSerializer(many=True)


class FeedbackAudienceCheckSerializer(serializers.Serializer):
    matched = serializers.BooleanField()
    rules = FeedbackRuleCheckSerializer(many=True)


class FeedbackCheckUserQuerySerializer(serializers.Serializer):
    user_uuid = serializers.UUIDField()


class FeedbackAudienceDraftSerializer(serializers.Serializer):
    audience_rules = FeedbackAudienceRuleSerializer(many=True)
    user = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=core_models.User.objects.all(),
        required=False,
        allow_null=True,
    )


class FeedbackAudiencePreviewSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    check = FeedbackAudienceCheckSerializer(allow_null=True)


# Context keys a report may carry, and the keys of the picked element.
CONTEXT_KEYS = {
    "route_name",
    "route_params",
    "path",
    "frontend_version",
    "browser",
    "viewport",
    "locale",
    "theme",
    "customer_uuid",
    "project_uuid",
    "sentry_event_id",
    "element",
    # The micro-app a report was sent from, by its name.
    "micro_app",
}
ELEMENT_KEYS = {"selector", "label", "page", "box"}
CONTEXT_MAX_BYTES = 16 * 1024

SCREENSHOT_TYPES = {"PNG", "JPEG", "WEBP"}
SCREENSHOT_MAX_BYTES = 5 * 1024 * 1024
SCREENSHOT_MAX_SIDE = 1920
SCREENSHOT_MAX_PIXELS = 40_000_000


def reencode_screenshot(upload):
    """Check the upload is an image of an allowed type and size, and store a
    fresh WebP of it: this drops metadata and anything hidden in the file."""
    if upload.size > SCREENSHOT_MAX_BYTES:
        raise serializers.ValidationError("The screenshot is larger than 5 MB.")
    try:
        # Only these decoders ever see the upload: others, such as EPS which
        # hands the file to Ghostscript, are not for untrusted input.
        image = Image.open(upload, formats=sorted(SCREENSHOT_TYPES))
        # Refuse a small file that unpacks into a huge bitmap before decoding it.
        if image.width * image.height > SCREENSHOT_MAX_PIXELS:
            raise serializers.ValidationError("The screenshot is too large.")
        image.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise serializers.ValidationError(
            "The screenshot is not a PNG, JPEG or WebP image."
        )
    image.thumbnail((SCREENSHOT_MAX_SIDE, SCREENSHOT_MAX_SIDE))
    if image.mode not in ("RGB", "RGBA"):
        image = image.convert("RGBA")
    output = BytesIO()
    image.save(output, "WEBP", quality=85)
    return ContentFile(output.getvalue(), name="screenshot.webp")


class FeedbackReportSerializer(serializers.ModelSerializer):
    """A report as its author sees it."""

    collector = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.FeedbackCollector.objects.all(),
        write_only=True,
        allow_null=True,
    )
    collector_uuid = serializers.UUIDField(
        source="collector.uuid", read_only=True, allow_null=True
    )
    collector_name = serializers.ReadOnlyField(source="collector.name")
    organization_names = serializers.ListField(
        child=serializers.CharField(), read_only=True
    )

    class Meta:
        model = models.FeedbackReport
        fields = (
            "uuid",
            "created",
            "collector",
            "collector_uuid",
            "collector_name",
            "organization_names",
            "sentiment",
            "comment",
            "context",
            "screenshot",
            "state",
            "resolution_message",
            "closed_at",
        )
        read_only_fields = (
            "uuid",
            "created",
            "state",
            "resolution_message",
            "closed_at",
        )

    def validate_context(self, context):
        if not isinstance(context, dict):
            raise serializers.ValidationError("Expected an object.")
        unknown = set(context) - CONTEXT_KEYS
        if unknown:
            raise serializers.ValidationError(
                f"Unknown keys: {', '.join(sorted(unknown))}."
            )
        element = context.get("element")
        if element is not None and (
            not isinstance(element, dict) or set(element) - ELEMENT_KEYS
        ):
            raise serializers.ValidationError("Unknown element keys.")
        if len(json.dumps(context)) > CONTEXT_MAX_BYTES:
            raise serializers.ValidationError("The context is too large.")
        return context

    def validate_screenshot(self, screenshot):
        return reencode_screenshot(screenshot) if screenshot else screenshot

    def validate(self, attrs):
        collector = attrs.get("collector")
        user = self.context["request"].user
        # The same answer for an unknown, closed and foreign collector, so the
        # refusal does not tell which collectors exist.
        if (
            collector is None
            or not collector.is_open()
            or not audience.is_in_audience(collector, user)
        ):
            raise exceptions.PermissionDenied(
                "You can't send feedback through this collector."
            )
        if attrs.get("screenshot") and not collector.allow_screenshots:
            raise serializers.ValidationError(
                {"screenshot": "This collector does not take screenshots."}
            )
        return attrs

    def create(self, validated_data):
        user = self.context["request"].user
        customers = audience.get_audience_customers(validated_data["collector"], user)
        validated_data["user"] = user
        validated_data["backend_version"] = waldur_core.__version__ or ""
        validated_data["organization_names"] = sorted(
            customers.values_list("name", flat=True)
        )
        validated_data["organization_uuids"] = sorted(
            value.hex for value in customers.values_list("uuid", flat=True)
        )
        return super().create(validated_data)


class FeedbackReportStaffSerializer(FeedbackReportSerializer):
    """A report as staff and support see it, with the triage fields."""

    user_uuid = serializers.UUIDField(source="user.uuid", read_only=True)
    user_full_name = serializers.ReadOnlyField(source="user.full_name")
    user_email = serializers.ReadOnlyField(source="user.email")
    assignee = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=core_models.User.objects.filter(Q(is_staff=True) | Q(is_support=True)),
        required=False,
        allow_null=True,
    )
    assignee_full_name = serializers.ReadOnlyField(source="assignee.full_name")
    duplicate_of = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.FeedbackReport.objects.all(),
        required=False,
        allow_null=True,
    )
    issue_uuid = serializers.UUIDField(
        source="issue.uuid", read_only=True, allow_null=True
    )
    issue_key = serializers.ReadOnlyField(source="issue.key")
    tags = serializers.ListField(child=serializers.CharField(), required=False)

    class Meta(FeedbackReportSerializer.Meta):
        fields = FeedbackReportSerializer.Meta.fields + (
            "user_uuid",
            "user_full_name",
            "user_email",
            "organization_uuids",
            "backend_version",
            "screenshot_shareable",
            "assignee",
            "assignee_full_name",
            "tags",
            "internal_note",
            "duplicate_of",
            "issue_uuid",
            "issue_key",
            "backend_id",
        )
        read_only_fields = (
            "uuid",
            "created",
            "closed_at",
            "backend_version",
            "backend_id",
        )


class FeedbackReportTriageSerializer(FeedbackReportStaffSerializer):
    """PATCH by staff and support: only the triage fields change."""

    class Meta(FeedbackReportStaffSerializer.Meta):
        read_only_fields = tuple(
            name
            for name in FeedbackReportStaffSerializer.Meta.fields
            if name
            not in (
                "state",
                "assignee",
                "tags",
                "internal_note",
                "duplicate_of",
                "resolution_message",
                "screenshot_shareable",
            )
        )

    def get_fields(self):
        fields = super().get_fields()
        # Where a report came from does not change in triage.
        fields.pop("collector")
        return fields

    def validate(self, attrs):
        return attrs

    def validate_duplicate_of(self, value):
        if value and self.instance and value.pk == self.instance.pk:
            raise serializers.ValidationError("A report can't duplicate itself.")
        return value

    def update(self, instance, validated_data):
        state = validated_data.get("state")
        if state is not None:
            closing = state in models.FeedbackReport.CLOSED_STATES
            if closing and not instance.is_closed:
                validated_data["closed_at"] = timezone.now()
            elif not closing:
                validated_data["closed_at"] = None
        return super().update(instance, validated_data)


class FeedbackReportBulkDeleteSerializer(serializers.Serializer):
    uuids = serializers.ListField(
        child=serializers.UUIDField(), allow_empty=False, max_length=500
    )


class FeedbackReportBulkDeleteResultSerializer(serializers.Serializer):
    count = serializers.IntegerField()


class FeedbackReportExportSerializer(serializers.Serializer):
    """What to export and how much of each report to keep.

    The reports are the ones the list filters in the query match, narrowed to
    `uuids` when given.
    """

    uuids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        allow_empty=False,
        help_text="Export only these reports.",
    )
    author = serializers.ChoiceField(
        choices=enums.ExportAuthorModes.choices,
        default=enums.ExportAuthorModes.PSEUDONYM,
        help_text="Name each author User 1, User 2 and so on, or leave authors out.",
    )
    organizations = serializers.ChoiceField(
        choices=enums.ExportOrganizationModes.choices,
        default=enums.ExportOrganizationModes.PSEUDONYM,
    )
    comment = serializers.ChoiceField(
        choices=enums.ExportCommentModes.choices,
        default=enums.ExportCommentModes.SCRUB,
        help_text="Replace personal data found in the text, on a best-effort basis.",
    )
    screenshots = serializers.ChoiceField(
        choices=enums.ExportScreenshotModes.choices,
        default=enums.ExportScreenshotModes.SHAREABLE,
        help_text="Include the screenshots flagged as shareable, or none.",
    )
    timestamps = serializers.ChoiceField(
        choices=enums.ExportTimestampModes.choices,
        default=enums.ExportTimestampModes.DATE,
    )
    triage_fields = serializers.MultipleChoiceField(
        choices=enums.ExportTriageFields.choices,
        # The stubs want a set; DRF calls any default that can be called.
        default=list,  # ty: ignore[invalid-argument-type]
        help_text="Triage fields to add to the state and tags.",
    )
    sentry_event_id = serializers.BooleanField(default=False)


class FeedbackReportBackendIdSerializer(serializers.Serializer):
    backend_id = serializers.CharField(
        max_length=255,
        allow_blank=True,
        help_text="The vendor's ticket id; blank clears it.",
    )


class FeedbackReportBackendIdRowSerializer(serializers.Serializer):
    uuid = serializers.UUIDField()
    backend_id = serializers.CharField(
        max_length=255,
        allow_blank=True,
        help_text="Blank leaves the report as it is.",
    )

    def validate_backend_id(self, value):
        # The row may come from the tickets.csv of an export.
        return exports.uncsv_value(value)


@extend_schema_field(FeedbackReportBackendIdRowSerializer(many=True))
class FeedbackReportBackendIdRowsField(serializers.ListField):
    """Rows are checked one by one, so a bad row doesn't refuse the rest."""

    child = serializers.JSONField()


def row_error(errors):
    return "; ".join(
        f"{field}: {' '.join(str(message) for message in messages)}"
        for field, messages in errors.items()
    )


class FeedbackReportBackendIdImportSerializer(serializers.Serializer):
    rows = FeedbackReportBackendIdRowsField(
        allow_empty=False, max_length=utils.BACKEND_ID_IMPORT_MAX_ROWS
    )
    dry_run = serializers.BooleanField(default=False)
    overwrite = serializers.BooleanField(
        default=False,
        help_text="Replace a different id a report already has.",
    )

    def validate_rows(self, rows):
        entries = []
        by_uuid = {}
        for index, raw in enumerate(rows):
            row = FeedbackReportBackendIdRowSerializer(
                data=raw if isinstance(raw, dict) else {}
            )
            if not isinstance(raw, dict):
                entry = utils.BackendIdRow(index, error="Expected an object.")
            elif not row.is_valid():
                entry = utils.BackendIdRow(
                    index,
                    uuid=str(raw.get("uuid") or ""),
                    backend_id=str(raw.get("backend_id") or ""),
                    error=row_error(row.errors),
                )
            else:
                report_uuid = row.validated_data["uuid"]
                entry = utils.BackendIdRow(
                    index,
                    uuid=report_uuid.hex,
                    backend_id=row.validated_data["backend_id"],
                )
                by_uuid.setdefault(report_uuid, []).append(entry)
            entries.append(entry)
        # Which of the ids was meant is unknown, so none of them is taken.
        # A blank row leaves the report alone and contradicts nothing.
        for repeats in by_uuid.values():
            if len({entry.backend_id for entry in repeats} - {""}) > 1:
                indexes = ", ".join(str(entry.index) for entry in repeats)
                for entry in repeats:
                    entry.error = f"Rows {indexes} give this report different ids."
        return entries


class FeedbackReportBackendIdImportRowResultSerializer(serializers.Serializer):
    index = serializers.IntegerField(help_text="The row's position, from 0.")
    uuid = serializers.CharField()
    backend_id = serializers.CharField()
    current_backend_id = serializers.CharField(
        help_text="The report's id before the import."
    )
    status = serializers.ChoiceField(choices=enums.BackendIdImportStatuses.choices)
    applied = serializers.BooleanField()
    error = serializers.CharField()


class FeedbackReportBackendIdImportResultSerializer(serializers.Serializer):
    dry_run = serializers.BooleanField()
    rows = FeedbackReportBackendIdImportRowResultSerializer(many=True)
    counts = serializers.DictField(
        child=serializers.IntegerField(), help_text="Number of rows per status."
    )
