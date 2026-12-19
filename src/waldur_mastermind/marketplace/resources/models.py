import datetime
import logging
from collections.abc import Callable
from decimal import ROUND_CEILING, Decimal
from typing import TYPE_CHECKING, cast

from dateutil.relativedelta import relativedelta
from django.db import models, transaction
from django.db.models import Index, Q, Sum, UniqueConstraint
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from django_fsm import FSMIntegerField, transition
from model_utils import FieldTracker
from model_utils.models import TimeFramedModel, TimeStampedModel
from model_utils.tracker import FieldInstanceTracker

from waldur_core.core import fields as core_fields
from waldur_core.core import mixins as core_mixins
from waldur_core.core import models as core_models
from waldur_core.core import utils as core_utils
from waldur_core.core.enums import ReviewStates
from waldur_core.core.models import User
from waldur_core.logging.mixins import LoggableMixin
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.mixins import PermissionMixin
from waldur_core.structure import models as structure_models
from waldur_mastermind.common import formula as common_formula
from waldur_mastermind.common import mixins as common_mixins
from waldur_mastermind.common.utils import quantize_price
from waldur_mastermind.marketplace import billing_mode, managers, plugins, signals
from waldur_mastermind.marketplace import hooks as marketplace_hooks
from waldur_mastermind.marketplace.catalog.models import (
    Offering,
    OfferingComponent,
    Plan,
)
from waldur_mastermind.marketplace.catalog.plugin_options import LifecyclePluginOptions
from waldur_mastermind.marketplace.enums import (
    RESOURCE_SLUG_MAX_LENGTH,
    BillingTypes,
    DiscountAggregations,
    LimitDecreasePolicies,
    LimitPeriods,
    OrderStates,
    OrderTypes,
    RenewalLimitDecreasePolicies,
    RenewalTerms,
    ResourceStates,
    UsageLimitAction,
)
from waldur_mastermind.marketplace.pricing import periods as pricing_periods
from waldur_mastermind.marketplace.resources import lifecycle

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.orders.models import Order
    from waldur_mastermind.marketplace.usage.models import (
        ComponentQuota,
        ComponentUsage,
    )

logger = logging.getLogger(__name__)

# The furthest a lowered prepaid limit moves the paid-up end date when none of
# its components sets a maximum renewal duration: 50 years, the renewal cap.
MAX_STRETCH_MONTHS = 600


class CostEstimateMixin(models.Model):
    """
    Mixin for cost estimation functionality.

    Provides cost estimation with plan-based calculations and policy
    validation. Used for calculating costs based on limits and plans
    with policy compliance checking.
    """

    class Meta:
        abstract = True

    # Cost estimate is computed with respect to limit components
    cost = models.DecimalField(max_digits=22, decimal_places=10, null=True, blank=True)
    plan = models.ForeignKey(on_delete=models.CASCADE, to=Plan, null=True, blank=True)
    limits = models.JSONField(blank=True, default=dict)

    def _get_cost_dates(self):
        """Return (start_date, end_date) for prepaid duration calculation."""
        start_date = getattr(self, "start_date", None) or timezone.localdate()
        end_date = getattr(self, "end_date", None)
        return start_date, end_date

    def _prepaid_duration_months(self):
        """The subscription's length, where whoever created this recorded one.

        A proposal stores it on the request and it travels here with the rest of
        the attributes, which lets the cost be exact before the dates are.
        """
        # getattr, as _get_cost_dates does for start_date: not every model that
        # estimates a cost carries attributes.
        attributes = getattr(self, "attributes", None) or {}
        try:
            months = int(attributes.get("prepaid_duration_months") or 0)
        except (TypeError, ValueError):
            return None
        return months if months > 0 else None

    def init_cost(self):
        if not self.plan:
            return
        start_date, end_date = self._get_cost_dates()
        duration_months = self._prepaid_duration_months()
        if duration_months and not getattr(self, "start_date", None):
            # The term starts when the resource is activated, which is not
            # known yet: the stated length prices it, rather than the span
            # from today, which would add the wait for a scheduled start.
            # Billing counts the calendar months from activation and the
            # creation order then shows what was billed.
            start_date = None
        self.cost = self.plan.get_estimate(
            self.limits, start_date, end_date, duration_months
        )

        # Proactive policy validation for new resources. PolicyException is
        # a DRF ValidationError, so letting it propagate yields HTTP 400
        # from orders.services.place_order and rolls back the transaction.
        if self._should_validate_cost_policies():
            self._validate_project_cost_policies()

    def _should_validate_cost_policies(self):
        """
        Determine if we should proactively validate cost policies.

        Returns True only for NEW Resource instances (not Orders, not updates).
        """

        # Only validate for Resource instances, not Order instances
        if not isinstance(self, Resource):
            return False

        # Only validate for new resources (pk is None before first save)
        if self.pk is not None:
            return False

        # Must have a calculated cost to validate
        if self.cost is None:
            return False

        return True

    def _validate_project_cost_policies(self):
        """
        Emit signal to allow external modules to validate resource creation.

        This prevents the first resource from bypassing cost limits when policy.has_fired=False.
        External modules (e.g., policy) can subscribe to this signal and raise PolicyException.
        """
        # Emit signal with resource and cost information
        # External validators (policy module) can raise PolicyException
        signals.resource_creation_validation.send(
            sender=self.__class__, resource=self, cost=self.cost
        )


class SafeAttributesMixin(models.Model):
    """
    Mixin for safe attribute handling.

    Provides safe attribute functionality excluding secret attributes.
    Used for secure attribute access that filters out sensitive
    information like passwords and credentials.
    """

    class Meta:
        abstract = True

    offering = models.ForeignKey(Offering, related_name="+", on_delete=models.CASCADE)
    attributes = models.JSONField(blank=True, default=dict)

    @property
    def safe_attributes(self) -> dict:
        """
        Get attributes excluding secret attributes, such as username and password.
        """
        secret_attributes = plugins.manager.get_secret_attributes(self.offering.type)
        attributes = self.attributes or {}
        return {
            key: attributes[key]
            for key in attributes.keys()
            if key not in secret_attributes
        }


class ResourceDetailsMixin(
    SafeAttributesMixin,
    CostEstimateMixin,
    core_models.NameMixin,
    core_models.SlugMixin,
    core_models.DescribableMixin,
):
    """
    Mixin combining resource details with cost estimation.

    Provides comprehensive resource details including cost estimation,
    safe attributes, and end date management. Used for resource
    lifecycle management and billing calculations.
    """

    class Meta:
        abstract = True

    end_date = models.DateField(
        null=True,
        blank=True,
        help_text=_(
            "The resource is scheduled for termination on this date, so the day before is the last full day of use."
        ),
    )
    end_date_requested_by = models.ForeignKey[core_models.User](
        on_delete=models.SET_NULL,
        to=core_models.User,
        blank=True,
        null=True,
        related_name="+",
    )
    end_date_updated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("Timestamp of the last end_date change."),
    )


# Upper bound on how far a {counter} slug template will advance its counter while
# searching for a free slug. Bounded so a pathological offering cannot loop forever;
# beyond it we fall back to suffix-based uniqueness.
MAX_SLUG_COUNTER_ATTEMPTS = 10000


# Once its creation order is executing, a site agent may already be naming a
# backend account after the resource slug; ERRED counts too, since the account
# may exist in part. Pending, canceled and rejected orders leave it free.
SLUG_LOCKING_ORDER_STATES = (OrderStates.EXECUTING, OrderStates.DONE, OrderStates.ERRED)


def slug_locked_q():
    """Resources whose slug only staff may still change."""
    return ~Q(backend_id="") | Q(
        order__type=OrderTypes.CREATE, order__state__in=SLUG_LOCKING_ORDER_STATES
    )


def _renewal_line_discount(plan_component, line) -> dict:
    """The volume discount a renewal line will get on the invoice.

    The invoice discounts renewal items on the allocation (billing_discount;
    the extension carries the new limit and the rest of the current term adds
    nothing), so a discount computed per resource is known here: the percent the
    plan component's formula gives for the new limit, on the line's price,
    rounded as the invoice's discount line is. One aggregated over the
    customer's resources depends on what else the month's invoice holds, so it
    is only flagged as deferred, as the order form does for a new order.
    """
    result = {
        "discount_percent": Decimal("0"),
        "discount_total": Decimal("0"),
        "discount_deferred": False,
    }
    formula = (getattr(plan_component, "discount_formula", "") or "").strip()
    if not formula:
        return result
    if plan_component.discount_aggregation != DiscountAggregations.PER_RESOURCE:
        result["discount_deferred"] = True
        return result
    try:
        percent = plan_component.get_discount_percent(line["new_limit"])
    except common_formula.FormulaError:
        # Billing skips a broken formula too, so there is no discount to defer.
        logger.warning(
            "Volume discount formula of plan component %s failed to evaluate on "
            "%s; the renewal is quoted without it.",
            plan_component.pk,
            line["new_limit"],
        )
        return result
    if percent <= 0:
        return result
    result["discount_percent"] = percent
    result["discount_total"] = quantize_price(
        line["unit_price"] * line["quantity"] * percent / 100
    )
    return result


class Resource(
    PermissionMixin,
    ResourceDetailsMixin,
    core_models.UuidMixin,
    core_models.BackendMixin,
    TimeStampedModel,
    core_mixins.ScopeMixin,
    structure_models.StructureLoggableMixin,
    common_mixins.BackendMetadataMixin,
    core_models.ErrorMessageMixin,
    core_models.LastSyncMixin,
):
    """
    Core marketplace resource model representing provisioned services.

    Represents provisioned services with state management, usage tracking,
    and backend integration. Provides comprehensive resource lifecycle
    management including billing, quotas, and access control.

    Core resource is abstract model, marketplace resource is not abstract,
    therefore we don't need to compromise database query efficiency when
    we are getting a list of all resources.

    While migration from ad-hoc resources to marketplace as single entry point is pending,
    the core resource model may continue to be used in plugins and referenced via
    generic foreign key, and marketplace resource is going to be used as consolidated
    model for synchronization with external plugins.

    Eventually it is expected that core resource model is going to be superseded by
    marketplace resource model as a primary mean.
    """

    id: int
    offering_id: int
    children: models.Manager["Resource"]
    quotas: models.Manager["ComponentQuota"]
    usages: models.Manager["ComponentUsage"]
    endpoints: models.Manager["ResourceAccessEndpoint"]
    get_state_display: Callable[[], str]

    class States(ResourceStates):
        pass

    class Permissions:
        customer_path = "project__customer"
        project_path = "project"
        list_permission = PermissionEnum.LIST_RESOURCES
        # Read paths also let through resources granted read-only one by one
        # (a call manager reading what the call allocated).
        read_only_resource_path = "id"

    class Meta:
        app_label = "marketplace"
        ordering = ["created", "id"]
        unique_together = ("content_type", "object_id")
        indexes = [
            Index(fields=["offering", "state"], name="mp_resource_offering_state_idx"),
            Index(fields=["project", "state"], name="mp_resource_project_state_idx"),
        ]

    @property
    def is_usage_based(self) -> bool:
        """Whether this resource bills anything by usage under its plan."""
        return billing_mode.resolve_for_resource(self).is_usage_based

    @property
    def is_limit_based(self) -> bool:
        """Whether this resource bills anything on limits under its plan."""
        return billing_mode.resolve_for_resource(self).is_limit_based

    state = FSMIntegerField(default=States.CREATING, choices=States.CHOICES)
    project = models.ForeignKey(structure_models.Project, on_delete=models.CASCADE)
    parent = models.ForeignKey["Resource"](
        on_delete=models.SET_NULL,
        to="Resource",
        related_name="children",
        null=True,
        blank=True,
    )
    report = models.JSONField(blank=True, null=True)
    options = models.JSONField(blank=True, null=True)
    current_usages = models.JSONField(
        blank=True,
        default=dict,
        help_text="Dictionary mapping component types to their current usage amounts. "
        "For usage-based and limit-based components, it stores the most recent reported amounts or consumed quotas. "
        "Populated by backend synchronization tasks or explicit usage reports.",
    )
    tracker = cast(FieldInstanceTracker, FieldTracker())
    objects: managers.ResourceManager = managers.ResourceManager()
    # Effective ID is used when resource is provisioned through remote Waldur
    effective_id = models.CharField(max_length=255, blank=True)
    downscaled = models.BooleanField(default=False)
    restrict_member_access = models.BooleanField(default=False)
    paused = models.BooleanField(default=False)
    usage_limit_restriction = models.CharField(
        max_length=10,
        blank=True,
        default="",
        choices=UsageLimitAction.FLAG_CHOICES,
        help_text=(
            "Which restriction (paused or downscaled) was automatically applied "
            "because reported usage reached a component limit. Empty when no such "
            "restriction is active. Used so the automatic lift never clears a "
            "restriction that was set for another reason."
        ),
    )
    usage_limit_resumes_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        help_text=(
            "When the spending limits that restrict the resource reset and the "
            "restriction lifts. Empty when no spending limit restricts the "
            "resource, when a limit-based component's limit does too, or while a "
            "reached total limit holds it: a total never resets, so the "
            "restriction lifts only when that limit is raised or cleared."
        ),
    )
    spending_limits = models.JSONField(
        blank=True,
        default=dict,
        help_text=(
            "Spending limits on usage-based components, per calendar period: "
            '{"token_cost": {"day": 20, "month": 300}}. Never billed; reaching '
            "one applies the offering's action_on_usage_limit."
        ),
    )
    paused_by_grace_period = models.BooleanField(
        default=False,
        help_text=(
            "Waldur paused the resource because its project entered the grace "
            "period after its end date. Lets the pause be lifted when the end "
            "date is extended, without lifting a pause set for another reason."
        ),
    )
    last_sync_requested = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "When the periodic reconcile last asked the resource's site agent "
            "to sync it. Separate from last_sync, which only the agent moves, "
            "so that a resource whose agent never confirms does not keep the "
            "others from their turn."
        ),
    )
    flags_changed_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "When paused or downscaled last changed. Tells how long the site "
            "agent has had to apply the change. Empty if it has not changed "
            "since this was first recorded."
        ),
    )
    terminated_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "When the resource was terminated. Unlike end_date, which is the "
            "planned date, this is the moment it happened. It stays set during "
            "a restore and is cleared once the resource is OK again, so check "
            "the state before reading it as the end of a live resource. Empty "
            "if the date is not known."
        ),
    )

    NON_LOGGABLE_FIELDS = (
        "modified",
        "backend_metadata",
        "action",
        "report",
        "action_details",
        "plan",
        "object_id",
        "content_type_id",
        "error_message",
        "error_traceback",
        "current_usages",
        "paused_by_grace_period",
        "terminated_at",
        "flags_changed_at",
    )

    # The flags a site agent applies on the backend, for flags_changed_at.
    BACKEND_FLAGS = ("paused", "downscaled")

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = set(update_fields)
            kwargs["update_fields"] = update_fields
        # Only the fields save() acts on: changed() would compare every
        # tracked field, JSON blobs included, on every save.
        changed = (
            set()
            if self._state.adding
            else {
                field
                for field in ("state", "end_date", *self.BACKEND_FLAGS)
                if self.tracker.has_changed(field)
            }
        )
        if "state" in changed and (update_fields is None or "state" in update_fields):
            self._update_terminated_at(update_fields)
        self._update_flags_changed_at(changed, update_fields)
        end_date_changed = "end_date" in changed
        # One transaction for a save and what it means, when it may mean
        # something: the lifecycle events go out from post_save
        # (resources.lifecycle), and a receiver that cannot follow the change
        # (billing, plan periods) undoes it.
        if lifecycle.may_announce(self, update_fields):
            with transaction.atomic():
                super().save(*args, **kwargs)
        else:
            super().save(*args, **kwargs)
        if end_date_changed:
            Resource.objects.filter(pk=self.pk).update(
                end_date_updated_at=timezone.now()
            )

    def has_open_plan_period(self) -> bool:
        """Whether a plan period of the resource is open: it is in service."""
        return ResourcePlanPeriod.objects.filter(resource=self, end=None).exists()

    def _update_flags_changed_at(self, changed, update_fields: set[str] | None):
        if not any(
            flag in changed and (update_fields is None or flag in update_fields)
            for flag in self.BACKEND_FLAGS
        ):
            return
        self.flags_changed_at = timezone.now()
        if update_fields is not None:
            update_fields.add("flags_changed_at")

    def _update_terminated_at(self, update_fields: set[str] | None):
        # Done here because the transition is not the only way in:
        # marketplace_remote assigns the state directly.
        if self.state == self.States.OK:
            # Only reaching OK means it came back. A restore in progress may be
            # refused, or fail, and either leaves it as dead as it was.
            terminated_at = None
        elif self.state == self.States.TERMINATED and not self._was_already_dead():
            terminated_at = timezone.now()
        else:
            return

        if terminated_at != self.terminated_at:
            self.terminated_at = terminated_at
            if update_fields is not None:
                update_fields.add("terminated_at")

    def _was_already_dead(self):
        # Coming out of a restore that did not work is not the end of the
        # resource, which ended at a date that may not be known here.
        if self.tracker.previous("state") not in (
            self.States.CREATING,
            self.States.ERRED,
            # Retrying an old Terminate order passes through here too.
            self.States.TERMINATING,
        ):
            return False
        latest_order = self.order_set.order_by("-created").first()
        if self.terminated_at:
            # Only a newer order that ran ends it again: an erred resource does
            # not pass through TERMINATING. An older one is what the date came
            # from. It may still be EXECUTING, as processors save the resource
            # before completing it.
            return not (
                latest_order
                and latest_order.type == OrderTypes.TERMINATE
                and latest_order.state in (OrderStates.EXECUTING, OrderStates.DONE)
                and latest_order.created > self.terminated_at
            )
        return bool(
            latest_order
            and latest_order.type == OrderTypes.RESTORE
            and latest_order.state != OrderStates.DONE
        )

    def generate_slug(self):
        options = (
            LifecyclePluginOptions.of(self.offering)
            if self.offering_id
            else LifecyclePluginOptions()
        )
        if options.resource_slug_template:
            return self._generate_template_slug(options.resource_slug_template)
        if options.resource_slug_max_length:
            return self._generate_name_slug(options.resource_slug_max_length)
        return super().generate_slug()

    def _generate_name_slug(self, max_length):
        try:
            max_length = int(max_length)
        except (TypeError, ValueError):
            return super().generate_slug()
        max_length = max(1, min(max_length, RESOURCE_SLUG_MAX_LENGTH))
        base_slug = core_models.clean_slug_hyphens(
            slugify(self.name)[:max_length]
        ).strip("-")
        if not base_slug:
            return super().generate_slug()
        return self._ensure_slug_unique(base_slug)

    def _generate_template_slug(self, template):
        context = self._get_slug_context()

        # Templates that embed a {counter}/{counter_padded} get their counter
        # advanced until the rendered slug is unique. This keeps a single, clean
        # counter (e.g. ``proj-32``) instead of letting _ensure_slug_unique append
        # a second one (``proj-2-31``) when the count-based starting counter lands
        # on a slug that already exists (e.g. after resource churn). For non-counter
        # templates there is no counter to advance, so we fall back to the
        # suffix-based uniqueness used elsewhere.
        if "{counter}" in template or "{counter_padded}" in template:
            return self._generate_counter_template_slug(template, context)

        try:
            raw_slug = template.format(**context)
        except (KeyError, ValueError) as e:
            logger.error(
                "Failed to format resource slug template '%s' for offering %s: %s. "
                "Falling back to default slug generation.",
                template,
                self.offering_id,
                e,
            )
            return super().generate_slug()

        base_slug = self._clean_template_slug(raw_slug)
        if not base_slug:
            return super().generate_slug()
        return self._ensure_slug_unique(base_slug)

    def _generate_counter_template_slug(self, template, context):
        counter = self._calculate_slug_counter()
        last_slug = ""
        for _attempt in range(MAX_SLUG_COUNTER_ATTEMPTS):
            local_context = dict(context)
            local_context["counter"] = str(counter)
            local_context["counter_padded"] = f"{counter:03d}"
            try:
                raw_slug = template.format(**local_context)
            except (KeyError, ValueError) as e:
                logger.error(
                    "Failed to format resource slug template '%s' for offering %s: %s. "
                    "Falling back to default slug generation.",
                    template,
                    self.offering_id,
                    e,
                )
                return super().generate_slug()
            base_slug = self._clean_template_slug(raw_slug)
            if not base_slug:
                return super().generate_slug()
            if (
                not Resource.objects.filter(slug=base_slug)
                .exclude(pk=self.pk if self.pk else None)
                .exists()
            ):
                return base_slug
            last_slug = base_slug
            counter += 1
        # Exhausted the counter window — fall back to suffix-based uniqueness so a
        # slug is still produced (degenerate templates with no {counter} variation).
        return self._ensure_slug_unique(last_slug)

    def _clean_template_slug(self, raw_slug):
        return core_models.clean_slug_hyphens(slugify(raw_slug))[
            :RESOURCE_SLUG_MAX_LENGTH
        ].strip("-")

    def _get_slug_context(self):
        now = timezone.now()
        counter = self._calculate_slug_counter()
        return {
            "customer_slug": self.project.customer.slug if self.project_id else "",
            "project_slug": self.project.slug if self.project_id else "",
            "project_name": slugify(self.project.name) if self.project_id else "",
            "offering_slug": self.offering.slug if self.offering_id else "",
            "year": now.strftime("%Y"),
            "month": now.strftime("%m"),
            "counter": str(counter),
            "counter_padded": f"{counter:03d}",
        }

    def _calculate_slug_counter(self):
        existing_count = (
            Resource.objects.filter(project=self.project, offering=self.offering)
            .exclude(pk=self.pk if self.pk else None)
            .count()
        )
        return existing_count + 1

    def _ensure_slug_unique(self, base_slug):
        return core_models.ensure_unique_slug(base_slug, Resource)

    @property
    def customer(self) -> structure_models.Customer:
        return self.project.customer

    @transition(
        field=state,
        source=[States.ERRED, States.CREATING, States.UPDATING, States.TERMINATING],
        target=States.OK,
    )
    def set_state_ok(self):
        pass

    @transition(
        field=state,
        source=[States.TERMINATED, States.ERRED],
        target=States.CREATING,
    )
    def set_state_creating(self):
        pass

    @transition(field=state, source="*", target=States.ERRED)
    def set_state_erred(self):
        pass

    @transition(field=state, source="*", target=States.UPDATING)
    def set_state_updating(self):
        pass

    @transition(field=state, source="*", target=States.TERMINATING)
    def set_state_terminating(self):
        pass

    @transition(field=state, source="*", target=States.TERMINATED)
    def set_state_terminated(self):
        pass

    @property
    def backend_uuid(self) -> str | None:
        if self.scope:
            return self.scope.uuid

    @property
    def backend_type(self) -> str | None:
        if self.scope:
            scope_type = self.scope.get_scope_type()
            return scope_type if scope_type else "Marketplace.Resource"

    def get_log_fields(self):
        return (
            "uuid",
            "name",
            "project",
            "offering",
            "created",
            "modified",
            "attributes",
            "cost",
            "plan",
            "limits",
            "get_state_display",
            "backend_metadata",
            "backend_uuid",
            "backend_type",
            "backend_id",
            "effective_id",
            "slug",
        )

    @classmethod
    def get_scope_type(cls):
        return "Marketplace.Resource"

    @classmethod
    def get_url_name(cls):
        return "marketplace-resource"

    def get_homeport_link(self) -> str:
        return core_utils.format_homeport_link(
            "resource-details/{resource_uuid}/",
            resource_uuid=self.uuid.hex,
        )

    @property
    def is_expired(self) -> bool:
        if not self.end_date:
            return False
        return self.end_date <= timezone.localdate()

    def project_grace_days(self) -> int:
        """Days added to the project end date for this resource's offering."""
        configured = self.offering.configured_grace_period_days()
        if configured is None:
            project = self.project
            return project.get_grace_period_days() if project is not None else 0
        return configured

    def resource_grace_days(self) -> int:
        """Days added to this resource's own end date.

        Unset stays 0: a resource end date is a hard stop unless the offering
        names a length.
        """
        configured = self.offering.configured_grace_period_days()
        return 0 if configured is None else configured

    def project_effective_end(self) -> datetime.date | None:
        """When the project clock terminates this resource. None without a project end date."""
        project = self.project
        if project is None or not project.end_date:
            return None
        return project.end_date + datetime.timedelta(days=self.project_grace_days())

    def resource_effective_end(self) -> datetime.date | None:
        """When this resource's own end date terminates it. None without one."""
        if not self.end_date:
            return None
        return self.end_date + datetime.timedelta(days=self.resource_grace_days())

    @staticmethod
    def _grace_window_is_open(raw, days: int, today) -> bool:
        """True on the days after ``raw`` up to and including ``raw + days``."""
        if not raw or days <= 0:
            return False
        return raw < today <= raw + datetime.timedelta(days=days)

    @property
    def effective_end_date(self) -> datetime.date | None:
        """The date this resource is scheduled to terminate.

        The earliest of its own end date and the project end date, each plus
        the grace length the offering resolves. Unset offering grace keeps a
        resource end date as a hard stop and inherits the project grace.
        ``grace_period_days`` 0, and the legacy ``disable_grace_period``, use
        the raw project end date.

        A child resource whose parent offering (rather than its own) sets the
        length terminates with its parent; that edge case is not reflected
        here.
        """
        candidates = [
            day
            for day in (self.resource_effective_end(), self.project_effective_end())
            if day is not None
        ]
        return min(candidates) if candidates else None

    def is_in_grace_period_on(self, today) -> bool:
        """Whether this resource is in its grace window on ``today``.

        Past a raw end date, on or before the effective end. A resource end
        date that terminates sooner closes the window. ``today`` is the date
        the caller is working from, so a daily task uses one date for the
        window and for termination.
        """
        project = self.project
        project_open = self._grace_window_is_open(
            project.end_date if project is not None else None,
            self.project_grace_days(),
            today,
        )
        resource_open = self._grace_window_is_open(
            self.end_date, self.resource_grace_days(), today
        )
        if not (project_open or resource_open):
            return False
        effective = self.effective_end_date
        return bool(effective and today <= effective)

    @property
    def is_in_grace_period(self) -> bool:
        """True while this resource is past a raw end date and still inside the
        grace window its offering resolves. Independent of ``paused``.

        Matches ``Project.is_in_grace_period`` when the offering does not set a
        length. A resource end date that terminates sooner closes the window.
        """
        return self.is_in_grace_period_on(timezone.localdate())

    @property
    def grace_period_end_date(self) -> datetime.date | None:
        """The last day of this resource's grace window, or None when it has none.

        This is the termination date when a positive length pushes it past a raw
        end date. A hard stop, including an explicit 0, has no such day.
        """
        effective = self.effective_end_date
        if effective is None:
            return None
        project = self.project
        project_extends = (
            project is not None
            and project.end_date
            and self.project_grace_days() > 0
            and project.end_date < effective
        )
        resource_extends = (
            self.end_date
            and self.resource_grace_days() > 0
            and self.end_date < effective
        )
        if project_extends or resource_extends:
            return effective
        return None

    def __str__(self):
        if self.name:
            return f"{self.name} ({self.offering.name})"
        if self.scope:
            return f"{self.name} ({self.content_type} / {self.object_id})"

        return f"{self.uuid} ({self.offering.name})"

    # List views load these orders for a whole page at once, as
    # ``prefetched_create_orders`` and ``prefetched_pending_orders`` (see
    # ``ResourceSerializer.eager_load``); both keep the default Order ordering,
    # so their first element is what ``.first()`` would return.

    @property
    def creation_order(self) -> "Order | None":
        prefetched = getattr(self, "prefetched_create_orders", None)
        if prefetched is not None:
            return prefetched[0] if prefetched else None
        return self.order_set.filter(type=OrderTypes.CREATE).first()

    @property
    def order_in_progress(self) -> "Order | None":
        prefetched = getattr(self, "prefetched_pending_orders", None)
        if prefetched is not None:
            return prefetched[0] if prefetched else None
        return self.order_set.filter(state__in=OrderStates.PENDING_STATES).first()

    def get_prepaid_balance(
        self, offering_component: "OfferingComponent", excluded_ids: list | None = None
    ) -> int:
        """
        Calculates the comprehensive remaining prepaid balance for a component.

        This method uses a consistent SUBSCRIPTION-BASED logic for all periodic limits,
        meaning periods are calculated relative to the resource's creation date.

        The behavior for each period is as follows:
        - MONTH: Usage is summed for the current subscription month (e.g., from the
                 15th of one month to the 14th of the next).
        - QUARTERLY: Usage is summed for the current 3-month subscription quarter.
        - ANNUAL: Usage is summed for the current 12-month subscription year.
        - TOTAL: Usage is summed over the entire lifetime of the resource.

        Args:
            offering_component (OfferingComponent): The component object to check.
            excluded_ids (list, optional): A list of ComponentUsage primary keys
                                            to exclude from the sum. This is crucial
                                            for getting the balance *before* an update.

        Returns:
            int: The remaining non-negative prepaid quota. Overage is represented
                 as a balance of 0.
        """
        # 1. Get the initial quota purchased by the customer for the period.
        initial_quota = self.limits.get(offering_component.type, 0)
        if not isinstance(initial_quota, int | float) or initial_quota <= 0:
            return 0

        # 2. Determine the time window for summing up usage based on the limit period.
        now = timezone.now()
        period_start, period_end = None, None
        limit_period = offering_component.limit_period

        # Calculate the time delta from creation to now for all periodic calculations.
        delta = relativedelta(now, self.created)
        total_months_passed = delta.years * 12 + delta.months

        if limit_period == LimitPeriods.MONTH:
            # SUBSCRIPTION-BASED MONTH: The period is relative to the creation day.
            period_start = self.created + relativedelta(months=total_months_passed)
            period_end = (
                period_start + relativedelta(months=1) - relativedelta(microseconds=1)
            )

        elif limit_period == LimitPeriods.QUARTERLY:
            # SUBSCRIPTION-BASED QUARTER: A 3-month period relative to creation.
            num_quarters_passed = total_months_passed // 3
            months_to_add = num_quarters_passed * 3
            period_start = self.created + relativedelta(months=months_to_add)
            period_end = (
                period_start + relativedelta(months=3) - relativedelta(microseconds=1)
            )

        elif limit_period == LimitPeriods.ANNUAL:
            # SUBSCRIPTION-BASED YEAR: A 12-month period relative to creation.
            num_years_passed = total_months_passed // 12
            period_start = self.created + relativedelta(years=num_years_passed)
            period_end = (
                period_start + relativedelta(years=1) - relativedelta(microseconds=1)
            )

        elif limit_period == LimitPeriods.TOTAL:
            # SUBSCRIPTION-BASED LIFETIME: The entire resource duration.
            period_start = self.created
            period_end = self.end_date or now

        else:
            # If limit_period is not set or invalid, there is no balance.
            return 0

        # 3. Sum the total usage reported for this component within the calculated time window.
        usage_query = self.usages.filter(
            component=offering_component,
            date__gte=period_start,
            date__lte=period_end,
        )

        if excluded_ids:
            usage_query = usage_query.exclude(pk__in=excluded_ids)

        usage_aggregation = usage_query.aggregate(total_usage=Sum("usage"))
        total_usage = usage_aggregation.get("total_usage") or 0

        # 4. Calculate the final balance and ensure it's not negative.
        balance = initial_quota - total_usage

        return max(0, int(balance))

    def _prepaid_quote_components(
        self, new_limits: dict | None, current_limits: dict | None = None
    ) -> tuple[list[dict], dict]:
        """The prepaid components of the resource's plan, each with its current
        and new limit in billed units and its unit price, for a quote; and the
        plan components by type. The current limits default to the resource's."""
        components = []
        plan_components = {}
        if self.plan:
            if current_limits is None:
                current_limits = self.limits or {}
            # A component left out of the new limits keeps its limit: read as 0
            # it would look like a lowered limit and stretch the paid-up period.
            final_limits = {**current_limits, **(new_limits or {})}
            plan_components = {
                pc.component.type: pc
                for pc in self.plan.components.all()
                if pc.component is not None
            }
            factors = self.offering.component_factors
            resolved = billing_mode.resolve_plan(self.plan)
            for key, component in self.offering.get_limit_components(self.plan).items():
                effective = resolved.get(key)
                if not (effective.is_prepaid if effective else component.is_prepaid):
                    continue
                plan_component = plan_components.get(key)
                if plan_component is None:
                    continue
                factor = Decimal(str(factors.get(key, 1)))
                components.append(
                    {
                        "component_type": key,
                        "component_name": component.name,
                        "current_limit": Decimal(str(current_limits.get(key, 0)))
                        / factor,
                        "new_limit": Decimal(str(final_limits.get(key, 0))) / factor,
                        "unit_price": plan_component.price,
                        "plan_component": plan_component,
                        "max_renewal_duration": component.max_renewal_duration,
                        "measured_unit": (
                            effective.measured_unit
                            if effective
                            else component.measured_unit
                        )
                        or "",
                    }
                )
        return components, plan_components

    @staticmethod
    def get_stretched_end_date(components, today, current_end_date):
        """The end date of the paid-up term once its value is spread over lower
        limits, or ``current_end_date`` when nothing stretches.

        Counted by the day, unlike a charge: a stretch converts value already
        paid, so a rounded month would either give unpaid time away or take
        paid time back. The paid-up term ends ceil(days left x value paid per
        month / new monthly cost) days from ``today``. The value is summed over
        the prepaid components, because the resource has one end date for all
        of them. The term moves out at most by the shortest maximum renewal
        duration of the components (``MAX_STRETCH_MONTHS`` when none is set).
        A raise in the same change, a term already over or lowering to nothing
        stretches nothing; the end date never moves earlier.
        """
        remaining_days = (current_end_date - today).days
        if remaining_days <= 0:
            return current_end_date
        if any(c["new_limit"] > c["current_limit"] for c in components):
            return current_end_date
        value_left = sum(
            (c["current_limit"] * c["unit_price"] for c in components), Decimal(0)
        )
        new_cost = sum(
            (c["new_limit"] * c["unit_price"] for c in components), Decimal(0)
        )
        if new_cost <= 0 or value_left <= new_cost:
            return current_end_date
        cap_months = min(
            (
                c["max_renewal_duration"]
                for c in components
                if c.get("max_renewal_duration")
            ),
            default=MAX_STRETCH_MONTHS,
        )
        cap_days = (
            current_end_date + relativedelta(months=cap_months) - current_end_date
        ).days
        # Capped before converting, so an extreme ratio cannot overflow a date.
        extra_days = min(
            (remaining_days * value_left / new_cost).to_integral_value(
                rounding=ROUND_CEILING
            )
            - remaining_days,
            Decimal(cap_days),
        )
        return current_end_date + datetime.timedelta(days=int(extra_days))

    def get_renewal_quote(
        self, extension_months: int, new_limits: dict | None = None
    ) -> dict:
        """
        The terms and priced lines of a prepaid renewal.

        A raised limit applies as soon as the renewal completes, so the rise is
        charged for what is left of the current term in calendar months, as a
        plain limit change is: the monthly price x the months from today to the
        current end date, a partial month as the fraction of its own days
        (``core_utils.calendar_months``). Billing prices that line again on the
        day the renewal completes. The extension is charged in whole months at
        the new limits, from the current end date to the new one.

        A renewal that only lowers limits gets no credit for the prepaid current
        term. If the offering's ``renewal_limit_decrease_policy`` is
        ``stretch_paid_term``, what is left of it is spread over the lower
        limits instead, so the paid-up period lasts longer
        (``get_stretched_end_date``), and the extension starts there.

        Returns ``lines`` (one per prepaid component and term, each with the total
        its invoice item comes to), ``current_end_date``, ``paid_up_end_date``
        (where the extension starts) and ``new_end_date``.
        """
        # Count from the local date, as the end-date sweeps do: a resource whose
        # end date has passed has no current term left and is extended from today.
        today = timezone.localdate()
        current_end_date = max(self.end_date or today, today)
        remaining_days = (current_end_date - today).days
        remaining_months = core_utils.calendar_months(today, current_end_date)

        components, plan_components = self._prepaid_quote_components(new_limits)

        stretches = (
            LifecyclePluginOptions.of(self.offering).renewal_limit_decrease_policy
            == RenewalLimitDecreasePolicies.STRETCH_PAID_TERM
        )
        paid_up_end_date = (
            self.get_stretched_end_date(components, today, current_end_date)
            if stretches
            else current_end_date
        )
        new_end_date = paid_up_end_date + relativedelta(months=extension_months)

        lines = []
        for c in components:
            increase = c["new_limit"] - c["current_limit"]
            if increase > 0 and remaining_days > 0:
                lines.append(
                    {
                        **c,
                        "term": RenewalTerms.CURRENT,
                        "start": today,
                        "end": current_end_date,
                        "days": remaining_days,
                        "months_exact": remaining_months,
                        "quantity": pricing_periods.term_quantity(
                            increase, remaining_months
                        ),
                    }
                )
            lines.append(
                {
                    **c,
                    "term": RenewalTerms.EXTENSION,
                    "start": paid_up_end_date,
                    "end": new_end_date,
                    "days": None,
                    "months_exact": Decimal(extension_months),
                    "quantity": c["new_limit"] * extension_months,
                }
            )

        # The quantity is stored on the invoice item to PRICE_DECIMAL_PLACES, and
        # the item's price is rounded up to the cent, so the line is too.
        precision = Decimal(1).scaleb(-common_mixins.PRICE_DECIMAL_PLACES)
        for line in lines:
            line["quantity"] = line["quantity"].quantize(precision)
            line["total"] = quantize_price(line["unit_price"] * line["quantity"])
            line.update(
                _renewal_line_discount(
                    plan_components.get(line["component_type"]), line
                )
            )
        return {
            "lines": lines,
            "discount_total": sum(
                (line["discount_total"] for line in lines), Decimal("0")
            ),
            "current_end_date": current_end_date,
            "paid_up_end_date": paid_up_end_date,
            "new_end_date": new_end_date,
        }

    def price_current_term(
        self, replaced_limits: dict, term_end, today, unit_prices=None
    ) -> list[dict]:
        """The rest-of-term lines of a renewal as it is applied: each prepaid
        component raised from ``replaced_limits``, the limits the renewal's
        save replaces, to the resource's limits now, for the calendar months
        from ``today`` to ``term_end``, the end date before the renewal moved
        it. Priced and discounted as ``get_renewal_quote`` prices them, so a
        limit changed between the quote and the renewal is neither charged
        twice nor given back for free. ``unit_prices`` (by component type)
        replace the plan's prices: the renewal is charged at those it was
        quoted at."""
        if not term_end or term_end <= today:
            return []
        components, plan_components = self._prepaid_quote_components(
            self.limits, current_limits=replaced_limits
        )
        months = core_utils.calendar_months(today, term_end)
        lines = []
        for c in components:
            increase = c["new_limit"] - c["current_limit"]
            if increase <= 0:
                continue
            price = (unit_prices or {}).get(c["component_type"])
            line = {
                **c,
                "unit_price": Decimal(str(price))
                if price is not None
                else c["unit_price"],
                "term": RenewalTerms.CURRENT,
                "start": today,
                "end": term_end,
                "days": (term_end - today).days,
                "months_exact": months,
                "quantity": pricing_periods.term_quantity(increase, months),
            }
            line["total"] = quantize_price(line["unit_price"] * line["quantity"])
            line.update(
                _renewal_line_discount(plan_components.get(c["component_type"]), line)
            )
            lines.append(line)
        return lines

    def get_renewal_lines(
        self, extension_months: int, new_limits: dict | None = None
    ) -> list[dict]:
        """The priced lines of ``get_renewal_quote``."""
        return self.get_renewal_quote(extension_months, new_limits)["lines"]

    def get_renewal_cost(
        self, extension_months: int, new_limits: dict | None = None
    ) -> Decimal:
        """The total of ``get_renewal_lines`` less their volume discounts: what a
        prepaid renewal is charged."""
        return sum(
            (
                line["total"] - line["discount_total"]
                for line in self.get_renewal_lines(extension_months, new_limits)
            ),
            Decimal("0.0"),
        )

    def get_limit_change_quote(self, new_limits: dict) -> dict:
        """
        The priced lines of a prepaid limit change outside a renewal: what
        ``MarketplaceBillingService`` invoices when the new limits are saved.

        Each prepaid component whose limit changes is charged, or for a lower
        limit credited, in calendar months: the difference x the monthly price
        x the months from today to the end date, a partial month as the
        fraction of its own days (``core_utils.calendar_months``), as the
        purchase is. A resource with no end date, or one that has passed, has
        no term left and gets no lines. The volume
        discount is the plan component's percent for the larger of the two
        limits -- the allocation the invoice discounts the line on.

        If staff set the offering's ``limit_decrease_policy`` to
        ``stretch_paid_term``, a lowered limit is not credited: when nothing is
        raised in the same change, the end date moves out instead
        (``get_stretched_end_date``).

        Returns ``lines`` (with ``days``, ``months_exact``, ``quantity``,
        ``total`` and the discount, a credit negative), ``remaining_days``,
        ``remaining_months_exact``, ``remaining_months`` (whole months, a
        partial one counted as whole, kept for older clients), ``end_date``,
        ``new_end_date`` and ``total``.
        """
        return self.price_limit_change(
            self._prepaid_quote_components(new_limits), timezone.localdate()
        )

    def price_limit_change(
        self, quote_components, today, end_date=None, stretch=True
    ) -> dict:
        """``get_limit_change_quote`` for components already resolved, so that
        billing, which knows the limits a save replaced, prices it the same.
        ``end_date`` replaces the resource's as the end of the term priced;
        with ``stretch`` false a lowered limit is credited whatever the
        offering's policy, for a term whose end date cannot move.

        A credit's discount is the percent the latest prepaid charge of the
        component got on the invoice, so a lowered limit is given back at what
        was paid for it."""
        components, plan_components = quote_components
        end_date = end_date or self.end_date
        remaining_days = (end_date - today).days if end_date and end_date > today else 0
        months_exact = core_utils.calendar_months(today, end_date)
        # Whole months, a partial one counted as whole: kept for older clients.
        remaining_months = (
            core_utils.calculate_duration_months(today, end_date)
            if remaining_days
            else 0
        )
        stretches = (
            stretch
            and LifecyclePluginOptions.of(self.offering).limit_decrease_policy
            == LimitDecreasePolicies.STRETCH_PAID_TERM
        )
        new_end_date = (
            self.get_stretched_end_date(components, today, end_date)
            if stretches and end_date
            else end_date
        )

        lines = []
        for c in components:
            difference = c["new_limit"] - c["current_limit"]
            if not difference or not remaining_days:
                continue
            if difference < 0 and stretches:
                # Carried over into the end date, or forfeited with a raise.
                continue
            line = {
                **c,
                "period_start": today,
                "period_end": end_date,
                "months": remaining_months,
                "days": remaining_days,
                "months_exact": months_exact,
                "quantity": pricing_periods.term_quantity(difference, months_exact),
            }
            # Priced on the absolute amount and signed afterwards, so a credit is
            # rounded the way the invoice rounds its negative item.
            sign = 1 if difference > 0 else -1
            line["total"] = sign * quantize_price(
                c["unit_price"] * abs(line["quantity"])
            )
            if difference > 0:
                # The new allocation's tier, as the invoice discounts it.
                discount = _renewal_line_discount(
                    plan_components.get(c["component_type"]), line
                )
            else:
                # Given back at the discount the capacity was charged at -- what
                # the invoice records, not today's formula or tier.
                percent = marketplace_hooks.get_charged_discount_percent(
                    self, c["plan_component"]
                )
                # Rounded from the unrounded price, as the invoice's discount
                # line is (billing_discount._discount_line), not from the total.
                discount = {
                    "discount_percent": percent,
                    "discount_total": -quantize_price(
                        abs(c["unit_price"] * line["quantity"]) * percent / 100
                    )
                    if percent > 0
                    else Decimal("0"),
                    "discount_deferred": False,
                }
            line.update(discount)
            lines.append(line)

        return {
            "lines": lines,
            "remaining_months": remaining_months,
            "remaining_days": remaining_days,
            "remaining_months_exact": months_exact,
            "end_date": end_date,
            "new_end_date": new_end_date,
            "discount_total": sum(
                (line["discount_total"] for line in lines), Decimal("0")
            ),
            "total": sum(
                (line["total"] - line["discount_total"] for line in lines),
                Decimal("0"),
            ),
        }

    def get_renewal_estimate(
        self, extension_months: int, new_limits: dict | None = None
    ) -> dict:
        """
        Returns a detailed cost breakdown for renewal including prepaid
        subscription components and limit-based component changes.
        """
        components = []
        subscription_total = Decimal("0.0")
        limit_change_total = Decimal("0.0")
        final_limits = {**(self.limits or {}), **(new_limits or {})}

        quote = self.get_renewal_quote(extension_months, new_limits)
        today = timezone.localdate()
        new_end_date = quote["new_end_date"]
        remaining_days = (new_end_date - today).days

        if self.plan:
            # The plan's billing mode can make a builtin component prepaid or
            # limit-based regardless of what is stored on the component, so the
            # two loops below select on the resolved values rather than filtering
            # in SQL.
            resolved = billing_mode.resolve_plan(self.plan)

            # 1. Subscription items (prepaid components), priced exactly as the
            # renewal order is: the rest of the current term for a raised limit,
            # then the extension.
            for line in quote["lines"]:
                if line["term"] == RenewalTerms.CURRENT:
                    period_description = (
                        f"{line['days']} days to {line['end'].isoformat()}"
                    )
                else:
                    period_description = f"{extension_months} months"
                components.append(
                    {
                        "component_type": line["component_type"],
                        "component_name": line["component_name"],
                        "billing_type": "prepaid",
                        "billing_period": None,
                        "term": line["term"],
                        "current_limit": line["current_limit"],
                        "new_limit": line["new_limit"],
                        "unit_price": line["unit_price"],
                        "measured_unit": line["measured_unit"],
                        "period_description": period_description,
                        "period_start": line["start"],
                        "period_end": line["end"],
                        "days": line["days"],
                        "months_exact": line["months_exact"],
                        "quantity": line["quantity"],
                        "total": line["total"],
                        "discount_percent": line["discount_percent"],
                        "discount_total": line["discount_total"],
                        "discount_deferred": line["discount_deferred"],
                    }
                )
                subscription_total += line["total"]

            # 2. Limit change items (billing_type='limit', where new_limit > current_limit)
            for plan_component in self.plan.components.all():
                component = plan_component.component
                if not component:
                    continue
                effective = resolved.get(component.type)
                billing_type = (
                    effective.billing_type if effective else component.billing_type
                )
                is_prepaid = effective.is_prepaid if effective else component.is_prepaid
                if billing_type != BillingTypes.LIMIT or is_prepaid:
                    continue

                current_limit = self.limits.get(component.type, 0)
                new_limit = final_limits.get(component.type, 0)
                delta = new_limit - current_limit

                if delta <= 0:
                    continue

                # Skip components with no periodic billing. The plan's mode can
                # impose a period of its own, and the invoice reads it through
                # the resolver, so the estimate has to as well or it quotes a
                # different period than it charges.
                limit_period = (
                    effective.limit_period if effective else component.limit_period
                )
                if not limit_period or limit_period == LimitPeriods.TOTAL:
                    continue

                billing_period_days = {
                    LimitPeriods.MONTH: 30,
                    LimitPeriods.QUARTERLY: 91,
                    LimitPeriods.ANNUAL: 365,
                }.get(limit_period)

                if not billing_period_days:
                    continue

                total = (
                    plan_component.price * delta * remaining_days / billing_period_days
                )

                period_label = {
                    LimitPeriods.MONTH: "mo",
                    LimitPeriods.QUARTERLY: "qtr",
                    LimitPeriods.ANNUAL: "yr",
                }.get(limit_period, limit_period)

                components.append(
                    {
                        "component_type": component.type,
                        "component_name": component.name,
                        "billing_type": "limit",
                        "billing_period": limit_period,
                        "term": None,
                        "current_limit": current_limit,
                        "new_limit": new_limit,
                        "unit_price": plan_component.price,
                        "measured_unit": component.measured_unit or "",
                        "period_description": f"{remaining_days}d / {billing_period_days}d ({period_label})",
                        "period_start": None,
                        "period_end": None,
                        "days": None,
                        "months_exact": None,
                        "quantity": None,
                        "total": total,
                        "discount_percent": Decimal("0"),
                        "discount_total": Decimal("0"),
                        "discount_deferred": False,
                    }
                )
                limit_change_total += total

        return {
            "components": components,
            "subscription_total": subscription_total,
            "limit_change_total": limit_change_total,
            "discount_total": quote["discount_total"],
            # Whether a volume discount may still apply on the invoice that the
            # estimate cannot price: one aggregated over the customer's resources.
            "discount_deferred": any(
                line["discount_deferred"] for line in quote["lines"]
            ),
            "total": subscription_total + limit_change_total - quote["discount_total"],
            "remaining_days": remaining_days,
            "paid_up_end_date": quote["paid_up_end_date"],
            "new_end_date": new_end_date,
        }


class ResourcePlanPeriod(TimeStampedModel, TimeFramedModel, core_models.UuidMixin):
    """
    Time-framed billing plan tracking for resources.

    Tracks billing plans for specific timeframes during resource lifecycle.
    Allows for plan changes over time and maintains historical billing
    information for accurate cost calculation.
    """

    """
    This model allows to track billing plan for timeframes during resource lifecycle.
    """

    components: models.Manager["ComponentUsage"]

    resource = models.ForeignKey(
        on_delete=models.CASCADE, to=Resource, related_name="+"
    )
    plan = models.ForeignKey(on_delete=models.CASCADE, to=Plan)

    def __str__(self):
        return str(self.resource.name)

    @property
    def current_components(self):
        now = timezone.now()
        return self.components.filter(billing_period=core_utils.month_start(now))

    class Meta:
        app_label = "marketplace"


class ResourceAccessEndpoint(core_models.UuidMixin, core_models.NameMixin):
    """
    Access endpoints for resources.

    Provides access endpoint functionality for resources with URL management.
    Used for defining access points and integration endpoints for resources.
    """

    url = core_fields.BackendURLField()
    resource = models.ForeignKey(
        on_delete=models.CASCADE, to=Resource, related_name="endpoints"
    )

    class Meta:
        app_label = "marketplace"


class ResourceLimitChangeRequest(
    core_models.UuidMixin, core_mixins.ReviewMixin, LoggableMixin
):
    """
    Request from project member (without UPDATE_RESOURCE_LIMITS) to change resource limits.
    Organization owners can approve or reject.
    """

    class Meta:
        app_label = "marketplace"
        ordering = ["created", "id"]
        verbose_name = _("Resource limit change request")
        verbose_name_plural = _("Resource limit change requests")
        constraints = [
            models.UniqueConstraint(
                fields=["resource", "created_by"],
                condition=models.Q(state=ReviewStates.PENDING),
                name="unique_pending_limit_change_request_per_resource_and_user",
            )
        ]

    class Permissions:
        customer_path = "resource__project__customer"
        project_path = "resource__project"

    tracker = cast(FieldInstanceTracker, FieldTracker())
    resource = models.ForeignKey(
        Resource,
        on_delete=models.CASCADE,
        related_name="limit_change_requests",
    )
    requested_limits = models.JSONField()
    created_by = models.ForeignKey(
        "core.User",
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
    )

    def get_log_fields(self):
        return ("uuid", "state")

    def __str__(self):
        return f"Limit change request for {self.resource} ({self.get_state_display()})"


class ResourceEndDateChangeRequest(
    core_models.UuidMixin, core_mixins.ReviewMixin, LoggableMixin
):
    """
    Request from a project member who may not change the resource end date
    themselves. Users holding that permission approve or reject it, and approval
    writes the date onto the resource — no order is involved.

    The decision does not have to be taken inside Waldur: the request is
    published as an observable event and carries a ``backend_id``, so an
    external approval system can pick it up, record its own identifier, and call
    approve or reject when its verdict is known.
    """

    class Meta:
        app_label = "marketplace"
        ordering = ["created", "id"]
        verbose_name = _("Resource end date change request")
        verbose_name_plural = _("Resource end date change requests")
        constraints = [
            models.UniqueConstraint(
                fields=["resource", "created_by"],
                condition=models.Q(state=ReviewStates.PENDING),
                name="unique_pending_end_date_request_per_resource_and_user",
            )
        ]

    class Permissions:
        customer_path = "resource__project__customer"
        project_path = "resource__project"

    tracker = cast(FieldInstanceTracker, FieldTracker())
    resource = models.ForeignKey(
        Resource,
        on_delete=models.CASCADE,
        related_name="end_date_change_requests",
    )
    requested_end_date = models.DateField(
        help_text=_("The requested new end date for the resource"),
    )
    created_by = models.ForeignKey(
        "core.User",
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
    )
    comment = models.TextField(
        blank=True,
        null=True,
        help_text=_("Optional comment from the requester"),
    )
    backend_id = models.CharField(
        max_length=255,
        blank=True,
        help_text=_(
            "Identifier of this request in an external approval system. Empty "
            "means it has not been submitted there yet."
        ),
    )

    def get_log_fields(self):
        return ("uuid", "state")

    def __str__(self):
        return (
            f"End date change request for {self.resource} ({self.get_state_display()})"
        )


class ResourceOptionSecret(TimeStampedModel):
    """The value of one of a resource's secret options, stored encrypted.

    An offering asks for a secret with an option of type ``secret``: a VPN
    pre-shared key, an API token, a kubeconfig. Its value is never part of the
    order's or the resource's attributes or options; it lives here alone,
    written with ``encryption.encrypt_value`` and read back only by the reveal
    actions.
    """

    class Sources:
        CUSTOMER = "customer"
        PROVIDER = "provider"

        CHOICES = (
            (CUSTOMER, "Customer"),
            (PROVIDER, "Provider"),
        )

    resource = models.ForeignKey(
        to="marketplace.Resource",
        on_delete=models.CASCADE,
        related_name="option_secrets",
    )
    resource_id: int
    option_name = models.CharField(
        max_length=255,
        help_text=_("Name of the secret option, in the offering's options."),
    )
    value = core_fields.CiphertextField(
        help_text=_("The secret, encrypted with encryption.encrypt_value.")
    )
    source = models.CharField(
        max_length=16,
        choices=Sources.CHOICES,
        help_text=_("Who set the value: the customer or the provider."),
    )
    set_by = models.ForeignKey(
        to=User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=_("The user who last set the value."),
    )

    class Meta:
        app_label = "marketplace"
        constraints = [
            UniqueConstraint(
                fields=["resource", "option_name"],
                name="marketplace_resource_option_secret_unique",
            )
        ]

    def __str__(self) -> str:
        return f"Secret of option {self.option_name} of {self.resource}"
