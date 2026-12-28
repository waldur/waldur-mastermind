from collections.abc import Iterable
from typing import Literal, get_args

from django.db import models
from django.utils.translation import gettext_lazy as _


class BillingTypes(models.TextChoices):
    # if billing type is fixed, service provider specifies exact values of amount field of plan component model
    FIXED = "fixed", "Fixed-price"
    # if billing type is usage-based billing is applied when usage report is submitted
    USAGE = "usage", "Usage-based"
    # if billing type is limit, user specifies limit when resource is provisioned or updated
    LIMIT = "limit", "Limit-based"
    # if billing type is one-time, billing is applied once on resource activation
    ONE_TIME = "one", "One-time"
    # applies fee every time the plan of an existing resource is changed, using pricing of the new plan;
    # nothing is charged when the resource is first activated
    ON_PLAN_SWITCH = "few", "One-time on plan switch"


class BillingModes(models.TextChoices):
    """How a plan bills the offering's builtin components.

    Custom components always keep their own ``OfferingComponent.billing_type``;
    the plan mode overrides only the components the plugin registers
    (for OpenStack: cores, ram, storage and the per-volume-type quotas).
    """

    # builtin components keep the billing type stored on the offering component
    INHERIT = "inherit", "Inherit from components"
    # builtin components are billed monthly on the requested limits
    LIMIT = "limit", "Limit-based"
    # builtin components are billed on accumulated usage (component-hours)
    USAGE = "usage", "Usage-based"
    # Prepaid is deliberately absent. It is not a third way of counting a
    # component -- it is limit-based billing paid upfront for a fixed term --
    # and it stays where it already lives, on OfferingComponent.is_prepaid,
    # which providers set per component through the component API and the
    # offering-level switch.


class SwitchBillingModes(models.TextChoices):
    """Offering-level switch of the builtin components' billing type."""

    MONTHLY = "monthly", "Monthly (Limit-based)"
    PREPAID = "prepaid", "Prepaid (One-time)"
    USAGE = "usage", "Usage-based"


# The offering-level switch says the same thing as a plan mode, in the older
# vocabulary, and applies it to the offering's plans. Prepaid has no plan mode,
# so the plans are set to inherit and the components govern, which is what
# prepaid has always meant.
PLAN_MODE_BY_SWITCH_MODE: dict[str, BillingModes] = {
    SwitchBillingModes.MONTHLY: BillingModes.LIMIT,
    SwitchBillingModes.PREPAID: BillingModes.INHERIT,
    SwitchBillingModes.USAGE: BillingModes.USAGE,
}


class RenewalTerms(models.TextChoices):
    """The term a priced line of a prepaid renewal covers."""

    # What is left of the term already paid for: a raised limit applies at once.
    CURRENT = "current_term", "Rest of the current term"
    # From the current end date to the new one.
    EXTENSION = "extension", "Extension"


class LimitDecreasePolicies(models.TextChoices):
    """What lowering a prepaid limit outside a renewal does with the value
    already paid for the rest of the term. Staff set it on an offering in
    ``plugin_options["limit_decrease_policy"]``."""

    # The difference is credited for the calendar months left of the term, a
    # partial month as the fraction of its own days.
    CREDIT = "credit", "Credit the months left"
    # Nothing is credited; the value left is spread over the lower limits, so
    # the end date moves out.
    STRETCH_PAID_TERM = "stretch_paid_term", "Move the end date"


class RenewalLimitDecreasePolicies(models.TextChoices):
    """What a renewal that only lowers prepaid limits does with the value
    already paid for the rest of the current term. An offering sets it in
    ``plugin_options["renewal_limit_decrease_policy"]``."""

    # The lower limits apply at once and the extension starts at the current
    # end date; the rest of the term is neither credited nor carried over.
    NO_CREDIT = "no_credit", "No credit"
    # The value left is spread over the lower limits, so the paid-up period
    # lasts longer, and the extension starts when it runs out.
    STRETCH_PAID_TERM = "stretch_paid_term", "Stretch the paid-up term"


class LimitPeriods(models.TextChoices):
    MONTH = (
        "month",
        (
            "Maximum monthly - every month service provider "
            "can report up to the amount requested by user."
        ),
    )
    QUARTERLY = (
        "quarterly",
        (
            "Maximum quarterly - every quarter service provider "
            "can report up to the amount requested by user."
        ),
    )
    ANNUAL = (
        "annual",
        (
            "Maximum annually - every year service provider "
            "can report up to the amount requested by user."
        ),
    )
    TOTAL = (
        "total",
        (
            "Maximum total - SP can report up to the requested "
            "amount over the whole active state of resource."
        ),
    )


class SpendingLimitPeriods(models.TextChoices):
    """Calendar periods, in UTC, that a spending limit on a usage-based component covers.

    A week starts on Monday. Day and week are measured from per-day usage
    reports; month and longer from the monthly usage rows invoicing reads.
    Total is all the usage since the resource started, and never resets.
    """

    DAY = "day", "Day, resets at 00:00 UTC"
    WEEK = "week", "Week, resets on Monday at 00:00 UTC"
    MONTH = "month", "Month, resets on the 1st at 00:00 UTC"
    QUARTER = (
        "quarter",
        "Quarter, resets on the 1st of January, April, July and October",
    )
    YEAR = "year", "Year, resets on the 1st of January"
    TOTAL = "total", "Total, all usage since the resource started; never resets"


# Shortest first: a shorter period's limit may not exceed a longer one's.
SPENDING_LIMIT_PERIOD_ORDER = tuple(SpendingLimitPeriods)
DAILY_SPENDING_LIMIT_PERIODS = frozenset(
    {SpendingLimitPeriods.DAY, SpendingLimitPeriods.WEEK}
)


class MissingUsagePolicies(models.TextChoices):
    """What to record for a component when a period passes with no usage report.

    Stored on ``ComponentUsage`` and carried onto the row created for the next
    billing period by
    ``invoices.handlers.create_carried_over_usage_if_invoice_has_been_created``.
    """

    # nothing is recorded — the period stays unreported
    NONE = "none", "Leave the period unreported."
    # the last reported value is repeated until the provider reports a new one
    REUSE = "reuse", "Reuse the reported value every month until changed."
    # silence is treated as an explicit zero
    ZERO = "zero", "Record zero when no usage is reported."


# Policies that materialize a row for the following billing period.
CARRIED_OVER_USAGE_POLICIES = frozenset(
    {MissingUsagePolicies.REUSE, MissingUsagePolicies.ZERO}
)


class UsageLimitAction(models.TextChoices):
    """Restriction applied to a resource when reported usage reaches a component limit.

    Configured per offering via ``plugin_options["action_on_usage_limit"]``.
    A single value keeps the two restrictions mutually exclusive.
    """

    PAUSE = "pause", "Pause resources when reported usage reaches the component limit."
    DOWNSCALE = (
        "downscale",
        "Downscale resources when reported usage reaches the component limit.",
    )


class UsageLimitRestrictions(models.TextChoices):
    """The restriction in force, stored in Resource.usage_limit_restriction and
    named after the Resource boolean flag it sets."""

    PAUSED = "paused", "Paused"
    DOWNSCALED = "downscaled", "Downscaled"


# The restriction, and Resource flag, each configured action drives.
USAGE_LIMIT_RESTRICTIONS: dict[str, UsageLimitRestrictions] = {
    UsageLimitAction.PAUSE: UsageLimitRestrictions.PAUSED,
    UsageLimitAction.DOWNSCALE: UsageLimitRestrictions.DOWNSCALED,
}


class DiscountAggregations(models.TextChoices):
    # each resource of the offering is discounted on its own component usage
    PER_RESOURCE = "resource", "Per resource"
    # the component usage is summed across all of the customer's resources of
    # the offering and a single discount percentage is applied to the total
    PER_CUSTOMER = "customer", "Aggregated per customer"


class OfferingStates(models.IntegerChoices):
    DRAFT = 1, "Draft"
    ACTIVE = 2, "Active"
    PAUSED = 3, "Paused"
    ARCHIVED = 4, "Archived"
    UNAVAILABLE = 5, "Unavailable"


ISD_ALLOWED_OFFERING_STATES = frozenset(
    {
        OfferingStates.ACTIVE,
        OfferingStates.PAUSED,
        OfferingStates.UNAVAILABLE,
    }
)


class RobotAccountStates(models.IntegerChoices):
    REQUESTED = 1, "Requested"
    CREATING = 2, "Creating"
    OK = 3, "OK"
    REQUESTED_DELETION = 4, "Requested deletion"
    DELETED = 5, "Deleted"
    ERROR = 6, "Error"


class AccountScopes(models.TextChoices):
    """Where a user's login/POSIX account is held.

    ``OFFERING`` is the historical behaviour: one account row, and one set of
    values, per offering. ``PROVIDER`` holds one account per user per service
    provider, which is what a directory shared across several offerings needs.
    """

    OFFERING = "offering", "Per offering"
    PROVIDER = "provider", "Per service provider"


class PosixIdSources(models.TextChoices):
    """Where an offering user's UID or primary GID comes from."""

    POOL = "pool", "POSIX ID pool"
    USER_ATTRIBUTE = "user_attribute", "User attribute"


class AccountSettingSources(models.TextChoices):
    """Where an offering's effective account setting comes from."""

    OFFERING = "offering", "Set on the offering"
    PROVIDER = "provider", "Inherited from the service provider"
    DEFAULT = "default", "Built-in default"


class OfferingUserStates(models.IntegerChoices):
    # creation flow
    CREATION_REQUESTED = 1, "Requested"
    CREATING = 2, "Creating"
    PENDING_ACCOUNT_LINKING = 3, "Pending account linking"
    PENDING_ADDITIONAL_VALIDATION = 4, "Pending additional validation"
    OK = 5, "OK"
    # removal flow
    DELETION_REQUESTED = 6, "Requested deletion"
    DELETING = 7, "Deleting"
    DELETED = 8, "Deleted"
    # error states
    ERROR_CREATING = 9, "Error creating"
    ERROR_DELETING = 10, "Error deleting"


# States in which the account is (or is about to be) present at the provider.
LIVE_OFFERING_USER_STATES = frozenset(
    {
        OfferingUserStates.CREATION_REQUESTED,
        OfferingUserStates.CREATING,
        OfferingUserStates.PENDING_ACCOUNT_LINKING,
        OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
        OfferingUserStates.OK,
        OfferingUserStates.ERROR_CREATING,
    }
)
# States an account passes through on its way out; a returning member is
# restored from any of them.
DELETION_FLOW_OFFERING_USER_STATES = frozenset(
    {
        OfferingUserStates.DELETION_REQUESTED,
        OfferingUserStates.DELETING,
        OfferingUserStates.ERROR_DELETING,
        OfferingUserStates.DELETED,
    }
)


class OfferingUserRuntimeStates(models.TextChoices):
    """Runtime/operational state of an offering user account.

    Separate from the lifecycle state, this tracks whether the user can
    actually access the service (e.g. TOU accepted, account linked).
    Can be set freely by the service provider at any lifecycle state
    except Deleted.

    String values are stored in the DB and used directly in the API,
    matching the RuntimeStateMixin pattern used by VMs.
    """

    ACTIVE = "Active", "Active"
    PENDING_ACCOUNT_LINKING = "Pending account linking", "Pending account linking"
    PENDING_ADDITIONAL_VALIDATION = (
        "Pending additional validation",
        "Pending additional validation",
    )


class OrderTypes(models.IntegerChoices):
    CREATE = 1, "Create"
    UPDATE = 2, "Update"
    TERMINATE = 3, "Terminate"
    RESTORE = 4, "Restore"


class CategoryColumnWidget(models.TextChoices):
    CSV = "csv", "csv"
    FILESIZE = "filesize", "filesize"
    ATTACHED_INSTANCE = "attached_instance", "attached_instance"


class OrderStates(models.IntegerChoices):
    PENDING_CONSUMER = 1, "pending-consumer"
    PENDING_PROVIDER = 7, "pending-provider"
    PENDING_PROJECT = 8, "pending-project"
    PENDING_START_DATE = 9, "pending-start-date"
    EXECUTING = 2, "executing"
    DONE = 3, "done"
    ERRED = 4, "erred"
    CANCELED = 5, "canceled"
    REJECTED = 6, "rejected"


TERMINAL_ORDER_STATES = frozenset(
    {
        OrderStates.DONE,
        OrderStates.ERRED,
        OrderStates.CANCELED,
        OrderStates.REJECTED,
    }
)
PENDING_ORDER_STATES = frozenset(
    {
        OrderStates.PENDING_CONSUMER,
        OrderStates.PENDING_PROVIDER,
        OrderStates.PENDING_PROJECT,
        OrderStates.PENDING_START_DATE,
        OrderStates.EXECUTING,
    }
)
# Past review the purchase order and the rest of the order can no longer
# change, so reaching one of these first counts as the order's approval.
# ERRED is left out: an order can also fail while still pending.
APPROVED_ORDER_STATES = frozenset(
    {
        OrderStates.PENDING_START_DATE,
        OrderStates.EXECUTING,
        OrderStates.DONE,
    }
)


class ResourceStates(models.IntegerChoices):
    CREATING = 1, "Creating"
    OK = 2, "OK"
    ERRED = 3, "Erred"
    UPDATING = 4, "Updating"
    TERMINATING = 5, "Terminating"
    TERMINATED = 6, "Terminated"


class MaintenanceState(models.IntegerChoices):
    DRAFT = 1, "Draft"
    SCHEDULED = 2, "Scheduled"
    IN_PROGRESS = 3, "In progress"
    COMPLETED = 4, "Completed"
    CANCELLED = 5, "Cancelled"


class MaintenanceType(models.IntegerChoices):
    SCHEDULED = 1, "Scheduled maintenance"
    EMERGENCY = 2, "Emergency maintenance"
    SECURITY = 3, "Security maintenance"
    UPGRADE = 4, "System upgrade"
    PATCH = 5, "Patch deployment"


class ImpactLevel(models.IntegerChoices):
    NO_IMPACT = 1, "No impact"
    DEGRADED_PERFORMANCE = 2, "Degraded performance"
    PARTIAL_OUTAGE = 3, "Partial outage"
    FULL_OUTAGE = 4, "Full outage"


class MaintenanceTimingBucket(models.TextChoices):
    """Classification of a maintenance's start/end timing (see
    MaintenanceAnnouncement.timing_bucket)."""

    PENDING = "pending", "Pending"
    OVERRUN = "overrun", "Overrun"
    LATE_START = "late_start", "Late start"
    EARLY = "early", "Early"
    ON_TIME = "on_time", "On time"


class RemoteResourceSyncStatus(models.TextChoices):
    IN_SYNC = "in_sync", "In sync"
    OUT_OF_SYNC = "out_of_sync", "Out of sync"
    SYNC_FAILED = "sync_failed", "Sync failed"


class ServiceAccountState(models.IntegerChoices):
    OK = 1, "OK"
    CLOSED = 2, "Closed"
    ERRED = 3, "Erred"


class ResourceApiKeyStates(models.TextChoices):
    # Reuses the resource state vocabulary so the portal renders keys with the
    # standard StateIndicator: Creating/Updating/Deleting show a spinner, OK is
    # green, Erred is red. Paused is a settled state: the key keeps its value but
    # the backend refuses it. Deleted is terminal and soft — the row survives so
    # the usage it reported stays part of the resource's history.
    CREATING = "Creating", "Creating"
    OK = "OK", "OK"
    UPDATING = "Updating", "Updating"
    PAUSED = "Paused", "Paused"
    DELETING = "Deleting", "Deleting"
    DELETED = "Deleted", "Deleted"
    ERRED = "Erred", "Erred"


class ResourceApiKeyActions(models.TextChoices):
    """A command Waldur sends the site agent about one resource API key.

    Carried as ``action`` in the command payload and stored as the key's
    ``pending_action`` while the agent works on it, so the portal can tell a
    rotation from a pause although both show the key as Updating.
    """

    CREATE = "create", "Create"
    ROTATE = "rotate", "Rotate"
    PAUSE = "pause", "Pause"
    RESUME = "resume", "Resume"
    DELETE = "delete", "Delete"
    UPDATE = "update", "Update"


# Commands that tell the agent the key's limits and model allowlist. A resume
# carries them too: settings edited while the key was paused are applied
# when it comes back. So does a rotation, so the replacement value keeps the
# settings Waldur has for the key.
API_KEY_ACTIONS_WITH_SETTINGS = frozenset(
    {
        ResourceApiKeyActions.CREATE,
        ResourceApiKeyActions.ROTATE,
        ResourceApiKeyActions.UPDATE,
        ResourceApiKeyActions.RESUME,
    }
)


class CourseAccountState(models.IntegerChoices):
    OK = 1, _("OK")
    CLOSED = 2, _("Closed")
    ERRED = 3, _("Erred")
    PENDING = 4, _("Pending")


# Ceiling on OfferingComponent.limit_decimal_places. ComponentQuota and
# ResourceComponentUsageSummary store limits as DecimalField(decimal_places=2),
# so a finer limit would be rounded there while InvoiceItem.quantity, which has
# ten places, kept it — the reported allocation and the invoice would disagree.
# Raising this means migrating those columns first.
MAX_LIMIT_DECIMAL_PLACES = 2


class SupportBackendType(models.TextChoices):
    """Kinds of service desk. Here because telemetry reports the one in use."""

    BASIC = "basic", "Basic"
    ATLASSIAN = "atlassian", "Atlassian"
    ZAMMAD = "zammad", "Zammad"
    SMAX = "smax", "SMAX"


class OfferingTypes(models.TextChoices):
    """Every offering type a plugin registers: one missing here cannot be disabled."""

    SUPPORT = "Support.OfferingTemplate", "Support"
    BOOKING = "Marketplace.Booking", "Booking"
    BASIC = "Marketplace.Basic", "Basic"
    OPENSTACK_TENANT = "OpenStack.Tenant", "OpenStack Tenant"
    OPENSTACK_INSTANCE = "OpenStack.Instance", "OpenStack Instance"
    OPENSTACK_VOLUME = "OpenStack.Volume", "OpenStack Volume"
    RANCHER = "Marketplace.Rancher", "Rancher"
    VMWARE_VM = "VMware.VirtualMachine", "VMware Virtual Machine"
    REMOTE = "Waldur.RemoteOffering", "Remote Offering"
    SCRIPT = "Marketplace.Script", "Script"
    SITE_AGENT = "Marketplace.SiteAgent", "Site Agent"
    OPENPORTAL = "Marketplace.OpenPortal", "OpenPortal"
    OPENPORTAL_REMOTE = "Marketplace.OpenPortalRemote", "OpenPortal Remote"
    LEXIS = "LEXIS", "LEXIS"


# The same types as plain strings.
SUPPORT_OFFERING = OfferingTypes.SUPPORT.value
BOOKING_OFFERING = OfferingTypes.BOOKING.value
BASIC_OFFERING = OfferingTypes.BASIC.value
OPENSTACK_TENANT_OFFERING = OfferingTypes.OPENSTACK_TENANT.value
OPENSTACK_INSTANCE_OFFERING = OfferingTypes.OPENSTACK_INSTANCE.value
OPENSTACK_VOLUME_OFFERING = OfferingTypes.OPENSTACK_VOLUME.value
RANCHER_OFFERING = OfferingTypes.RANCHER.value
VMWARE_VM_OFFERING = OfferingTypes.VMWARE_VM.value
REMOTE_OFFERING = OfferingTypes.REMOTE.value
SCRIPT_OFFERING = OfferingTypes.SCRIPT.value
# The plugin has been removed; old resources and invoices keep the type.
SLURM_OFFERING = "SlurmInvoices.SlurmPackage"
SITE_AGENT_OFFERING = OfferingTypes.SITE_AGENT.value
OPENPORTAL_OFFERING = OfferingTypes.OPENPORTAL.value
OPENPORTAL_REMOTE_OFFERING = OfferingTypes.OPENPORTAL_REMOTE.value
LEXIS_OFFERING = OfferingTypes.LEXIS.value


class OfferingVisibilityModes(models.TextChoices):
    """Which shared offerings a regular user sees in the catalog."""

    SHOW_ALL = "show_all", "Show all shared offerings"
    SHOW_RESTRICTED_DISABLED = (
        "show_restricted_disabled",
        "Show all but mark inaccessible as disabled",
    )
    HIDE_INACCESSIBLE = "hide_inaccessible", "Hide offerings user cannot access"
    REQUIRE_MEMBERSHIP = (
        "require_membership",
        "Hide all unless user belongs to an organization/project",
    )


class SiteAgentDeliveryProblems(models.TextChoices):
    """What a site agent did not carry out for a resource."""

    FLAGS_NOT_APPLIED = "flags_not_applied", "Flags not applied"
    NEVER_CONFIRMED = "never_confirmed", "Never confirmed"


# Mode the site agent registers for usage reporting, both the long-running
# report process and the one-shot command. The User-Agent is
# ``waldur-site-agent-<mode>/<version>``, so the mark is that same mode.
REPORT_SERVICE_MODE = "report"
USAGE_REPORTING_AGENT_MARK = f"waldur-site-agent-{REPORT_SERVICE_MODE}"
# Former name of the site-agent type, from when the agent only drove SLURM.
# Accepted on every input path and resolved to SITE_AGENT_OFFERING; never
# stored or returned.
LEGACY_SITE_AGENT_OFFERING = "Marketplace.Slurm"

LEGACY_OFFERING_TYPE_ALIASES = {
    LEGACY_SITE_AGENT_OFFERING: SITE_AGENT_OFFERING,
}


def normalize_offering_type(offering_type: str) -> str:
    """Return the canonical name of an offering type, resolving legacy aliases."""
    return LEGACY_OFFERING_TYPE_ALIASES.get(offering_type, offering_type)


def expand_offering_types(offering_types: Iterable[str]) -> list[str]:
    """Return the given types plus every other name of the same types.

    Filters use it so ``?type=Marketplace.Slurm`` keeps matching rows stored
    under the canonical name, and vice versa.
    """
    canonical = {normalize_offering_type(t) for t in offering_types}
    aliases = {
        alias
        for alias, target in LEGACY_OFFERING_TYPE_ALIASES.items()
        if target in canonical
    }
    return sorted(canonical | aliases)


# Offering types whose users get accounts (offering users) at the provider.
OFFERING_USER_ALLOWED_OFFERING_TYPES = [
    BASIC_OFFERING,
    SITE_AGENT_OFFERING,
    SCRIPT_OFFERING,
]

# Offering types that can be swapped between each other in-place via the
# `update_type` action. The site-agent processors inherit from the Basic
# processors and only no-op the send paths (delegating to the external
# waldur-site-agent), so the persisted data shape is interchangeable.
SWAPPABLE_OFFERING_TYPES = frozenset({BASIC_OFFERING, SITE_AGENT_OFFERING})

# Offering types a site agent may be attached to: it registers an identity and
# ships logs against one of these. Keep this list in one place.
SITE_AGENT_COMPATIBLE_OFFERING_TYPES = frozenset(
    {
        SITE_AGENT_OFFERING,
        SCRIPT_OFFERING,
        OPENSTACK_TENANT_OFFERING,
        BASIC_OFFERING,
        SUPPORT_OFFERING,
    }
)


class ResourceAction(models.TextChoices):
    TERMINATE = "terminate", _("Terminate")
    SWITCH_PLAN = "switch_plan", _("Switch plan")
    UPDATE_LIMITS = "update_limits", _("Update limits")
    EDIT_TERMINATION_DATE = "edit_termination_date", _("Edit termination date")
    UPDATE_BACKEND_ID = "update_backend_id", _("Update backend ID")
    UNLINK = "unlink", _("Unlink")
    MOVE_RESOURCE = "move_resource", _("Move resource")
    SET_SLUG = "set_slug", _("Set slug")
    SHOW_USAGE = "show_usage", _("Show usage")
    SET_AS_ERRED = "set_as_erred", _("Set as erred")
    CREATE_ROBOT_ACCOUNT = "create_robot_account", _("Create robot account")
    SUBMIT_REPORT = "submit_report", _("Submit report")
    REPORT_USAGE = "report_usage", _("Report usage")
    VIEW_DETAILS = "view_details", _("View details")
    SYNCHRONIZE = "synchronize", _("Synchronize")
    VERSION_HISTORY = "version_history", _("Version history")


class S3VersioningStatuses(models.TextChoices):
    """A bucket's versioning as S3 reports it; Disabled when never enabled."""

    DISABLED = "Disabled", "Disabled"
    ENABLED = "Enabled", "Enabled"
    SUSPENDED = "Suspended", "Suspended"


class S3BrowserFlavors(models.TextChoices):
    """The kind of S3 gateway behind an offering's resources."""

    GENERIC = "generic", "Other S3-compatible gateway"
    CEPH = "ceph", "Ceph RADOS Gateway"
    MINIO = "minio", "MinIO-compatible (MinIO, RustFS)"
    GARAGE = "garage", "Garage"


class OrderFlowSteps(models.TextChoices):
    """The steps of an offering's order flow, in order."""

    PLACED = "placed", _("Placed")
    CONSUMER_REVIEW = "consumer_review", _("Consumer review")
    PROJECT_START = "project_start", _("Project start")
    PROVIDER_REVIEW = "provider_review", _("Provider review")
    START_DATE = "start_date", _("Start date")
    EXECUTION = "execution", _("Execution")
    DONE = "done", _("Done")


class OrderFlowActors(models.TextChoices):
    """Who acts at a step of an offering's order flow."""

    CONSUMER = "consumer", _("Consumer")
    PROVIDER = "provider", _("Provider")
    SCHEDULER = "scheduler", _("Scheduler")
    BACKEND = "backend", _("Backend")


class OrderFlowTerminals(models.TextChoices):
    """How an order ends other than done."""

    REJECTED = "rejected", _("Rejected")
    CANCELED = "canceled", _("Canceled")
    ERRED = "erred", _("Erred")


DEPLOYMENT_MODE_MANAGED = "managed"
DEPLOYMENT_MODE_SELF_MANAGED = "self_managed"

OPENSTACK_RAM_TYPE = "ram"
OPENSTACK_CORES_TYPE = "cores"
OPENSTACK_STORAGE_TYPE = "storage"
InstanceMetricKey = Literal[
    "vm.cpu.utilization",
    "vm.cpu.time",
    "vm.memory.utilization",
    "vm.network.io",
    "vm.disk.io",
    "vm.disk.operations",
]
VolumeMetricKey = Literal["volume.io", "volume.operations"]
MetricKey = Literal[InstanceMetricKey, VolumeMetricKey]

INSTANCE_METRIC_KEYS: tuple[InstanceMetricKey, ...] = get_args(InstanceMetricKey)
VOLUME_METRIC_KEYS: tuple[VolumeMetricKey, ...] = get_args(VolumeMetricKey)

# Resource.slug is a SlugField (max_length 50). When slug generation is customized
# on the offering (via a slug template or a custom length), the slug is bounded by
# this value to leave room for a uniqueness suffix appended on collisions. The
# offering's plugin options are validated against it too.
RESOURCE_SLUG_MAX_LENGTH = 40


class OfferingReleaseStatuses(models.TextChoices):
    """Whether a release of an offering may still be ordered or moved to."""

    AVAILABLE = "available", "Available"
    DEPRECATED = "deprecated", "Deprecated"


class ReleaseUpgradePolicies(models.TextChoices):
    """Which releases a resource may move to: none; within its major.minor
    (patch); within its major version (minor); or any."""

    NONE = "none", "None"
    PATCH = "patch", "Patch"
    MINOR = "minor", "Minor"
    ANY = "any", "Any"


class ReleaseStabilities(models.TextChoices):
    """How stable a release is, from its SemVer pre-release identifier."""

    STABLE = "stable", "Stable"
    RC = "rc", "Release candidate"
    BETA = "beta", "Beta"
    ALPHA = "alpha", "Alpha"


# Least stable first.
RELEASE_STABILITY_ORDER = (
    ReleaseStabilities.ALPHA,
    ReleaseStabilities.BETA,
    ReleaseStabilities.RC,
    ReleaseStabilities.STABLE,
)


class UsernameGenerationPolicy(models.TextChoices):
    # The provider submits the usernames of the offering users.
    SERVICE_PROVIDER = "service_provider"
    # Usernames are <prefix><posix uid>, e.g. "anonym_9001", or a per-offering
    # counter ("anonym_00001") when no POSIX UID resolves. The prefix comes from
    # the "username_anonymized_prefix" account setting (offering, else provider).
    ANONYMIZED = "anonymized"
    # First and last name with a numerical suffix, e.g. "john_doe_01".
    FULL_NAME = "full_name"
    # The username field of the User model.
    WALDUR_USERNAME = "waldur_username"
    # The username field of the waldur_freeipa.Profile model.
    FREEIPA = "freeipa"
    # The username from an external identity provider.
    IDENTITY_CLAIM = "identity_claim"


class MarketplaceLayoutModes(models.TextChoices):
    """How HomePort lays out the marketplace."""

    CLASSIC = "classic", "Classic"
    SIDEBAR = "sidebar", "Sidebar"
    CAROUSEL = "carousel", "Carousel"


class MarketplaceCardStyles(models.TextChoices):
    """How HomePort draws an offering in the marketplace."""

    COMPACT = "compact", "Compact"
    DETAILED = "detailed", "Detailed"
    LIST = "list", "List"
    MINIMAL = "minimal", "Minimal"


class AttributeTypes(models.TextChoices):
    BOOLEAN = "boolean", "boolean"
    STRING = "string", "string"
    TEXT = "text", "text"
    INTEGER = "integer", "integer"
    CHOICE = "choice", "choice"
    LIST = "list", "list"


class StorageFolderPermissions(models.TextChoices):
    """Exported via OpenAPI as StorageFolderPermissionEnum."""

    GROUP_WRITE_SETGID = (
        "2770",
        "2770 - Group write, setgid (recommended for shared projects)",
    )
    WORLD_READ_SETGID = "2775", "2775 - Group write, world read, setgid"
    FULL_ACCESS_SETGID = "2777", "2777 - Full access, setgid (least secure)"
    GROUP_WRITE = "770", "770 - Group write, no setgid"
    WORLD_READ = "775", "775 - Group write, world read, no setgid"
    FULL_ACCESS = "777", "777 - Full access, no setgid"


class GlauthGroupKinds(models.TextChoices):
    PROJECT = "project", "project"
    PROVIDER_PROJECT = "provider_project", "provider_project"
    RESOURCE_ROLE = "resource_role", "resource_role"
    RESOURCE_PROJECT_ROLE = "resource_project_role", "resource_project_role"
    PERSONAL = "personal", "personal"


class SiteAgentRoles(models.TextChoices):
    """The roles a site agent has for an offering."""

    ORDER_PROCESSING = "order_processing"
    MEMBERSHIP_SYNC = "membership_sync"
    REPORTING = "reporting"
    USERNAME_MANAGEMENT = "username_management"


class AgentComponentFields(models.TextChoices):
    """Component fields the offering's components hold: compared, never imported."""

    MEASURED_UNIT = "measured_unit"
    UNIT_FACTOR = "unit_factor"
    ACCOUNTING_TYPE = "accounting_type"
    LABEL = "label"
    LIMIT = "limit"


class ConsistencyRules(models.TextChoices):
    """The rules an offering's site agent configuration is checked by."""

    SLURM_TRES = "slurm_component_tres"
    SLURM_BILLING_TYPE = "slurm_component_billing_type"
    DWDI_NODE_COMPONENT = "dwdi_node_component"
    DWDI_UNIT_FACTOR_REPORTING = "dwdi_unit_factor_reporting"
    CLUSTER_NAME = "slurm_cluster_name"
    SLURM_QOS_SWAP = "slurm_qos_swap"
    REQUIRED_SETTING = "required_backend_setting"
    PLAN_PRICES = "plan_component_price"


class OfferingMergeAreas(models.TextChoices):
    """Areas of the service a covered row belongs to. Shared with the frontend
    through the API, so the values are stable identifiers and the titles are
    what staff read."""

    RESOURCES_AND_ORDERS = "resources_and_orders", "Resources and orders"
    BILLING_HISTORY = "billing_history", "Billing history"
    INVOICES = "invoices", "Invoices"
    ACCOUNTS_AND_ACCESS = "accounts_and_access", "Accounts and access"
    OFFERING_CONFIGURATION = "offering_configuration", "Offering configuration"


class OfferingMergeEffects(models.TextChoices):
    """What a merge does to a covered row, derived from its strategy and kind."""

    MOVED = "moved", "Moved to the target"
    REWRITTEN = "rewritten", "Rewritten in place"
    RECOMPUTED = "recomputed", "Recomputed after the merge"
    DEDUPLICATED = "deduplicated", "Moved unless the target has it already"
    KEPT_ON_SOURCE = "kept_on_source", "Kept on the archived source"


class OrdererKinds(models.TextChoices):
    """Who places the order an order flow is described for."""

    ANY = "any", "Anyone (all branches)"
    STAFF = "staff", "Staff"
    ROLE = "role", "Role"
    PROVIDER_OWNER = "provider_owner", "Owner of the provider's organization"
    PROPOSAL = "proposal_allocation", "Proposal allocation"
    SYSTEM = "system", "Waldur (automatic)"


class AgentSecretRequirements(models.TextChoices):
    """How much a backend needs one of its secrets, most first."""

    REQUIRED = "required"
    REQUIRED_WITH_PARENT = "required_with_parent"
    OPTIONAL = "optional"
