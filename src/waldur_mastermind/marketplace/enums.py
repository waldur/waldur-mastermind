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


class OfferingStates:
    DRAFT = 1
    ACTIVE = 2
    PAUSED = 3
    ARCHIVED = 4
    UNAVAILABLE = 5

    CHOICES = (
        (DRAFT, "Draft"),
        (ACTIVE, "Active"),
        (PAUSED, "Paused"),
        (ARCHIVED, "Archived"),
        (UNAVAILABLE, "Unavailable"),
    )

    ISD_ALLOWED_STATES = (ACTIVE, PAUSED, UNAVAILABLE)

    VALUES = [val for (_, val) in CHOICES]


class RobotAccountStates:
    REQUESTED = 1
    CREATING = 2
    OK = 3
    REQUESTED_DELETION = 4
    DELETED = 5
    ERROR = 6

    CHOICES = (
        (REQUESTED, "Requested"),
        (CREATING, "Creating"),
        (OK, "OK"),
        (REQUESTED_DELETION, "Requested deletion"),
        (DELETED, "Deleted"),
        (ERROR, "Error"),
    )

    VALUES = [val for (_, val) in CHOICES]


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


class OfferingUserStates:
    # creation flow
    CREATION_REQUESTED = 1
    CREATING = 2
    PENDING_ACCOUNT_LINKING = 3
    PENDING_ADDITIONAL_VALIDATION = 4
    OK = 5
    # removal flow
    DELETION_REQUESTED = 6
    DELETING = 7
    DELETED = 8
    # error states
    ERROR_CREATING = 9
    ERROR_DELETING = 10

    CHOICES = (
        (CREATION_REQUESTED, "Requested"),
        (CREATING, "Creating"),
        (PENDING_ACCOUNT_LINKING, "Pending account linking"),
        (PENDING_ADDITIONAL_VALIDATION, "Pending additional validation"),
        (OK, "OK"),
        (DELETION_REQUESTED, "Requested deletion"),
        (DELETING, "Deleting"),
        (DELETED, "Deleted"),
        (ERROR_CREATING, "Error creating"),
        (ERROR_DELETING, "Error deleting"),
    )

    VALUES = [val for (_, val) in CHOICES]

    # States in which the account is (or is about to be) present at the provider.
    LIVE_STATES = (
        CREATION_REQUESTED,
        CREATING,
        PENDING_ACCOUNT_LINKING,
        PENDING_ADDITIONAL_VALIDATION,
        OK,
        ERROR_CREATING,
    )
    # States an account passes through on its way out; a returning member is
    # restored from any of them.
    DELETION_FLOW_STATES = (DELETION_REQUESTED, DELETING, ERROR_DELETING, DELETED)


OfferingUserStatesType = Literal[
    "Requested",
    "Creating",
    "Pending account linking",
    "Pending additional validation",
    "OK",
    "Requested deletion",
    "Deleting",
    "Deleted",
    "Error creating",
    "Error deleting",
]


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


class OrderTypes:
    CREATE = 1
    UPDATE = 2
    TERMINATE = 3
    RESTORE = 4

    CHOICES = (
        (CREATE, "Create"),
        (UPDATE, "Update"),
        (TERMINATE, "Terminate"),
        (RESTORE, "Restore"),
    )

    VALUES = [val for (_, val) in CHOICES]


class CategoryColumnWidget(models.TextChoices):
    CSV = "csv", "csv"
    FILESIZE = "filesize", "filesize"
    ATTACHED_INSTANCE = "attached_instance", "attached_instance"


class OrderStates:
    PENDING_START_DATE = 9
    PENDING_PROJECT = 8
    PENDING_CONSUMER = 1
    PENDING_PROVIDER = 7
    EXECUTING = 2
    DONE = 3
    ERRED = 4
    CANCELED = 5
    REJECTED = 6

    CHOICES = (
        (PENDING_CONSUMER, "pending-consumer"),
        (PENDING_PROVIDER, "pending-provider"),
        (PENDING_PROJECT, "pending-project"),
        (PENDING_START_DATE, "pending-start-date"),
        (EXECUTING, "executing"),
        (DONE, "done"),
        (ERRED, "erred"),
        (CANCELED, "canceled"),
        (REJECTED, "rejected"),
    )

    TERMINAL_STATES = {DONE, ERRED, CANCELED, REJECTED}
    PENDING_STATES = {
        PENDING_CONSUMER,
        PENDING_PROVIDER,
        PENDING_PROJECT,
        PENDING_START_DATE,
        EXECUTING,
    }
    # Past review the purchase order and the rest of the order can no longer
    # change, so reaching one of these first counts as the order's approval.
    # ERRED is left out: an order can also fail while still pending.
    APPROVED_STATES = {PENDING_START_DATE, EXECUTING, DONE}
    VALUES = [val for (_, val) in CHOICES]


OrderStatesType = Literal[
    "pending-consumer",
    "pending-provider",
    "pending-project",
    "pending-start-date",
    "executing",
    "done",
    "erred",
    "canceled",
    "rejected",
]


class ResourceStates:
    CREATING = 1
    OK = 2
    ERRED = 3
    UPDATING = 4
    TERMINATING = 5
    TERMINATED = 6

    CHOICES = (
        (CREATING, "Creating"),
        (OK, "OK"),
        (ERRED, "Erred"),
        (UPDATING, "Updating"),
        (TERMINATING, "Terminating"),
        (TERMINATED, "Terminated"),
    )
    VALUES = [val for (_, val) in CHOICES]


ResourceStatesType = Literal[
    "Creating",
    "OK",
    "Erred",
    "Updating",
    "Terminating",
    "Terminated",
]


class MaintenanceState:
    DRAFT = 1
    SCHEDULED = 2
    IN_PROGRESS = 3
    COMPLETED = 4
    CANCELLED = 5

    CHOICES = (
        (DRAFT, "Draft"),
        (SCHEDULED, "Scheduled"),
        (IN_PROGRESS, "In progress"),
        (COMPLETED, "Completed"),
        (CANCELLED, "Cancelled"),
    )


class MaintenanceType:
    SCHEDULED = 1
    EMERGENCY = 2
    SECURITY = 3
    UPGRADE = 4
    PATCH = 5

    CHOICES = (
        (SCHEDULED, "Scheduled maintenance"),
        (EMERGENCY, "Emergency maintenance"),
        (SECURITY, "Security maintenance"),
        (UPGRADE, "System upgrade"),
        (PATCH, "Patch deployment"),
    )


class ImpactLevel:
    NO_IMPACT = 1
    DEGRADED_PERFORMANCE = 2
    PARTIAL_OUTAGE = 3
    FULL_OUTAGE = 4

    CHOICES = (
        (NO_IMPACT, "No impact"),
        (DEGRADED_PERFORMANCE, "Degraded performance"),
        (PARTIAL_OUTAGE, "Partial outage"),
        (FULL_OUTAGE, "Full outage"),
    )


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


class ServiceAccountState:
    OK = 1
    CLOSED = 2
    ERRED = 3
    CHOICES = (
        (OK, "OK"),
        (CLOSED, "Closed"),
        (ERRED, "Erred"),
    )

    VALUES = [val for (_, val) in CHOICES]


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


ServiceAccountStatesType = Literal[
    "OK",
    "Closed",
    "Erred",
]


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


SUPPORT_OFFERING = "Support.OfferingTemplate"
BOOKING_OFFERING = "Marketplace.Booking"
BASIC_OFFERING = "Marketplace.Basic"
OPENSTACK_TENANT_OFFERING = "OpenStack.Tenant"
OPENSTACK_INSTANCE_OFFERING = "OpenStack.Instance"
OPENSTACK_VOLUME_OFFERING = "OpenStack.Volume"
RANCHER_OFFERING = "Marketplace.Rancher"
VMWARE_VM_OFFERING = "VMware.VirtualMachine"
REMOTE_OFFERING = "Waldur.RemoteOffering"
SCRIPT_OFFERING = "Marketplace.Script"
SLURM_OFFERING = "SlurmInvoices.SlurmPackage"
SITE_AGENT_OFFERING = "Marketplace.SiteAgent"
OPENPORTAL_OFFERING = "Marketplace.OpenPortal"
OPENPORTAL_REMOTE_OFFERING = "Marketplace.OpenPortalRemote"
LEXIS_OFFERING = "LEXIS"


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


class OrderFlowChoices:
    """Choice sets of the offering order-flow description."""

    STEPS = (
        "placed",
        "consumer_review",
        "project_start",
        "provider_review",
        "start_date",
        "execution",
        "done",
    )
    ACTORS = ("consumer", "provider", "scheduler", "backend")
    TERMINALS = ("rejected", "canceled", "erred")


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
