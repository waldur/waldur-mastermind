from typing import TYPE_CHECKING

from django.contrib.contenttypes.fields import GenericRelation
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from model_utils.models import TimeStampedModel

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.core import models as core_models
from waldur_core.permissions import models as permissions_models
from waldur_core.structure import models as structure_models

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager


class FeedbackSurvey(core_models.UuidMixin, core_models.NameMixin, TimeStampedModel):
    """A feedback questionnaire shown to its audience after login during its window."""

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        audience_rules: RelatedManager["FeedbackAudienceRule"]

    intro = models.TextField(
        blank=True, help_text=_("Markdown text shown above the questions.")
    )
    checklist = models.ForeignKey(
        checklist_models.Checklist,
        on_delete=models.PROTECT,
        related_name="feedback_surveys",
        limit_choices_to={"checklist_type": checklist_enums.ChecklistTypes.FEEDBACK},
    )
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    is_active = models.BooleanField(default=True)
    # Who is asked lives in audience_rules (FeedbackAudienceRule).
    max_prompts = models.PositiveSmallIntegerField(
        default=3,
        validators=[MinValueValidator(1)],
        help_text=_("How many times a user is prompted at most."),
    )
    snooze_days = models.PositiveSmallIntegerField(
        default=3,
        validators=[MinValueValidator(1)],
        help_text=_("Days the prompt stays hidden after it is shown or postponed."),
    )

    class Meta:
        ordering = ["-starts_at", "id"]

    def __str__(self):
        return self.name

    @property
    def is_open(self) -> bool:
        return self.is_active and self.starts_at <= timezone.now() <= self.ends_at


class FeedbackRequest(core_models.UuidMixin, TimeStampedModel):
    """One user's prompt for one survey. It is the scope of the answers."""

    class States:
        PENDING = "pending"
        ANSWERED = "answered"
        DISMISSED = "dismissed"
        # Not answered and can no longer be: the survey ended or the prompts ran out.
        EXPIRED = "expired"

        CHOICES = (
            (PENDING, _("Pending")),
            (ANSWERED, _("Answered")),
            (DISMISSED, _("Dismissed")),
            (EXPIRED, _("Expired")),
        )

    survey = models.ForeignKey(
        FeedbackSurvey, on_delete=models.CASCADE, related_name="requests"
    )
    user = models.ForeignKey(
        core_models.User, on_delete=models.CASCADE, related_name="feedback_requests"
    )
    state = models.CharField(
        max_length=20, choices=States.CHOICES, default=States.PENDING
    )
    prompt_count = models.PositiveSmallIntegerField(default=0)
    snoozed_until = models.DateTimeField(null=True, blank=True)
    answered_at = models.DateTimeField(null=True, blank=True)
    # Snapshot taken at creation so answers keep their organisation even if
    # the user's roles change later.
    organization_names = models.JSONField(default=list, blank=True)
    organization_uuids = models.JSONField(default=list, blank=True)
    checklist_completions = GenericRelation(
        checklist_models.ChecklistCompletion,
        content_type_field="scope_content_type",
        object_id_field="scope_object_id",
    )

    class Meta:
        ordering = ["-created", "id"]
        unique_together = ("survey", "user")

    def __str__(self):
        return f"{self.survey} / {self.user}"

    @property
    def checklist_completion(self):
        # all() so a prefetch serves it.
        return next(iter(self.checklist_completions.all()), None)


class FeedbackCollector(core_models.UuidMixin, core_models.NameMixin, TimeStampedModel):
    """Who may send in-context feedback from any page, and how."""

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        audience_rules: RelatedManager["FeedbackAudienceRule"]

    description = models.TextField(blank=True, help_text=_("For staff only."))
    intro = models.TextField(
        blank=True, help_text=_("Markdown text shown at the top of the widget.")
    )
    is_active = models.BooleanField(default=True)
    starts_at = models.DateTimeField(null=True, blank=True)
    ends_at = models.DateTimeField(null=True, blank=True)
    allow_screenshots = models.BooleanField(default=True)
    show_launcher = models.BooleanField(
        default=False,
        help_text=_("Show a floating button as well as the menu entry."),
    )
    priority = models.IntegerField(
        default=0,
        help_text=_(
            "Which collector wins when several match a user; ties go to the newest."
        ),
    )

    class Meta:
        ordering = ["-priority", "-created", "id"]

    def __str__(self):
        return self.name

    def is_open(self, now=None) -> bool:
        now = now or timezone.now()
        return (
            self.is_active
            and (self.starts_at is None or self.starts_at <= now)
            and (self.ends_at is None or now <= self.ends_at)
        )


class FeedbackAudienceRule(core_models.UserDetailsMatchMixin, core_models.UuidMixin):
    """One way into a collector's or survey's audience.

    A user matches the rule when every condition set on it matches; a user is
    in the audience when any of its rules matches.
    """

    class UserKinds:
        STAFF = "staff"
        SUPPORT = "support"
        REGULAR = "regular"

        CHOICES = (
            (STAFF, _("Staff")),
            (SUPPORT, _("Support")),
            (REGULAR, _("Regular user")),
        )

    collector = models.ForeignKey(
        FeedbackCollector,
        on_delete=models.CASCADE,
        related_name="audience_rules",
        null=True,
        blank=True,
    )
    survey = models.ForeignKey(
        FeedbackSurvey,
        on_delete=models.CASCADE,
        related_name="audience_rules",
        null=True,
        blank=True,
    )
    roles = models.ManyToManyField(
        permissions_models.Role, blank=True, related_name="+"
    )
    customers = models.ManyToManyField(
        structure_models.Customer, blank=True, related_name="+"
    )
    offerings = models.ManyToManyField(
        "marketplace.Offering", blank=True, related_name="+"
    )
    users = models.ManyToManyField(core_models.User, blank=True, related_name="+")
    user_kinds = models.JSONField(default=list, blank=True)
    user_claims = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Identity provider claims, as a mapping of claim name to accepted values."
        ),
    )

    class Meta:
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(collector__isnull=False, survey__isnull=True)
                    | models.Q(collector__isnull=True, survey__isnull=False)
                ),
                name="feedback_audience_rule_has_one_owner",
            )
        ]

    def __str__(self):
        return f"{self.collector or self.survey} / rule {self.pk}"


class FeedbackReport(core_models.UuidMixin, core_models.BackendMixin, TimeStampedModel):
    """Feedback one user sent from a page through a collector.

    backend_id holds the id of the ticket a vendor opened for the report.
    """

    class Sentiments:
        POSITIVE = "positive"
        NEGATIVE = "negative"
        IDEA = "idea"

        CHOICES = (
            (POSITIVE, _("Positive")),
            (NEGATIVE, _("Negative")),
            (IDEA, _("Idea")),
        )

    class States:
        NEW = "new"
        TRIAGED = "triaged"
        PLANNED = "planned"
        DONE = "done"
        WONT_FIX = "wont_fix"
        DUPLICATE = "duplicate"

        CHOICES = (
            (NEW, _("New")),
            (TRIAGED, _("Triaged")),
            (PLANNED, _("Planned")),
            (DONE, _("Done")),
            (WONT_FIX, _("Won't fix")),
            (DUPLICATE, _("Duplicate")),
        )
        CLOSED = (DONE, WONT_FIX, DUPLICATE)

    user = models.ForeignKey(
        core_models.User, on_delete=models.CASCADE, related_name="feedback_reports"
    )
    collector = models.ForeignKey(
        FeedbackCollector,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reports",
    )
    # Snapshot taken at creation, as FeedbackRequest does.
    organization_names = models.JSONField(default=list, blank=True)
    organization_uuids = models.JSONField(default=list, blank=True)
    sentiment = models.CharField(max_length=20, choices=Sentiments.CHOICES)
    comment = models.TextField()
    context = models.JSONField(default=dict, blank=True)
    backend_version = models.CharField(max_length=100, blank=True)
    screenshot = models.FileField(upload_to="feedback_screenshots", blank=True)
    screenshot_shareable = models.BooleanField(
        default=False,
        help_text=_(
            "Staff looked at the screenshot and found nothing in it that may not "
            "leave the deployment."
        ),
    )
    state = models.CharField(max_length=20, choices=States.CHOICES, default=States.NEW)
    assignee = models.ForeignKey(
        core_models.User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    tags = models.JSONField(default=list, blank=True)
    internal_note = models.TextField(blank=True)
    duplicate_of = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    resolution_message = models.TextField(
        blank=True, help_text=_("Shown to the author.")
    )
    issue = models.ForeignKey(
        "support.Issue",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created", "id"]

    def __str__(self):
        return f"{self.user} / {self.get_sentiment_display()}"

    @property
    def is_closed(self) -> bool:
        return self.state in self.States.CLOSED


# For the schema's enum naming, which needs an importable name.
REPORT_STATES = FeedbackReport.States.CHOICES
