import datetime
import logging
from collections.abc import Callable
from decimal import Decimal
from typing import cast

from django.core.validators import (
    MinValueValidator,
)
from django.db import models
from django.db.models import Index, Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_fsm import FSMIntegerField, transition
from model_utils import FieldTracker
from model_utils.models import TimeStampedModel
from model_utils.tracker import FieldInstanceTracker

from waldur_core.core import models as core_models
from waldur_core.core.models import User, generate_slug
from waldur_core.media.validators import FileTypeValidator
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.structure import models as structure_models
from waldur_mastermind.common import mixins as common_mixins
from waldur_mastermind.marketplace import hooks as marketplace_hooks
from waldur_mastermind.marketplace.catalog import releases as catalog_releases
from waldur_mastermind.marketplace.catalog.models import (
    Plan,
)
from waldur_mastermind.marketplace.enums import (
    APPROVED_ORDER_STATES,
    OrderStates,
    OrderTypes,
)
from waldur_mastermind.marketplace.resources import models as _resources_models
from waldur_mastermind.marketplace.resources.flag_attribution import without_entries
from waldur_mastermind.marketplace.resources.models import (
    CostEstimateMixin,
    Resource,
    SafeAttributesMixin,
)

logger = logging.getLogger(__name__)


def _months_text(months) -> str:
    """Calendar months as a decimal string, to the precision prices are kept."""
    return str(
        Decimal(months).quantize(Decimal(1).scaleb(-common_mixins.PRICE_DECIMAL_PLACES))
    )


def serialize_limit_change_lines(lines) -> list[dict]:
    """``Resource.price_limit_change`` lines as JSON for a limit-change order's
    attributes: the renewal lines' shape, with the days of the term it is
    prorated over (and its months, counted whole, for older clients) instead
    of a renewal term. A credit's quantity and totals are negative."""
    return [
        {
            "component_type": line["component_type"],
            "start": line["period_start"].isoformat(),
            "end": line["period_end"].isoformat(),
            "months": line["months"],
            "days": line["days"],
            "months_exact": _months_text(line["months_exact"]),
            "current_limit": str(line["current_limit"]),
            "new_limit": str(line["new_limit"]),
            "quantity": str(line["quantity"]),
            "unit_price": str(line["unit_price"]),
            "total": str(line["total"]),
            "discount_percent": str(line["discount_percent"]),
            "discount_total": str(line["discount_total"]),
            "discount_deferred": line["discount_deferred"],
        }
        for line in lines
    ]


class Order(
    core_models.UuidMixin,
    core_models.BackendMixin,
    core_models.ErrorMessageMixin,
    core_models.SlugMixin,
    CostEstimateMixin,
    structure_models.StructureLoggableMixin,
    SafeAttributesMixin,
    TimeStampedModel,
):
    """
    Order processing model with approval workflow.

    Manages order lifecycle with state transitions, approval workflow,
    and review tracking by consumers and providers. Supports different
    order types and comprehensive order management.
    """

    type = models.PositiveSmallIntegerField(
        choices=OrderTypes.choices, default=OrderTypes.CREATE
    )

    old_plan = models.ForeignKey(
        on_delete=models.CASCADE, to=Plan, related_name="+", null=True, blank=True
    )
    # Snapshotted by init_cost() at creation time, over the same window as
    # `cost`. old_cost_estimate reads this back instead of recomputing live,
    # so the two figures stay comparable no matter how long the order sits
    # before someone looks at it -- see old_cost_estimate's docstring.
    old_cost = models.DecimalField(
        max_digits=22, decimal_places=10, null=True, blank=True
    )
    project = models.ForeignKey(on_delete=models.CASCADE, to=structure_models.Project)
    resource = models.ForeignKey(on_delete=models.CASCADE, to=Resource)
    state = FSMIntegerField(
        default=OrderStates.PENDING_CONSUMER, choices=OrderStates.choices
    )
    output = models.TextField(blank=True)
    output_updated_at = models.DateTimeField(editable=False, null=True, blank=True)
    error_updated_at = models.DateTimeField(editable=False, null=True, blank=True)
    tracker = cast(FieldInstanceTracker, FieldTracker())

    created_by = models.ForeignKey(
        on_delete=models.SET_NULL,
        to=core_models.User,
        related_name="+",
        null=True,
    )
    consumer_reviewed_by = models.ForeignKey(
        on_delete=models.SET_NULL,
        to=core_models.User,
        blank=True,
        null=True,
        related_name="+",
    )
    consumer_reviewed_at = models.DateTimeField(editable=False, null=True, blank=True)
    provider_reviewed_by = models.ForeignKey(
        on_delete=models.SET_NULL,
        to=core_models.User,
        blank=True,
        null=True,
        related_name="+",
    )
    provider_reviewed_at = models.DateTimeField(editable=False, null=True, blank=True)
    callback_url = models.URLField(null=True, blank=True)
    termination_comment = models.CharField(blank=True, null=True, max_length=255)
    completed_at = models.DateTimeField(
        _("completion time"), null=True, blank=True, editable=False
    )
    approved_at = models.DateTimeField(
        _("approval time"),
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "When the order first passed review, after which its purchase "
            "order can no longer change. Empty for orders approved before "
            "this was recorded."
        ),
    )
    start_date = models.DateField(
        null=True,
        blank=True,
        help_text=_("Enables delayed processing of resource provisioning order."),
    )
    request_comment = models.CharField(blank=True, null=True, max_length=255)
    attachment = models.FileField(
        upload_to="marketplace_order_attachments",
        blank=True,
        null=True,
        validators=[FileTypeValidator(allowed_types=["application/pdf"])],
    )

    # Provider-to-consumer communication
    provider_message = models.TextField(blank=True, default="")
    provider_message_url = models.URLField(blank=True, default="")
    provider_message_attachment = models.FileField(
        upload_to="marketplace_order_provider_attachments",
        blank=True,
        null=True,
        validators=[FileTypeValidator(allowed_types=["application/pdf"])],
    )

    provider_message_updated_at = models.DateTimeField(
        editable=False, null=True, blank=True
    )

    # Consumer-to-provider response
    consumer_message = models.TextField(blank=True, default="")
    consumer_message_attachment = models.FileField(
        upload_to="marketplace_order_consumer_attachments",
        blank=True,
        null=True,
        validators=[FileTypeValidator(allowed_types=["application/pdf"])],
    )
    consumer_message_updated_at = models.DateTimeField(
        editable=False, null=True, blank=True
    )

    consumer_rejection_comment = models.TextField(blank=True, default="")
    provider_rejection_comment = models.TextField(blank=True, default="")

    placed_automatically = models.BooleanField(
        default=False,
        editable=False,
        help_text=(
            "The order was placed by an automated flow on behalf of the "
            "person in created_by, rather than by that person. Proposal "
            "allocation sets this: the call review authorized the spend and "
            "the accepting call manager is recorded as the consumer "
            "reviewer, while created_by only names who the order is for. "
            "The end-date and cost-policy termination sweeps set it too "
            "when they name the person an allocated resource's creation "
            "order was for, recording the system robot as the consumer "
            "reviewer. Such an order is not announced as a new order, and is "
            "carried "
            "out with system authority, since the person named need hold no "
            "role on the project."
        ),
    )

    auto_approved_by_rule = models.ForeignKey(
        "ProjectOrderAutoApproval",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_orders",
    )
    # Set instead of auto_approved_by_rule when the organization's rule
    # approved the order; at most one of the two is set.
    auto_approved_by_customer_rule = models.ForeignKey(
        "CustomerOrderAutoApproval",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_orders",
    )
    auto_approved_cost_limit_snapshot = models.DecimalField(
        max_digits=22, decimal_places=10, null=True, blank=True
    )

    get_type_display: Callable[[], str]

    class Permissions:
        customer_path = "project__customer"
        project_path = "project"
        list_permission = PermissionEnum.LIST_ORDERS

    class Meta:
        app_label = "marketplace"
        verbose_name = _("Order")
        ordering = ["created", "id"]
        indexes = [
            Index(fields=["state", "-created"], name="mp_order_state_created_idx"),
            # Media downloads resolve an attachment back to its order by
            # storage path. Partial, because the overwhelming majority of
            # orders carry no attachment.
            Index(
                fields=["attachment"],
                name="mp_order_attachment_idx",
                condition=Q(attachment__isnull=False),
            ),
            Index(
                fields=["provider_message_attachment"],
                name="mp_order_provider_att_idx",
                condition=Q(provider_message_attachment__isnull=False),
            ),
            Index(
                fields=["consumer_message_attachment"],
                name="mp_order_consumer_att_idx",
                condition=Q(consumer_message_attachment__isnull=False),
            ),
        ]

    def _get_cost_dates(self):
        """Return (start_date, end_date) for prepaid duration calculation.

        For orders, end_date comes from the resource or order attributes.
        """
        start_date = self.start_date or timezone.localdate()
        end_date = None
        if self.resource_id and self.resource and self.resource.end_date:
            end_date = self.resource.end_date
        elif self.attributes.get("end_date"):
            try:
                end_date = datetime.date.fromisoformat(self.attributes["end_date"])
            except (ValueError, TypeError):
                pass
        return start_date, end_date

    def init_cost(self):
        super().init_cost()
        if self.plan:
            # Set above for an order with a plan. The plan's prices are decimals,
            # though annotated as numbers for the schema.
            cost = cast(Decimal, self.cost)
            if self.type == OrderTypes.CREATE:
                self.cost = cost + cast(Decimal, self.plan.non_prepaid_init_price)
            elif self.type == OrderTypes.UPDATE:
                self.cost = cost + cast(Decimal, self.plan.switch_price)
        # Snapshot now, over the same window as `cost` above, rather than
        # leaving old_cost_estimate to recompute it on every future read (see
        # that property's docstring for why that drifted).
        self.old_cost = self._compute_old_cost_estimate()
        self._apply_limit_change_quote()
        # Pre-flight check for UPDATE / plan-switch orders. CREATE orders are
        # validated at Resource.init_cost; here we cover the case where an
        # existing resource is scaled up or moved to a more expensive plan
        # and the increase would push the customer/project/offering over a
        # cost policy limit [HPCMP-484].
        self._validate_update_cost_policies()

    def _validate_update_cost_policies(self):
        if self.pk is not None:
            return
        if self.type != OrderTypes.UPDATE or not self.resource_id:
            return
        if self.cost is None:
            return
        if self.is_quoted_limit_change:
            # Priced as the invoice charges it: the change itself, net of the
            # volume discount, not the resource's cost over another window.
            old_cost = self.old_cost or 0
        else:
            old_cost = self.resource.cost or 0
        delta = self.cost - old_cost
        if delta <= 0:
            return
        marketplace_hooks.validate_resource_cost(self.resource, delta)

    @property
    def is_limit_change(self) -> bool:
        """An update order that changes limits outside a renewal."""
        attributes = self.attributes or {}
        return (
            self.type == OrderTypes.UPDATE
            and "old_limits" in attributes
            and attributes.get("action") != "renew"
        )

    @property
    def is_release_change(self) -> bool:
        """An update order that moves the resource to another release."""
        return self.type == OrderTypes.UPDATE and catalog_releases.is_release_change(
            self.attributes
        )

    @property
    def is_quoted_limit_change(self) -> bool:
        """A limit change whose prepaid part is priced by the recorded quote."""
        return self.is_limit_change and "cost_lines" in (self.attributes or {})

    def _apply_limit_change_quote(self):
        """Estimate the prepaid part of a limit change as billing prices it.

        ``MarketplaceBillingService`` invoices a prepaid limit change through
        ``Resource.price_limit_change``: the calendar months left of the term,
        a partial month as the fraction of its own days, the volume
        discount, a credit for a lower limit, or a later end date instead of
        the credit where staff chose so. The quote is taken on the day the
        order starts and its lines are recorded on the order as an estimate:
        billing prices the change again when it is applied, and the order is
        then updated to what was charged.

        Like a renewal's, the order's cost is what the order charges: the
        quote's total, a one-off charge, plus the estimated change of the
        recurring cost of the components that are not prepaid, with
        ``old_cost`` zero, so that ``cost`` less ``old_cost`` is still the
        cost change. A resource with no prepaid component is priced by the
        estimate alone, as before.
        """
        if not self.is_limit_change:
            return
        quote_components = self._limit_change_quote_components()
        if quote_components is None:
            # Nothing prepaid to quote, now: a quote recorded before the limits
            # were edited would no longer describe the order.
            self.attributes.pop("cost_lines", None)
            self.attributes.pop("new_end_date", None)
            return
        resource = self.resource
        components = quote_components[0]
        quote = resource.price_limit_change(
            quote_components, self.start_date or timezone.localdate()
        )

        # Updated in place: assigning a new dict here would widen the type
        # checkers infer for every read of Order.attributes.
        self.attributes["cost_lines"] = serialize_limit_change_lines(quote["lines"])
        if quote["new_end_date"] and quote["new_end_date"] != quote["end_date"]:
            self.attributes["new_end_date"] = quote["new_end_date"].isoformat()
        else:
            self.attributes.pop("new_end_date", None)

        # The prepaid components held at their old limits, so that only the
        # others' change is estimated; the quote prices the prepaid ones.
        old_limits = self.attributes.get("old_limits") or {}
        unchanged_prepaid = dict(self.limits or {})
        for c in components:
            key = c["component_type"]
            if key in old_limits:
                unchanged_prepaid[key] = old_limits[key]
            else:
                unchanged_prepaid.pop(key, None)
        start_date, end_date = self._get_cost_dates()
        plan = cast(Plan, self.plan)
        # Over the window old_cost was just priced over, so the two cancel
        # but for the components that are not prepaid.
        estimated_change = plan.get_estimate(
            unchanged_prepaid, start_date, end_date
        ) - (self.old_cost or 0)
        self.cost = quote["total"] + estimated_change + plan.switch_price
        self.old_cost = Decimal(0)

    def forget_quoted_end_date(self):
        """Drop the end date a limit change was quoted with, as it is applied.

        Billing prices the change again when the limits are saved and records
        the end date it moved to, if any; an order applied without billing
        must not show an end date it did not get."""
        if self.is_quoted_limit_change and "new_end_date" in self.attributes:
            self.attributes.pop("new_end_date")
            self.save(update_fields=["attributes"])

    def _limit_change_quote_components(self):
        """The resource's prepaid components with the order's old and new
        limits, or None when the order has nothing prepaid to quote."""
        if not self.resource_id or not self.plan:
            return None
        resource = self.resource
        if resource.plan_id != self.plan_id:
            return None
        components, plan_components = resource._prepaid_quote_components(
            self.limits or {},
            current_limits=self.attributes.get("old_limits") or {},
        )
        if not components:
            return None
        return components, plan_components

    @property
    def fixed_price(self) -> float:
        # Without a plan this raises AttributeError, and the serializers leave
        # the price out.
        if self.type == OrderTypes.CREATE:
            return cast(Plan, self.plan).fixed_price
        return 0

    def _compute_old_cost_estimate(self) -> Decimal:
        """Price old_limits over the same window `cost` is priced over.

        Renewals use their own pre-extension duration (old subscription
        creation date through old_end_date); a plain limit-change order uses
        today through the resource's real end date, matching _get_cost_dates().
        """
        if "old_limits" not in self.attributes:
            return Decimal(0)
        plan = self.old_plan or self.plan
        if not plan:
            return Decimal(0)

        old_end_date_str = self.attributes.get("old_end_date")
        if old_end_date_str:
            try:
                end_date = datetime.date.fromisoformat(old_end_date_str)
            except (ValueError, TypeError):
                end_date = None
            if end_date and self.resource_id and self.resource:
                start_date = (
                    timezone.localdate(self.resource.created)
                    if hasattr(self.resource.created, "date")
                    else self.resource.created
                )
                return plan.get_estimate(
                    self.attributes["old_limits"], start_date, end_date
                )

        start_date, end_date = self._get_cost_dates()
        return plan.get_estimate(self.attributes["old_limits"], start_date, end_date)

    @property
    def old_cost_estimate(self) -> Decimal:
        """The old-limits estimate, snapshotted by init_cost() at creation.

        Must not recompute live: _compute_old_cost_estimate() prices from
        "today", which keeps advancing on every read while `cost` stays fixed
        from creation -- the shown cost change would grow the longer an order
        sits unread. Orders that predate this field have no snapshot, so they
        fall back to the live computation rather than a wrong zero.
        """
        if self.old_cost is not None:
            return self.old_cost
        return self._compute_old_cost_estimate()

    @property
    def activation_price(self) -> float:
        # Without a plan, as in fixed_price.
        if self.type == OrderTypes.CREATE:
            return cast(Plan, self.plan).non_prepaid_init_price
        elif self.type == OrderTypes.UPDATE:
            return cast(Plan, self.plan).switch_price
        return 0

    @classmethod
    def get_url_name(cls):
        return "marketplace-order"

    def generate_slug(self) -> str:
        return generate_slug(
            f"{self.project.customer.slug}-{self.offering.slug}-{timezone.now().date().isoformat()}",
            self.__class__,
        )

    def review_by_consumer(self, user=None):
        self.consumer_reviewed_by = user
        self.consumer_reviewed_at = timezone.now()
        self.save()

    def review_by_provider(self, user=None):
        self.provider_reviewed_by = user
        self.provider_reviewed_at = timezone.now()
        self.save()

    def _set_completed_at_timestamp(self):
        logger.debug("Setting order %s completion time", self)
        self.completed_at = timezone.now()
        self.save()

    @transition(field=state, source=OrderStates.EXECUTING, target=OrderStates.DONE)
    def complete(self):
        self._set_completed_at_timestamp()

    @transition(field=state, source="*", target=OrderStates.CANCELED)
    def cancel(self, termination_comment=None):
        if termination_comment:
            self.termination_comment = termination_comment
        self._set_completed_at_timestamp()

    @transition(
        field=state,
        source=(OrderStates.PENDING_CONSUMER, OrderStates.PENDING_PROVIDER),
        target=OrderStates.REJECTED,
    )
    def reject(self):
        self._set_completed_at_timestamp()

    @transition(field=state, source="*", target=OrderStates.ERRED)
    def fail(self):
        self._set_completed_at_timestamp()

    @transition(
        field=state,
        source=[
            OrderStates.PENDING_CONSUMER,
            OrderStates.PENDING_PROVIDER,
            OrderStates.PENDING_PROJECT,
            OrderStates.PENDING_START_DATE,
            OrderStates.ERRED,
        ],
        target=OrderStates.EXECUTING,
    )
    def set_state_executing(self):
        pass

    @transition(field=state, source="*", target=OrderStates.ERRED)
    def set_state_erred(self):
        pass

    _TRACKED_TIMESTAMP_GROUPS = (
        (("output",), "output_updated_at", True),
        (("error_message", "error_traceback"), "error_updated_at", True),
        (
            (
                "provider_message",
                "provider_message_url",
                "provider_message_attachment",
            ),
            "provider_message_updated_at",
            False,
        ),
        (
            ("consumer_message", "consumer_message_attachment"),
            "consumer_message_updated_at",
            False,
        ),
    )

    def _stamp_tracked_timestamps(
        self, normalized_update_fields: set[str] | None
    ) -> None:
        if self.pk:
            stamped_at = None
            for watched, ts_field, add_watched in self._TRACKED_TIMESTAMP_GROUPS:
                changed = [f for f in watched if self.tracker.has_changed(f)]
                if not changed:
                    continue
                stamped_at = stamped_at or timezone.now()
                setattr(self, ts_field, stamped_at)
                if normalized_update_fields is not None:
                    normalized_update_fields.add(ts_field)
                    if add_watched:
                        normalized_update_fields.update(changed)

        # Only on the state change itself: an order approved before this field
        # existed must not be stamped whenever it is saved again.
        if (
            self.approved_at is None
            and self.state in APPROVED_ORDER_STATES
            and (not self.pk or self.tracker.has_changed("state"))
        ):
            self.approved_at = timezone.now()
            if normalized_update_fields is not None:
                normalized_update_fields.add("approved_at")

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        normalized_update_fields = (
            set(update_fields) if update_fields is not None else None
        )
        self._stamp_tracked_timestamps(normalized_update_fields)
        if normalized_update_fields is not None:
            kwargs["update_fields"] = list(normalized_update_fields)
        super().save(*args, **kwargs)

    @property
    def safe_attributes(self) -> dict:
        """Orders restoring a resource used to copy who held its flags, too."""
        return without_entries(super().safe_attributes)

    def get_log_fields(self):
        return (
            "uuid",
            "created",
            "modified",
            "cost",
            "limits",
            "attributes",
            "offering",
            "resource",
            "project",
            "plan",
            "get_state_display",
            "get_type_display",
            "created_by",
            "consumer_reviewed_by",
            "consumer_reviewed_at",
            "provider_reviewed_by",
            "provider_reviewed_at",
            "output_updated_at",
            "error_updated_at",
        )

    def __str__(self):
        return f"UUID: {self.uuid}, type: {self.get_type_display()}, offering: {self.offering}, created_by: {self.created_by}"


class ProjectOrderAutoApproval(
    core_models.UuidMixin,
    TimeStampedModel,
):
    project = models.OneToOneField(
        structure_models.Project,
        on_delete=models.CASCADE,
        related_name="order_auto_approval",
    )
    monthly_cost_limit = models.DecimalField(
        max_digits=22, decimal_places=10, validators=[MinValueValidator(Decimal("0"))]
    )
    enabled = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    modified_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Permissions:
        customer_path = "project__customer"
        project_path = "project"

    class Meta:
        app_label = "marketplace"
        verbose_name = _("Project order auto-approval")

    def __str__(self):
        return f"Auto-approval for {self.project} (limit={self.monthly_cost_limit}, enabled={self.enabled})"


class CustomerOrderAutoApproval(
    core_models.UuidMixin,
    TimeStampedModel,
):
    """An organization's auto-approval rule, for each of its projects that has
    no rule of its own: a project's rule, enabled or not, replaces it."""

    customer = models.OneToOneField(
        structure_models.Customer,
        on_delete=models.CASCADE,
        related_name="order_auto_approval",
    )
    monthly_cost_limit = models.DecimalField(
        max_digits=22, decimal_places=10, validators=[MinValueValidator(Decimal("0"))]
    )
    enabled = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    modified_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Permissions:
        customer_path = "customer"

    class Meta:
        verbose_name = _("Organization order auto-approval")

    def __str__(self):
        return f"Auto-approval for {self.customer} (limit={self.monthly_cost_limit}, enabled={self.enabled})"


# Expose Order in resources.models for runtime typing.get_type_hints() resolution
# (e.g., drf-spectacular inspecting Resource.creation_order -> 'Order | None').
_resources_models.Order = Order  # type: ignore[attr-defined]
