import reversion
from django.db import models
from django.utils.translation import gettext_lazy as _
from model_utils.models import TimeStampedModel

from waldur_core.core import models as core_models
from waldur_mastermind.marketplace.catalog.models import (  # noqa: F401
    AccessSubnetOfferingScope,
    Attribute,
    AttributeOption,
    BaseComponent,
    Category,
    CategoryColumn,
    CategoryComponent,
    CategoryGroup,
    CategoryHelpArticle,
    InternalNameValidator,
    LoadedOffering,
    Offering,
    OfferingAccessEndpoint,
    OfferingAccessSubnet,
    OfferingComponent,
    OfferingFile,
    OfferingGroup,
    OfferingProfile,
    OfferingTermsOfService,
    OfferingUserAttributeConfig,
    Plan,
    PlanComponent,
    Screenshot,
    Section,
    ServiceProvider,
    Tag,
    UserAttributeConfigBase,
    UserOfferingConsent,
    offering_has_plans,
)
from waldur_mastermind.marketplace.enums import (  # noqa: F401
    MAX_LIMIT_DECIMAL_PLACES,
    AccountScopes,
    AccountSettingSources,
    BillingModes,
    BillingTypes,
    CategoryColumnWidget,
    CourseAccountState,
    DiscountAggregations,
    ImpactLevel,
    LimitDecreasePolicies,
    LimitPeriods,
    MaintenanceState,
    MaintenanceTimingBucket,
    MaintenanceType,
    MissingUsagePolicies,
    OfferingStates,
    OfferingUserRuntimeStates,
    OfferingUserStates,
    OrderStates,
    OrderTypes,
    RenewalLimitDecreasePolicies,
    RenewalTerms,
    ResourceStates,
    RobotAccountStates,
    ServiceAccountState,
    UsageLimitAction,
)
from waldur_mastermind.marketplace.orders.models import (  # noqa: F401
    CustomerOrderAutoApproval,
    Order,
    ProjectOrderAutoApproval,
    serialize_limit_change_lines,
)
from waldur_mastermind.marketplace.resources.models import (  # noqa: F401
    MAX_SLUG_COUNTER_ATTEMPTS,
    MAX_STRETCH_MONTHS,
    RESOURCE_SLUG_MAX_LENGTH,
    SLUG_LOCKING_ORDER_STATES,
    CostEstimateMixin,
    Resource,
    ResourceAccessEndpoint,
    ResourceDetailsMixin,
    ResourceEndDateChangeRequest,
    ResourceLimitChangeRequest,
    ResourceOptionSecret,
    ResourcePlanPeriod,
    SafeAttributesMixin,
    _renewal_line_discount,
    slug_locked_q,
)

reversion.register(Screenshot)


reversion.register(OfferingComponent)


reversion.register(PlanComponent)


reversion.register(Plan, follow=("components",))


# secret_options is excluded: it holds credentials that are encrypted at rest, and
# reversion would otherwise serialize the decrypted plaintext into version history.
# Reverting secrets is not a use case anyway. Existing history is scrubbed in a
# data migration (see 0270_scrub_secret_options_from_reversion).
reversion.register(
    Offering, follow=("components", "plans", "screenshots"), exclude=["secret_options"]
)


reversion.register(
    Resource,
    fields=[
        # Business-relevant fields to track:
        "name",
        "description",
        "slug",
        "state",
        "limits",
        "attributes",
        "options",
        "cost",
        "end_date",
        "downscaled",
        "restrict_member_access",
        "paused",
        # Note: plan_id is tracked to capture plan switches
        "plan",
    ],
)


class DemoPresetLoad(TimeStampedModel, core_models.UuidMixin):
    """One load of a demo preset, run in the background.

    A load deletes every user, so this table has no foreign key to one: a
    cascade from ``core_user`` would empty it mid-load. ``requested_by`` keeps
    the caller's username instead.
    """

    class States:
        PENDING = "pending"
        RUNNING = "running"
        DONE = "done"
        ERRED = "erred"

        ACTIVE = (PENDING, RUNNING)
        CHOICES = (
            (PENDING, "Pending"),
            (RUNNING, "Running"),
            (DONE, "Done"),
            (ERRED, "Erred"),
        )

    preset = models.CharField(max_length=255)
    state = models.CharField(
        max_length=20, choices=States.CHOICES, default=States.PENDING
    )
    options = models.JSONField(
        default=dict,
        blank=True,
        help_text=_("Load options: cleanup_first, skip_users, skip_roles."),
    )
    requested_by = models.CharField(max_length=255, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True)
    output = models.TextField(blank=True)

    class Meta:
        ordering = ["-created", "-id"]

    def __str__(self):
        return f"{self.preset} ({self.state})"


from waldur_mastermind.marketplace.accounts.models import (  # noqa: E402, F401
    AccountCreationFailure,
    BaseAccount,
    BaseServiceAccount,
    CourseAccount,
    CustomerServiceAccount,
    OfferingRoleGroup,
    OfferingUser,
    OfferingUserGroup,
    ProjectServiceAccount,
    RobotAccount,
    ScopedServiceAccount,
    ServiceProviderAccount,
)
from waldur_mastermind.marketplace.api_keys.models import (  # noqa: E402, F401
    ResourceApiKey,
    ResourceApiKeyDailyUsage,
)
from waldur_mastermind.marketplace.maintenance.models import (  # noqa: E402, F401
    MaintenanceAnnouncement,
    MaintenanceAnnouncementOffering,
    MaintenanceAnnouncementOfferingTemplate,
    MaintenanceAnnouncementTemplate,
)
from waldur_mastermind.marketplace.offering_merge.models import (  # noqa: E402, F401
    OfferingMerge,
    OfferingMergeChange,
)
from waldur_mastermind.marketplace.offering_templates.models import (  # noqa: E402, F401
    OfferingTemplate,
    OfferingTemplateVersion,
    offering_template_document_hash,
)
from waldur_mastermind.marketplace.posix.models import (  # noqa: E402, F401
    PosixIdentity,
    PosixIdPool,
    ServiceProviderProjectGroup,
)
from waldur_mastermind.marketplace.resource_projects.models import (  # noqa: E402, F401
    ResourceMemberSyncReport,
    ResourceMemberSyncStatus,
    ResourceProject,
)
from waldur_mastermind.marketplace.site_agent.models import (  # noqa: E402, F401
    BackendResource,
    BackendResourceRequest,
    IntegrationStatus,
    filter_by_backend_resource_permission,
)
from waldur_mastermind.marketplace.slurm_qos.models import (  # noqa: E402, F401
    NonNumericQoSNameValidator,
    OfferingPartition,
    SlurmOfferingQoS,
    SlurmPartitionQoS,
    TRESStringValidator,
)
from waldur_mastermind.marketplace.software_catalog.models import (  # noqa: E402, F401
    OfferingSoftwareAvailability,
    OfferingSoftwareCatalog,
    PendingSoftwareCatalogImport,
    SoftwareCatalog,
    SoftwarePackage,
    SoftwareTarget,
    SoftwareVersion,
)
from waldur_mastermind.marketplace.usage.models import (  # noqa: E402, F401
    CategoryComponentUsage,
    ComponentDailyUsage,
    ComponentQuota,
    ComponentUsage,
    ComponentUsageMonthly,
    ComponentUsagePollRecord,
    ComponentUserUsage,
    ComponentUserUsageLimit,
    filter_by_usage_reporter_permission,
    usage_reporter_scope_ids,
)
