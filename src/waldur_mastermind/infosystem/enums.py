from django.db import models
from django.utils.translation import gettext_lazy as _

FEATURE = "infosystem.enabled"
# The features of the modules, each working only while FEATURE is enabled too.
RESILIENCE = "infosystem.resilience"
COST_ESTIMATION = "infosystem.cost_estimation"
DISASTER_RECOVERY = "infosystem.disaster_recovery"
MODULES = (RESILIENCE, COST_ESTIMATION, DISASTER_RECOVERY)
# Deployment-wide: the portal shows no prices to anyone but staff and support.
# It switches the cost estimation off.
CONCEAL_PRICES = "marketplace.conceal_prices"


class InfosystemStates(models.TextChoices):
    DRAFT = "draft", _("Draft")
    ACTIVE = "active", _("Active")
    RETIRED = "retired", _("Retired")


class TemplateStates(models.TextChoices):
    DRAFT = "draft", _("Draft")
    PUBLISHED = "published", _("Published")


class EnvironmentKinds(models.TextChoices):
    PRODUCTION = "production", _("Production")
    STAGING = "staging", _("Staging")
    TEST = "test", _("Test")
    DEVELOPMENT = "development", _("Development")


def environment_kind_label(kind):
    return dict(EnvironmentKinds.choices).get(kind, kind)


class ComponentRoles(models.TextChoices):
    """One vocabulary for every aspect of an infosystem."""

    DATABASE = "database", _("Database")
    APPLICATION = "application", _("Application")
    WEB = "web", _("Web")
    # The way in: a bastion, a jump host, a VPN gateway.
    ACCESS = "access", _("Access")
    CACHE = "cache", _("Cache")
    QUEUE = "queue", _("Queue")
    LOAD_BALANCER = "load-balancer", _("Load balancer")
    MONITORING = "monitoring", _("Monitoring")
    OTHER = "other", _("Other")


class ComponentKinds(models.TextChoices):
    # Backed by resources in Waldur, found by a selector or bound by hand.
    BOUND = "bound", _("Bound")
    # Outside Waldur: described by declared values only.
    EXTERNAL = "external", _("External")
    # Not ordered yet: priced from its intended plan.
    PLANNED = "planned", _("Planned")
    # A component another infosystem of the organisation owns, used here too:
    # its resources are the owner's, and it binds none of its own.
    REFERENCE = "reference", _("Reference")


class SelectorTypes(models.TextChoices):
    RESOURCE = "resource"
    MANUAL = "manual"


class BindingOrigins(models.TextChoices):
    SELECTOR = "selector", _("Selector")
    MANUAL = "manual", _("Manual")


class DependencyTypes(models.TextChoices):
    # The dependant does not start, or does not work, without the other end.
    # Only these edges are kept free of cycles: they give a start order.
    DEPENDS_ON = "depends_on", _("Depends on")
    # Traffic flows between the two, but neither waits for the other.
    CONNECTS_TO = "connects_to", _("Connects to")


class DependencyCriticalities(models.TextChoices):
    # The dependant fails when the other end fails.
    HARD = "hard", _("Hard")
    # The dependant degrades but keeps working.
    SOFT = "soft", _("Soft")


class PromiseSources(models.TextChoices):
    # Stated in the provider's contract or service level agreement.
    CONTRACT = "contract", _("Contract")
    # What the provider aims for, without a commitment.
    TARGET = "target", _("Target")
    # What was observed over a past period.
    MEASURED = "measured", _("Measured")


class DependencyOrigins(models.TextChoices):
    # Suggested from what the cloud knows, such as security-group rules.
    DETECTED = "detected", _("Detected")
    USER = "user", _("User")


# Disaster recovery (DRIM, drim/v1beta1). The vocabulary below is the whole
# of what a DR service may tell Waldur (spec §9.5): no field outside it is
# stored.

DRIM_API_VERSION = "drim/v1beta1"
DRIM_PROTOCOL_VERSION = "1.0"


class DROperations(models.TextChoices):
    BACKUP = "backup", _("Backup")
    VALIDATE = "validate", _("Validate")
    RECOVER = "recover", _("Recover")
    ABORT = "abort", _("Abort")
    PRUNE = "prune", _("Prune")


class DRStates(models.TextChoices):
    PENDING = "PENDING", _("Pending")
    RUNNING = "RUNNING", _("Running")
    WAITING_INPUT = "WAITING_INPUT", _("Waiting for input")
    COMPLETED = "COMPLETED", _("Completed")
    FAILED = "FAILED", _("Failed")
    ABORTED = "ABORTED", _("Aborted")


TERMINAL_DR_STATES = frozenset({DRStates.COMPLETED, DRStates.FAILED, DRStates.ABORTED})


class DREvents(models.TextChoices):
    ACCEPTED = "accepted"
    STARTED = "started"
    STATE_CHANGED = "state-changed"
    PROGRESS = "progress"
    PACKAGE_STORED = "package-stored"
    VALIDATION_SUMMARY = "validation-summary"
    COMPLETED = "completed"
    FAILED = "failed"
    ABORTED = "aborted"


class DRStages(models.TextChoices):
    SNAPSHOT = "snapshot"
    ARTIFACT_CAPTURE = "artifact-capture"
    UPLOAD = "upload"
    RESTORE = "restore"
    VERIFY = "verify"
    CLEANUP = "cleanup"


class DRSteps(models.TextChoices):
    """Where in a stage the work is, for a progress event's ``detail``: a
    fixed vocabulary, so no backend detail crosses the §9.5 boundary."""

    PREPARING = "preparing"  # making the disk readable: a copy, an image
    READING = "reading"  # reading the disk into the package
    STORED = "stored"  # the artifact is complete in the store
    FINALIZING = "finalizing"  # manifest, index and checksums
    WAITING = "waiting"  # held at a gate until someone acts
    BOOTING = "booting"  # a restored machine is starting


class DRReasonCodes(models.TextChoices):
    INPUT_TIMEOUT = "input-timeout"
    STORAGE_ERROR = "storage-error"
    VALIDATION_FAILED = "validation-failed"
    PRECONDITION_FAILED = "precondition-failed"
    ABORTED = "aborted"
    INTERNAL_ERROR = "internal-error"
    BASE_UNAVAILABLE = "base-unavailable"


class DRFailureCauses(models.TextChoices):
    """Why a DR operation failed or was aborted (DRIM §9.7): an enumerated
    cause, each belonging to exactly one reason code. ``service-silent`` is
    Waldur's own: the watchdog failed an operation whose DR service fell
    silent, so a DR service never reports it."""

    # precondition-failed
    TARGET_NOT_CONFIGURED = "target-not-configured"
    PROJECT_NOT_ALLOWED = "project-not-allowed"
    STORE_MISMATCH = "store-mismatch"
    STORE_NOT_CONFIGURED = "store-not-configured"
    PROFILE_MISSING = "profile-missing"
    SIGNING_KEY_MISSING = "signing-key-missing"
    SCHEMA_INVALID = "schema-invalid"
    DEPENDENCY_CYCLE = "dependency-cycle"
    UNSUPPORTED_OPERATION = "unsupported-operation"
    STARTUP_GATE_REFUSED = "startup-gate-refused"
    STARTUP_GATE_FAILED = "startup-gate-failed"
    PROBE_IMAGE_UNUSABLE = "probe-image-unusable"
    FLAVOR_UNAVAILABLE = "flavor-unavailable"
    PACKAGE_MISSING = "package-missing"
    # validation-failed
    INDEX_MISMATCH = "index-mismatch"
    INDEX_IDENTITY_MISMATCH = "index-identity-mismatch"
    ARTIFACT_MISMATCH = "artifact-mismatch"
    ARTIFACT_MISSING = "artifact-missing"
    MANIFEST_INVALID = "manifest-invalid"
    # storage-error
    STORE_UNREACHABLE = "store-unreachable"
    STORE_DENIED = "store-denied"
    OBJECT_MISSING = "object-missing"
    UPLOAD_FAILED = "upload-failed"
    # input-timeout
    GATE_TIMED_OUT = "gate-timed-out"
    # internal-error
    CLOUD_API_ERROR = "cloud-api-error"
    QUOTA_EXCEEDED = "quota-exceeded"
    BOOT_TIMEOUT = "boot-timeout"
    BOOT_FAILED = "boot-failed"
    GUEST_UNREACHABLE = "guest-unreachable"
    IMAGE_UPLOAD_FAILED = "image-upload-failed"
    UNEXPECTED = "unexpected"
    SERVICE_SILENT = "service-silent"
    # aborted, on the aborted event
    ABORT_REQUESTED = "abort-requested"
    INTERRUPTED = "interrupted"
    OPERATOR_ABORT = "operator-abort"


# The reason code each cause belongs to.
DR_FAILURE_REASON_CODES = {
    **dict.fromkeys(
        (
            DRFailureCauses.TARGET_NOT_CONFIGURED,
            DRFailureCauses.PROJECT_NOT_ALLOWED,
            DRFailureCauses.STORE_MISMATCH,
            DRFailureCauses.STORE_NOT_CONFIGURED,
            DRFailureCauses.PROFILE_MISSING,
            DRFailureCauses.SIGNING_KEY_MISSING,
            DRFailureCauses.SCHEMA_INVALID,
            DRFailureCauses.DEPENDENCY_CYCLE,
            DRFailureCauses.UNSUPPORTED_OPERATION,
            DRFailureCauses.STARTUP_GATE_REFUSED,
            DRFailureCauses.STARTUP_GATE_FAILED,
            DRFailureCauses.PROBE_IMAGE_UNUSABLE,
            DRFailureCauses.FLAVOR_UNAVAILABLE,
            DRFailureCauses.PACKAGE_MISSING,
        ),
        DRReasonCodes.PRECONDITION_FAILED,
    ),
    **dict.fromkeys(
        (
            DRFailureCauses.INDEX_MISMATCH,
            DRFailureCauses.INDEX_IDENTITY_MISMATCH,
            DRFailureCauses.ARTIFACT_MISMATCH,
            DRFailureCauses.ARTIFACT_MISSING,
            DRFailureCauses.MANIFEST_INVALID,
        ),
        DRReasonCodes.VALIDATION_FAILED,
    ),
    **dict.fromkeys(
        (
            DRFailureCauses.STORE_UNREACHABLE,
            DRFailureCauses.STORE_DENIED,
            DRFailureCauses.OBJECT_MISSING,
            DRFailureCauses.UPLOAD_FAILED,
        ),
        DRReasonCodes.STORAGE_ERROR,
    ),
    DRFailureCauses.GATE_TIMED_OUT: DRReasonCodes.INPUT_TIMEOUT,
    **dict.fromkeys(
        (
            DRFailureCauses.CLOUD_API_ERROR,
            DRFailureCauses.QUOTA_EXCEEDED,
            DRFailureCauses.BOOT_TIMEOUT,
            DRFailureCauses.BOOT_FAILED,
            DRFailureCauses.GUEST_UNREACHABLE,
            DRFailureCauses.IMAGE_UPLOAD_FAILED,
            DRFailureCauses.UNEXPECTED,
            DRFailureCauses.SERVICE_SILENT,
        ),
        DRReasonCodes.INTERNAL_ERROR,
    ),
    **dict.fromkeys(
        (
            DRFailureCauses.ABORT_REQUESTED,
            DRFailureCauses.INTERRUPTED,
            DRFailureCauses.OPERATOR_ABORT,
        ),
        DRReasonCodes.ABORTED,
    ),
}
# Only Waldur records these.
WALDUR_ONLY_DR_FAILURE_CAUSES = (DRFailureCauses.SERVICE_SILENT,)


class DRFailureResources(models.TextChoices):
    """The kind of thing a failure concerns (DRIM §9.7 ``resource``)."""

    COMPUTE = "compute"
    VOLUME = "volume"
    IMAGE = "image"
    NETWORK = "network"
    STORE = "store"
    QUOTA = "quota"


class DRFailureLimits(models.TextChoices):
    """The quota a failure hit (DRIM §9.7 ``limit``)."""

    INSTANCES = "instances"
    CORES = "cores"
    RAM = "ram"
    VOLUMES = "volumes"
    GIGABYTES = "gigabytes"
    SNAPSHOTS = "snapshots"
    PORTS = "ports"
    NETWORKS = "networks"
    SUBNETS = "subnets"
    ROUTERS = "routers"
    FLOATING_IPS = "floating-ips"
    SECURITY_GROUPS = "security-groups"
    SECURITY_GROUP_RULES = "security-group-rules"
    KEY_PAIRS = "key-pairs"


class DRRecoveryPhases(models.TextChoices):
    """The two phases of a recovery's boot (DRIM §9.6): infrastructure boots
    before the before-applications gates, applications after them."""

    INFRASTRUCTURE = "infrastructure"
    APPLICATIONS = "applications"


class DREventSources(models.TextChoices):
    """Who wrote an event of an operation's timeline: the DR service, or
    Waldur when it ended the operation itself (a gate timeout, an abort, the
    watchdog)."""

    SERVICE = "service", _("DR service")
    WALDUR = "waldur", _("Portal")


class DRConsistency(models.TextChoices):
    CRASH = "crash", _("Crash-consistent")
    QUIESCED = "quiesced", _("Quiesced")


class DREncryption(models.TextChoices):
    NONE = "none", _("None")
    CLIENT_SIDE = "client-side", _("Client-side")
    SSE_KMS = "sse-kms", _("Server-side with KMS")


# Defined by the specification, but no DR service encrypts packages itself yet:
# a package sent to such a store would be plain text.
UNSUPPORTED_DR_ENCRYPTION = frozenset({DREncryption.CLIENT_SIDE})
UNSUPPORTED_DR_ENCRYPTION_MESSAGE = _(
    "Client-side encryption is not available yet: no DR service encrypts "
    "packages itself. Choose server-side encryption with KMS or none."
)


class DRAddressModes(models.TextChoices):
    STATIC_REMAP = "static-remap", _("Remap static addresses")
    DHCP = "dhcp", _("DHCP")
    PRESERVE = "preserve", _("Preserve addresses")


class DRValidationVerdicts(models.TextChoices):
    """A validation run's verdict (DRIM §8): a run that could not establish
    what it set out to is inconclusive, never passed."""

    PASSED = "passed", _("Passed")
    FAILED = "failed", _("Failed")
    INCONCLUSIVE = "inconclusive", _("Inconclusive")


class DRCheckVerdicts(models.TextChoices):
    """The verdict of one check or level: a level whose checks were all
    skipped, or a stub that cannot honour its contract (§8.3), is skipped."""

    PASSED = "passed", _("Passed")
    FAILED = "failed", _("Failed")
    INCONCLUSIVE = "inconclusive", _("Inconclusive")
    SKIPPED = "skipped", _("Skipped")


class DRValidationLevels(models.TextChoices):
    """The check levels of DRIM §8.1, in the order they run."""

    PACKAGE = "package", _("Package")
    INFRASTRUCTURE = "infrastructure", _("Infrastructure")
    CONNECTIVITY = "connectivity", _("Connectivity")
    APPLICATION = "application", _("Application")


class DRProtectionStatuses(models.TextChoices):
    """Whether the newest package keeps to the RPO: ok when it is younger,
    stale when it is older or there is none, none when no RPO is declared."""

    OK = "ok"
    STALE = "stale"
    NONE = "none"


class DRGateOperations(models.TextChoices):
    """The operations that stop at gates (DRIM §9.6): those that restore
    something. A backup has none."""

    RECOVER = "recover", _("Recover")
    VALIDATE = "validate", _("Validate")
    FAILBACK = "failback", _("Failback")


class DRGatePositions(models.TextChoices):
    """Where in an operation a gate stops it, in the order an operation
    passes them (DRIM §9.6)."""

    BEFORE_FREEZE = "before-freeze", _("Before writes stop at the DR site")
    BEFORE_TRANSFER = "before-transfer", _("Before the transfer")
    AFTER_RESTORE = "after-restore", _("After the volumes are restored")
    BEFORE_LEVEL = "before-level", _("Before a boot level")
    BEFORE_APPLICATIONS = "before-applications", _("Before the applications")
    BEFORE_CHECKS = "before-checks", _("Before the application checks")
    BEFORE_SWITCHOVER = "before-switchover", _("Before traffic moves back")
    BEFORE_HANDOVER = "before-handover", _("Before the hand-over")
    BEFORE_TEARDOWN = "before-teardown", _("Before the validation clone is deleted")
    BEFORE_DECOMMISSION = (
        "before-decommission",
        _("Before the DR site's copy is deleted"),
    )


# The positions each operation has, in the order it passes them.
DR_GATE_POSITIONS_BY_OPERATION: dict[str, tuple[str, ...]] = {
    DRGateOperations.RECOVER: (
        DRGatePositions.BEFORE_TRANSFER,
        DRGatePositions.AFTER_RESTORE,
        DRGatePositions.BEFORE_LEVEL,
        DRGatePositions.BEFORE_APPLICATIONS,
        DRGatePositions.BEFORE_CHECKS,
        DRGatePositions.BEFORE_HANDOVER,
    ),
    DRGateOperations.VALIDATE: (
        DRGatePositions.BEFORE_TRANSFER,
        DRGatePositions.AFTER_RESTORE,
        DRGatePositions.BEFORE_LEVEL,
        DRGatePositions.BEFORE_APPLICATIONS,
        DRGatePositions.BEFORE_CHECKS,
        DRGatePositions.BEFORE_TEARDOWN,
    ),
    DRGateOperations.FAILBACK: (
        DRGatePositions.BEFORE_FREEZE,
        DRGatePositions.BEFORE_TRANSFER,
        DRGatePositions.AFTER_RESTORE,
        DRGatePositions.BEFORE_LEVEL,
        DRGatePositions.BEFORE_APPLICATIONS,
        DRGatePositions.BEFORE_CHECKS,
        DRGatePositions.BEFORE_SWITCHOVER,
        DRGatePositions.BEFORE_HANDOVER,
        DRGatePositions.BEFORE_DECOMMISSION,
    ),
}


class DRGateKinds(models.TextChoices):
    # Distinct DR approvers, never the one who asked for the recovery.
    APPROVAL = "approval", _("Approval")
    # Custodians of the named secrets confirm they supplied them on the
    # target; the values never reach the portal.
    SECRET = "secret", _("Secret confirmation")
    # A step someone performs and marks done.
    MANUAL = "manual", _("Manual step")


class DRGateRunStates(models.TextChoices):
    PENDING = "pending", _("Pending")
    CLEARED = "cleared", _("Cleared")
    TIMED_OUT = "timed-out", _("Timed out")


class DRGateActionKinds(models.TextChoices):
    APPROVE = "approve", _("Approved")
    CONFIRM = "confirm", _("Confirmed a secret")
    COMPLETE = "complete", _("Completed")


class DRPlanRowTypes(models.TextChoices):
    """A row of an operation's plan, or a stage of a recovery plan."""

    STEP = "step", "Step"
    GATE = "gate", "Gate"


class AvailabilityStatuses(models.TextChoices):
    """Statuses of a result."""

    KNOWN = "known"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


class AvailabilityMethods(models.TextChoices):
    """How the service figure was found: every state of the sites enumerated,
    or, beyond MAX_ENUMERATED_SITES sites, the product of the components'
    values."""

    EXACT = "exact"
    APPROXIMATE = "approximate"


class AvailabilityExclusionReasons(models.TextChoices):
    """Why a component does not count toward the service figure."""

    SOFT_DEPENDENCY = "soft-dependency"
    NOT_CRITICAL = "not-critical"
    OFF_PATH = "off-path"
    OPERATOR_ACCESS = "operator-access"
    HIDDEN = "hidden"


class SinglePointOfFailureReasons(models.TextChoices):
    """Why a component on the path is a single point of failure."""

    SINGLE_COPY = "single-copy"
    SINGLE_SITE = "single-site"


class DRPlanStages(models.TextChoices):
    """The steps of a recover, validate or failback operation, in run order."""

    FREEZE = "freeze"
    CAPTURE = "capture"
    TRANSFER = "transfer"
    RESTORE = "restore"
    BOOT = "boot"
    CHECKS = "checks"
    SWITCHOVER = "switchover"
    HANDOVER = "handover"
    TEARDOWN = "teardown"
    DECOMMISSION = "decommission"


class DRPlanFindingCodes(models.TextChoices):
    """What stands in the way of a plan's operation."""

    NO_APPROVER = "no-approver"
    NO_CUSTODIAN = "no-custodian"
    OVER_RTO = "over-rto"
    TIMEOUT_OVER_RTO = "timeout-over-rto"
    MISSING_LEVEL = "missing-level"
    NO_ROLES = "no-roles"
    UNSUPPORTED = "unsupported"
    LEVEL_CONFLICT = "level-conflict"


class DRSupportLevels(models.TextChoices):
    """How well a target supports a capability, best first."""

    FAITHFUL = "faithful"
    DEGRADED = "degraded"
    DROPPED = "dropped"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class DRRecoveryBases(models.TextChoices):
    """What the estimate of a recovery plan's stage rests on."""

    MEASURED_VALIDATION = "measured-validation"
    MEASURED_BACKUP = "measured-backup"
    DESCRIPTOR = "descriptor"
    DEFAULT = "default"


class DRRecoveryGapKinds(models.TextChoices):
    """What a recovery would miss."""

    SECRET_WITHOUT_SOURCE = "secret-without-source"
    COMPONENT_WITHOUT_CHECKS = "component-without-checks"
    SINGLE_POINT_OF_FAILURE = "single-point-of-failure"
    NO_TARGET_PROFILE = "no-target-profile"
    NO_PACKAGE = "no-package"


class ServiceCharges(models.TextChoices):
    """How often a service's cost is charged."""

    MONTHLY = "monthly"
    ONE_TIME = "one_time"
