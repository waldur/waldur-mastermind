from typing import TYPE_CHECKING

from django.db import models
from django.utils.translation import gettext_lazy as _
from django_fsm import FSMField, transition
from model_utils.models import TimeStampedModel

from waldur_core.core import models as core_models

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager


class OfferingMerge(core_models.UuidMixin, TimeStampedModel):
    """A staff request to move everything that belongs to ``sources`` onto ``target``.

    The merge engine in ``offering_merge.py`` drives it through its lifecycle:
    a preview is computed and stored, the executor re-computes it under lock and
    refuses if anything changed, then repoints every row the coverage registry
    lists and archives the sources. Each write is journalled as an
    :class:`OfferingMergeChange`, which is what undo replays.

    Offerings are never deleted by a merge: ``Resource.offering`` cascades.
    """

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        changes: RelatedManager["OfferingMergeChange"]

    class States:
        DRAFT = "draft"
        PREVIEWED = "previewed"
        QUEUED = "queued"
        RUNNING = "running"
        DONE = "done"
        FAILED = "failed"
        UNDOING = "undoing"
        UNDONE = "undone"

        CHOICES = (
            (DRAFT, "Draft"),
            (PREVIEWED, "Previewed"),
            (QUEUED, "Queued"),
            (RUNNING, "Running"),
            (DONE, "Done"),
            (FAILED, "Failed"),
            (UNDOING, "Undoing"),
            (UNDONE, "Undone"),
        )

        # The record, and its mappings, may still be edited or deleted.
        EDITABLE = (DRAFT, PREVIEWED)
        # A preview may be computed and stored.
        PREVIEWABLE = (DRAFT, PREVIEWED, FAILED)

    class InvoicePolicies:
        OPEN_MONTH = "open_month"
        ALL_MONTHS = "all_months"

        CHOICES = (
            (OPEN_MONTH, "Current open month only"),
            (ALL_MONTHS, "All months"),
        )

    sources = models.ManyToManyField("marketplace.Offering", related_name="+")
    target = models.ForeignKey(
        "marketplace.Offering", on_delete=models.PROTECT, related_name="+"
    )
    created_by = models.ForeignKey(
        core_models.User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    plan_mapping = models.JSONField(
        default=dict,
        blank=True,
        help_text=_("Source plan UUID (hex) to target plan UUID (hex)."),
    )
    component_mapping = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Per source offering UUID (hex): source component type to target "
            "component type."
        ),
    )
    attribute_key_mapping = models.JSONField(
        default=dict,
        blank=True,
        help_text=_("Order and resource answer key renames: old key to new key."),
    )
    invoice_policy = models.CharField(
        max_length=20,
        choices=InvoicePolicies.CHOICES,
        default=InvoicePolicies.OPEN_MONTH,
    )
    state = FSMField(max_length=20, default=States.DRAFT, choices=States.CHOICES)
    preview = models.JSONField(default=dict, blank=True)
    verification = models.JSONField(default=dict, blank=True)
    progress = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Execution progress: the current step, steps and rows done and in "
            "total. Committed outside the merge's transaction while it runs."
        ),
    )
    error_message = models.TextField(blank=True)

    class Meta:
        ordering = ["-created", "id"]

    def __str__(self):
        return f"Offering merge {self.uuid.hex} into {self.target} ({self.state})"

    @classmethod
    def get_url_name(cls):
        return "marketplace-offering-merge"

    @transition(
        field=state,
        source=[States.DRAFT, States.PREVIEWED, States.FAILED],
        target=States.PREVIEWED,
    )
    def set_previewed(self):
        pass

    @transition(field=state, source=States.PREVIEWED, target=States.DRAFT)
    def set_draft(self):
        """An edit invalidates the stored preview."""

    @transition(field=state, source=States.PREVIEWED, target=States.QUEUED)
    def set_queued(self):
        """Execution was requested; a second request is refused from here on."""

    @transition(
        field=state, source=[States.PREVIEWED, States.QUEUED], target=States.RUNNING
    )
    def set_running(self):
        pass

    @transition(field=state, source=States.RUNNING, target=States.DONE)
    def set_done(self):
        pass

    @transition(
        field=state,
        source=[States.PREVIEWED, States.QUEUED, States.RUNNING],
        target=States.FAILED,
    )
    def set_failed(self):
        pass

    @transition(field=state, source=States.DONE, target=States.UNDOING)
    def set_undoing(self):
        """Undo was requested; a second request is refused from here on."""

    @transition(field=state, source=States.UNDOING, target=States.DONE)
    def set_undo_refused(self):
        """Undo was refused or failed; the merge is still in effect."""

    @transition(field=state, source=[States.DONE, States.UNDOING], target=States.UNDONE)
    def set_undone(self):
        pass


class OfferingMergeChange(models.Model):
    """One journalled write of an offering merge: which row, which field, before and after.

    ``field`` is the column's attname (``offering_id``, ``limits``, ``state``);
    values are JSON — ids for foreign keys, whole documents for JSON fields.
    Undo replays these in reverse order.
    """

    merge = models.ForeignKey(
        OfferingMerge, on_delete=models.CASCADE, related_name="changes"
    )
    model = models.CharField(
        max_length=150, help_text=_("Model label, e.g. marketplace.Resource.")
    )
    object_id = models.BigIntegerField()
    field = models.CharField(max_length=150)
    old_value = models.JSONField(null=True, blank=True)
    new_value = models.JSONField(null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        indexes = [
            models.Index(fields=["merge", "model", "field"]),
        ]

    def __str__(self):
        return f"{self.model}#{self.object_id}.{self.field}"
