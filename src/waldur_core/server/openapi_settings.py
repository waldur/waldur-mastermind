from waldur_auth_social.settings_groups import PROVIDER_CHOICES
from waldur_core.checklist import enums as checklist_enums
from waldur_core.core.enums import (
    GENDER_CHOICES,
    CoreStates,
    FindingSeverities,
    FontFamilies,
    IdentityDeactivationPolicies,
    LoginPageLayouts,
    ReauthenticationAction,
    ReauthenticationMethod,
    ReportingScreens,
    ServiceAccessModes,
    SidebarStyles,
    TableGrowthPeriods,
    UserAttributes,
)
from waldur_core.core.features import SCOPES as FEATURE_SCOPES
from waldur_core.logging.enums import ObservableObjectType, QueueKind
from waldur_core.onboarding.enums import VerificationStatus
from waldur_core.onboarding.settings_groups import ONBOARDING_VALIDATION_CHOICES
from waldur_core.permissions.enums import TYPE_MAP
from waldur_core.structure.enums import SshKeyTypes, Weekdays
from waldur_core.users.enums import InvitationState, MicroAppModes, ScimMatchAttributes
from waldur_mastermind.chat.enums import FeedbackCategory
from waldur_mastermind.chat.input_guards.base import SeverityLevel
from waldur_mastermind.chat.settings_groups import AI_ASSISTANT_ENABLED_ROLES_CHOICES
from waldur_mastermind.common.enums import Units
from waldur_mastermind.infosystem import availability as infosystem_availability
from waldur_mastermind.infosystem import enums as infosystem_enums
from waldur_mastermind.invoices.enums import (
    CompensateIn,
    CreditTransactionChannel,
    PolicyPeriods,
)
from waldur_mastermind.marketplace.attribute_types import ATTRIBUTE_TYPES
from waldur_mastermind.marketplace.enums import (
    AccountScopes,
    AccountSettingSources,
    BillingModes,
    MarketplaceCardStyles,
    MarketplaceLayoutModes,
    OfferingReleaseStatuses,
    OfferingStates,
    OfferingUserStates,
    OrderFlowChoices,
    OrderStates,
    OrderTypes,
    PosixIdSources,
    ReleaseStabilities,
    ReleaseUpgradePolicies,
    RenewalLimitDecreasePolicies,
    RenewalTerms,
    ResourceApiKeyActions,
    ResourceApiKeyStates,
    ResourceStates,
    RobotAccountStates,
    S3BrowserFlavors,
    S3VersioningStatuses,
    ServiceAccountState,
    SiteAgentDeliveryProblems,
    SpendingLimitPeriods,
    SwitchBillingModes,
)
from waldur_mastermind.marketplace.offering_merge import (
    coverage as offering_merge_coverage,
)
from waldur_mastermind.marketplace.settings_groups import (
    OFFERING_TYPE_CHOICES,
    OFFERING_VISIBILITY_CHOICES,
    SUPPORT_BACKEND_CHOICES,
)
from waldur_mastermind.marketplace_metrics import enums as metrics_enums
from waldur_mastermind.marketplace_script.settings_groups import SCRIPT_RUN_MODE_CHOICES
from waldur_mastermind.marketplace_site_agent.enums import (
    AgentHealthProblems,
    AgentServiceState,
    LogLevel,
)
from waldur_mastermind.matrix_chat.settings_groups import (
    MATRIX_EXTERNAL_LOGIN_METHOD_CHOICES,
)
from waldur_mastermind.policy.structures import PolicyGates
from waldur_mastermind.proposal.enums import (
    ApplicantVisibilityTimings,
    AssignmentBatchStatuses,
    AssignmentItemStatuses,
    AssignmentSources,
    BulkStepDecisionStates,
    CallStates,
    CheckRunStatuses,
    COISeverityLevels,
    COITypes,
    ContributionOutcomes,
    EligibilityReasonCodes,
    ExpertAvailabilityAnswers,
    ManagerMessageRecipients,
    MatchingAlgorithms,
    NonWorkingDayKinds,
    PickApprovalStates,
    ProposalFieldStates,
    ProposalReviewerSuggestionStatuses,
    ProposalStates,
    RequestedOfferingStates,
    ResponsibleRoles,
    ReviewerPoolInvitationStatuses,
    ReviewerStandings,
    ReviewScoreAggregations,
    RoundStatuses,
    ScenarioStatuses,
    ScheduleSources,
    ScheduleWarnings,
    StepContributionStatuses,
    StepDiscussionStates,
    StepKinds,
    SuggestionSourceTypes,
    WorkflowChangeKinds,
    WorkflowChangeTypes,
    WorkflowPhases,
    WorkflowStepOutcomes,
    WorkflowVersionReasons,
)
from waldur_mastermind.proposal.settings_groups import (
    PROPOSAL_CONFIGURABLE_FIELD_CHOICES,
)
from waldur_mastermind.support.enums import IssueStatusTypes, ZammadArticleTypes
from waldur_openportal.settings_groups import OPENPORTAL_MEMBERSHIP_SYNC_MODE_CHOICES
from waldur_openstack.enums import Ipv6Modes, RbacPolicyDirections
from waldur_rancher.enums import (
    RANCHER_TEMPLATE_QUESTION_TYPE,
    ROLE_CHOICES,
    CatalogScopeTypeChoices,
    KeycloakUserGroupMembershipState,
    RoleScopeType,
)
from waldur_sram import enums as sram_enums

SPECTACULAR_SETTINGS = {
    "TITLE": "Waldur API",
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "POSTPROCESSING_HOOKS": [
        "drf_spectacular.hooks.postprocess_schema_enums",
        "waldur_mastermind.marketplace.schema_hooks.add_polymorphic_attributes_schema",
        "waldur_core.core.schema_hooks.postprocess_drop_description",
        "waldur_core.core.schema_hooks.postprocess_fix_enum",
        "waldur_core.core.schema_hooks.refactor_pagination_parameters",
        "waldur_core.core.schema_hooks.transform_paginated_arrays",
        "waldur_core.core.schema_hooks.make_fields_optional",
        "waldur_core.core.schema_hooks.make_readonly_fields_required",
        "waldur_core.core.schema_hooks.relax_conditionally_optional_fields",
        "waldur_core.core.schema_hooks.require_always_returned_fields",
        "waldur_core.core.schema_hooks.remove_waldur_cookie_auth",
        "waldur_core.core.schema_hooks.mark_optional_request_bodies",
        "waldur_core.core.schema_hooks.preprocess_request_bodies",
        "waldur_core.core.schema_hooks.add_result_count_header",
        "waldur_core.core.schema_hooks.inject_waldur_operation_ids",
        "waldur_core.core.schema_hooks.validate_waldur_operation_ids",
        "waldur_core.core.schema_hooks.validate_go_sdk_naming_collisions",
        "waldur_core.core.schema_hooks.extract_query_enums",
        "waldur_core.core.schema_hooks.sanitize_schema",
        "waldur_core.core.schema_hooks.check_action_responses",
        # Last, so it checks every component, including those added above.
        "waldur_core.core.schema_hooks.validate_python_sdk_naming_collisions",
    ],
    "DEFAULT_GENERATOR_CLASS": "waldur_core.core.openapi_generators.WaldurSchemaGenerator",
    "ENUM_GENERATE_CHOICE_DESCRIPTION": False,
    "COMPONENT_SPLIT_REQUEST": True,
    "SCHEMA_PATH_PREFIX": "/api/",
    "ENUM_NAME_OVERRIDES": {
        # Site agent delivery health: what an agent did not carry out for a
        # resource, and why an agent cannot be relied on to recover it.
        "DeliveryProblemEnum": SiteAgentDeliveryProblems.choices,
        "AgentHealthProblemEnum": AgentHealthProblems,
        # Infosystems: the kind of an environment, a template's state, and
        # the role of a component, shared by components and template ones.
        "EnvironmentKindEnum": infosystem_enums.EnvironmentKinds,
        "InfosystemTemplateStateEnum": infosystem_enums.TemplateStates,
        "ComponentRoleEnum": infosystem_enums.ComponentRoles,
        "InfosystemStateEnum": infosystem_enums.InfosystemStates,
        # DR validation runs: a run's verdict, a check's or level's, and the
        # check level, on runs, policies and the public status.
        "DRValidationVerdictEnum": infosystem_enums.DRValidationVerdicts,
        # Infosystem availability: why a component does not count toward the
        # service, and why one on the path is a single point of failure.
        "AvailabilityStatusEnum": list(infosystem_availability.STATUSES),
        "AvailabilityMethodEnum": list(infosystem_availability.METHODS),
        "AvailabilityExclusionReasonEnum": list(
            infosystem_availability.EXCLUSION_REASONS
        ),
        "SinglePointOfFailureReasonEnum": list(infosystem_availability.SPOF_REASONS),
        "DRCheckVerdictEnum": infosystem_enums.DRCheckVerdicts,
        "DRValidationLevelEnum": infosystem_enums.DRValidationLevels,
        "DRProtectionStatusEnum": list(infosystem_enums.DRProtectionStatuses.ALL),
        # Recovery gates: their kind and position, and a run's state, on the
        # gates, operations and commands.
        "DRGateKindEnum": infosystem_enums.DRGateKinds,
        "DRGatePositionEnum": infosystem_enums.DRGatePositions,
        "DRGateRunStateEnum": infosystem_enums.DRGateRunStates,
        # Why an operation failed (DRIM §9.7), who wrote a timeline event, and
        # the boot phase of a recovery plan's stage: named so that the SDKs do
        # not get a bare CauseEnum, ResourceEnum or LimitEnum.
        "DRFailureCauseEnum": list(infosystem_enums.DRFailureCauses.ALL),
        "DRFailureResourceEnum": list(infosystem_enums.DRFailureResources.ALL),
        "DRFailureLimitEnum": list(infosystem_enums.DRFailureLimits.ALL),
        "DREventSourceEnum": infosystem_enums.DREventSources,
        "DRRecoveryPhaseEnum": list(infosystem_enums.DRRecoveryPhases.ALL),
        # The operation a gate stops, a plan row's type (a step or a gate,
        # also a recovery plan stage's kind) and a plan finding's severity
        # (drim/plan.py).
        "DRGateOperationEnum": infosystem_enums.DRGateOperations,
        # A DR operation's kind keeps the name it had before the gates'
        # operation joined the schema.
        "OperationEnum": infosystem_enums.DROperations,
        "DRPlanRowTypeEnum": infosystem_enums.DRPlanRowTypes,
        # Shared by the findings of the role hygiene, call workflow and DR plan
        # checks.
        "FindingSeverityEnum": FindingSeverities,
        # The site agent's log level keeps the name it had before another
        # field named "level" (a DR validation level) joined the schema.
        "LevelEnum": LogLevel,
        # A per-recipient notification record's outcome.
        "NotificationDeliveryStatusEnum": (
            "waldur_core.logging.models.NotificationDelivery.Status"
        ),
        # Where a row of a user's notification list comes from.
        "NotificationSourceEnum": "waldur_core.logging.models.NotificationSource",
        # Who of a project's users sees its costs: on the organization and,
        # as customer_project_billing_visibility, on its projects.
        "ProjectBillingVisibilityEnum": (
            "waldur_core.structure.models.ProjectBillingVisibility"
        ),
        # A feature flag's scope, in the flag metadata and a user's flags.
        "FeatureScopeEnum": list(FEATURE_SCOPES),
        # A micro-app setting's mode, on the setting and a user's apps.
        "MicroAppModeEnum": MicroAppModes.choices,
        # The offering order-flow description: its steps, lanes and exits.
        "OrderFlowStepKeyEnum": list(OrderFlowChoices.STEPS),
        "OrderFlowActorEnum": list(OrderFlowChoices.ACTORS),
        "OrderFlowTerminalKeyEnum": list(OrderFlowChoices.TERMINALS),
        # Offering releases: on the release, the offering's plugin options
        # and a resource's release targets.
        "OfferingReleaseStatusEnum": OfferingReleaseStatuses.choices,
        "ReleaseUpgradePolicyEnum": ReleaseUpgradePolicies.choices,
        "ReleaseStabilityEnum": ReleaseStabilities.choices,
        # A bucket's versioning, on the bucket row and in its details.
        "S3VersioningStatusEnum": S3VersioningStatuses.choices,
        # On the offering's plugin options and in the browser's capabilities.
        "S3BrowserFlavorEnum": S3BrowserFlavors.choices,
        "MetricKindEnum": metrics_enums.MetricKinds,
        # A definition's state, on the catalogue and inside a metric pack.
        "MetricDefinitionStateEnum": metrics_enums.DefinitionStates,
        # A reviewer's pool invitation, on the pool entry and on a suggestion.
        "InvitationStatusEnum": ReviewerPoolInvitationStatuses.choices,
        # A reviewer's standing, on the profile, the registry and the pool.
        "ReviewerStandingEnum": ReviewerStandings.choices,
        # When a call step runs; shared by steps, step instances and runs.
        "WorkflowPhaseEnum": WorkflowPhases.choices,
        # A bulk step decision's state, on a run and on the run list.
        "BulkStepDecisionStateEnum": BulkStepDecisionStates.choices,
        # A round's step schedule: where a step's due date comes from, what
        # to look at, and why a day is not worked. "warnings" and "source"
        # alone would rename other serializers' enums of those names.
        "RoundScheduleSourceEnum": ScheduleSources.choices,
        "RoundScheduleWarningEnum": ScheduleWarnings.choices,
        "NonWorkingDayKindEnum": NonWorkingDayKinds.choices,
        # An offering user's warnings keep their name beside the round
        # schedule's. A dotted path: the module imports models, which the
        # settings may not.
        "WarningsEnum": (
            "waldur_mastermind.marketplace.accounts.warnings.AccountWarnings.values"
        ),
        # When the applicant learns how a step ended, on the call step, the
        # proposal's step and the workflow description alike.
        "ApplicantVisibilityTimingEnum": ApplicantVisibilityTimings.choices,
        # A step's discussion, on a proposal's step and on a round step.
        "StepDiscussionStateEnum": StepDiscussionStates.choices,
        # An expert's availability for a round, as answered and as decided.
        "ExpertAvailabilityEnum": ExpertAvailabilityAnswers.choices,
        # A pick of an evaluator waiting for a call manager's approval.
        "PickApprovalStateEnum": PickApprovalStates.choices,
        # Why a caller may not apply to a call; would otherwise be a generic
        # CodeEnum.
        "EligibilityReasonCodeEnum": EligibilityReasonCodes.choices,
        # Template checks and a call's scenarios run in the background alike.
        "CheckRunStatusEnum": CheckRunStatuses.choices,
        # trigger_status.gate would otherwise be a bare GateEnum in the SDK.
        "PolicyGateEnum": PolicyGates,
        # Where a payment of earlier invoices goes: the project credit's setting
        # and the pay_earlier_invoices action share one choice set.
        "CompensateInEnum": CompensateIn,
        # A ledger row's channel; would otherwise be a generic ChannelEnum.
        "CreditTransactionChannelEnum": CreditTransactionChannel,
        # Shared by the Constance setting and the credentials response, so the
        # SDK gets one named type instead of a generic MethodEnum.
        "MatrixExternalLoginMethodEnum": MATRIX_EXTERNAL_LOGIN_METHOD_CHOICES,
        # A rule's "project_field" would otherwise take ProjectFieldEnum, the
        # name of the projects endpoints' field selector.
        "SramProjectRuleField": sram_enums.ProjectField.choices,
        "SramProjectRuleMatch": sram_enums.MatchType.choices,
        "SramProjectRuleSourceKind": sram_enums.SourceKind.choices,
        # An offering option transform's "case"; would otherwise be a generic
        # CaseEnum. A path, so settings do not import the serializers module.
        "OptionTransformCase": "waldur_mastermind.common.serializers.TRANSFORM_CASES",
        "OptionGroupEnum": "waldur_mastermind.common.serializers.OPTION_GROUPS",
        "ResourceReferenceScopeEnum": "waldur_mastermind.common.serializers.RESOURCE_REFERENCE_SCOPES",
        "ResourceReferenceStateEnum": "waldur_mastermind.common.serializers.RESOURCE_REFERENCE_STATES",
        # Shared by the load balancer and firewall modes; named as before.
        "LoadBalancerModeEnum": "waldur_mastermind.marketplace_k8s.serializers.K8S_LOAD_BALANCER_MODES",
        "NodeConfigurationModeEnum": "waldur_mastermind.marketplace_k8s.constants.K8S_NODE_CONFIGURATION_MODES",
        # A component field an agent configuration import may set; would
        # otherwise be the generic FieldEnum. A path, as above.
        "AgentComponentFieldEnum": (
            "waldur_mastermind.marketplace.site_agent.agent_import_serializers."
            "COMPARED_COMPONENT_FIELDS"
        ),
        # Where a role sits on an offering's resources: the agent's membership
        # sync report and the identity-provider role listing share it. Keeps
        # the name the sync report's enum already had in the SDKs; without it
        # both would get a numbered ScopeTypeEnum. A path, as above.
        "MemberSyncStatusEntryScopeTypeEnum": (
            "waldur_mastermind.marketplace.resources.serializers."
            "RESOURCE_ROLE_SCOPE_TYPES"
        ),
        "RoleType": TYPE_MAP.keys(),
        "InvitationState": InvitationState.values,
        "BillingUnit": Units,
        # Plan-level billing mode; "BillingModeEnum" is taken by switch_billing_mode
        "PlanBillingMode": BillingModes.choices,
        "BillingModeEnum": SwitchBillingModes.choices,
        "CoreStates": CoreStates.labels,
        # Would otherwise be the generic ActionEnum and MethodsEnum.
        "ReauthenticationActionEnum": ReauthenticationAction.choices,
        "ReauthenticationMethodEnum": ReauthenticationMethod.choices,
        "OfferingState": OfferingStates.labels,
        "OrderState": OrderStates.labels,
        "ResourceState": ResourceStates.labels,
        "CallStates": CallStates.choices,
        "ProposalStates": ProposalStates.choices,
        "WorkflowChangeKind": WorkflowChangeKinds,
        "WorkflowChangeType": WorkflowChangeTypes,
        # A call template's saved scenario results.
        "WorkflowScenarioStatus": ScenarioStatuses,
        # The result notice a proposal is due, in a round's
        # missing-result-notices. A path, because the module loads models.
        "ResultNoticeEnum": "waldur_mastermind.proposal.sent_mails.ResultNotices",
        "WorkflowVersionReason": WorkflowVersionReasons,
        # Whom a call manager's own message reaches.
        "ManagerMessageRecipientsEnum": ManagerMessageRecipients,
        "ReviewScoreAggregationEnum": ReviewScoreAggregations,
        "RequestedOfferingStates": RequestedOfferingStates.choices,
        "RoundStatus": RoundStatuses.values,
        "RequestTypes": OrderTypes.labels,
        "RancherTemplateQuestionType": RANCHER_TEMPLATE_QUESTION_TYPE,
        "RancherRoleScopeType": RoleScopeType,
        "KeycloakUserGroupMembershipState": KeycloakUserGroupMembershipState,
        "RancherCatalogScopeType": CatalogScopeTypeChoices,
        "ResourceApiKeyState": ResourceApiKeyStates.values,
        "ResourceApiKeyAction": ResourceApiKeyActions.choices,
        "RobotAccountStates": RobotAccountStates.labels,
        "ChecklistOperators": checklist_enums.ConditionOperators.choices,
        # A survey question takes every type but the file ones; naming both
        # sets keeps the full one from losing its name to a hash-suffixed one.
        "QuestionTypeEnum": checklist_enums.QuestionTypes.choices,
        "SurveyQuestionTypeEnum": "waldur_mastermind.feedback.questions.SURVEY_QUESTION_TYPES",
        "FeedbackReportStateEnum": "waldur_mastermind.feedback.models.REPORT_STATES",
        "FeedbackExportAuthorEnum": "waldur_mastermind.feedback.exports.AUTHOR_CHOICES",
        "FeedbackExportOrganizationsEnum": "waldur_mastermind.feedback.exports.ORGANIZATION_CHOICES",
        "FeedbackExportCommentEnum": "waldur_mastermind.feedback.exports.COMMENT_CHOICES",
        "FeedbackExportScreenshotsEnum": "waldur_mastermind.feedback.exports.SCREENSHOT_CHOICES",
        "FeedbackExportTimestampsEnum": "waldur_mastermind.feedback.exports.TIMESTAMP_CHOICES",
        "FeedbackExportTriageFieldEnum": "waldur_mastermind.feedback.exports.OPTIONAL_TRIAGE_FIELDS",
        "ServiceAccountState": ServiceAccountState.labels,
        "OfferingUserState": OfferingUserStates.labels,
        # Where a user's account lives: the ServiceProvider column and the
        # offering plugin option override it carry the same two values, so
        # name the set once instead of letting the collision resolver mint a
        # hash-suffixed name that moves whenever anything else shifts.
        "AccountScope": AccountScopes.choices,
        # SubNet.ipv6_ra_mode and ipv6_address_mode take the same three
        # Neutron modes; name the set once.
        "Ipv6Mode": Ipv6Modes,
        # A field named "source" appears on several serializers; give the
        # account-setting one a stable name of its own.
        "AccountSettingSource": AccountSettingSources.choices,
        "OnboardingVerificationStatus": VerificationStatus.values,
        "AgentServiceState": AgentServiceState.labels,
        # Rename Rancher role enum to avoid conflict with permissions RoleEnum
        "RancherNodeRoleEnum": ROLE_CHOICES,
        # Matching algorithm choices
        "MatchingAlgorithm": MatchingAlgorithms.choices,
        # COI severity levels
        "COISeverityLevel": COISeverityLevels.choices,
        # COI type codes are shared by the ConflictOfInterest.coi_type field and
        # the three CallCOIConfiguration rule lists;
        "CoiTypeEnum": COITypes.choices,
        # All four CallProposalFieldConfig columns and the per-field metadata
        # carry the same three states; name the set once so drf-spectacular
        # does not emit one enum per column.
        "ProposalFieldStateEnum": ProposalFieldStates.choices,
        # A call step's completer and its deprecated alias responsible_role
        # share this choice set.
        "ResponsibleRoleEnum": ResponsibleRoles.choices,
        # CallWorkflowStep.kind; other components have a "kind" of their own.
        "CallStepKindEnum": StepKinds.choices,
        # Assignment batch and item statuses
        "AssignmentBatchStatus": AssignmentBatchStatuses.choices,
        "AssignmentItemStatus": AssignmentItemStatuses.choices,
        "StepContributionStatus": StepContributionStatuses.choices,
        "ProposalReviewerSuggestionStatus": ProposalReviewerSuggestionStatuses.choices,
        # The source of a suggestion and of the request that generates them.
        "SourceTypeEnum": SuggestionSourceTypes.choices,
        # The step outcome and a contribution's outcome share the field name.
        "OutcomeEnum": WorkflowStepOutcomes.choices,
        "ContributionOutcomeEnum": ContributionOutcomes.choices,
        "AssignmentSource": AssignmentSources.choices,
        "IssueStatusType": IssueStatusTypes.choices,
        "ObservableObjectTypeEnum": ObservableObjectType,
        # RmqQueueStats.queue_kind and AgentQueueInfo.kind classify a queue the
        # same way; name the set once so drf-spectacular does not emit a
        # collision-suffixed Kind<n>Enum for the second one.
        "QueueKindEnum": QueueKind,
        "GlauthGroupKind": (
            "waldur_mastermind.marketplace.posix.serializers.GLAUTH_GROUP_KIND_CHOICES"
        ),
        # GLAuth uid_source and gid_source share the same choice set; give it a
        # single enum name so drf-spectacular doesn't emit clashing
        # Uid/GidSourceEnum names for the identical choices.
        "PosixIdSourceEnum": PosixIdSources,
        # A merge preview entry's area and effect. "Area" and "Effect" are
        # words another serializer could easily want; name these two sets after
        # what they classify so the SDK's names stay put.
        "OfferingMergeAreaEnum": offering_merge_coverage.AREAS,
        "OfferingMergeEffectEnum": offering_merge_coverage.EFFECTS,
        "GenderEnum": GENDER_CHOICES,
        "InjectionSeverityEnum": SeverityLevel,
        "FeedbackCategoryEnum": FeedbackCategory.choices,
        "GrowthPeriodEnum": TableGrowthPeriods,
        # The term a prepaid line of a renewal estimate covers.
        "RenewalTermEnum": RenewalTerms.choices,
        # An offering's choice for renewals that only lower prepaid limits.
        "RenewalLimitDecreasePolicyEnum": RenewalLimitDecreasePolicies.choices,
        # Shared by the spending limit status of resources and of API keys.
        "SpendingLimitPeriodEnum": SpendingLimitPeriods.choices,
        "PolicyPeriodEnum": PolicyPeriods,
        "UserAttributeEnum": UserAttributes.choices,
        # Shared by the two DEFAULT_PROPOSAL_*_FIELDS settings.
        "ProposalConfigurableFieldEnum": PROPOSAL_CONFIGURABLE_FIELD_CHOICES,
        "OfferingTypeEnum": OFFERING_TYPE_CHOICES,
        "OnboardingValidationEnum": ONBOARDING_VALIDATION_CHOICES,
        # The other Constance settings with choices. Without an entry here a
        # setting's enum is named after its key, e.g. "SIDEBARSTYLEEnum".
        "AiAssistantEnabledRolesEnum": AI_ASSISTANT_ENABLED_ROLES_CHOICES,
        "DefaultIdpEnum": PROVIDER_CHOICES,
        "FontFamilyEnum": FontFamilies.choices,
        "IdentityDeactivationPolicyEnum": IdentityDeactivationPolicies.choices,
        "LoginPageLayoutEnum": LoginPageLayouts.choices,
        "MarketplaceCardStyleEnum": MarketplaceCardStyles.choices,
        "MarketplaceLayoutModeEnum": MarketplaceLayoutModes.choices,
        "OfferingVisibilityModeEnum": OFFERING_VISIBILITY_CHOICES,
        "OpenPortalMembershipSyncModeEnum": OPENPORTAL_MEMBERSHIP_SYNC_MODE_CHOICES,
        "OperatorReportDayOfWeekEnum": Weekdays.choices,
        "ReportingScreenEnum": ReportingScreens.choices,
        "ScimUserMatchAttributeEnum": ScimMatchAttributes.choices,
        "ScriptRunModeEnum": SCRIPT_RUN_MODE_CHOICES,
        "ServiceAccessModeEnum": ServiceAccessModes.choices,
        "SidebarStyleEnum": SidebarStyles.choices,
        "SshKeyTypeEnum": SshKeyTypes.choices,
        # Also the backend of a support issue, user, priority and the like.
        "SupportBackendTypeEnum": SUPPORT_BACKEND_CHOICES,
        "ZammadArticleTypeEnum": ZammadArticleTypes.choices,
        # Protocol fields - avoid collision between Pool/Listener (TCP/UDP) and SecurityGroupRule (tcp/udp/icmp)
        # Pool and Listener share the same TCP/UDP choices - use single enum name to avoid duplication
        # Lazy import path (no waldur_openstack.models at settings load — AppRegistryNotReady)
        "LoadBalancerProtocolEnum": "waldur_openstack.models.PROTOCOL_CHOICES",
        # SecurityGroupRule.protocol is free-form: "tcp", "udp", "icmp", "" or any
        # IANA protocol number 0-255 — too large for an enum.
        # Marketplace attribute type (string, integer, boolean, choice, list, etc.)
        "AttributeTypeEnum": ATTRIBUTE_TYPES,
        # Three distinct ``direction`` enum sources need explicit names so
        # drf-spectacular doesn't fall back to opaque hash-suffixed
        # ``DirectionXxxEnum`` names that change on every schema regen:
        #  - SecurityGroupRule field (ingress / egress)
        #  - NetworkRBACPolicy filter param (outbound / inbound / all)
        #  - NetworkRBACPolicy serializer field (outbound / inbound)
        "SecurityGroupRuleDirectionEnum": (
            "waldur_openstack.models.BaseSecurityGroupRule.DIRECTIONS"
        ),
        "RbacPolicyDirectionFilterEnum": (
            "waldur_openstack.filters.NetworkRBACPolicyFilter.DIRECTION_CHOICES"
        ),
        "RbacPolicyDirectionEnum": RbacPolicyDirections,
        # Network options (cidr, ipsec_vpn_config): their policies and values.
        "CidrIpVersionEnum": "waldur_mastermind.common.cidr.IP_VERSIONS",
        "IpsecEncryptionEnum": (
            "waldur_mastermind.common.ipsec.IPSEC_ENCRYPTION_ALGORITHMS"
        ),
        "IpsecIntegrityEnum": (
            "waldur_mastermind.common.ipsec.IPSEC_INTEGRITY_ALGORITHMS"
        ),
        "IpsecDhGroupEnum": "waldur_mastermind.common.ipsec.IPSEC_DH_GROUPS",
        # Who sets a secret option's value, in its policy and in its status.
        "OptionSecretSourceEnum": "waldur_mastermind.common.secrets.SECRET_SOURCES",
    },
    "VERSION": None,
}
