from typing import TYPE_CHECKING, cast

from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models import Index, Q
from django.db.models.constraints import UniqueConstraint
from model_utils import FieldTracker
from model_utils.models import TimeStampedModel
from model_utils.tracker import FieldInstanceTracker

from waldur_core.core import mixins as core_mixins
from waldur_core.core import models as core_models
from waldur_core.core.models import User
from waldur_core.logging.mixins import LoggableMixin
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import get_scope_ids
from waldur_mastermind.marketplace import managers
from waldur_mastermind.marketplace.enums import (
    MissingUsagePolicies,
)

if TYPE_CHECKING:
    # ruff does not read the foreign keys' subscripts, where they are used.
    from waldur_mastermind.marketplace.accounts.models import OfferingUser  # noqa: F401
    from waldur_mastermind.marketplace.resources.models import (
        ResourcePlanPeriod,  # noqa: F401
    )


class CategoryComponentUsage(core_mixins.ScopeMixin):
    """
    Usage tracking for category components.

    Tracks usage of category components with date-based reporting
    and fixed usage override capabilities. Used for monitoring
    and reporting component consumption.
    """

    component = models.ForeignKey(
        on_delete=models.CASCADE, to="marketplace.CategoryComponent"
    )
    date = models.DateField()
    reported_usage = models.BigIntegerField(null=True)
    fixed_usage = models.BigIntegerField(null=True)
    objects = managers.MixinManager("scope")

    def __str__(self):
        return f"component: {str(self.component.name)}, date: {self.date}"

    class Meta:
        app_label = "marketplace"


class ComponentQuota(TimeStampedModel):
    """
    Resource-level quota management for components.

    Manages quotas for resource components with limit and usage tracking.
    Provides quota enforcement and monitoring for resource consumption.
    """

    resource = models.ForeignKey(
        on_delete=models.CASCADE, to="marketplace.Resource", related_name="quotas"
    )
    component = models.ForeignKey(
        on_delete=models.CASCADE,
        to="marketplace.OfferingComponent",
    )
    limit = models.DecimalField(default=-1, decimal_places=2, max_digits=20)
    usage = models.DecimalField(default=0, decimal_places=2, max_digits=20)

    class Meta:
        app_label = "marketplace"
        unique_together = ("resource", "component")

    def __str__(self):
        return f"resource: {self.resource.name}, component: {self.component.name}"


def usage_reporter_scope_ids(user):
    """Ids of the service providers and of the offerings the user may report usage for."""
    from waldur_mastermind.marketplace.catalog.models import ServiceProvider

    permission = PermissionEnum.SET_RESOURCE_USAGE
    provider_ids = get_scope_ids(
        user,
        ContentType.objects.get_for_model(ServiceProvider),
        permission=permission,
    )
    offering_ids = managers.get_connected_offerings_by_permission(user, permission)
    return provider_ids, offering_ids


def filter_by_usage_reporter_permission(user, prefix):
    """Usage rows of offerings the user may report usage for.

    Organization roles already see these through customer_path. This adds the
    provider-side roles held elsewhere: an offering manager on the offering, a
    service provider manager on the ServiceProvider. Either can write usage
    for the offering, so either may read it back. Matched on the permission
    itself, as has_permission does; staff and global support never reach this.
    """
    provider_ids, offering_ids = usage_reporter_scope_ids(user)
    return Q(**{f"{prefix}offering__customer__serviceprovider__in": provider_ids}) | Q(
        **{f"{prefix}offering__in": offering_ids}
    )


class ComponentUsage(
    TimeStampedModel,
    core_models.DescribableMixin,
    core_models.BackendMixin,
    core_models.UuidMixin,
    LoggableMixin,
):
    """
    Detailed usage tracking for resource components.

    Tracks component usage with billing period and plan period associations.
    Each row carries a missing-usage policy telling Waldur what to record for
    the following billing period if the provider reports nothing.
    """

    resource = models.ForeignKey(
        on_delete=models.CASCADE, to="marketplace.Resource", related_name="usages"
    )
    component = models.ForeignKey(
        on_delete=models.CASCADE,
        to="marketplace.OfferingComponent",
    )
    usage = models.DecimalField(default=0, decimal_places=2, max_digits=20)
    date = models.DateTimeField()
    plan_period = models.ForeignKey["ResourcePlanPeriod | None"](
        on_delete=models.CASCADE,
        to="ResourcePlanPeriod",
        related_name="components",
        null=True,
    )
    billing_period = models.DateField()
    missing_usage_policy = models.CharField(
        max_length=10,
        choices=MissingUsagePolicies.CHOICES,
        default=MissingUsagePolicies.NONE,
        help_text="What to record when no usage is reported for the following billing period.",
    )
    modified_by = models.ForeignKey["User | None"](
        to=User, related_name="+", blank=True, null=True, on_delete=models.SET_NULL
    )

    tracker = cast(FieldInstanceTracker, FieldTracker())

    class Permissions:
        customer_path = ["resource__project__customer", "resource__offering__customer"]
        project_path = "resource__project"
        read_only_resource_path = "resource"

        @staticmethod
        def build_query(user):
            return filter_by_usage_reporter_permission(user, "resource__")

    class Meta:
        app_label = "marketplace"
        constraints = [
            UniqueConstraint(
                fields=["resource", "component", "plan_period", "billing_period"],
                name="unique_with_optional",
            ),
            UniqueConstraint(
                fields=["resource", "component", "billing_period"],
                condition=models.Q(plan_period=None),
                name="unique_without_optional",
            ),
        ]
        indexes = [
            Index(fields=["resource", "-date"], name="mp_compusage_resource_date_idx"),
        ]

    def __str__(self):
        return f"resource: {self.resource.name}, component: {self.component.name}"

    def get_log_fields(self):
        return ("uuid", "description", "usage", "date", "resource", "component")


class ComponentDailyUsage(TimeStampedModel):
    """Usage of a usage-based component on one UTC date.

    Written when a provider reports usage per day. For a month that has daily
    amounts, the month's ``ComponentUsage`` rows are their sum per plan period,
    so invoicing reads the same rows as for a monthly report. Day and week
    spending limits are measured here (see ``marketplace/daily_usage.py``).
    """

    resource = models.ForeignKey(
        on_delete=models.CASCADE, to="marketplace.Resource", related_name="daily_usages"
    )
    component = models.ForeignKey(
        on_delete=models.CASCADE, to="marketplace.OfferingComponent"
    )
    date = models.DateField()
    usage = models.DecimalField(default=0, decimal_places=2, max_digits=20)
    modified_by = models.ForeignKey["User | None"](
        to=User, related_name="+", blank=True, null=True, on_delete=models.SET_NULL
    )

    tracker = cast(FieldInstanceTracker, FieldTracker())

    class Permissions:
        customer_path = ["resource__project__customer", "resource__offering__customer"]
        project_path = "resource__project"

        @staticmethod
        def build_query(user):
            return filter_by_usage_reporter_permission(user, "resource__")

    class Meta:
        app_label = "marketplace"
        ordering = ["date", "id"]
        constraints = [
            UniqueConstraint(
                fields=["resource", "component", "date"],
                name="mp_component_daily_usage_unique",
            ),
        ]

    def __str__(self):
        return f"resource: {self.resource.name}, component: {self.component.name}, date: {self.date}"


class ComponentUsagePollRecord(models.Model):
    """Tracks the latest usage poll state per resource+component for staff debugging.

    One row per (resource, component) — upserted on each poll.
    Replaces Django cache for last_poll_time tracking and provides
    staff observability into usage-based billing accumulation.
    """

    resource = models.ForeignKey(
        "marketplace.Resource",
        on_delete=models.CASCADE,
        related_name="usage_poll_records",
    )
    component = models.ForeignKey(
        "marketplace.OfferingComponent", on_delete=models.CASCADE
    )
    last_poll_time = models.DateTimeField(
        help_text="When this resource+component was last polled."
    )
    raw_usage = models.DecimalField(
        max_digits=20,
        decimal_places=2,
        help_text="Raw value from the backend API at last poll.",
    )
    elapsed_hours = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text="Hours since previous poll (capped at 24h).",
    )
    increment = models.DecimalField(
        max_digits=20,
        decimal_places=2,
        help_text="raw_usage × elapsed_hours added to the running total.",
    )
    accumulated_total = models.DecimalField(
        max_digits=20,
        decimal_places=2,
        help_text="Running total for the current billing period.",
    )
    billing_period = models.DateField(help_text="Month this accumulation belongs to.")

    class Meta:
        app_label = "marketplace"
        unique_together = ("resource", "component")

    def __str__(self):
        return (
            f"{self.resource.name} / {self.component.type}: "
            f"last_poll={self.last_poll_time}, total={self.accumulated_total}"
        )


class ComponentUserUsage(
    TimeStampedModel,
    core_models.DescribableMixin,
    core_models.BackendMixin,
    core_models.UuidMixin,
    LoggableMixin,
):
    """
    Per-user component usage tracking.

    Tracks component usage on a per-user basis for resources.
    Provides user-specific consumption data for detailed billing
    and usage analysis.
    """

    """
    This model represents an amount of a component consumed by a user.
    """

    user = models.ForeignKey["OfferingUser | None"](
        to="OfferingUser", on_delete=models.CASCADE, blank=True, null=True
    )
    username = models.CharField(max_length=100)
    component_usage = models.ForeignKey(ComponentUsage, on_delete=models.CASCADE)
    usage = models.DecimalField(default=0, decimal_places=2, max_digits=20)

    class Permissions:
        customer_path = [
            "component_usage__resource__project__customer",
            "component_usage__resource__offering__customer",
        ]
        project_path = "component_usage__resource__project"

        @staticmethod
        def build_query(user):
            return filter_by_usage_reporter_permission(
                user, "component_usage__resource__"
            )

    class Meta:
        app_label = "marketplace"
        unique_together = ("username", "component_usage")


class ComponentUserUsageLimit(
    TimeStampedModel,
    core_models.UuidMixin,
    LoggableMixin,
):
    """
    Per-user usage limits for components.

    Defines usage limits for individual users on specific components.
    Provides granular control over user consumption and resource access.
    """

    resource = models.ForeignKey(on_delete=models.CASCADE, to="marketplace.Resource")
    component = models.ForeignKey(
        on_delete=models.CASCADE,
        to="marketplace.OfferingComponent",
    )
    user = models.ForeignKey["OfferingUser"](
        to="OfferingUser", on_delete=models.CASCADE, null=False
    )
    limit = models.DecimalField(default=0, decimal_places=2, max_digits=20)

    class Meta:
        app_label = "marketplace"
        unique_together = ("resource", "component", "user")

    class Permissions:
        customer_path = ["resource__project__customer", "resource__offering__customer"]
        project_path = "resource__project"


class ComponentUsageMonthly(models.Model):
    """
    Denormalized reporting table summarizing component usage and limits per month.
    """

    component = models.ForeignKey(
        "OfferingComponent", on_delete=models.CASCADE, related_name="monthly_summaries"
    )
    billing_period = models.DateField(
        help_text="Always the first day of the month (e.g., 2023-10-01)"
    )

    # Pre-calculated aggregations
    total_consumed = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    total_allocated = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    usage_percent = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )

    class Meta:
        app_label = "marketplace"
        ordering = ["-billing_period", "id"]
        unique_together = ("component", "billing_period")
        indexes = [
            models.Index(fields=["billing_period", "component"]),
        ]
