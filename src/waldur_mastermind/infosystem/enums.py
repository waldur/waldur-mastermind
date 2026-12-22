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


class InfosystemStates:
    DRAFT = "draft"
    ACTIVE = "active"
    RETIRED = "retired"

    CHOICES = (
        (DRAFT, _("Draft")),
        (ACTIVE, _("Active")),
        (RETIRED, _("Retired")),
    )


class TemplateStates:
    DRAFT = "draft"
    PUBLISHED = "published"

    CHOICES = (
        (DRAFT, _("Draft")),
        (PUBLISHED, _("Published")),
    )


class EnvironmentKinds:
    PRODUCTION = "production"
    STAGING = "staging"
    TEST = "test"
    DEVELOPMENT = "development"

    CHOICES = (
        (PRODUCTION, _("Production")),
        (STAGING, _("Staging")),
        (TEST, _("Test")),
        (DEVELOPMENT, _("Development")),
    )

    @classmethod
    def label(cls, kind):
        return dict(cls.CHOICES).get(kind, kind)


class ComponentRoles:
    """One vocabulary for every aspect of an infosystem."""

    DATABASE = "database"
    APPLICATION = "application"
    WEB = "web"
    # The way in: a bastion, a jump host, a VPN gateway.
    ACCESS = "access"
    CACHE = "cache"
    QUEUE = "queue"
    LOAD_BALANCER = "load-balancer"
    MONITORING = "monitoring"
    OTHER = "other"

    CHOICES = (
        (DATABASE, _("Database")),
        (APPLICATION, _("Application")),
        (WEB, _("Web")),
        (ACCESS, _("Access")),
        (CACHE, _("Cache")),
        (QUEUE, _("Queue")),
        (LOAD_BALANCER, _("Load balancer")),
        (MONITORING, _("Monitoring")),
        (OTHER, _("Other")),
    )


class ComponentKinds:
    # Backed by resources in Waldur, found by a selector or bound by hand.
    BOUND = "bound"
    # Outside Waldur: described by declared values only.
    EXTERNAL = "external"
    # Not ordered yet: priced from its intended plan.
    PLANNED = "planned"
    # A component another infosystem of the organisation owns, used here too:
    # its resources are the owner's, and it binds none of its own.
    REFERENCE = "reference"

    CHOICES = (
        (BOUND, _("Bound")),
        (EXTERNAL, _("External")),
        (PLANNED, _("Planned")),
        (REFERENCE, _("Reference")),
    )


class SelectorTypes:
    RESOURCE = "resource"
    MANUAL = "manual"

    CHOICES = (RESOURCE, MANUAL)


class BindingOrigins:
    SELECTOR = "selector"
    MANUAL = "manual"

    CHOICES = (
        (SELECTOR, _("Selector")),
        (MANUAL, _("Manual")),
    )


class DependencyTypes:
    # The dependant does not start, or does not work, without the other end.
    # Only these edges are kept free of cycles: they give a start order.
    DEPENDS_ON = "depends_on"
    # Traffic flows between the two, but neither waits for the other.
    CONNECTS_TO = "connects_to"

    CHOICES = (
        (DEPENDS_ON, _("Depends on")),
        (CONNECTS_TO, _("Connects to")),
    )


class DependencyCriticalities:
    # The dependant fails when the other end fails.
    HARD = "hard"
    # The dependant degrades but keeps working.
    SOFT = "soft"

    CHOICES = (
        (HARD, _("Hard")),
        (SOFT, _("Soft")),
    )


class PromiseSources:
    # Stated in the provider's contract or service level agreement.
    CONTRACT = "contract"
    # What the provider aims for, without a commitment.
    TARGET = "target"
    # What was observed over a past period.
    MEASURED = "measured"

    CHOICES = (
        (CONTRACT, _("Contract")),
        (TARGET, _("Target")),
        (MEASURED, _("Measured")),
    )


class DependencyOrigins:
    # Suggested from what the cloud knows, such as security-group rules.
    DETECTED = "detected"
    USER = "user"

    CHOICES = (
        (DETECTED, _("Detected")),
        (USER, _("User")),
    )


# Disaster recovery (DRIM, drim/v1beta1). The vocabulary below is the whole
# of what a DR service may tell Waldur (spec §9.5): no field outside it is
# stored.

DRIM_API_VERSION = "drim/v1beta1"
DRIM_PROTOCOL_VERSION = "1.0"


class DROperations:
    BACKUP = "backup"
    VALIDATE = "validate"
    RECOVER = "recover"
    ABORT = "abort"
    PRUNE = "prune"

    CHOICES = (
        (BACKUP, _("Backup")),
        (VALIDATE, _("Validate")),
        (RECOVER, _("Recover")),
        (ABORT, _("Abort")),
        (PRUNE, _("Prune")),
    )


class DRStates:
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    WAITING_INPUT = "WAITING_INPUT"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    ABORTED = "ABORTED"

    CHOICES = (
        (PENDING, _("Pending")),
        (RUNNING, _("Running")),
        (WAITING_INPUT, _("Waiting for input")),
        (COMPLETED, _("Completed")),
        (FAILED, _("Failed")),
        (ABORTED, _("Aborted")),
    )
    TERMINAL = (COMPLETED, FAILED, ABORTED)


class DREvents:
    ACCEPTED = "accepted"
    STARTED = "started"
    STATE_CHANGED = "state-changed"
    PROGRESS = "progress"
    PACKAGE_STORED = "package-stored"
    VALIDATION_SUMMARY = "validation-summary"
    COMPLETED = "completed"
    FAILED = "failed"
    ABORTED = "aborted"

    ALL = (
        ACCEPTED,
        STARTED,
        STATE_CHANGED,
        PROGRESS,
        PACKAGE_STORED,
        VALIDATION_SUMMARY,
        COMPLETED,
        FAILED,
        ABORTED,
    )


class DRStages:
    SNAPSHOT = "snapshot"
    ARTIFACT_CAPTURE = "artifact-capture"
    UPLOAD = "upload"
    RESTORE = "restore"
    VERIFY = "verify"
    CLEANUP = "cleanup"

    ALL = (SNAPSHOT, ARTIFACT_CAPTURE, UPLOAD, RESTORE, VERIFY, CLEANUP)


class DRSteps:
    """Where in a stage the work is, for a progress event's ``detail``: a
    fixed vocabulary, so no backend detail crosses the §9.5 boundary."""

    PREPARING = "preparing"  # making the disk readable: a copy, an image
    READING = "reading"  # reading the disk into the package
    STORED = "stored"  # the artifact is complete in the store
    FINALIZING = "finalizing"  # manifest, index and checksums
    WAITING = "waiting"  # held at a gate until someone acts
    BOOTING = "booting"  # a restored machine is starting

    ALL = (PREPARING, READING, STORED, FINALIZING, WAITING, BOOTING)


class DRReasonCodes:
    INPUT_TIMEOUT = "input-timeout"
    STORAGE_ERROR = "storage-error"
    VALIDATION_FAILED = "validation-failed"
    PRECONDITION_FAILED = "precondition-failed"
    ABORTED = "aborted"
    INTERNAL_ERROR = "internal-error"
    BASE_UNAVAILABLE = "base-unavailable"

    ALL = (
        INPUT_TIMEOUT,
        STORAGE_ERROR,
        VALIDATION_FAILED,
        PRECONDITION_FAILED,
        ABORTED,
        INTERNAL_ERROR,
        BASE_UNAVAILABLE,
    )


class DRFailureCauses:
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
    REASON_CODES = {
        **dict.fromkeys(
            (
                TARGET_NOT_CONFIGURED,
                PROJECT_NOT_ALLOWED,
                STORE_MISMATCH,
                STORE_NOT_CONFIGURED,
                PROFILE_MISSING,
                SIGNING_KEY_MISSING,
                SCHEMA_INVALID,
                DEPENDENCY_CYCLE,
                UNSUPPORTED_OPERATION,
                STARTUP_GATE_REFUSED,
                STARTUP_GATE_FAILED,
                PROBE_IMAGE_UNUSABLE,
                FLAVOR_UNAVAILABLE,
                PACKAGE_MISSING,
            ),
            DRReasonCodes.PRECONDITION_FAILED,
        ),
        **dict.fromkeys(
            (
                INDEX_MISMATCH,
                INDEX_IDENTITY_MISMATCH,
                ARTIFACT_MISMATCH,
                ARTIFACT_MISSING,
                MANIFEST_INVALID,
            ),
            DRReasonCodes.VALIDATION_FAILED,
        ),
        **dict.fromkeys(
            (STORE_UNREACHABLE, STORE_DENIED, OBJECT_MISSING, UPLOAD_FAILED),
            DRReasonCodes.STORAGE_ERROR,
        ),
        GATE_TIMED_OUT: DRReasonCodes.INPUT_TIMEOUT,
        **dict.fromkeys(
            (
                CLOUD_API_ERROR,
                QUOTA_EXCEEDED,
                BOOT_TIMEOUT,
                BOOT_FAILED,
                GUEST_UNREACHABLE,
                IMAGE_UPLOAD_FAILED,
                UNEXPECTED,
                SERVICE_SILENT,
            ),
            DRReasonCodes.INTERNAL_ERROR,
        ),
        **dict.fromkeys(
            (ABORT_REQUESTED, INTERRUPTED, OPERATOR_ABORT), DRReasonCodes.ABORTED
        ),
    }
    ALL = tuple(REASON_CODES)
    # Only Waldur records these.
    WALDUR_ONLY = (SERVICE_SILENT,)


class DRFailureResources:
    """The kind of thing a failure concerns (DRIM §9.7 ``resource``)."""

    COMPUTE = "compute"
    VOLUME = "volume"
    IMAGE = "image"
    NETWORK = "network"
    STORE = "store"
    QUOTA = "quota"

    ALL = (COMPUTE, VOLUME, IMAGE, NETWORK, STORE, QUOTA)


class DRFailureLimits:
    """The quota a failure hit (DRIM §9.7 ``limit``)."""

    ALL = (
        "instances",
        "cores",
        "ram",
        "volumes",
        "gigabytes",
        "snapshots",
        "ports",
        "networks",
        "subnets",
        "routers",
        "floating-ips",
        "security-groups",
        "security-group-rules",
        "key-pairs",
    )


class DRRecoveryPhases:
    """The two phases of a recovery's boot (DRIM §9.6): infrastructure boots
    before the before-applications gates, applications after them."""

    INFRASTRUCTURE = "infrastructure"
    APPLICATIONS = "applications"

    ALL = (INFRASTRUCTURE, APPLICATIONS)


class DREventSources:
    """Who wrote an event of an operation's timeline: the DR service, or
    Waldur when it ended the operation itself (a gate timeout, an abort, the
    watchdog)."""

    SERVICE = "service"
    WALDUR = "waldur"

    CHOICES = ((SERVICE, _("DR service")), (WALDUR, _("Portal")))


class DRConsistency:
    CRASH = "crash"
    QUIESCED = "quiesced"

    CHOICES = ((CRASH, _("Crash-consistent")), (QUIESCED, _("Quiesced")))


class DREncryption:
    NONE = "none"
    CLIENT_SIDE = "client-side"
    SSE_KMS = "sse-kms"

    CHOICES = (
        (NONE, _("None")),
        (CLIENT_SIDE, _("Client-side")),
        (SSE_KMS, _("Server-side with KMS")),
    )
    # Defined by the specification, but no DR service encrypts packages
    # itself yet: a package sent to such a store would be plain text.
    UNSUPPORTED = (CLIENT_SIDE,)
    UNSUPPORTED_MESSAGE = _(
        "Client-side encryption is not available yet: no DR service encrypts "
        "packages itself. Choose server-side encryption with KMS or none."
    )


class DRAddressModes:
    STATIC_REMAP = "static-remap"
    DHCP = "dhcp"
    PRESERVE = "preserve"

    CHOICES = (
        (STATIC_REMAP, _("Remap static addresses")),
        (DHCP, _("DHCP")),
        (PRESERVE, _("Preserve addresses")),
    )


class DRValidationVerdicts:
    """A validation run's verdict (DRIM §8): a run that could not establish
    what it set out to is inconclusive, never passed."""

    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"

    CHOICES = (
        (PASSED, _("Passed")),
        (FAILED, _("Failed")),
        (INCONCLUSIVE, _("Inconclusive")),
    )
    ALL = (PASSED, FAILED, INCONCLUSIVE)


class DRCheckVerdicts:
    """The verdict of one check or level: a level whose checks were all
    skipped, or a stub that cannot honour its contract (§8.3), is skipped."""

    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"
    SKIPPED = "skipped"

    CHOICES = (
        (PASSED, _("Passed")),
        (FAILED, _("Failed")),
        (INCONCLUSIVE, _("Inconclusive")),
        (SKIPPED, _("Skipped")),
    )
    ALL = (PASSED, FAILED, INCONCLUSIVE, SKIPPED)


class DRValidationLevels:
    """The check levels of DRIM §8.1, in the order they run."""

    PACKAGE = "package"
    INFRASTRUCTURE = "infrastructure"
    CONNECTIVITY = "connectivity"
    APPLICATION = "application"

    CHOICES = (
        (PACKAGE, _("Package")),
        (INFRASTRUCTURE, _("Infrastructure")),
        (CONNECTIVITY, _("Connectivity")),
        (APPLICATION, _("Application")),
    )
    ALL = (PACKAGE, INFRASTRUCTURE, CONNECTIVITY, APPLICATION)


class DRProtectionStatuses:
    """Whether the newest package keeps to the RPO: ok when it is younger,
    stale when it is older or there is none, none when no RPO is declared."""

    OK = "ok"
    STALE = "stale"
    NONE = "none"

    ALL = (OK, STALE, NONE)


class DRGateOperations:
    """The operations that stop at gates (DRIM §9.6): those that restore
    something. A backup has none."""

    RECOVER = "recover"
    VALIDATE = "validate"
    FAILBACK = "failback"

    CHOICES = (
        (RECOVER, _("Recover")),
        (VALIDATE, _("Validate")),
        (FAILBACK, _("Failback")),
    )
    ALL = (RECOVER, VALIDATE, FAILBACK)


class DRGatePositions:
    """Where in an operation a gate stops it, in the order an operation
    passes them (DRIM §9.6)."""

    BEFORE_FREEZE = "before-freeze"
    BEFORE_TRANSFER = "before-transfer"
    AFTER_RESTORE = "after-restore"
    BEFORE_LEVEL = "before-level"
    BEFORE_APPLICATIONS = "before-applications"
    BEFORE_CHECKS = "before-checks"
    BEFORE_SWITCHOVER = "before-switchover"
    BEFORE_HANDOVER = "before-handover"
    BEFORE_TEARDOWN = "before-teardown"
    BEFORE_DECOMMISSION = "before-decommission"

    CHOICES = (
        (BEFORE_FREEZE, _("Before writes stop at the DR site")),
        (BEFORE_TRANSFER, _("Before the transfer")),
        (AFTER_RESTORE, _("After the volumes are restored")),
        (BEFORE_LEVEL, _("Before a boot level")),
        (BEFORE_APPLICATIONS, _("Before the applications")),
        (BEFORE_CHECKS, _("Before the application checks")),
        (BEFORE_SWITCHOVER, _("Before traffic moves back")),
        (BEFORE_HANDOVER, _("Before the hand-over")),
        (BEFORE_TEARDOWN, _("Before the validation clone is deleted")),
        (BEFORE_DECOMMISSION, _("Before the DR site's copy is deleted")),
    )
    ALL = (
        BEFORE_FREEZE,
        BEFORE_TRANSFER,
        AFTER_RESTORE,
        BEFORE_LEVEL,
        BEFORE_APPLICATIONS,
        BEFORE_CHECKS,
        BEFORE_SWITCHOVER,
        BEFORE_HANDOVER,
        BEFORE_TEARDOWN,
        BEFORE_DECOMMISSION,
    )
    # The positions each operation has, in the order it passes them.
    OF_OPERATION = {
        DRGateOperations.RECOVER: (
            BEFORE_TRANSFER,
            AFTER_RESTORE,
            BEFORE_LEVEL,
            BEFORE_APPLICATIONS,
            BEFORE_CHECKS,
            BEFORE_HANDOVER,
        ),
        DRGateOperations.VALIDATE: (
            BEFORE_TRANSFER,
            AFTER_RESTORE,
            BEFORE_LEVEL,
            BEFORE_APPLICATIONS,
            BEFORE_CHECKS,
            BEFORE_TEARDOWN,
        ),
        DRGateOperations.FAILBACK: (
            BEFORE_FREEZE,
            BEFORE_TRANSFER,
            AFTER_RESTORE,
            BEFORE_LEVEL,
            BEFORE_APPLICATIONS,
            BEFORE_CHECKS,
            BEFORE_SWITCHOVER,
            BEFORE_HANDOVER,
            BEFORE_DECOMMISSION,
        ),
    }


class DRGateKinds:
    # Distinct DR approvers, never the one who asked for the recovery.
    APPROVAL = "approval"
    # Custodians of the named secrets confirm they supplied them on the
    # target; the values never reach the portal.
    SECRET = "secret"
    # A step someone performs and marks done.
    MANUAL = "manual"

    CHOICES = (
        (APPROVAL, _("Approval")),
        (SECRET, _("Secret confirmation")),
        (MANUAL, _("Manual step")),
    )
    ALL = (APPROVAL, SECRET, MANUAL)


class DRGateRunStates:
    PENDING = "pending"
    CLEARED = "cleared"
    TIMED_OUT = "timed-out"

    CHOICES = (
        (PENDING, _("Pending")),
        (CLEARED, _("Cleared")),
        (TIMED_OUT, _("Timed out")),
    )
    ALL = (PENDING, CLEARED, TIMED_OUT)


class DRGateActionKinds:
    APPROVE = "approve"
    CONFIRM = "confirm"
    COMPLETE = "complete"

    CHOICES = (
        (APPROVE, _("Approved")),
        (CONFIRM, _("Confirmed a secret")),
        (COMPLETE, _("Completed")),
    )


class DRPlanRowTypes(models.TextChoices):
    """A row of an operation's plan, or a stage of a recovery plan."""

    STEP = "step", "Step"
    GATE = "gate", "Gate"
