# Mixin classes documentation

This document lists all mixin classes found in the Waldur codebase.

| Mixin Name | Module | Short Description |
|------------|--------|-------------------|
| [`BaseChecklistMixin`](#basechecklistmixin) | `waldur_core.checklist.mixins` | Base mixin providing common checklist functionality |
| [`ReviewerChecklistMixin`](#reviewerchecklistmixin) | `waldur_core.checklist.mixins` | Mixin for ViewSets that provide checklist review functionality to reviewers |
| [`UserChecklistMixin`](#userchecklistmixin) | `waldur_core.checklist.mixins` | Mixin for ViewSets that provide checklist functionality to end users |
| [`DependenciesInfoMixin`](#dependenciesinfomixin) | `waldur_core.checklist.serializers` | Serves a question's ``dependencies_info``: the conditions on... |
| [`AnswerFileUploadMixin`](#answerfileuploadmixin) | `waldur_core.checklist.tests.test_answer_file_upload` | No description available |
| [`FormMixin`](#formmixin) | `waldur_core.checklist.tests.test_answer_rules` | No description available |
| [`ColumnRuleMixin`](#columnrulemixin) | `waldur_core.checklist.tests.test_column_rules` | No description available |
| [`CountLimitMixin`](#countlimitmixin) | `waldur_core.checklist.tests.test_count_limits` | No description available |
| [`FormMixin`](#formmixin) | `waldur_core.checklist.tests.test_duplicate` | A form with a select question, a question shown for one of its options, a... |
| [`AdminMixin`](#adminmixin) | `waldur_core.checklist.tests.test_export_alias_autofill` | No description available |
| [`LatestAnswerTestMixin`](#latestanswertestmixin) | `waldur_core.checklist.tests.test_latest_answers` | No description available |
| [`LayoutMixin`](#layoutmixin) | `waldur_core.checklist.tests.test_layout_elements` | No description available |
| [`PageCountCacheMixin`](#pagecountcachemixin) | `waldur_core.checklist.tests.test_pdf_page_limit` | Each test counts afresh: the page counts of a process are kept |
| [`SumMixin`](#summixin) | `waldur_core.checklist.tests.test_question_sums` | No description available |
| [`RepeatingGroupMixin`](#repeatinggroupmixin) | `waldur_core.checklist.tests.test_repeating_group` | No description available |
| [`TopLevelRuleMixin`](#toplevelrulemixin) | `waldur_core.checklist.tests.test_repeating_group` | A group whose required "Cores" column is shown only while the top-level... |
| [`RowRuleMixin`](#rowrulemixin) | `waldur_core.checklist.tests.test_row_rules` | A group whose required "GPU model" column is asked only in a row whose kind... |
| [`ChecklistEditGuardMixin`](#checklisteditguardmixin) | `waldur_core.checklist.views` | Runs the checklist edit guards before a question, option or dependency is... |
| [`ChecklistEditorMixin`](#checklisteditormixin) | `waldur_core.checklist.views` | Staff reach every checklist |
| [`SampleMixin`](#samplemixin) | `waldur_core.configuration.tests.test_field_types` | A class whose instances are single test cases |
| [`ConstanceTableMixin`](#constancetablemixin) | `waldur_core.configuration.tests.utils` | Gives a test django-constance's settings table |
| [`ExcludedFieldsAdminMixin`](#excludedfieldsadminmixin) | `waldur_core.core.admin` | This mixin allows to toggle display of fields in Django model admin... |
| [`ExtraActionsMixin`](#extraactionsmixin) | `waldur_core.core.admin` | Allows to add extra actions to admin list page |
| [`ExtraActionsObjectMixin`](#extraactionsobjectmixin) | `waldur_core.core.admin` | Allows to add extra actions to admin object edit page |
| [`HideAdminOriginalMixin`](#hideadminoriginalmixin) | `waldur_core.core.admin` | Encapsulate all admin options and functionality for a given model |
| [`ReadOnlyAdminMixin`](#readonlyadminmixin) | `waldur_core.core.admin` | Disables all editing capabilities |
| [`CopyButtonMixin`](#copybuttonmixin) | `waldur_core.core.admin_widgets` | Mixin to add copy-to-clipboard functionality to form fields in Django admin |
| [`BatchFieldsMixin`](#batchfieldsmixin) | `waldur_core.core.contributions` | Serializer mixin enabling class-level ``batch_fields`` declarations |
| [`DeleteExecutorMixin`](#deleteexecutormixin) | `waldur_core.core.executors` | Delete object on success or if force flag is enabled |
| [`ErrorExecutorMixin`](#errorexecutormixin) | `waldur_core.core.executors` | Set object as erred on fail |
| [`SuccessExecutorMixin`](#successexecutormixin) | `waldur_core.core.executors` | Set object as OK on success, cleanup action and its details |
| [`FacetsMixin`](#facetsmixin) | `waldur_core.core.facets` | Adds a ``facets`` collection action; see the module docstring |
| [`EmailDatingFieldMixin`](#emaildatingfieldmixin) | `waldur_core.core.fields` | A field of the date a user took their email, written only by the save that... |
| [`SelectiveEncryptionMixin`](#selectiveencryptionmixin) | `waldur_core.core.fields` | Encrypts the values under sensitive keys of a JSON-valued field |
| [`_ContributedOrderingFilterMixin`](#_contributedorderingfiltermixin) | `waldur_core.core.filter_contributions` | Runtime ``OrderingFilter`` extension that runs contributed orderings |
| [`GenericKeyMixin`](#generickeymixin) | `waldur_core.core.managers` | Filtering by generic key field  Support filtering by:  - generic key... |
| [`CreateExecutorMixin`](#createexecutormixin) | `waldur_core.core.mixins` | Mixin to execute create operations using background executors |
| [`DataciteMixin`](#datacitemixin) | `waldur_core.core.mixins` | A marker model for models that can be registered with PIDs and referred to... |
| [`DeleteExecutorMixin`](#deleteexecutormixin) | `waldur_core.core.mixins` | Mixin to execute delete operations using background executors |
| [`EagerLoadMixin`](#eagerloadmixin) | `waldur_core.core.mixins` | Reduce number of requests to DB |
| [`ExecutorMixin`](#executormixin) | `waldur_core.core.mixins` | Execute create/update/delete operation with executor |
| [`GetValueMixin`](#getvaluemixin) | `waldur_core.core.mixins` | Mixin to provide helper method for getting values from attrs or instance |
| [`ProjectNameTemplateMixin`](#projectnametemplatemixin) | `waldur_core.core.mixins` | Mixin for models that need to generate project names from templates |
| [`ReviewMixin`](#reviewmixin) | `waldur_core.core.mixins` | An abstract base class model that provides self-updating ``created`` and... |
| [`ReviewStateMixin`](#reviewstatemixin) | `waldur_core.core.mixins` | Make subclasses preserve the alters_data attribute on overridden methods |
| [`ScopeMixin`](#scopemixin) | `waldur_core.core.mixins` | Make subclasses preserve the alters_data attribute on overridden methods |
| [`UpdateExecutorMixin`](#updateexecutormixin) | `waldur_core.core.mixins` | Mixin to execute update operations using background executors |
| [`ActionMixin`](#actionmixin) | `waldur_core.core.models` | Mixin for action tracking with state management |
| [`AvailableMixin`](#availablemixin) | `waldur_core.core.models` | Make subclasses preserve the alters_data attribute on overridden methods |
| [`BackendMissingMixin`](#backendmissingmixin) | `waldur_core.core.models` | Mixin for resources that may disappear from the backend |
| [`BackendMixin`](#backendmixin) | `waldur_core.core.models` | Mixin to add standard backend_id field |
| [`BackendModelMixin`](#backendmodelmixin) | `waldur_core.core.models` | Mixin for models connected to backend objects |
| [`DescendantMixin`](#descendantmixin) | `waldur_core.core.models` | Mixin to provide child-parent relationships |
| [`DescribableMixin`](#describablemixin) | `waldur_core.core.models` | Mixin to add a standardized "description" field |
| [`ErrorMessageMixin`](#errormessagemixin) | `waldur_core.core.models` | Mixin to add standardized error handling fields |
| [`LastSyncMixin`](#lastsyncmixin) | `waldur_core.core.models` | Mixin to track last synchronization time |
| [`NameMixin`](#namemixin) | `waldur_core.core.models` | Mixin to add a standardized "name" field with validation |
| [`RuntimeStateMixin`](#runtimestatemixin) | `waldur_core.core.models` | Mixin to provide runtime state tracking |
| [`SlugMixin`](#slugmixin) | `waldur_core.core.models` | Mixin to automatically generate a name-based slug |
| [`StateMixin`](#statemixin) | `waldur_core.core.models` | Mixin implementing finite state machine (FSM) functionality |
| [`UiDescribableMixin`](#uidescribablemixin) | `waldur_core.core.models` | Mixin to add a standardized "description" and "icon url" fields |
| [`UserDetailsMatchMixin`](#userdetailsmatchmixin) | `waldur_core.core.models` | Make subclasses preserve the alters_data attribute on overridden methods |
| [`UserDetailsMixin`](#userdetailsmixin) | `waldur_core.core.models` | This mixin is shared by User and Invitation model |
| [`UuidMixin`](#uuidmixin) | `waldur_core.core.models` | Mixin to identify models by UUID |
| [`NestedMixin`](#nestedmixin) | `waldur_core.core.nested_routers` | Mixin for creating nested routers that handle hierarchical URL structures |
| [`ThrottledGrantEndpointMixin`](#throttledgrantendpointmixin) | `waldur_core.core.reauthentication` | The per-user rate limit of the endpoints that issue grants |
| [`AccessSubnetMixin`](#accesssubnetmixin) | `waldur_core.core.serializers` | Shared mask and provenance rules for the access-subnet serializers |
| [`AugmentedSerializerMixin`](#augmentedserializermixin) | `waldur_core.core.serializers` | This mixin provides several extensions to stock Serializer class:  1 |
| [`ConditionalUniqueValidatedInSerializerMixin`](#conditionaluniquevalidatedinserializermixin) | `waldur_core.core.serializers` | Leaves conditional UniqueConstraints (such as one active row per customer)... |
| [`NetworkAclValidationMixin`](#networkaclvalidationmixin) | `waldur_core.core.serializers` | Validate + canonicalise ``allowed_networks`` and enforce the entry cap |
| [`ProtectedFieldsMixin`](#protectedfieldsmixin) | `waldur_core.core.serializers` | Enforce ``Meta |
| [`RestrictedSerializerMixin`](#restrictedserializermixin) | `waldur_core.core.serializers` | This mixin allows to specify list of fields to be rendered by serializer |
| [`SlugSerializerMixin`](#slugserializermixin) | `waldur_core.core.serializers` | Ensures that slug is editable only by staff |
| [`StoredChoiceMixin`](#storedchoicemixin) | `waldur_core.core.serializers` | Accepts the setting's currently stored choice too, so submitting... |
| [`TranslatedModelSerializerMixin`](#translatedmodelserializermixin) | `waldur_core.core.serializers` | A `ModelSerializer` is just a regular `Serializer`, except that:  * A set of... |
| [`UserClaimsValidatorMixin`](#userclaimsvalidatormixin) | `waldur_core.core.serializers` | Provides validate_user_claims for serializers with a user_claims field |
| [`UserEmailPatternsValidatorMixin`](#useremailpatternsvalidatormixin) | `waldur_core.core.serializers` | Provides validate_user_email_patterns for serializers with a... |
| [`NonObjectBodyMixin`](#nonobjectbodymixin) | `waldur_core.core.tests.helpers` | For the tests of an endpoint that reads the body before a serializer does |
| [`ExportMixin`](#exportmixin) | `waldur_core.core.tests.test_access` | No description available |
| [`BackfillMixin`](#backfillmixin) | `waldur_core.core.tests.test_email_changed_at_migration` | No description available |
| [`ActionMethodMixin`](#actionmethodmixin) | `waldur_core.core.views` | Implements helper methods for viewset when use separate nested endpoints for... |
| [`ConstanceCheckExtensionMixin`](#constancecheckextensionmixin) | `waldur_core.core.views` | Raise exception if extension is disabled |
| [`CreateReversionMixin`](#createreversionmixin) | `waldur_core.core.views` | Mixin to automatically create revision tracking for create operations |
| [`HistoryViewSetMixin`](#historyviewsetmixin) | `waldur_core.core.views` | Mixin that adds version history endpoints to ViewSets |
| [`UpdateReversionMixin`](#updatereversionmixin) | `waldur_core.core.views` | Mixin to automatically create revision tracking for update operations |
| [`LoggableMixin`](#loggablemixin) | `waldur_core.logging.mixins` | Mixin to serialize model in logs |
| [`EventTypesMixin`](#eventtypesmixin) | `waldur_core.logging.models` | Mixin to add a event_types and event_groups fields |
| [`UuidMixin`](#uuidmixin) | `waldur_core.logging.models` | Make subclasses preserve the alters_data attribute on overridden methods |
| [`WebhookConsumerFieldsMixin`](#webhookconsumerfieldsmixin) | `waldur_core.logging.serializers` | Webhook destination and payload filters, shared by create and update |
| [`ImageModelMixin`](#imagemodelmixin) | `waldur_core.media.mixins` | Make subclasses preserve the alters_data attribute on overridden methods |
| [`PermissionMixin`](#permissionmixin) | `waldur_core.permissions.mixins` | Base permission management mixin for customer and project |
| [`NotOptedInMixin`](#notoptedinmixin) | `waldur_core.permissions.tests.test_pat_binding_on_source_path` | No description available |
| [`UserRoleMixin`](#userrolemixin) | `waldur_core.permissions.views` | Mixin to provide user role management functionality for viewsets |
| [`ExtendableQuotaModelMixin`](#extendablequotamodelmixin) | `waldur_core.quotas.models` | Allows to add quotas to model in runtime |
| [`QuotaModelMixin`](#quotamodelmixin) | `waldur_core.quotas.models` | Add general fields and methods to model for quotas usage |
| [`SharedQuotaMixin`](#sharedquotamixin) | `waldur_core.quotas.models` | This mixin updates quotas for several scopes |
| [`ChangeReadonlyMixin`](#changereadonlymixin) | `waldur_core.structure.admin` | Mixin to set different readonly fields for add and change views in Django admin |
| [`FormRequestAdminMixin`](#formrequestadminmixin) | `waldur_core.structure.admin` | This mixin allows you to get current request user in the model admin... |
| [`ProtectedModelMixin`](#protectedmodelmixin) | `waldur_core.structure.admin` | Mixin to handle protected model deletion errors gracefully in Django admin |
| [`CoordinatesMixin`](#coordinatesmixin) | `waldur_core.structure.mixins` | Mixin to add a latitude and longitude fields |
| [`IPCoordinatesMixin`](#ipcoordinatesmixin) | `waldur_core.structure.mixins` | Mixin to add a latitude and longitude fields |
| [`CustomerAddressDetailsMixin`](#customeraddressdetailsmixin) | `waldur_core.structure.models` | Mixin contains customer address detail fields |
| [`CustomerDetailsMixin`](#customerdetailsmixin) | `waldur_core.structure.models` | Mixin containing customer detail fields |
| [`ProjectOECDFOS2007CodeMixin`](#projectoecdfos2007codemixin) | `waldur_core.structure.models` | Mixin providing OECD FOS 2007 classification codes for research projects |
| [`ServiceAccountMixin`](#serviceaccountmixin) | `waldur_core.structure.models` | Mixin for models that support service accounts |
| [`StructureLoggableMixin`](#structureloggablemixin) | `waldur_core.structure.models` | Extends LoggableMixin with structure-specific permission filtering |
| [`VATMixin`](#vatmixin) | `waldur_core.structure.models` | Add country and VAT number fields for tax compliance and record keeping |
| [`CountrySerializerMixin`](#countryserializermixin) | `waldur_core.structure.serializers` | The BaseSerializer class provides a minimal class which may be used for... |
| [`FieldFilteringMixin`](#fieldfilteringmixin) | `waldur_core.structure.serializers` | Mixin allowing to filter fields by user |
| [`PermissionFieldFilteringMixin`](#permissionfieldfilteringmixin) | `waldur_core.structure.serializers` | Mixin allowing to filter related fields |
| [`SshPublicKeySerializerMixin`](#sshpublickeyserializermixin) | `waldur_core.structure.serializers` | A type of `ModelSerializer` that uses hyperlinked relationships instead of... |
| [`DashboardFeedHelpersMixin`](#dashboardfeedhelpersmixin) | `waldur_core.structure.tests.test_dashboard` | Helpers for driving the dashboard feed from throwaway providers |
| [`ProjectMetadataTestMixin`](#projectmetadatatestmixin) | `waldur_core.structure.tests.test_project_metadata` | Shared test setup and utilities for project metadata tests |
| [`ProjectTeamTestMixin`](#projectteamtestmixin) | `waldur_core.structure.tests.test_project_team` | Similar to TransactionTestCase, but use `transaction |
| [`AvailabilityCheckViewMixin`](#availabilitycheckviewmixin) | `waldur_core.structure.views` | A viewset that provides default `create()`, `retrieve()`,... |
| [`CreateRequiresProjectAdminMixin`](#createrequiresprojectadminmixin) | `waldur_core.structure.views` | Let only those who may change a resource create one |
| [`ScopeInvitationMixin`](#scopeinvitationmixin) | `waldur_core.users.models` | Mixin for invitations scoped to a Customer with a system Role |
| [`CheckExtensionMixin`](#checkextensionmixin) | `waldur_freeipa.views` | Raise exception if extension is disabled |
| [`DocsTestMixin`](#docstestmixin) | `waldur_mastermind.chat.tests.test_search_docs` | No description available |
| [`MCPCallMixin`](#mcpcallmixin) | `waldur_mastermind.chat.tests.test_tool_request_rules` | The MCP server, with a personal access token |
| [`NetworkRulesMixin`](#networkrulesmixin) | `waldur_mastermind.chat.tests.test_tool_request_rules` | What REST hides from a caller outside the allowed networks, the tools hide too |
| [`PortalRestrictionMixin`](#portalrestrictionmixin) | `waldur_mastermind.chat.tests.test_tool_request_rules` | The organization limits portal access to some networks |
| [`SessionCallMixin`](#sessioncallmixin) | `waldur_mastermind.chat.tests.test_tool_request_rules` | The tool-execute endpoint, signed in |
| [`SubnetConcealmentMixin`](#subnetconcealmentmixin) | `waldur_mastermind.chat.tests.test_tool_request_rules` | The offering conceals resources outside their access subnets |
| [`TokenCallMixin`](#tokencallmixin) | `waldur_mastermind.chat.tests.test_tool_request_rules` | The tool-execute endpoint, with a personal access token |
| [`LLMConfigurationMixin`](#llmconfigurationmixin) | `waldur_mastermind.chat.views` | Validates that AI Assistant is enabled, the user has the required role, and... |
| [`DeploymentPresetsMixin`](#deploymentpresetsmixin) | `waldur_mastermind.demo_presets.tests.test_demo_preset_deployment` | Built-in presets in one temporary directory and the deployment's in another,... |
| [`PreviewTestMixin`](#previewtestmixin) | `waldur_mastermind.demo_presets.tests.test_demo_preset_preview` | No description available |
| [`PresetSettingsTestMixin`](#presetsettingstestmixin) | `waldur_mastermind.demo_presets.tests.test_demo_preset_settings` | No description available |
| [`ImportMixin`](#importmixin) | `waldur_mastermind.demo_presets.tests.test_import_structure_strict` | Imports a dict through import_structure; the output is kept in ``output`` |
| [`MediaTestMixin`](#mediatestmixin) | `waldur_mastermind.demo_presets.tests.test_media` | No description available |
| [`AudienceRulesMixin`](#audiencerulesmixin) | `waldur_mastermind.feedback.serializers` | Writes nested audience rules: each save replaces the owner's rules |
| [`FeedbackTestMixin`](#feedbacktestmixin) | `waldur_mastermind.feedback.tests.test_feedback` | No description available |
| [`DRGatedMixin`](#drgatedmixin) | `waldur_mastermind.infosystem.drim.views` | Every route 404s unless the infosystems and their DR module are on for the... |
| [`DRSettingLogMixin`](#drsettinglogmixin) | `waldur_mastermind.infosystem.drim.views` | The audit events of an organization's DR stores and profiles: on its feed,... |
| [`InfosystemEnvironmentDRMixin`](#infosystemenvironmentdrmixin) | `waldur_mastermind.infosystem.drim.views` | The DR actions of InfosystemViewSet |
| [`DraftRequestMixin`](#draftrequestmixin) | `waldur_mastermind.infosystem.serializers` | The functions of a template put together in the calculator, priced or... |
| [`FeatureGatedMixin`](#featuregatedmixin) | `waldur_mastermind.infosystem.views` | Every route 404s until the infosystems are on for the caller, and an action... |
| [`PeriodMixin`](#periodmixin) | `waldur_mastermind.invoices.models` | Make subclasses preserve the alters_data attribute on overridden methods |
| [`PaidCreditAffiliateMixin`](#paidcreditaffiliatemixin) | `waldur_mastermind.invoices.tests.test_credit_lots` | The referred customer's invoice is 300; the affiliate earns 10% |
| [`SettlementTestMixin`](#settlementtestmixin) | `waldur_mastermind.invoices.tests.test_earlier_invoices_settlement` | No description available |
| [`PrepaidScenarioMixin`](#prepaidscenariomixin) | `waldur_mastermind.invoices.tests.test_prepaid_limit_change_scenarios` | No description available |
| [`PrepaidRenewalMixin`](#prepaidrenewalmixin) | `waldur_mastermind.invoices.tests.test_renewal_billing` | A prepaid storage allocation of 50 at 4 |
| [`UserProfileAttributeFieldsMixin`](#userprofileattributefieldsmixin) | `waldur_mastermind.marketplace.accounts.serializers` | Read-only ``user_<attr>`` fields for the personal-data attributes... |
| [`ProviderOfferingAccountsMixin`](#providerofferingaccountsmixin) | `waldur_mastermind.marketplace.accounts.views` | Offering users and service accounts of a provider offering |
| [`ServiceProviderAccountsMixin`](#serviceprovideraccountsmixin) | `waldur_mastermind.marketplace.accounts.views` | Account options, offering usernames and robot accounts of a service provider |
| [`ConnectedResourceMixin`](#connectedresourcemixin) | `waldur_mastermind.marketplace.admin` | Protects object from modification if there are connected resources |
| [`ParentInlineMixin`](#parentinlinemixin) | `waldur_mastermind.marketplace.admin` | Mixin to get parent object from request in Django admin inline views |
| [`SyncedOfferingFieldsMixin`](#syncedofferingfieldsmixin) | `waldur_mastermind.marketplace.catalog.serializers` | Marks fields the offering's plugin syncs from an external source as read-only |
| [`ValidateOnlySerializerMixin`](#validateonlyserializermixin) | `waldur_mastermind.marketplace.catalog.serializers` | No description available |
| [`OfferingFilterMixin`](#offeringfiltermixin) | `waldur_mastermind.marketplace.filter_mixins` | Mixin to provide common offering-related filters |
| [`OwnOfferingsMixin`](#ownofferingsmixin) | `waldur_mastermind.marketplace.maintenance.models` | For an announcement or a template of one |
| [`ProviderOfferingMaintenanceMixin`](#providerofferingmaintenancemixin) | `waldur_mastermind.marketplace.maintenance.views` | Maintenance reservations of a provider offering |
| [`ProviderOfferingTemplatesMixin`](#providerofferingtemplatesmixin) | `waldur_mastermind.marketplace.offering_templates.views` | Offering templates saved from, and compared with, a provider offering |
| [`ProviderOfferingOrdersMixin`](#providerofferingordersmixin) | `waldur_mastermind.marketplace.orders.views` | Orders placed for a provider offering |
| [`ProviderOfferingPosixMixin`](#providerofferingposixmixin) | `waldur_mastermind.marketplace.posix.views` | POSIX identities and the GLAuth directory of a provider offering |
| [`ProviderResourcePosixMixin`](#providerresourceposixmixin) | `waldur_mastermind.marketplace.posix.views` | The GLAuth directory of one resource's project, for its provider |
| [`ServiceProviderPosixMixin`](#serviceproviderposixmixin) | `waldur_mastermind.marketplace.posix.views` | The GLAuth directory of a service provider's shared accounts |
| [`CostEstimateMixin`](#costestimatemixin) | `waldur_mastermind.marketplace.resources.models` | Mixin for cost estimation functionality |
| [`ResourceDetailsMixin`](#resourcedetailsmixin) | `waldur_mastermind.marketplace.resources.models` | Mixin combining resource details with cost estimation |
| [`SafeAttributesMixin`](#safeattributesmixin) | `waldur_mastermind.marketplace.resources.models` | Mixin for safe attribute handling |
| [`ServiceProviderConsumersMixin`](#serviceproviderconsumersmixin) | `waldur_mastermind.marketplace.resources.provider_consumers` | A list of a service provider's consumers, nested under the provider |
| [`MemberSyncFieldsMixin`](#membersyncfieldsmixin) | `waldur_mastermind.marketplace.resources.serializers` | Adds agent-reported sync fields to a UserRole-shaped serializer |
| [`ConnectedOfferingDetailsMixin`](#connectedofferingdetailsmixin) | `waldur_mastermind.marketplace.resources.views` | Mixin to provide offering details action for connected resources |
| [`ConnectedResourceDetailsMixin`](#connectedresourcedetailsmixin) | `waldur_mastermind.marketplace.resources.views` | Mixin to provide resource details action for connected resources |
| [`ProviderOfferingResourcesMixin`](#providerofferingresourcesmixin) | `waldur_mastermind.marketplace.resources.views` | Resources of a provider offering: import from the backend and user access |
| [`PublicViewsetMixin`](#publicviewsetmixin) | `waldur_mastermind.marketplace.shared.public_access` | Mixin to allow anonymous access to offerings when configured |
| [`ConsumerResourceSiteAgentMixin`](#consumerresourcesiteagentmixin) | `waldur_mastermind.marketplace.site_agent.views` | Track site-agent resource list/retrieve polls on ``/api/marketplace-resources/`` |
| [`IntegrationPollMixin`](#integrationpollmixin) | `waldur_mastermind.marketplace.site_agent.views` | Record site-agent and GLAuth endpoint polls against ``IntegrationStatus`` |
| [`OrderSiteAgentMixin`](#ordersiteagentmixin) | `waldur_mastermind.marketplace.site_agent.views` | Track site-agent order list/retrieve polls on ``/api/marketplace-orders/`` |
| [`ProviderOfferingSiteAgentMixin`](#providerofferingsiteagentmixin) | `waldur_mastermind.marketplace.site_agent.views` | Site agent configuration and synchronisation of a provider offering |
| [`ProviderResourceSiteAgentMixin`](#providerresourcesiteagentmixin) | `waldur_mastermind.marketplace.site_agent.views` | Track site-agent resource and GLAuth polls on... |
| [`ServiceProviderSiteAgentMixin`](#serviceprovidersiteagentmixin) | `waldur_mastermind.marketplace.site_agent.views` | Site agent configuration of a service provider's offerings |
| [`ProviderOfferingSlurmQosMixin`](#providerofferingslurmqosmixin) | `waldur_mastermind.marketplace.slurm_qos.views` | SLURM partitions and QoS of a provider offering |
| [`OfferingSoftwareFilterMixin`](#offeringsoftwarefiltermixin) | `waldur_mastermind.marketplace.software_catalog.filters` | The ``offering_uuid`` and ``installed`` filters of packages, versions and... |
| [`VisibleCatalogFieldMixin`](#visiblecatalogfieldmixin) | `waldur_mastermind.marketplace.software_catalog.serializers` | Narrows the ``catalog`` field to the catalogs the request's user may read |
| [`ProviderOfferingSoftwareCatalogMixin`](#providerofferingsoftwarecatalogmixin) | `waldur_mastermind.marketplace.software_catalog.views` | Software catalogs attached to a provider offering |
| [`SoftwareCatalogVisibilityMixin`](#softwarecatalogvisibilitymixin) | `waldur_mastermind.marketplace.software_catalog.views` | Narrows a software catalog viewset to the catalogs the caller may read |
| [`AgentConfigurationTestMixin`](#agentconfigurationtestmixin) | `waldur_mastermind.marketplace.tests.test_agent_configuration` | No description available |
| [`AgentConfigurationTrustTestMixin`](#agentconfigurationtrusttestmixin) | `waldur_mastermind.marketplace.tests.test_agent_configuration_trust` | An offering with a SLURM agent configuration, its owner, service... |
| [`CustomerRuleMixin`](#customerrulemixin) | `waldur_mastermind.marketplace.tests.test_customer_order_auto_approval` | An offering whose plan costs 50 a month, and helpers for both rules |
| [`DerivedLimitsOrderMixin`](#derivedlimitsordermixin) | `waldur_mastermind.marketplace.tests.test_derived_limits` | No description available |
| [`LimitChangeOrderQuoteMixin`](#limitchangeorderquotemixin) | `waldur_mastermind.marketplace.tests.test_limit_change_order_quote` | No description available |
| [`SecretAbsenceMixin`](#secretabsencemixin) | `waldur_mastermind.marketplace.tests.test_network_options` | No description available |
| [`LimitActionPermissionMixin`](#limitactionpermissionmixin) | `waldur_mastermind.marketplace.tests.test_order_creation_permission` | No description available |
| [`OrderResourceVisibilityMixin`](#orderresourcevisibilitymixin) | `waldur_mastermind.marketplace.tests.test_order_resource_visibility` | No description available |
| [`ServiceTestMixin`](#servicetestmixin) | `waldur_mastermind.marketplace.tests.test_order_services` | No description available |
| [`SoftwareAvailabilityTestMixin`](#softwareavailabilitytestmixin) | `waldur_mastermind.marketplace.tests.test_provider_software_catalogs` | No description available |
| [`SoftwareCatalogPushTestMixin`](#softwarecatalogpushtestmixin) | `waldur_mastermind.marketplace.tests.test_provider_software_catalogs` | No description available |
| [`GuardedRevealMixin`](#guardedrevealmixin) | `waldur_mastermind.marketplace.tests.test_reveal_reauthentication` | What holds for every reveal |
| [`ScopeHelperAgreementMixin`](#scopehelperagreementmixin) | `waldur_mastermind.marketplace.tests.test_scope_helpers_by_permission` | Each helper must list exactly the scopes has_permission allows |
| [`GrantMixin`](#grantmixin) | `waldur_mastermind.marketplace.tests.test_slug_permissions` | No description available |
| [`SpendingLimitsSetupMixin`](#spendinglimitssetupmixin) | `waldur_mastermind.marketplace.tests.test_spending_limits` | No description available |
| [`OrderValidationTokenScopeMixin`](#ordervalidationtokenscopemixin) | `waldur_mastermind.marketplace.tests.test_token_scope_order_validation` | A subclass builds the offering and says how the limit refuses an... |
| [`OfferingUsageMixin`](#offeringusagemixin) | `waldur_mastermind.marketplace.usage.views` | Shared logic for customer/project per-offering usage ViewSets |
| [`ProviderPlanUsageMixin`](#providerplanusagemixin) | `waldur_mastermind.marketplace.usage.views` | Usage reported against the provider's plans |
| [`CustomerVpcMixin`](#customervpcmixin) | `waldur_mastermind.marketplace_k8s.tests.test_k8s_customer_vpc` | No description available |
| [`SitesMixin`](#sitesmixin) | `waldur_mastermind.marketplace_k8s.tests.test_k8s_sites` | Three OpenStack tenant offerings with overlapping flavors |
| [`TenantMixin`](#tenantmixin) | `waldur_mastermind.marketplace_openstack.processors` | No description available |
| [`AggregateFixtureMixin`](#aggregatefixturemixin) | `waldur_mastermind.marketplace_openstack.tests.test_aggregate_offerings` | No description available |
| [`ConcealmentMixin`](#concealmentmixin) | `waldur_mastermind.marketplace_openstack.tests.test_plugin_resource_concealment` | No description available |
| [`ClusterImportMixin`](#clusterimportmixin) | `waldur_mastermind.marketplace_rancher.tests.test_import` | A class whose instances are single test cases |
| [`SelectiveDNSMockMixin`](#selectivednsmockmixin) | `waldur_mastermind.marketplace_remote.tests.dns_utils` | Mixin class that provides selective DNS mocking for test classes |
| [`ContainerExecutorMixin`](#containerexecutormixin) | `waldur_mastermind.marketplace_script.utils` | Mixin to execute scripts in containers for marketplace script processing |
| [`ImportTestMixin`](#importtestmixin) | `waldur_mastermind.marketplace_site_agent.tests.test_agent_import` | No description available |
| [`ConformanceMixin`](#conformancemixin) | `waldur_mastermind.marketplace_site_agent.tests.test_contract_conformance` | Capture what a consumer queue receives and check it against a contract |
| [`ResourceGlauthAccessMixin`](#resourceglauthaccessmixin) | `waldur_mastermind.marketplace_site_agent.tests.test_glauth_resource_access` | No description available |
| [`MultiOfferingAgentMixin`](#multiofferingagentmixin) | `waldur_mastermind.marketplace_site_agent.tests.test_pat_template` | No description available |
| [`SiteAgentFixtureMixin`](#siteagentfixturemixin) | `waldur_mastermind.marketplace_site_agent.tests.test_pat_template` | No description available |
| [`ChatPushTestMixin`](#chatpushtestmixin) | `waldur_mastermind.matrix_chat.tests.test_os_push` | No description available |
| [`RegisteredScopeMixin`](#registeredscopemixin) | `waldur_mastermind.matrix_chat.tests.test_room_scopes` | Registers Customer, for the test only, as a kind of room scope whose members... |
| [`AppserviceErrorCountMixin`](#appserviceerrorcountmixin) | `waldur_mastermind.matrix_chat.views` | Counts the view's 4xx and 5xx answers for the webhook_errors diagnostic |
| [`MatrixEnabledWriteGuardMixin`](#matrixenabledwriteguardmixin) | `waldur_mastermind.matrix_chat.views` | Reject mutating requests while the Matrix integration is disabled |
| [`ConsentTestMixin`](#consenttestmixin) | `waldur_mastermind.mcp.tests.test_consent` | No description available |
| [`OAuthTestMixin`](#oauthtestmixin) | `waldur_mastermind.mcp.tests.test_oauth` | No description available |
| [`CorsAssertionsMixin`](#corsassertionsmixin) | `waldur_mastermind.mcp.tests.test_server` | No description available |
| [`EstimatedCostPolicyMixin`](#estimatedcostpolicymixin) | `waldur_mastermind.policy.models` | Make subclasses preserve the alters_data attribute on overridden methods |
| [`OfferingPolicySerializerMixin`](#offeringpolicyserializermixin) | `waldur_mastermind.policy.serializers` | This mixin provides several extensions to stock Serializer class:  1 |
| [`SlurmFlagTestMixin`](#slurmflagtestmixin) | `waldur_mastermind.policy.tests.test_slurm_flag_keepers` | A resource on an offering that pauses and downscales, with SLURM usage per... |
| [`CoverageTestMixin`](#coveragetestmixin) | `waldur_mastermind.policy.tests.test_slurm_policy_paths_coverage` | An offering whose SLURM policy names one group: ``covered`` belongs to... |
| [`PolicyScopeMixin`](#policyscopemixin) | `waldur_mastermind.policy.tests.test_unsupported_resources` | No description available |
| [`PolicyEventsMixin`](#policyeventsmixin) | `waldur_mastermind.policy.views` | Log policy changes made through the API |
| [`AllocationOrderFieldsMixin`](#allocationorderfieldsmixin) | `waldur_mastermind.proposal.serializers` | How the order that provisions an allocated item went |
| [`CallNotArchivedCreateMixin`](#callnotarchivedcreatemixin) | `waldur_mastermind.proposal.serializers` | Provide the ``validate_call_not_archived`` hook used by ``ActionMethodMixin |
| [`PoolRoundSerializerMixin`](#poolroundserializermixin) | `waldur_mastermind.proposal.serializers` | The round of a pool invitation: on a call whose team is per round, every... |
| [`ReadRestrictedSerializerMixin`](#readrestrictedserializermixin) | `waldur_mastermind.proposal.serializers` | ``field`` narrows what its own list or object returns when read, and nothing... |
| [`SingleRequestSwitchMixin`](#singlerequestswitchmixin) | `waldur_mastermind.proposal.serializers` | Switches on ``RequestedOffering |
| [`_RoundStepChoiceMixin`](#_roundstepchoicemixin) | `waldur_mastermind.proposal.serializers` | Names a call step of the round's call by step_uuid or its key |
| [`TeamMixin`](#teammixin) | `waldur_mastermind.proposal.tests.test_administrative_checks` | No description available |
| [`UploadClientMixin`](#uploadclientmixin) | `waldur_mastermind.proposal.tests.test_answer_file_upload` | No description available |
| [`AnsweredFormMixin`](#answeredformmixin) | `waldur_mastermind.proposal.tests.test_answered_call_forms` | No description available |
| [`ApplicantCapacityMixin`](#applicantcapacitymixin) | `waldur_mastermind.proposal.tests.test_applicant_capacity` | No description available |
| [`ApplicantIdentityTestMixin`](#applicantidentitytestmixin) | `waldur_mastermind.proposal.tests.test_applicant_identity_paths` | No description available |
| [`TeamTestMixin`](#teamtestmixin) | `waldur_mastermind.proposal.tests.test_applicant_team` | A proposal whose author manages it, with a second manager and a member, on a... |
| [`AssignmentBatchTestMixin`](#assignmentbatchtestmixin) | `waldur_mastermind.proposal.tests.test_assignment_batch_notifications` | No description available |
| [`OwnedFormsMixin`](#ownedformsmixin) | `waldur_mastermind.proposal.tests.test_call_owned_forms` | No description available |
| [`PanelsTestMixin`](#panelstestmixin) | `waldur_mastermind.proposal.tests.test_call_panels` | Two panels, physics and chemistry, each with a chair and members; a chair... |
| [`CallStepsTestMixin`](#callstepstestmixin) | `waldur_mastermind.proposal.tests.test_call_steps` | No description available |
| [`HeldDecisionMixin`](#helddecisionmixin) | `waldur_mastermind.proposal.tests.test_call_workflow_reads` | A proposal whose approved allocation decision is held for the... |
| [`EvaluatorDetectionTestMixin`](#evaluatordetectiontestmixin) | `waldur_mastermind.proposal.tests.test_coi_detection` | The physics and chemistry panels; a submitted proposal on each, both from... |
| [`ApprovalMixin`](#approvalmixin) | `waldur_mastermind.proposal.tests.test_contribution_approvals` | Two experts evaluate, and the first of them writes the report |
| [`OpenApprovalMixin`](#openapprovalmixin) | `waldur_mastermind.proposal.tests.test_contribution_approvals` | Two experts evaluate, and the first of them writes the report |
| [`DelegationActionsMixin`](#delegationactionsmixin) | `waldur_mastermind.proposal.tests.test_contribution_delegation` | No description available |
| [`CalendarMixin`](#calendarmixin) | `waldur_mastermind.proposal.tests.test_dry_run_working_calendar` | No description available |
| [`AnswerConflictMixin`](#answerconflictmixin) | `waldur_mastermind.proposal.tests.test_edit_conflicts` | On top of a form two managers of the proposal fill in |
| [`TracksMixin`](#tracksmixin) | `waldur_mastermind.proposal.tests.test_evaluation_tracks` | The office picks the track; a technical check runs on every proposal beside... |
| [`FormIsolationMixin`](#formisolationmixin) | `waldur_mastermind.proposal.tests.test_form_isolation` | No description available |
| [`ExtendedStepMixin`](#extendedstepmixin) | `waldur_mastermind.proposal.tests.test_held_steps` | The individual report step due in two days; the call's manager gives one... |
| [`HeldStepMixin`](#heldstepmixin) | `waldur_mastermind.proposal.tests.test_held_steps` | A call with a rapporteur role, picked from its panel members in... |
| [`LeadOnlyStepMixin`](#leadonlystepmixin) | `waldur_mastermind.proposal.tests.test_lead_only_contributions` | A call with a rapporteur role, picked from its panel members in... |
| [`OverrideApiMixin`](#overrideapimixin) | `waldur_mastermind.proposal.tests.test_notification_overrides` | No description available |
| [`ApplicantRolesMixin`](#applicantrolesmixin) | `waldur_mastermind.proposal.tests.test_notification_roles` | No description available |
| [`PanelChairMixin`](#panelchairmixin) | `waldur_mastermind.proposal.tests.test_panel_chair_completer` | The rapporteur assignment is the panel chair's step |
| [`PanelExportTestMixin`](#panelexporttestmixin) | `waldur_mastermind.proposal.tests.test_panel_exports` | A call with two panels, physics and chemistry, each with a chair and a member |
| [`PageCountCacheMixin`](#pagecountcachemixin) | `waldur_mastermind.proposal.tests.test_pdf_page_limits` | Each test counts afresh: the page counts of a process are kept |
| [`SubmitMixin`](#submitmixin) | `waldur_mastermind.proposal.tests.test_pdf_page_limits` | Each test counts afresh: the page counts of a process are kept |
| [`ManagerSetupMixin`](#managersetupmixin) | `waldur_mastermind.proposal.tests.test_pool_invitation_expiry` | No description available |
| [`ActivityReaderMixin`](#activityreadermixin) | `waldur_mastermind.proposal.tests.test_proposal_activity` | No description available |
| [`ProposalAdminMixin`](#proposaladminmixin) | `waldur_mastermind.proposal.tests.test_proposal_admin` | No description available |
| [`ProposalComplianceTestMixin`](#proposalcompliancetestmixin) | `waldur_mastermind.proposal.tests.test_proposal_compliance` | Common setup for proposal compliance tests |
| [`ReviewerSuggestionsTestMixin`](#reviewersuggestionstestmixin) | `waldur_mastermind.proposal.tests.test_proposal_reviewer_suggestions` | No description available |
| [`EvaluatorRoleTestMixin`](#evaluatorroletestmixin) | `waldur_mastermind.proposal.tests.test_proposal_roles` | A call with a rapporteur role, picked from its panel members in... |
| [`ProposalTeamMixin`](#proposalteammixin) | `waldur_mastermind.proposal.tests.test_proposal_team` | No description available |
| [`RapporteurStepMixin`](#rapporteurstepmixin) | `waldur_mastermind.proposal.tests.test_rapporteur_picking` | The physics proposal waits at the rapporteur assignment, picked by the... |
| [`ReopenMixin`](#reopenmixin) | `waldur_mastermind.proposal.tests.test_reopen_completed_step` | No description available |
| [`ReopenReviewMixin`](#reopenreviewmixin) | `waldur_mastermind.proposal.tests.test_reopen_review` | No description available |
| [`ApplicantFormMixin`](#applicantformmixin) | `waldur_mastermind.proposal.tests.test_repeating_group` | No description available |
| [`RoundsTestMixin`](#roundstestmixin) | `waldur_mastermind.proposal.tests.test_requested_offering_rounds` | A call with an open round and a later one, an accepted offering and a draft... |
| [`ResubmissionMixin`](#resubmissionmixin) | `waldur_mastermind.proposal.tests.test_resubmissions` | The report starts from the one on the proposal resubmitted; the earlier... |
| [`DeclineReasonTestMixin`](#declinereasontestmixin) | `waldur_mastermind.proposal.tests.test_review_decline_reason` | No description available |
| [`ReviewRolesMixin`](#reviewrolesmixin) | `waldur_mastermind.proposal.tests.test_reviewer_pool_visibility` | No description available |
| [`CallSetupMixin`](#callsetupmixin) | `waldur_mastermind.proposal.tests.test_reviewer_registry` | No description available |
| [`ApplicationFormMixin`](#applicationformmixin) | `waldur_mastermind.proposal.tests.test_shared_answer_clearing` | Two managers of one proposal answering the same form |
| [`ResourceRequestFormMixin`](#resourcerequestformmixin) | `waldur_mastermind.proposal.tests.test_shared_answer_clearing` | Two managers of one proposal answering the same form |
| [`SharedAnswersMixin`](#sharedanswersmixin) | `waldur_mastermind.proposal.tests.test_shared_answer_clearing` | Two managers of one proposal answering the same form |
| [`SharedFormMixin`](#sharedformmixin) | `waldur_mastermind.proposal.tests.test_shared_answer_clearing` | Two managers of one proposal answering the same form |
| [`SingleManagerMixin`](#singlemanagermixin) | `waldur_mastermind.proposal.tests.test_single_proposal_manager` | No description available |
| [`SingleRequestMixin`](#singlerequestmixin) | `waldur_mastermind.proposal.tests.test_single_request_per_offering` | No description available |
| [`ExtendedContributionMixin`](#extendedcontributionmixin) | `waldur_mastermind.proposal.tests.test_step_contributions` | Two holders of an evaluator role each assess the proposal in a step with a... |
| [`StepInputsTestMixin`](#stepinputstestmixin) | `waldur_mastermind.proposal.tests.test_step_inputs` | No description available |
| [`StepWordingApiMixin`](#stepwordingapimixin) | `waldur_mastermind.proposal.tests.test_step_mail_wording` | No description available |
| [`ExtendedExpiryMixin`](#extendedexpirymixin) | `waldur_mastermind.proposal.tests.test_workflow` | The first evaluator given more time, past the step's deadline |
| [`DryRunMixin`](#dryrunmixin) | `waldur_mastermind.proposal.tests.test_workflow_dry_run` | No description available |
| [`InvitationAcceptanceMixin`](#invitationacceptancemixin) | `waldur_mastermind.proposal.views` | Mixin providing common logic for accepting/declining reviewer pool invitations |
| [`ProviderSettingsMixin`](#providersettingsmixin) | `waldur_mastermind.support.backend` | Reads settings of the operator, those of a provider helpdesk first |
| [`BackendNameMixin`](#backendnamemixin) | `waldur_mastermind.support.models` | Make subclasses preserve the alters_data attribute on overridden methods |
| [`FileMixin`](#filemixin) | `waldur_mastermind.support.models` | Mixin to provide file-related functionality and properties |
| [`StaffWritableFieldsMixin`](#staffwritablefieldsmixin) | `waldur_mastermind.support.serializers` | Lets staff alone change the fields in ``Meta |
| [`TicketBackendMixin`](#ticketbackendmixin) | `waldur_mastermind.support.serializers` | Answers availability from the backend that holds each ticket |
| [`SettingsFileMixin`](#settingsfilemixin) | `waldur_mastermind.support.tests.test_constance_override` | No description available |
| [`CheckExtensionMixin`](#checkextensionmixin) | `waldur_mastermind.support.views` | Raise exception if extension is disabled |
| [`UsageMixin`](#usagemixin) | `waldur_openportal.models` | Make subclasses preserve the alters_data attribute on overridden methods |
| [`AwardMixin`](#awardmixin) | `waldur_openportal.tests.test_award_attachments` | No description available |
| [`TemplateVisibilityMixin`](#templatevisibilitymixin) | `waldur_openportal.tests.test_template_visibility` | No description available |
| [`InfoVisibilityMixin`](#infovisibilitymixin) | `waldur_openportal.tests.test_userinfo_visibility` | No description available |
| [`ActionDetailsMixin`](#actiondetailsmixin) | `waldur_openstack.admin` | Encapsulate all admin options and functionality for a given model |
| [`ImageMetadataMixin`](#imagemetadatamixin) | `waldur_openstack.admin` | Encapsulate all admin options and functionality for a given model |
| [`MetadataMixin`](#metadatamixin) | `waldur_openstack.admin` | Encapsulate all admin options and functionality for a given model |
| [`TenantQuotaMixin`](#tenantquotamixin) | `waldur_openstack.models` | It allows to update both service settings and shared tenant quotas |
| [`LimitedPerTypeThrottleMixin`](#limitedpertypethrottlemixin) | `waldur_openstack.tasks` | No description available |
| [`TenantMixin`](#tenantmixin) | `waldur_openstack.tests.factories` | No description available |
| [`ExternalShareMixin`](#externalsharemixin) | `waldur_openstack.tests.test_external_share_ports` | The owner's network, shared with the consumer's tenant in one cloud |
| [`SubnetOnTwoRoutersMixin`](#subnetontworoutersmixin) | `waldur_openstack.tests.test_floating_ip_subnet_router` | No description available |
| [`TwoProjectsMixin`](#twoprojectsmixin) | `waldur_openstack.tests.test_port_token_bindings` | A user who administers projects A and B, each with a tenant |
| [`SharedSubnetMixin`](#sharedsubnetmixin) | `waldur_openstack.tests.test_rbac_shared_subnet_actions` | No description available |
| [`UnmanagedOwnerShareMixin`](#unmanagedownersharemixin) | `waldur_openstack.tests.test_unmanaged_owner_share` | No description available |
| [`FederatedAccessBackendTestMixin`](#federatedaccessbackendtestmixin) | `waldur_openstack.tests.unittests.test_federated_access` | No description available |
| [`LBaaSAuditMixin`](#lbaasauditmixin) | `waldur_openstack.views` | Emit lifecycle audit events for LBaaS resources on create/update/delete |
| [`UnmanagedOwnerReadOnlyMixin`](#unmanagedownerreadonlymixin) | `waldur_openstack.views` | Refuse write actions on a tenant Waldur does not manage, and on its networks |
| [`RoleMixin`](#rolemixin) | `waldur_rancher.models` | Make subclasses preserve the alters_data attribute on overridden methods |
| [`SettingsMixin`](#settingsmixin) | `waldur_rancher.models` | Make subclasses preserve the alters_data attribute on overridden methods |
| [`SyncDestroyMixin`](#syncdestroymixin) | `waldur_rancher.views` | No description available |
| [`YamlMixin`](#yamlmixin) | `waldur_rancher.views` | No description available |
| [`SramIntegrationEnabledMixin`](#sramintegrationenabledmixin) | `waldur_sram.rest_views` | No description available |
| [`VirtualMachineMixin`](#virtualmachinemixin) | `waldur_vmware.models` | Make subclasses preserve the alters_data attribute on overridden methods |

## Detailed Descriptions

### BaseChecklistMixin

**Module:** `waldur_core.checklist.mixins`

**Description:**

Base mixin providing common checklist functionality.

Provides shared helper methods used by both UserChecklistMixin and ReviewerChecklistMixin.
Should not be used directly - use UserChecklistMixin or ReviewerChecklistMixin instead.

### ReviewerChecklistMixin

**Module:** `waldur_core.checklist.mixins`

**Description:**

Mixin for ViewSets that provide checklist review functionality to reviewers.

Provides actions for designated reviewers to view full checklist information
including sensitive review logic:

- checklist_review: Get full checklist with review logic exposed
- completion_review_status: Get full completion status with review triggers exposed

Security Design:
This mixin exposes privileged review information and should only be used with
proper reviewer permission controls.

IMPORTANT: Must override permissions with app-specific reviewer checks:

- checklist_review_permissions = [permission_factory(...)]  # Reviewer permissions required
- completion_review_status_permissions = [permission_factory(...)]  # Reviewer permissions required

**Base classes:** `BaseChecklistMixin`

### UserChecklistMixin

**Module:** `waldur_core.checklist.mixins`

**Description:**

Mixin for ViewSets that provide checklist functionality to end users.

Provides actions for users filling in checklists or viewing their answers:

- checklist: Get checklist questions with existing answers (hides review logic)
- completion_status: Get completion status (hides review triggers)
- submit_answers: Submit answers to checklist questions
- upload_answer_file: Upload one file for a file question, for

  submit_answers to name by its stored_file_id

Security Design:
This mixin hides all review logic information to prevent users from gaming
the system by seeing which answers trigger reviews.

Default permissions are IsAdminUser but should be overridden with app-specific permissions:

- checklist_permissions = [permission_factory(...)]
- completion_status_permissions = [permission_factory(...)]
- submit_answers_permissions = [permission_factory(...)]

upload_answer_file is held to the permissions and validators of
submit_answers unless a viewset sets its own.

**Base classes:** `BaseChecklistMixin`

### DependenciesInfoMixin

**Module:** `waldur_core.checklist.serializers`

**Description:**

Serves a question's ``dependencies_info``: the conditions on other
questions' answers that show it. Declare the field as a
``SerializerMethodField``.

### AnswerFileUploadMixin

**Module:** `waldur_core.checklist.tests.test_answer_file_upload`

**Description:** No description available.

### FormMixin

**Module:** `waldur_core.checklist.tests.test_answer_rules`

**Description:** No description available.

### ColumnRuleMixin

**Module:** `waldur_core.checklist.tests.test_column_rules`

**Description:** No description available.

### CountLimitMixin

**Module:** `waldur_core.checklist.tests.test_count_limits`

**Description:** No description available.

### FormMixin

**Module:** `waldur_core.checklist.tests.test_duplicate`

**Description:**

A form with a select question, a question shown for one of its
options, a section and a repeating group with rules across rows.

### AdminMixin

**Module:** `waldur_core.checklist.tests.test_export_alias_autofill`

**Description:** No description available.

### LatestAnswerTestMixin

**Module:** `waldur_core.checklist.tests.test_latest_answers`

**Description:** No description available.

### LayoutMixin

**Module:** `waldur_core.checklist.tests.test_layout_elements`

**Description:** No description available.

### PageCountCacheMixin

**Module:** `waldur_core.checklist.tests.test_pdf_page_limit`

**Description:**

Each test counts afresh: the page counts of a process are kept.

### SumMixin

**Module:** `waldur_core.checklist.tests.test_question_sums`

**Description:** No description available.

### RepeatingGroupMixin

**Module:** `waldur_core.checklist.tests.test_repeating_group`

**Description:** No description available.

### TopLevelRuleMixin

**Module:** `waldur_core.checklist.tests.test_repeating_group`

**Description:**

A group whose required "Cores" column is shown only while the
top-level question "Runs in parallel" is answered yes.

**Base classes:** `RepeatingGroupMixin`

### RowRuleMixin

**Module:** `waldur_core.checklist.tests.test_row_rules`

**Description:**

A group whose required "GPU model" column is asked only in a row whose
kind is GPU, as "Other: specify" is asked only where the type is Other.

**Base classes:** `RepeatingGroupMixin`

### ChecklistEditGuardMixin

**Module:** `waldur_core.checklist.views`

**Description:**

Runs the checklist edit guards before a question, option or dependency
is written, so a checklist an app has locked can't be changed from here.

Changes to one checklist take turns, as its copies and reorders do: each
is checked, then saved, against what the one before it saved, so two can
neither undo each other nor between them break a rule, such as a question
inside a section that depends on it. A change works out every checklist
it touches, locks them all at once in a transaction of its own, then reads
and checks what it changes again.

Conditions across forms, which only staff set, are locked at both ends,
not along a chain of them: a loop through a section that spans three or
more forms, made by two such changes at once, is not ruled out.

**Base classes:** `ChecklistEditorMixin`

### ChecklistEditorMixin

**Module:** `waldur_core.checklist.views`

**Description:**

Staff reach every checklist. Anyone else reaches, through the view's
``editor_actions``, only the checklists an app lets them read, and changes
only those it lets them edit; once people have answered one, only in the
ways ``answered_changes`` allows.

**Base classes:** `ModelViewSet`

### SampleMixin

**Module:** `waldur_core.configuration.tests.test_field_types`

**Description:**

A class whose instances are single test cases.

By default, the test code itself should be placed in a method named
'runTest'.

If the fixture may be used for many test cases, create as
many test methods as are needed. When instantiating such a TestCase
subclass, specify in the constructor arguments the name of the test method
that the instance is to execute.

Test authors should subclass TestCase for their own tests. Construction
and deconstruction of the test's environment ('fixture') can be
implemented by overriding the 'setUp' and 'tearDown' methods respectively.

If it is necessary to override the __init__ method, the base class
__init__ method must always be called. It is important that subclasses
should not change the signature of their __init__ method, since instances
of the classes are instantiated automatically by parts of the framework
in order to be run.

When subclassing TestCase, you can set these attributes:

- failureException: determines which exception will be raised when

```python
the instance's assertion methods fail; test methods raising this
exception will be deemed to have 'failed' rather than 'errored'.
```

- longMessage: determines whether long messages (including repr of

```python
objects used in assert methods) will be printed on failure in *addition*
to any explicit message passed.
```

- maxDiff: sets the maximum length of a diff in failure messages

```python
by assert methods using difflib. It is looked up as an instance
attribute so can be configured by individual tests if required.
```

**Base classes:** `SimpleTestCase`

### ConstanceTableMixin

**Module:** `waldur_core.configuration.tests.utils`

**Description:**

Gives a test django-constance's settings table.

Migrations written against it run on databases that have it. The table is
created inside the test's transaction and goes away with it.

### ExcludedFieldsAdminMixin

**Module:** `waldur_core.core.admin`

**Description:**

This mixin allows to toggle display of fields in Django model admin according to custom logic.
It's expected that inherited class has implemented excluded_fields property.

**Base classes:** `ModelAdmin`

### ExtraActionsMixin

**Module:** `waldur_core.core.admin`

**Description:**

Allows to add extra actions to admin list page.

### ExtraActionsObjectMixin

**Module:** `waldur_core.core.admin`

**Description:**

Allows to add extra actions to admin object edit page.

### HideAdminOriginalMixin

**Module:** `waldur_core.core.admin`

**Description:**

Encapsulate all admin options and functionality for a given model.

**Base classes:** `ModelAdmin`

### ReadOnlyAdminMixin

**Module:** `waldur_core.core.admin`

**Description:**

Disables all editing capabilities.
Please ensure that readonly_fields is specified in derived class.

### CopyButtonMixin

**Module:** `waldur_core.core.admin_widgets`

**Description:**

Mixin to add copy-to-clipboard functionality to form fields in Django admin.

### BatchFieldsMixin

**Module:** `waldur_core.core.contributions`

**Description:**

Serializer mixin enabling class-level ``batch_fields`` declarations.

``AugmentedSerializerMixin`` inherits this mixin, so serializers using
``AugmentedSerializerMixin`` get ``batch_fields`` automatically. Plain
``Serializer`` / ``ModelSerializer`` subclasses can inherit
``BatchFieldsMixin`` directly (place it after ``RestrictedSerializerMixin``
in the base list so ``?field=`` filtering sees the batch fields).

### DeleteExecutorMixin

**Module:** `waldur_core.core.executors`

**Description:**

Delete object on success or if force flag is enabled

### ErrorExecutorMixin

**Module:** `waldur_core.core.executors`

**Description:**

Set object as erred on fail.

### SuccessExecutorMixin

**Module:** `waldur_core.core.executors`

**Description:**

Set object as OK on success, cleanup action and its details.

### FacetsMixin

**Module:** `waldur_core.core.facets`

**Description:**

Adds a ``facets`` collection action; see the module docstring.

### EmailDatingFieldMixin

**Module:** `waldur_core.core.fields`

**Description:**

A field of the date a user took their email, written only by the save
that dates it (``DATING_EMAIL`` set on the instance). Every other save of
an existing row keeps what the database holds, so a stale instance cannot
set it back over a date another account's change has just moved forward.
Raw saves (fixtures, reversion) write the instance's value, which the
pre_save handler has already checked.

### SelectiveEncryptionMixin

**Module:** `waldur_core.core.fields`

**Description:**

Encrypts the values under sensitive keys of a JSON-valued field.

Only the values whose key satisfies :meth:`_is_sensitive_key` are Fernet-encrypted;
JSON keys and non-sensitive values stay plaintext, so ``has_key`` / value lookups
keep working against the column.

Encryption and decryption use the **same** key predicate, and encryption is
unconditional: a token-shaped value under a sensitive key is wrapped rather than
passed through, and only sensitive keys are decrypted on read. That symmetry is
what stops the field being used as a decryption oracle (a caller planting a stolen
ciphertext under a non-sensitive key, or a token-shaped value under a sensitive
one, cannot read back another row's plaintext).

Encryption happens in ``pre_save`` and never writes ciphertext back to the instance
attribute — the attribute stays the plaintext dict, so FieldTracker compares
plaintext on both sides and handlers do not fire on an unchanged save.

Mixed into a concrete JSON field class, so the same behaviour applies to the
``jsonb``-backed :class:`EncryptedJSONField` and to the legacy text-backed
:class:`EncryptedOptionsField` without duplicating the logic. Subclasses must
implement :meth:`_is_sensitive_key`.

### _ContributedOrderingFilterMixin

**Module:** `waldur_core.core.filter_contributions`

**Description:**

Runtime ``OrderingFilter`` extension that runs contributed orderings.

### GenericKeyMixin

**Module:** `waldur_core.core.managers`

**Description:**

Filtering by generic key field

Support filtering by:

- generic key directly: <generic_key_name>=<value>
- is generic key null: <generic_key_name>__isnull=True|False

### CreateExecutorMixin

**Module:** `waldur_core.core.mixins`

**Description:**

Mixin to execute create operations using background executors.

**Base classes:** `AsyncExecutor`

### DataciteMixin

**Module:** `waldur_core.core.mixins`

**Description:**

A marker model for models that can be registered with PIDs and referred to in a Datacite PID way.

**Base classes:** `Model`

### DeleteExecutorMixin

**Module:** `waldur_core.core.mixins`

**Description:**

Mixin to execute delete operations using background executors.

**Base classes:** `AsyncExecutor`

### EagerLoadMixin

**Module:** `waldur_core.core.mixins`

**Description:**

Reduce number of requests to DB.

Serializer should implement static method "eager_load", that selects
objects that are necessary for serialization.

### ExecutorMixin

**Module:** `waldur_core.core.mixins`

**Description:**

Execute create/update/delete operation with executor

**Base classes:** `CreateExecutorMixin`, `UpdateExecutorMixin`, `DeleteExecutorMixin`

### GetValueMixin

**Module:** `waldur_core.core.mixins`

**Description:**

Mixin to provide helper method for getting values from attrs or instance.

### ProjectNameTemplateMixin

**Module:** `waldur_core.core.mixins`

**Description:**

Mixin for models that need to generate project names from templates.

**Base classes:** `Model`

### ReviewMixin

**Module:** `waldur_core.core.mixins`

**Description:**

An abstract base class model that provides self-updating
``created`` and ``modified`` fields.

**Base classes:** `ReviewStateMixin`, `TimeStampedModel`

### ReviewStateMixin

**Module:** `waldur_core.core.mixins`

**Description:**

Make subclasses preserve the alters_data attribute on overridden methods.

**Base classes:** `Model`

### ScopeMixin

**Module:** `waldur_core.core.mixins`

**Description:**

Make subclasses preserve the alters_data attribute on overridden methods.

**Base classes:** `Model`

### UpdateExecutorMixin

**Module:** `waldur_core.core.mixins`

**Description:**

Mixin to execute update operations using background executors.

**Base classes:** `AsyncExecutor`

### ActionMixin

**Module:** `waldur_core.core.models`

**Description:**

Mixin for action tracking with state management.

Extends StateMixin with action tracking fields including action name,
action details (JSON), and task ID for background task tracking.
Used for models that need to track ongoing operations.

**Base classes:** `StateMixin`

### AvailableMixin

**Module:** `waldur_core.core.models`

**Description:**

Make subclasses preserve the alters_data attribute on overridden methods.

**Base classes:** `Model`

### BackendMissingMixin

**Module:** `waldur_core.core.models`

**Description:**

Mixin for resources that may disappear from the backend.

Records the moment a resource was first observed as missing, so that a fresh
disappearance can be told apart from a long-dead leftover. The field is
cleared as soon as the resource is seen at the backend again.

**Base classes:** `Model`

### BackendMixin

**Module:** `waldur_core.core.models`

**Description:**

Mixin to add standard backend_id field.

Provides a backend_id CharField for storing identifiers from
external backend systems. Used for mapping local objects to
their corresponding backend representations.

**Base classes:** `Model`

### BackendModelMixin

**Module:** `waldur_core.core.models`

**Description:**

Mixin for models connected to backend objects.

Represents models that are synchronized with external backend systems.
These models cannot be created or updated via admin interface because
backend queries are not supported in the admin.

### DescendantMixin

**Module:** `waldur_core.core.models`

**Description:**

Mixin to provide child-parent relationships.

Each related model can provide list of its parents through the
get_parents() method. Used for hierarchical data structures
where objects have parent-child relationships.

### DescribableMixin

**Module:** `waldur_core.core.models`

**Description:**

Mixin to add a standardized "description" field.

**Base classes:** `Model`

### ErrorMessageMixin

**Module:** `waldur_core.core.models`

**Description:**

Mixin to add standardized error handling fields.

Provides error_message and error_traceback TextField for storing
error information and debugging details when operations fail.

**Base classes:** `Model`

### LastSyncMixin

**Module:** `waldur_core.core.models`

**Description:**

Mixin to track last synchronization time.

Provides a last_sync DateTimeField that defaults to the current time
and is not editable through forms. Used for tracking when data was
last synchronized with external systems.

**Base classes:** `Model`

### NameMixin

**Module:** `waldur_core.core.models`

**Description:**

Mixin to add a standardized "name" field with validation.

Provides a CharField with maximum length of 150 characters and
validates the name using the validate_name validator.

**Base classes:** `Model`

### RuntimeStateMixin

**Module:** `waldur_core.core.models`

**Description:**

Mixin to provide runtime state tracking.

Adds a runtime_state field with predefined ONLINE/OFFLINE states.
Used to track the current operational status of resources.

**Base classes:** `Model`

### SlugMixin

**Module:** `waldur_core.core.models`

**Description:**

Mixin to automatically generate a name-based slug.

Generates unique slugs based on the source field (default: 'name')
during save operations. Uses generate_slug() to ensure uniqueness
by appending numeric suffixes when needed.

**Base classes:** `Model`

### StateMixin

**Module:** `waldur_core.core.models`

**Description:**

Mixin implementing finite state machine (FSM) functionality.

Provides state management with transitions between creation, updating,
deletion, OK, and error states. Includes error handling capabilities.

There is no optimistic locking: saving a stale copy overwrites a state
changed elsewhere. django_fsm's ConcurrentTransitionMixin used to be listed
here but sat after django's Model in the MRO, so it never ran; enabling it
breaks transitions out of ERRED and deferred querysets (#866).

**Base classes:** `ErrorMessageMixin`

### UiDescribableMixin

**Module:** `waldur_core.core.models`

**Description:**

Mixin to add a standardized "description" and "icon url" fields.

Extends DescribableMixin with an icon_url field for UI display purposes.
The icon_url field accepts URLs up to 500 characters.

**Base classes:** `DescribableMixin`

### UserDetailsMatchMixin

**Module:** `waldur_core.core.models`

**Description:**

Make subclasses preserve the alters_data attribute on overridden methods.

**Base classes:** `Model`

### UserDetailsMixin

**Module:** `waldur_core.core.models`

**Description:**

This mixin is shared by User and Invitation model. All fields are optional.
User is populated with these details when invitation is approved.
Note that civil_number and email fields are not included in this mixin
because they have different constraints in User and Invitation model.

**Base classes:** `Model`

### UuidMixin

**Module:** `waldur_core.core.models`

**Description:**

Mixin to identify models by UUID.

Provides a UUID field for unique model identification.
The UUID is automatically generated and used as a primary identifier.

**Base classes:** `Model`

### NestedMixin

**Module:** `waldur_core.core.nested_routers`

**Description:**

Mixin for creating nested routers that handle hierarchical URL structures.

### ThrottledGrantEndpointMixin

**Module:** `waldur_core.core.reauthentication`

**Description:**

The per-user rate limit of the endpoints that issue grants.

### AccessSubnetMixin

**Module:** `waldur_core.core.serializers`

**Description:**

Shared mask and provenance rules for the access-subnet serializers.

Two rules, both of which need to know who is acting and therefore cannot
live on the model field:

- mask width — non-staff may only enter single hosts, staff any width but
  ``/0`` (see ``core_utils.validate_access_subnet_for_user``);
- provenance — an entry staff created is flagged ``is_staff_managed`` and

  becomes read-only for everyone else whatever its width, so a consumer
  cannot quietly remove a range an operator pinned. Deletion is guarded
  separately in the viewset, which the serializer never sees.

``is_staff_managed`` is derived from the acting user on create and is never
writable through the API.

### AugmentedSerializerMixin

**Module:** `waldur_core.core.serializers`

**Description:**

This mixin provides several extensions to stock Serializer class:

1. Add extra fields to serializer from dependent applications in a way

```python
that doesn't introduce circular dependencies.

To achieve this, dependent applications register a Contribution with
waldur_core.core.contributions in their AppConfig.ready().

Example:

from waldur_core.core import contributions
from waldur_core.structure.serializers import CustomerSerializer

contributions.register(
    CustomerSerializer,
    contributions.Contribution(
        key="my_app.extra",
        load=load_extra,
        fields={"extra": contributions.Projection(serializers.CharField(read_only=True))},
    ),
)

```

1. Declaratively add attributes fields of related entities for ModelSerializers.

```python
To achieve list related fields whose attributes you want to include.

Example:
    class ProjectSerializer(AugmentedSerializerMixin,
                            serializers.HyperlinkedModelSerializer):
        class Meta:
            model = models.Project
            fields = (
                'url', 'uuid', 'name',
                'customer', 'customer_uuid', 'customer_name',
            )
            related_paths = ('customer',)

# This is equivalent to listing the fields explicitly,
# by default "uuid" and "name" fields of related object are added:

    class ProjectSerializer(AugmentedSerializerMixin,
                            serializers.HyperlinkedModelSerializer):
        customer_uuid = serializers.UUIDField(read_only=True, source='customer.uuid')
        customer_name = serializers.ReadOnlyField(source='customer.name')
        class Meta:
            model = models.Project
            fields = (
                'url', 'uuid', 'name',
                'customer', 'customer_uuid', 'customer_name',
            )
            lookup_field = 'uuid'

# The fields of related object can be customized:

    class ProjectSerializer(AugmentedSerializerMixin,
                            serializers.HyperlinkedModelSerializer):
        class Meta:
            model = models.Project
            fields = (
                'url', 'uuid', 'name',
                'customer', 'customer_uuid',
                'customer_name', 'customer_native_name',
            )
            related_paths = {
                'customer': ('uuid', 'name', 'native_name')
            }

```

1. Protect some fields from change.

```python
Example:
    class ProjectSerializer(AugmentedSerializerMixin,
                            serializers.HyperlinkedModelSerializer):
        class Meta:
            model = models.Project
            fields = ('url', 'uuid', 'name', 'customer')
            protected_fields = ('customer',)

```

1. This mixin overrides "get_extra_kwargs" method and puts "view_name" to extra_kwargs

or uses URL name specified in a model of serialized object.

**Base classes:** `BatchFieldsMixin`

### ConditionalUniqueValidatedInSerializerMixin

**Module:** `waldur_core.core.serializers`

**Description:**

Leaves conditional UniqueConstraints (such as one active row per
customer) to the serializer's own validate(), which names the conflicting
row. Since 3.18.2 DRF generates a UniqueTogetherValidator for them too,
which runs first and answers with a generic "must make a unique set".

### NetworkAclValidationMixin

**Module:** `waldur_core.core.serializers`

**Description:**

Validate + canonicalise ``allowed_networks`` and enforce the entry cap.

### ProtectedFieldsMixin

**Module:** `waldur_core.core.serializers`

**Description:**

Enforce ``Meta.protected_fields`` alone, without the rest of
``AugmentedSerializerMixin``.

List it before ``ModelSerializer`` in the bases: ``ModelSerializer``'s
``get_fields()`` does not call ``super()``, so a mixin after it never runs.
For a serializer that lists ``AugmentedSerializerMixin`` after
``ModelSerializer``, moving that mixin to the front would also change its
``url`` view name, which ``AugmentedSerializerMixin.get_extra_kwargs()``
rewrites.

### RestrictedSerializerMixin

**Module:** `waldur_core.core.serializers`

**Description:**

This mixin allows to specify list of fields to be rendered by serializer.
It expects that request is available in serializer's context.

It is disabled for nested serializers (where parent is another serializer)
but remains active for list views (where parent is a ListSerializer).

### SlugSerializerMixin

**Module:** `waldur_core.core.serializers`

**Description:**

Ensures that slug is editable only by staff.

A serializer that sets ``slug_create_permission`` also accepts a slug on
create from a caller holding that permission, checked on the scope that
``get_slug_permission_scope`` returns. Defining such a serializer without
the hook fails at import, so the check cannot be left out.

**Base classes:** `Serializer`

### StoredChoiceMixin

**Module:** `waldur_core.core.serializers`

**Description:**

Accepts the setting's currently stored choice too, so submitting an
unchanged value retired from choices does not block other settings.

**Base classes:** `Field`

### TranslatedModelSerializerMixin

**Module:** `waldur_core.core.serializers`

**Description:**

A `ModelSerializer` is just a regular `Serializer`, except that:

- A set of default fields are automatically populated.
- A set of default validators are automatically populated.
- Default `.create()` and `.update()` implementations are provided.

The process of automatically determining a set of serializer fields
based on the model fields is reasonably complex, but you almost certainly
don't need to dig into the implementation.

If the `ModelSerializer` class *doesn't* generate the set of fields that
you need you should either declare the extra/differing fields explicitly on
the serializer class, or simply use a `Serializer` class.

**Base classes:** `ModelSerializer`

### UserClaimsValidatorMixin

**Module:** `waldur_core.core.serializers`

**Description:**

Provides validate_user_claims for serializers with a user_claims field.

The field maps a claim name to its accepted values; a bare '*' is refused,
since it would match every value the claim carries.

### UserEmailPatternsValidatorMixin

**Module:** `waldur_core.core.serializers`

**Description:**

Provides validate_user_email_patterns for serializers with a user_email_patterns field.

### NonObjectBodyMixin

**Module:** `waldur_core.core.tests.helpers`

**Description:**

For the tests of an endpoint that reads the body before a serializer does.

### ExportMixin

**Module:** `waldur_core.core.tests.test_access`

**Description:** No description available.

### BackfillMixin

**Module:** `waldur_core.core.tests.test_email_changed_at_migration`

**Description:** No description available.

### ActionMethodMixin

**Module:** `waldur_core.core.views`

**Description:**

Implements helper methods for viewset when use separate
nested endpoints for create/edit relations objects.
Example:

@decorators.action(detail=True, methods=["get", "post"])
def offerings(self, request, uuid=None):

```python
return self.action_list_method("requestedoffering_set")(self, request, uuid)

```

offerings_serializer_class = serializers.RequestedOfferingSerializer

def offering_detail(self, request, uuid=None, obj_uuid=None):

```python
return self.action_detail_method(
    "requestedoffering_set",
    delete_validators=[],
    update_validators=[
        core_validators.StateValidator(
            RequestedOfferingStates.REQUESTED
        )
    ],
)(self, request, uuid, obj_uuid)

```

offering_detail_serializer_class = serializers.RequestedOfferingSerializer

### ConstanceCheckExtensionMixin

**Module:** `waldur_core.core.views`

**Description:**

Raise exception if extension is disabled

### CreateReversionMixin

**Module:** `waldur_core.core.views`

**Description:**

Mixin to automatically create revision tracking for create operations.

### HistoryViewSetMixin

**Module:** `waldur_core.core.views`

**Description:**

Mixin that adds version history endpoints to ViewSets.

Requirements:

- Model must be registered with django-reversion
- ViewSet must have get_object() method
- ViewSet must support pagination

Provides:

- GET /{resource}/{uuid}/history/ - List version history
- GET /{resource}/{uuid}/history/at/?timestamp=... - State at timestamp

Configuration (optional class attributes):

- history_serializer_class: Serializer for version objects (default: VersionHistorySerializer)

### UpdateReversionMixin

**Module:** `waldur_core.core.views`

**Description:**

Mixin to automatically create revision tracking for update operations.

### LoggableMixin

**Module:** `waldur_core.logging.mixins`

**Description:**

Mixin to serialize model in logs.
Extends django model or custom class with fields extraction method.

### EventTypesMixin

**Module:** `waldur_core.logging.models`

**Description:**

Mixin to add a event_types and event_groups fields.

**Base classes:** `Model`

### UuidMixin

**Module:** `waldur_core.logging.models`

**Description:**

Make subclasses preserve the alters_data attribute on overridden methods.

**Base classes:** `Model`

### WebhookConsumerFieldsMixin

**Module:** `waldur_core.logging.serializers`

**Description:**

Webhook destination and payload filters, shared by create and update.

**Base classes:** `Serializer`

### ImageModelMixin

**Module:** `waldur_core.media.mixins`

**Description:**

Make subclasses preserve the alters_data attribute on overridden methods.

**Base classes:** `Model`

### PermissionMixin

**Module:** `waldur_core.permissions.mixins`

**Description:**

Base permission management mixin for customer and project.
It is expected that reverse `permissions` relation is created for this model.
Provides method to grant, revoke and check object permissions.

### NotOptedInMixin

**Module:** `waldur_core.permissions.tests.test_pat_binding_on_source_path`

**Description:** No description available.

### UserRoleMixin

**Module:** `waldur_core.permissions.views`

**Description:**

Mixin to provide user role management functionality for viewsets.

### ExtendableQuotaModelMixin

**Module:** `waldur_core.quotas.models`

**Description:**

Allows to add quotas to model in runtime.

Example:

```python
from waldur_core.quotas.fields import QuotaField

QuotaScopeModel.add_quota_field(
    name='quota_name',
    quota_field=QuotaField(...),
)
```

**Base classes:** `QuotaModelMixin`

### QuotaModelMixin

**Module:** `waldur_core.quotas.models`

**Description:**

Add general fields and methods to model for quotas usage.

Model with quotas have inherit this mixin.
For quotas implementation such methods and fields have to be defined:

- class Quota(QuotaModelMixin) - class with quotas fields as attributes.

Example:

```python
Customer(models.Model):
    ...
    Quotas(quotas_models.QuotaModelMixin.Quotas):
        nc_user_count = quotas_fields.QuotaField()  # define user count quota for customers

```

Use such methods to change objects quotas:
  set_quota_limit, set_quota_usage, add_quota_usage.

**Base classes:** `Model`

### SharedQuotaMixin

**Module:** `waldur_core.quotas.models`

**Description:**

This mixin updates quotas for several scopes.

### ChangeReadonlyMixin

**Module:** `waldur_core.structure.admin`

**Description:**

Mixin to set different readonly fields for add and change views in Django admin.

### FormRequestAdminMixin

**Module:** `waldur_core.structure.admin`

**Description:**

This mixin allows you to get current request user in the model admin form,
which then passed to add_user method, so that user which granted role,
is stored in the permission model.

### ProtectedModelMixin

**Module:** `waldur_core.structure.admin`

**Description:**

Mixin to handle protected model deletion errors gracefully in Django admin.

### CoordinatesMixin

**Module:** `waldur_core.structure.mixins`

**Description:**

Mixin to add a latitude and longitude fields

**Base classes:** `Model`

### IPCoordinatesMixin

**Module:** `waldur_core.structure.mixins`

**Description:**

Mixin to add a latitude and longitude fields

**Base classes:** `CoordinatesMixin`

### CustomerAddressDetailsMixin

**Module:** `waldur_core.structure.models`

**Description:**

Mixin contains customer address detail fields.

**Base classes:** `Model`

### CustomerDetailsMixin

**Module:** `waldur_core.structure.models`

**Description:**

Mixin containing customer detail fields.

Provides comprehensive customer information fields including
native name, contact details, agreement number, email, phone,
address, banking information, and external system integration.

**Base classes:** `NameMixin`, `VATMixin`, `CoordinatesMixin`, `CustomerAddressDetailsMixin`

### ProjectOECDFOS2007CodeMixin

**Module:** `waldur_core.structure.models`

**Description:**

Mixin providing OECD FOS 2007 classification codes for research projects.

Provides standardized classification codes for different scientific fields
according to the OECD Fields of Science and Technology (FOS) 2007 standard.
Used to categorize research projects by their scientific domain.

**Base classes:** `Model`

### ServiceAccountMixin

**Module:** `waldur_core.structure.models`

**Description:**

Mixin for models that support service accounts.

Provides functionality for managing service accounts with
configurable maximum limits. Used by customers and projects
to control service account creation.

**Base classes:** `Model`

### StructureLoggableMixin

**Module:** `waldur_core.structure.models`

**Description:**

Extends LoggableMixin with structure-specific permission filtering.

Provides permission filtering for logging operations based on
structure-specific user permissions and visibility rules.

**Base classes:** `LoggableMixin`

### VATMixin

**Module:** `waldur_core.structure.models`

**Description:**

Add country and VAT number fields for tax compliance and record keeping.
VAT validation is optional and can be done manually or through external services.

**Base classes:** `Model`

### CountrySerializerMixin

**Module:** `waldur_core.structure.serializers`

**Description:**

The BaseSerializer class provides a minimal class which may be used
for writing custom serializer implementations.

Note that we strongly restrict the ordering of operations/properties
that may be used on the serializer in order to enforce correct usage.

In particular, if a `data=` argument is passed then:

.is_valid() - Available.
.initial_data - Available.
.validated_data - Only available after calling `is_valid()`
.errors - Only available after calling `is_valid()`
.data - Only available after calling `is_valid()`

If a `data=` argument is not passed then:

.is_valid() - Not available.
.initial_data - Not available.
.validated_data - Not available.
.errors - Not available.
.data - Available.

**Base classes:** `Serializer`

### FieldFilteringMixin

**Module:** `waldur_core.structure.serializers`

**Description:**

Mixin allowing to filter fields by user.

In order to constrain the list of fields implement
`get_filtered_field()` method returning list of tuples
(field name, func for check access).

### PermissionFieldFilteringMixin

**Module:** `waldur_core.structure.serializers`

**Description:**

Mixin allowing to filter related fields.

In order to constrain the list of entities that can be used
as a value for the field:

1. Make sure that the entity in question has corresponding
   Permission class defined.

2. Implement `get_filtered_field_names()` method

   in the class that this mixin is mixed into and return
   the field in question from that method.

### SshPublicKeySerializerMixin

**Module:** `waldur_core.structure.serializers`

**Description:**

A type of `ModelSerializer` that uses hyperlinked relationships instead
of primary key relationships. Specifically:

- A 'url' field is included instead of the 'id' field.
- Relationships to other instances are hyperlinks, instead of primary keys.

**Base classes:** `HyperlinkedModelSerializer`

### DashboardFeedHelpersMixin

**Module:** `waldur_core.structure.tests.test_dashboard`

**Description:**

Helpers for driving the dashboard feed from throwaway providers.

Shared rather than copied: _item encodes the eight-key feed contract, so
two copies drift the moment that contract changes.

### ProjectMetadataTestMixin

**Module:** `waldur_core.structure.tests.test_project_metadata`

**Description:**

Shared test setup and utilities for project metadata tests.

### ProjectTeamTestMixin

**Module:** `waldur_core.structure.tests.test_project_team`

**Description:**

Similar to TransactionTestCase, but use `transaction.atomic()` to achieve
test isolation.

In most situations, TestCase should be preferred to TransactionTestCase as
it allows faster execution. However, there are some situations where using
TransactionTestCase might be necessary (e.g. testing some transactional
behavior).

On database backends with no transaction support, TestCase behaves as
TransactionTestCase.

**Base classes:** `APITestCase`

### AvailabilityCheckViewMixin

**Module:** `waldur_core.structure.views`

**Description:**

A viewset that provides default `create()`, `retrieve()`, `update()`,
`partial_update()`, `destroy()` and `list()` actions.

**Base classes:** `ModelViewSet`

### CreateRequiresProjectAdminMixin

**Module:** `waldur_core.structure.views`

**Description:**

Let only those who may change a resource create one.

Writes are checked with ``is_administrator`` on the object written to. A
create has no object yet, so that check passes without testing anything,
and the serializer's ``project`` queryset only asks whether the user can
see the project. Before anything is saved, this applies the same rule to
the object the resource is created under, read from the validated data.

``create_scope_field`` names that field. A serializer that derives the
project from another object, and checks it there, has no writable field
of that name, and this check does not apply to it. Where the field is
writable, a create without it is refused rather than let through.

Requests Waldur dispatches to itself, such as a marketplace order carried
out through the plugin's viewset, are not checked again: the order was
authorized when it was placed and approved.

### ScopeInvitationMixin

**Module:** `waldur_core.users.models`

**Description:**

Mixin for invitations scoped to a Customer with a system Role.

**Base classes:** `Model`

### CheckExtensionMixin

**Module:** `waldur_freeipa.views`

**Description:**

Raise exception if extension is disabled

**Base classes:** `ConstanceCheckExtensionMixin`

### DocsTestMixin

**Module:** `waldur_mastermind.chat.tests.test_search_docs`

**Description:** No description available.

### MCPCallMixin

**Module:** `waldur_mastermind.chat.tests.test_tool_request_rules`

**Description:**

The MCP server, with a personal access token.

### NetworkRulesMixin

**Module:** `waldur_mastermind.chat.tests.test_tool_request_rules`

**Description:**

What REST hides from a caller outside the allowed networks, the tools
hide too. Subclasses set the restriction up and say how a tool is called.

### PortalRestrictionMixin

**Module:** `waldur_mastermind.chat.tests.test_tool_request_rules`

**Description:**

The organization limits portal access to some networks.

**Base classes:** `NetworkRulesMixin`

### SessionCallMixin

**Module:** `waldur_mastermind.chat.tests.test_tool_request_rules`

**Description:**

The tool-execute endpoint, signed in.

### SubnetConcealmentMixin

**Module:** `waldur_mastermind.chat.tests.test_tool_request_rules`

**Description:**

The offering conceals resources outside their access subnets.

**Base classes:** `NetworkRulesMixin`

### TokenCallMixin

**Module:** `waldur_mastermind.chat.tests.test_tool_request_rules`

**Description:**

The tool-execute endpoint, with a personal access token.

**Base classes:** `SessionCallMixin`

### LLMConfigurationMixin

**Module:** `waldur_mastermind.chat.views`

**Description:**

Validates that AI Assistant is enabled, the user has the required role,
and the inference API is properly configured.

AI_ASSISTANT_ENABLED (boolean) is the master on/off switch.
AI_ASSISTANT_ENABLED_ROLES controls which user roles can access the feature.

**Base classes:** `ConstanceCheckExtensionMixin`

### DeploymentPresetsMixin

**Module:** `waldur_mastermind.demo_presets.tests.test_demo_preset_deployment`

**Description:**

Built-in presets in one temporary directory and the deployment's in
another, set as its extra directory.

### PreviewTestMixin

**Module:** `waldur_mastermind.demo_presets.tests.test_demo_preset_preview`

**Description:** No description available.

### PresetSettingsTestMixin

**Module:** `waldur_mastermind.demo_presets.tests.test_demo_preset_settings`

**Description:** No description available.

### ImportMixin

**Module:** `waldur_mastermind.demo_presets.tests.test_import_structure_strict`

**Description:**

Imports a dict through import_structure; the output is kept in ``output``.

### MediaTestMixin

**Module:** `waldur_mastermind.demo_presets.tests.test_media`

**Description:** No description available.

### AudienceRulesMixin

**Module:** `waldur_mastermind.feedback.serializers`

**Description:**

Writes nested audience rules: each save replaces the owner's rules.

### FeedbackTestMixin

**Module:** `waldur_mastermind.feedback.tests.test_feedback`

**Description:** No description available.

### DRGatedMixin

**Module:** `waldur_mastermind.infosystem.drim.views`

**Description:**

Every route 404s unless the infosystems and their DR module are on
for the caller. A viewset that serves DR services also opens to the
caller who is one somewhere while the module is on for anyone: a DR
service's account is not among the users a feature rule selects.

### DRSettingLogMixin

**Module:** `waldur_mastermind.infosystem.drim.views`

**Description:**

The audit events of an organization's DR stores and profiles: on its
feed, and on the feeds of the infosystems whose policies use the store
or profile.

### InfosystemEnvironmentDRMixin

**Module:** `waldur_mastermind.infosystem.drim.views`

**Description:**

The DR actions of InfosystemViewSet. Reading them needs only to see the
infosystem; changing the policy needs the permission to change it, and
starting an operation the permission to request one.

### DraftRequestMixin

**Module:** `waldur_mastermind.infosystem.serializers`

**Description:**

The functions of a template put together in the calculator, priced
or started as a saved template's would be.

**Base classes:** `Serializer`

### FeatureGatedMixin

**Module:** `waldur_mastermind.infosystem.views`

**Description:**

Every route 404s until the infosystems are on for the caller, and an
action of a module until that module is on for them too.

### PeriodMixin

**Module:** `waldur_mastermind.invoices.models`

**Description:**

Make subclasses preserve the alters_data attribute on overridden methods.

**Base classes:** `Model`

### PaidCreditAffiliateMixin

**Module:** `waldur_mastermind.invoices.tests.test_credit_lots`

**Description:**

The referred customer's invoice is 300; the affiliate earns 10%.

### SettlementTestMixin

**Module:** `waldur_mastermind.invoices.tests.test_earlier_invoices_settlement`

**Description:** No description available.

### PrepaidScenarioMixin

**Module:** `waldur_mastermind.invoices.tests.test_prepaid_limit_change_scenarios`

**Description:** No description available.

### PrepaidRenewalMixin

**Module:** `waldur_mastermind.invoices.tests.test_renewal_billing`

**Description:**

A prepaid storage allocation of 50 at 4.5 a month, paid until 2024-04-15,
and the helpers to renew it.

### UserProfileAttributeFieldsMixin

**Module:** `waldur_mastermind.marketplace.accounts.serializers`

**Description:**

Read-only ``user_<attr>`` fields for the personal-data attributes an
offering may expose to its service provider (OfferingUserAttributeConfig).

Sources are relative to an object with a ``user`` attribute, so the mixin
serves both offering users and user role grants. Username, full name and
email are declared by the serializers themselves.

**Base classes:** `Serializer`

### ProviderOfferingAccountsMixin

**Module:** `waldur_mastermind.marketplace.accounts.views`

**Description:**

Offering users and service accounts of a provider offering.

Its actions are served under /api/marketplace-provider-offerings/: the
composition root, waldur_mastermind.marketplace.provider_offerings, mixes
it into ProviderOfferingViewSet, so the offering is looked up, and its
visibility applied, as for every other action there.

### ServiceProviderAccountsMixin

**Module:** `waldur_mastermind.marketplace.accounts.views`

**Description:**

Account options, offering usernames and robot accounts of a service provider.

Its actions are served under /api/marketplace-service-providers/: the
composition root, waldur_mastermind.marketplace.service_providers, mixes
it into ServiceProviderViewSet, so the service provider is looked up as
for every other action there.

### ConnectedResourceMixin

**Module:** `waldur_mastermind.marketplace.admin`

**Description:**

Protects object from modification if there are connected resources.

### ParentInlineMixin

**Module:** `waldur_mastermind.marketplace.admin`

**Description:**

Mixin to get parent object from request in Django admin inline views.

### SyncedOfferingFieldsMixin

**Module:** `waldur_mastermind.marketplace.catalog.serializers`

**Description:**

Marks fields the offering's plugin syncs from an external source as read-only.

### ValidateOnlySerializerMixin

**Module:** `waldur_mastermind.marketplace.catalog.serializers`

**Description:** No description available.

### OfferingFilterMixin

**Module:** `waldur_mastermind.marketplace.filter_mixins`

**Description:**

Mixin to provide common offering-related filters.

**Base classes:** `FilterSet`

### OwnOfferingsMixin

**Module:** `waldur_mastermind.marketplace.maintenance.models`

**Description:**

For an announcement or a template of one.

### ProviderOfferingMaintenanceMixin

**Module:** `waldur_mastermind.marketplace.maintenance.views`

**Description:**

Maintenance reservations of a provider offering.

Its actions are served under /api/marketplace-provider-offerings/: the
composition root, waldur_mastermind.marketplace.provider_offerings, mixes
it into ProviderOfferingViewSet, so the offering is looked up, and its
visibility applied, as for every other action there.

### ProviderOfferingTemplatesMixin

**Module:** `waldur_mastermind.marketplace.offering_templates.views`

**Description:**

Offering templates saved from, and compared with, a provider offering.

Its actions are served under /api/marketplace-provider-offerings/: the
composition root, waldur_mastermind.marketplace.provider_offerings, mixes
it into ProviderOfferingViewSet, so the offering is looked up, and its
visibility applied, as for every other action there.

### ProviderOfferingOrdersMixin

**Module:** `waldur_mastermind.marketplace.orders.views`

**Description:**

Orders placed for a provider offering.

Its actions are served under /api/marketplace-provider-offerings/: the
composition root, waldur_mastermind.marketplace.provider_offerings, mixes
it into ProviderOfferingViewSet, so the offering is looked up, and its
visibility applied, as for every other action there.

### ProviderOfferingPosixMixin

**Module:** `waldur_mastermind.marketplace.posix.views`

**Description:**

POSIX identities and the GLAuth directory of a provider offering.

Its actions are served under /api/marketplace-provider-offerings/: the
composition root, waldur_mastermind.marketplace.provider_offerings, mixes
it into ProviderOfferingViewSet, so the offering is looked up, and its
visibility applied, as for every other action there.

### ProviderResourcePosixMixin

**Module:** `waldur_mastermind.marketplace.posix.views`

**Description:**

The GLAuth directory of one resource's project, for its provider.

Its actions are served under /api/marketplace-provider-resources/: the
composition root, waldur_mastermind.marketplace.provider_resources, mixes
it into ProviderResourceViewSet, so the resource is looked up, and its
visibility applied, as for every other action there.

### ServiceProviderPosixMixin

**Module:** `waldur_mastermind.marketplace.posix.views`

**Description:**

The GLAuth directory of a service provider's shared accounts.

Its actions are served under /api/marketplace-service-providers/: the
composition root, waldur_mastermind.marketplace.service_providers, mixes
it into ServiceProviderViewSet, so the service provider is looked up as
for every other action there.

### CostEstimateMixin

**Module:** `waldur_mastermind.marketplace.resources.models`

**Description:**

Mixin for cost estimation functionality.

Provides cost estimation with plan-based calculations and policy
validation. Used for calculating costs based on limits and plans
with policy compliance checking.

**Base classes:** `Model`

### ResourceDetailsMixin

**Module:** `waldur_mastermind.marketplace.resources.models`

**Description:**

Mixin combining resource details with cost estimation.

Provides comprehensive resource details including cost estimation,
safe attributes, and end date management. Used for resource
lifecycle management and billing calculations.

**Base classes:** `SafeAttributesMixin`, `CostEstimateMixin`, `NameMixin`, `SlugMixin`, `DescribableMixin`

### SafeAttributesMixin

**Module:** `waldur_mastermind.marketplace.resources.models`

**Description:**

Mixin for safe attribute handling.

Provides safe attribute functionality excluding secret attributes.
Used for secure attribute access that filters out sensitive
information like passwords and credentials.

**Base classes:** `Model`

### ServiceProviderConsumersMixin

**Module:** `waldur_mastermind.marketplace.resources.provider_consumers`

**Description:**

A list of a service provider's consumers, nested under the provider.

The provider is looked up and its permission checked once per request.
A scoped PAT's binding is matched against the provider as well
(``get_pat_binding_parent``), not against each listed object: the
consumers belong to other organizations, which no binding of the
provider's reaches.

### MemberSyncFieldsMixin

**Module:** `waldur_mastermind.marketplace.resources.serializers`

**Description:**

Adds agent-reported sync fields to a UserRole-shaped serializer.

The fields are emitted only when the view put a ``member_sync_index``
into the context (i.e. the offering opted in via
``enable_membership_sync_status`` and the view prefetched the rows).
Otherwise they are dropped from the payload entirely, so opted-out
offerings keep today's exact response shape. An index hit of None
serializes as null — "the agent has not reported on this grant",
which is distinct from any real state.

**Base classes:** `Serializer`

### ConnectedOfferingDetailsMixin

**Module:** `waldur_mastermind.marketplace.resources.views`

**Description:**

Mixin to provide offering details action for connected resources.

### ConnectedResourceDetailsMixin

**Module:** `waldur_mastermind.marketplace.resources.views`

**Description:**

Mixin to provide resource details action for connected resources.

### ProviderOfferingResourcesMixin

**Module:** `waldur_mastermind.marketplace.resources.views`

**Description:**

Resources of a provider offering: import from the backend and user access.

Its actions are served under /api/marketplace-provider-offerings/: the
composition root, waldur_mastermind.marketplace.provider_offerings, mixes
it into ProviderOfferingViewSet, so the offering is looked up, and its
visibility applied, as for every other action there.

### PublicViewsetMixin

**Module:** `waldur_mastermind.marketplace.shared.public_access`

**Description:**

Mixin to allow anonymous access to offerings when configured.

### ConsumerResourceSiteAgentMixin

**Module:** `waldur_mastermind.marketplace.site_agent.views`

**Description:**

Track site-agent resource list/retrieve polls on ``/api/marketplace-resources/``.

**Base classes:** `IntegrationPollMixin`

### IntegrationPollMixin

**Module:** `waldur_mastermind.marketplace.site_agent.views`

**Description:**

Record site-agent and GLAuth endpoint polls against ``IntegrationStatus``.

Mixed into the marketplace viewsets that agents poll (orders, resources,
provider offerings, provider resources) in the app shell so ``orders``,
``resources`` and ``posix`` stay ignorant of site agents.

Captures the object fetched by ``get_object()`` (avoiding a second lookup)
and stamps ``IntegrationStatus`` in ``finalize_response()`` only when the
response succeeded (HTTP 200), without overriding ``list``, ``retrieve`` or
``@action`` methods so DRF routing and ``@extend_schema_view`` stay intact.

### OrderSiteAgentMixin

**Module:** `waldur_mastermind.marketplace.site_agent.views`

**Description:**

Track site-agent order list/retrieve polls on ``/api/marketplace-orders/``.

**Base classes:** `IntegrationPollMixin`

### ProviderOfferingSiteAgentMixin

**Module:** `waldur_mastermind.marketplace.site_agent.views`

**Description:**

Site agent configuration and synchronisation of a provider offering.

Its actions are served under /api/marketplace-provider-offerings/: the
composition root, waldur_mastermind.marketplace.provider_offerings, mixes
it into ProviderOfferingViewSet, so the offering is looked up, and its
visibility applied, as for every other action there.

**Base classes:** `IntegrationPollMixin`

### ProviderResourceSiteAgentMixin

**Module:** `waldur_mastermind.marketplace.site_agent.views`

**Description:**

Track site-agent resource and GLAuth polls on ``/api/marketplace-provider-resources/``.

**Base classes:** `IntegrationPollMixin`

### ServiceProviderSiteAgentMixin

**Module:** `waldur_mastermind.marketplace.site_agent.views`

**Description:**

Site agent configuration of a service provider's offerings.

Its actions are served under /api/marketplace-service-providers/: the
composition root, waldur_mastermind.marketplace.service_providers, mixes
it into ServiceProviderViewSet, so the service provider is looked up as
for every other action there.

### ProviderOfferingSlurmQosMixin

**Module:** `waldur_mastermind.marketplace.slurm_qos.views`

**Description:**

SLURM partitions and QoS of a provider offering.

Its actions are served under /api/marketplace-provider-offerings/: the
composition root, waldur_mastermind.marketplace.provider_offerings, mixes
it into ProviderOfferingViewSet, so the offering is looked up, and its
visibility applied, as for every other action there.

### OfferingSoftwareFilterMixin

**Module:** `waldur_mastermind.marketplace.software_catalog.filters`

**Description:**

The ``offering_uuid`` and ``installed`` filters of packages, versions and targets.

An offering the caller can neither order nor manage matches nothing, the
same as an unknown uuid, so its links and installation state stay as
private as the offering.

``catalog_lookup`` is the path from the filtered model to its catalog.
``offering_cpu_rows`` picks, from the offering's ``OfferingCpuRule``,
the rows its catalog links allow by CPU, or leaves the rows whole when
None.
``installed_expression`` builds, from an offering uuid, the same
expression the serializer's ``installed`` field is computed from, so the
filter and the field always agree: rows whose link does not track
installation match neither true nor false.

### VisibleCatalogFieldMixin

**Module:** `waldur_mastermind.marketplace.software_catalog.serializers`

**Description:**

Narrows the ``catalog`` field to the catalogs the request's user may read.

A hidden pushed catalog is then refused as an unknown uuid would be, in
the same error and next to any other field's, so a link request does not
reveal that it exists.

### ProviderOfferingSoftwareCatalogMixin

**Module:** `waldur_mastermind.marketplace.software_catalog.views`

**Description:**

Software catalogs attached to a provider offering.

Its actions are served under /api/marketplace-provider-offerings/: the
composition root, waldur_mastermind.marketplace.provider_offerings, mixes
it into ProviderOfferingViewSet, so the offering is looked up, and its
visibility applied, as for every other action there.

### SoftwareCatalogVisibilityMixin

**Module:** `waldur_mastermind.marketplace.software_catalog.views`

**Description:**

Narrows a software catalog viewset to the catalogs the caller may read.

``catalog_lookup`` is the path from the viewset's model to its catalog.
The visible catalogs are collected once, as ids, so a list of thousands
of packages filters on a short list instead of repeating the offering
visibility query for each row.

### AgentConfigurationTestMixin

**Module:** `waldur_mastermind.marketplace.tests.test_agent_configuration`

**Description:** No description available.

### AgentConfigurationTrustTestMixin

**Module:** `waldur_mastermind.marketplace.tests.test_agent_configuration_trust`

**Description:**

An offering with a SLURM agent configuration, its owner, service provider
manager and offering manager, with the roles' grants from permissions.yaml.

### CustomerRuleMixin

**Module:** `waldur_mastermind.marketplace.tests.test_customer_order_auto_approval`

**Description:**

An offering whose plan costs 50 a month, and helpers for both rules.

### DerivedLimitsOrderMixin

**Module:** `waldur_mastermind.marketplace.tests.test_derived_limits`

**Description:** No description available.

### LimitChangeOrderQuoteMixin

**Module:** `waldur_mastermind.marketplace.tests.test_limit_change_order_quote`

**Description:** No description available.

### SecretAbsenceMixin

**Module:** `waldur_mastermind.marketplace.tests.test_network_options`

**Description:** No description available.

### LimitActionPermissionMixin

**Module:** `waldur_mastermind.marketplace.tests.test_order_creation_permission`

**Description:** No description available.

### OrderResourceVisibilityMixin

**Module:** `waldur_mastermind.marketplace.tests.test_order_resource_visibility`

**Description:** No description available.

### ServiceTestMixin

**Module:** `waldur_mastermind.marketplace.tests.test_order_services`

**Description:** No description available.

### SoftwareAvailabilityTestMixin

**Module:** `waldur_mastermind.marketplace.tests.test_provider_software_catalogs`

**Description:** No description available.

**Base classes:** `SoftwareCatalogPushTestMixin`

### SoftwareCatalogPushTestMixin

**Module:** `waldur_mastermind.marketplace.tests.test_provider_software_catalogs`

**Description:** No description available.

### GuardedRevealMixin

**Module:** `waldur_mastermind.marketplace.tests.test_reveal_reauthentication`

**Description:**

What holds for every reveal. A subclass names the secret, its owner,
the reveal's URL and action, and how to make its stored value unreadable.

### ScopeHelperAgreementMixin

**Module:** `waldur_mastermind.marketplace.tests.test_scope_helpers_by_permission`

**Description:**

Each helper must list exactly the scopes has_permission allows.

### GrantMixin

**Module:** `waldur_mastermind.marketplace.tests.test_slug_permissions`

**Description:** No description available.

### SpendingLimitsSetupMixin

**Module:** `waldur_mastermind.marketplace.tests.test_spending_limits`

**Description:** No description available.

### OrderValidationTokenScopeMixin

**Module:** `waldur_mastermind.marketplace.tests.test_token_scope_order_validation`

**Description:**

A subclass builds the offering and says how the limit refuses an order
(``refused_status``) and whether support is exempt from it, as staff are.

### OfferingUsageMixin

**Module:** `waldur_mastermind.marketplace.usage.views`

**Description:**

Shared logic for customer/project per-offering usage ViewSets.

Subclasses provide:

- `queryset` — Customer or Project queryset (the route lookup target)
- `_scope_resources(scope, offering=None)` — returns the resources at this

  scope (non-terminated unless `include_terminated` is set), optionally
  filtered to one offering

### ProviderPlanUsageMixin

**Module:** `waldur_mastermind.marketplace.usage.views`

**Description:**

Usage reported against the provider's plans.

Its action is served under /api/marketplace-plans/: the composition root,
waldur_mastermind.marketplace.provider_plans, mixes it into
ProviderPlanViewSet.

### CustomerVpcMixin

**Module:** `waldur_mastermind.marketplace_k8s.tests.test_k8s_customer_vpc`

**Description:** No description available.

### SitesMixin

**Module:** `waldur_mastermind.marketplace_k8s.tests.test_k8s_sites`

**Description:**

Three OpenStack tenant offerings with overlapping flavors.

m1.small and m1.large exist on every site with the same size; m1.odd
exists everywhere but is bigger on the third site; only-first exists on
the first site alone.

### TenantMixin

**Module:** `waldur_mastermind.marketplace_openstack.processors`

**Description:** No description available.

### AggregateFixtureMixin

**Module:** `waldur_mastermind.marketplace_openstack.tests.test_aggregate_offerings`

**Description:** No description available.

### ConcealmentMixin

**Module:** `waldur_mastermind.marketplace_openstack.tests.test_plugin_resource_concealment`

**Description:** No description available.

### ClusterImportMixin

**Module:** `waldur_mastermind.marketplace_rancher.tests.test_import`

**Description:**

A class whose instances are single test cases.

By default, the test code itself should be placed in a method named
'runTest'.

If the fixture may be used for many test cases, create as
many test methods as are needed. When instantiating such a TestCase
subclass, specify in the constructor arguments the name of the test method
that the instance is to execute.

Test authors should subclass TestCase for their own tests. Construction
and deconstruction of the test's environment ('fixture') can be
implemented by overriding the 'setUp' and 'tearDown' methods respectively.

If it is necessary to override the __init__ method, the base class
__init__ method must always be called. It is important that subclasses
should not change the signature of their __init__ method, since instances
of the classes are instantiated automatically by parts of the framework
in order to be run.

When subclassing TestCase, you can set these attributes:

- failureException: determines which exception will be raised when

```python
the instance's assertion methods fail; test methods raising this
exception will be deemed to have 'failed' rather than 'errored'.
```

- longMessage: determines whether long messages (including repr of

```python
objects used in assert methods) will be printed on failure in *addition*
to any explicit message passed.
```

- maxDiff: sets the maximum length of a diff in failure messages

```python
by assert methods using difflib. It is looked up as an instance
attribute so can be configured by individual tests if required.
```

**Base classes:** `TestCase`

### SelectiveDNSMockMixin

**Module:** `waldur_mastermind.marketplace_remote.tests.dns_utils`

**Description:**

Mixin class that provides selective DNS mocking for test classes.

Usage:

```python
class MyTestClass(SelectiveDNSMockMixin, test.APITransactionTestCase):
    def setUp(self):
        super().setUp()
# Your additional setup code here
```

### ContainerExecutorMixin

**Module:** `waldur_mastermind.marketplace_script.utils`

**Description:**

Mixin to execute scripts in containers for marketplace script processing.

### ImportTestMixin

**Module:** `waldur_mastermind.marketplace_site_agent.tests.test_agent_import`

**Description:** No description available.

### ConformanceMixin

**Module:** `waldur_mastermind.marketplace_site_agent.tests.test_contract_conformance`

**Description:**

Capture what a consumer queue receives and check it against a contract.

### ResourceGlauthAccessMixin

**Module:** `waldur_mastermind.marketplace_site_agent.tests.test_glauth_resource_access`

**Description:** No description available.

### MultiOfferingAgentMixin

**Module:** `waldur_mastermind.marketplace_site_agent.tests.test_pat_template`

**Description:** No description available.

**Base classes:** `SiteAgentFixtureMixin`

### SiteAgentFixtureMixin

**Module:** `waldur_mastermind.marketplace_site_agent.tests.test_pat_template`

**Description:** No description available.

### ChatPushTestMixin

**Module:** `waldur_mastermind.matrix_chat.tests.test_os_push`

**Description:** No description available.

### RegisteredScopeMixin

**Module:** `waldur_mastermind.matrix_chat.tests.test_room_scopes`

**Description:**

Registers Customer, for the test only, as a kind of room scope whose
members are whoever the test puts in ``self.member_ids``; the registry's
fallback (a role on the customer) does not apply to it then.

### AppserviceErrorCountMixin

**Module:** `waldur_mastermind.matrix_chat.views`

**Description:**

Counts the view's 4xx and 5xx answers for the webhook_errors diagnostic.

### MatrixEnabledWriteGuardMixin

**Module:** `waldur_mastermind.matrix_chat.views`

**Description:**

Reject mutating requests while the Matrix integration is disabled.

Reads stay open so the rooms list remains viewable, but a write would only
enqueue a Celery task against a non-existent homeserver: the row is left
stranded in a transient state (creating/disabling) that never resolves. The
frontend hides these actions; this is the backstop for direct or stale calls.

### ConsentTestMixin

**Module:** `waldur_mastermind.mcp.tests.test_consent`

**Description:** No description available.

**Base classes:** `OAuthTestMixin`

### OAuthTestMixin

**Module:** `waldur_mastermind.mcp.tests.test_oauth`

**Description:** No description available.

### CorsAssertionsMixin

**Module:** `waldur_mastermind.mcp.tests.test_server`

**Description:** No description available.

### EstimatedCostPolicyMixin

**Module:** `waldur_mastermind.policy.models`

**Description:**

Make subclasses preserve the alters_data attribute on overridden methods.

**Base classes:** `PeriodMixin`

### OfferingPolicySerializerMixin

**Module:** `waldur_mastermind.policy.serializers`

**Description:**

This mixin provides several extensions to stock Serializer class:

1. Add extra fields to serializer from dependent applications in a way

```python
that doesn't introduce circular dependencies.

To achieve this, dependent applications register a Contribution with
waldur_core.core.contributions in their AppConfig.ready().

Example:

from waldur_core.core import contributions
from waldur_core.structure.serializers import CustomerSerializer

contributions.register(
    CustomerSerializer,
    contributions.Contribution(
        key="my_app.extra",
        load=load_extra,
        fields={"extra": contributions.Projection(serializers.CharField(read_only=True))},
    ),
)

```

1. Declaratively add attributes fields of related entities for ModelSerializers.

```python
To achieve list related fields whose attributes you want to include.

Example:
    class ProjectSerializer(AugmentedSerializerMixin,
                            serializers.HyperlinkedModelSerializer):
        class Meta:
            model = models.Project
            fields = (
                'url', 'uuid', 'name',
                'customer', 'customer_uuid', 'customer_name',
            )
            related_paths = ('customer',)

# This is equivalent to listing the fields explicitly,
# by default "uuid" and "name" fields of related object are added:

    class ProjectSerializer(AugmentedSerializerMixin,
                            serializers.HyperlinkedModelSerializer):
        customer_uuid = serializers.UUIDField(read_only=True, source='customer.uuid')
        customer_name = serializers.ReadOnlyField(source='customer.name')
        class Meta:
            model = models.Project
            fields = (
                'url', 'uuid', 'name',
                'customer', 'customer_uuid', 'customer_name',
            )
            lookup_field = 'uuid'

# The fields of related object can be customized:

    class ProjectSerializer(AugmentedSerializerMixin,
                            serializers.HyperlinkedModelSerializer):
        class Meta:
            model = models.Project
            fields = (
                'url', 'uuid', 'name',
                'customer', 'customer_uuid',
                'customer_name', 'customer_native_name',
            )
            related_paths = {
                'customer': ('uuid', 'name', 'native_name')
            }

```

1. Protect some fields from change.

```python
Example:
    class ProjectSerializer(AugmentedSerializerMixin,
                            serializers.HyperlinkedModelSerializer):
        class Meta:
            model = models.Project
            fields = ('url', 'uuid', 'name', 'customer')
            protected_fields = ('customer',)

```

1. This mixin overrides "get_extra_kwargs" method and puts "view_name" to extra_kwargs

or uses URL name specified in a model of serialized object.

**Base classes:** `AugmentedSerializerMixin`

### SlurmFlagTestMixin

**Module:** `waldur_mastermind.policy.tests.test_slurm_flag_keepers`

**Description:**

A resource on an offering that pauses and downscales, with SLURM usage per policy.

### CoverageTestMixin

**Module:** `waldur_mastermind.policy.tests.test_slurm_policy_paths_coverage`

**Description:**

An offering whose SLURM policy names one group: ``covered`` belongs to an
organisation in it, ``uncovered`` to one outside. Usage is set per resource
with ``self.usage``.

### PolicyScopeMixin

**Module:** `waldur_mastermind.policy.tests.test_unsupported_resources`

**Description:** No description available.

### PolicyEventsMixin

**Module:** `waldur_mastermind.policy.views`

**Description:**

Log policy changes made through the API.

Policies are saved by the background tasks too (has_fired, fired_datetime),
so the events are emitted here rather than from post_save.

### AllocationOrderFieldsMixin

**Module:** `waldur_mastermind.proposal.serializers`

**Description:**

How the order that provisions an allocated item went.

Allocation creates a resource and its order together, so the resource is
there from the start whatever becomes of the order: waiting for the
provider, provisioning, refused or failed. The outcome needs to say which,
including to an applicant who holds no role on the created project and so
cannot read the order itself.

The state follows the item: whoever may read the item may read it. The
provider's reason for refusing follows the order: only those who may read
the order see it.

**Base classes:** `Serializer`

### CallNotArchivedCreateMixin

**Module:** `waldur_mastermind.proposal.serializers`

**Description:**

Provide the ``validate_call_not_archived`` hook used by
``ActionMethodMixin.action_list_method``'s ``additional_validators``.

The hook is looked up by name on the serializer and called with the parent
Call. It keeps archived calls read-only across their nested-create surface
(offerings / resource templates / workflow steps).

### PoolRoundSerializerMixin

**Module:** `waldur_mastermind.proposal.serializers`

**Description:**

The round of a pool invitation: on a call whose team is per round,
every invitation is for one of its rounds; otherwise for the call.

**Base classes:** `Serializer`

### ReadRestrictedSerializerMixin

**Module:** `waldur_mastermind.proposal.serializers`

**Description:**

``field`` narrows what its own list or object returns when read, and
nothing else.

Not a write: validation reads fields a narrowed write would drop (the
review's reviewer, the proposal's round). Nor rows nested in another
view's answer (a round's proposals, a step's reviews), which the
request's ``field`` names the fields of that answer for.

**Base classes:** `RestrictedSerializerMixin`

### SingleRequestSwitchMixin

**Module:** `waldur_mastermind.proposal.serializers`

**Description:**

Switches on ``RequestedOffering.single_request_per_proposal`` only while
no draft holds several requests for the offering.

**Base classes:** `ModelSerializer`

### _RoundStepChoiceMixin

**Module:** `waldur_mastermind.proposal.serializers`

**Description:**

Names a call step of the round's call by step_uuid or its key.

### TeamMixin

**Module:** `waldur_mastermind.proposal.tests.test_administrative_checks`

**Description:** No description available.

### UploadClientMixin

**Module:** `waldur_mastermind.proposal.tests.test_answer_file_upload`

**Description:** No description available.

### AnsweredFormMixin

**Module:** `waldur_mastermind.proposal.tests.test_answered_call_forms`

**Description:** No description available.

**Base classes:** `OwnedFormsMixin`

### ApplicantCapacityMixin

**Module:** `waldur_mastermind.proposal.tests.test_applicant_capacity`

**Description:** No description available.

### ApplicantIdentityTestMixin

**Module:** `waldur_mastermind.proposal.tests.test_applicant_identity_paths`

**Description:** No description available.

### TeamTestMixin

**Module:** `waldur_mastermind.proposal.tests.test_applicant_team`

**Description:**

A proposal whose author manages it, with a second manager and a
member, on a call whose first step after the check is the applicant's.

**Base classes:** `CallStepsTestMixin`

### AssignmentBatchTestMixin

**Module:** `waldur_mastermind.proposal.tests.test_assignment_batch_notifications`

**Description:** No description available.

### OwnedFormsMixin

**Module:** `waldur_mastermind.proposal.tests.test_call_owned_forms`

**Description:** No description available.

### PanelsTestMixin

**Module:** `waldur_mastermind.proposal.tests.test_call_panels`

**Description:**

Two panels, physics and chemistry, each with a chair and members; a
chair assignment step after the administrative check, then the
rapporteurs' assignment.

**Base classes:** `CallStepsTestMixin`

### CallStepsTestMixin

**Module:** `waldur_mastermind.proposal.tests.test_call_steps`

**Description:** No description available.

### HeldDecisionMixin

**Module:** `waldur_mastermind.proposal.tests.test_call_workflow_reads`

**Description:**

A proposal whose approved allocation decision is held for the round's
publication, applied for by one of the call's managers.

### EvaluatorDetectionTestMixin

**Module:** `waldur_mastermind.proposal.tests.test_coi_detection`

**Description:**

The physics and chemistry panels; a submitted proposal on each, both
from one organisation.

**Base classes:** `PanelsTestMixin`

### ApprovalMixin

**Module:** `waldur_mastermind.proposal.tests.test_contribution_approvals`

**Description:**

Two experts evaluate, and the first of them writes the report.

**Base classes:** `CallStepsTestMixin`

### OpenApprovalMixin

**Module:** `waldur_mastermind.proposal.tests.test_contribution_approvals`

**Description:**

Two experts evaluate, and the first of them writes the report.

**Base classes:** `ApprovalMixin`

### DelegationActionsMixin

**Module:** `waldur_mastermind.proposal.tests.test_contribution_delegation`

**Description:** No description available.

### CalendarMixin

**Module:** `waldur_mastermind.proposal.tests.test_dry_run_working_calendar`

**Description:** No description available.

**Base classes:** `DryRunMixin`

### AnswerConflictMixin

**Module:** `waldur_mastermind.proposal.tests.test_edit_conflicts`

**Description:**

On top of a form two managers of the proposal fill in.

**Base classes:** `SharedFormMixin`

### TracksMixin

**Module:** `waldur_mastermind.proposal.tests.test_evaluation_tracks`

**Description:**

The office picks the track; a technical check runs on every proposal
beside the experts' evaluation of the standard ones; a report follows on
two of the tracks, then the allocation decision.

**Base classes:** `CallStepsTestMixin`

### FormIsolationMixin

**Module:** `waldur_mastermind.proposal.tests.test_form_isolation`

**Description:** No description available.

### ExtendedStepMixin

**Module:** `waldur_mastermind.proposal.tests.test_held_steps`

**Description:**

The individual report step due in two days; the call's manager gives
one report more time than that (#1711).

**Base classes:** `HeldStepMixin`

### HeldStepMixin

**Module:** `waldur_mastermind.proposal.tests.test_held_steps`

**Description:**

A call with a rapporteur role, picked from its panel members in an
assignment step right after the administrative check.

**Base classes:** `LeadOnlyStepMixin`

### LeadOnlyStepMixin

**Module:** `waldur_mastermind.proposal.tests.test_lead_only_contributions`

**Description:**

A call with a rapporteur role, picked from its panel members in an
assignment step right after the administrative check.

**Base classes:** `EvaluatorRoleTestMixin`

### OverrideApiMixin

**Module:** `waldur_mastermind.proposal.tests.test_notification_overrides`

**Description:** No description available.

### ApplicantRolesMixin

**Module:** `waldur_mastermind.proposal.tests.test_notification_roles`

**Description:** No description available.

### PanelChairMixin

**Module:** `waldur_mastermind.proposal.tests.test_panel_chair_completer`

**Description:**

The rapporteur assignment is the panel chair's step.

**Base classes:** `EvaluatorRoleTestMixin`

### PanelExportTestMixin

**Module:** `waldur_mastermind.proposal.tests.test_panel_exports`

**Description:**

A call with two panels, physics and chemistry, each with a chair and a
member. One proposal per panel. A blind step of individual reports by
the panel members, a panel review chaired by the call's panel chair that
reads those reports, and a technical assessment per requested offering.

### PageCountCacheMixin

**Module:** `waldur_mastermind.proposal.tests.test_pdf_page_limits`

**Description:**

Each test counts afresh: the page counts of a process are kept.

### SubmitMixin

**Module:** `waldur_mastermind.proposal.tests.test_pdf_page_limits`

**Description:**

Each test counts afresh: the page counts of a process are kept.

**Base classes:** `PageCountCacheMixin`

### ManagerSetupMixin

**Module:** `waldur_mastermind.proposal.tests.test_pool_invitation_expiry`

**Description:** No description available.

### ActivityReaderMixin

**Module:** `waldur_mastermind.proposal.tests.test_proposal_activity`

**Description:** No description available.

### ProposalAdminMixin

**Module:** `waldur_mastermind.proposal.tests.test_proposal_admin`

**Description:** No description available.

### ProposalComplianceTestMixin

**Module:** `waldur_mastermind.proposal.tests.test_proposal_compliance`

**Description:**

Common setup for proposal compliance tests.

### ReviewerSuggestionsTestMixin

**Module:** `waldur_mastermind.proposal.tests.test_proposal_reviewer_suggestions`

**Description:** No description available.

**Base classes:** `CallStepsTestMixin`

### EvaluatorRoleTestMixin

**Module:** `waldur_mastermind.proposal.tests.test_proposal_roles`

**Description:**

A call with a rapporteur role, picked from its panel members in an
assignment step right after the administrative check.

**Base classes:** `CallStepsTestMixin`

### ProposalTeamMixin

**Module:** `waldur_mastermind.proposal.tests.test_proposal_team`

**Description:** No description available.

### RapporteurStepMixin

**Module:** `waldur_mastermind.proposal.tests.test_rapporteur_picking`

**Description:**

The physics proposal waits at the rapporteur assignment, picked by
the physics panel's chair.

**Base classes:** `PanelsTestMixin`

### ReopenMixin

**Module:** `waldur_mastermind.proposal.tests.test_reopen_completed_step`

**Description:** No description available.

### ReopenReviewMixin

**Module:** `waldur_mastermind.proposal.tests.test_reopen_review`

**Description:** No description available.

**Base classes:** `StepInputsTestMixin`

### ApplicantFormMixin

**Module:** `waldur_mastermind.proposal.tests.test_repeating_group`

**Description:** No description available.

### RoundsTestMixin

**Module:** `waldur_mastermind.proposal.tests.test_requested_offering_rounds`

**Description:**

A call with an open round and a later one, an accepted offering and
a draft proposal in the open round.

### ResubmissionMixin

**Module:** `waldur_mastermind.proposal.tests.test_resubmissions`

**Description:**

The report starts from the one on the proposal resubmitted; the
earlier proposal was rejected with a report in.

**Base classes:** `TracksMixin`

### DeclineReasonTestMixin

**Module:** `waldur_mastermind.proposal.tests.test_review_decline_reason`

**Description:** No description available.

### ReviewRolesMixin

**Module:** `waldur_mastermind.proposal.tests.test_reviewer_pool_visibility`

**Description:** No description available.

### CallSetupMixin

**Module:** `waldur_mastermind.proposal.tests.test_reviewer_registry`

**Description:** No description available.

### ApplicationFormMixin

**Module:** `waldur_mastermind.proposal.tests.test_shared_answer_clearing`

**Description:**

Two managers of one proposal answering the same form.

**Base classes:** `SharedFormMixin`

### ResourceRequestFormMixin

**Module:** `waldur_mastermind.proposal.tests.test_shared_answer_clearing`

**Description:**

Two managers of one proposal answering the same form.

**Base classes:** `SharedFormMixin`

### SharedAnswersMixin

**Module:** `waldur_mastermind.proposal.tests.test_shared_answer_clearing`

**Description:**

Two managers of one proposal answering the same form.

**Base classes:** `SharedFormMixin`

### SharedFormMixin

**Module:** `waldur_mastermind.proposal.tests.test_shared_answer_clearing`

**Description:**

Two managers of one proposal answering the same form.

### SingleManagerMixin

**Module:** `waldur_mastermind.proposal.tests.test_single_proposal_manager`

**Description:** No description available.

### SingleRequestMixin

**Module:** `waldur_mastermind.proposal.tests.test_single_request_per_offering`

**Description:** No description available.

### ExtendedContributionMixin

**Module:** `waldur_mastermind.proposal.tests.test_step_contributions`

**Description:**

Two holders of an evaluator role each assess the proposal in a step
with a deadline, whose outcome their contributions decide; the call's
manager gives the first of them more time.

**Base classes:** `EvaluatorRoleTestMixin`

### StepInputsTestMixin

**Module:** `waldur_mastermind.proposal.tests.test_step_inputs`

**Description:** No description available.

**Base classes:** `CallStepsTestMixin`

### StepWordingApiMixin

**Module:** `waldur_mastermind.proposal.tests.test_step_mail_wording`

**Description:** No description available.

### ExtendedExpiryMixin

**Module:** `waldur_mastermind.proposal.tests.test_workflow`

**Description:**

The first evaluator given more time, past the step's deadline.

**Base classes:** `ExtendedContributionMixin`

### DryRunMixin

**Module:** `waldur_mastermind.proposal.tests.test_workflow_dry_run`

**Description:** No description available.

### InvitationAcceptanceMixin

**Module:** `waldur_mastermind.proposal.views`

**Description:**

Mixin providing common logic for accepting/declining reviewer pool invitations.

Used by both CallReviewerPoolViewSet and PublicReviewerInvitationViewSet
to avoid code duplication.

### ProviderSettingsMixin

**Module:** `waldur_mastermind.support.backend`

**Description:**

Reads settings of the operator, those of a provider helpdesk first.

### BackendNameMixin

**Module:** `waldur_mastermind.support.models`

**Description:**

Make subclasses preserve the alters_data attribute on overridden methods.

**Base classes:** `Model`

### FileMixin

**Module:** `waldur_mastermind.support.models`

**Description:**

Mixin to provide file-related functionality and properties.

### StaffWritableFieldsMixin

**Module:** `waldur_mastermind.support.serializers`

**Description:**

Lets staff alone change the fields in ``Meta.staff_writable_fields``.

Only staff may create the provider helpdesk objects, but an owner of the
service provider's organization may update them. The fields that creation
reserves for staff stay reserved on update. Anyone may still read them,
and send one back as it is, as a form resubmitting what it read does; a
changed value is refused. A request that cannot be told to be staff's,
or none at all, is held to that.

### TicketBackendMixin

**Module:** `waldur_mastermind.support.serializers`

**Description:**

Answers availability from the backend that holds each ticket.

A ticket routed to a provider is held by the provider helpdesk's backend,
which is also where the views send changes to it. One backend is built
per helpdesk, and the active one reused for the operator's tickets, as a
list reuses one serializer for every row.

### SettingsFileMixin

**Module:** `waldur_mastermind.support.tests.test_constance_override`

**Description:** No description available.

### CheckExtensionMixin

**Module:** `waldur_mastermind.support.views`

**Description:**

Raise exception if extension is disabled

**Base classes:** `ConstanceCheckExtensionMixin`

### UsageMixin

**Module:** `waldur_openportal.models`

**Description:**

Make subclasses preserve the alters_data attribute on overridden methods.

**Base classes:** `Model`

### AwardMixin

**Module:** `waldur_openportal.tests.test_award_attachments`

**Description:** No description available.

### TemplateVisibilityMixin

**Module:** `waldur_openportal.tests.test_template_visibility`

**Description:** No description available.

### InfoVisibilityMixin

**Module:** `waldur_openportal.tests.test_userinfo_visibility`

**Description:** No description available.

### ActionDetailsMixin

**Module:** `waldur_openstack.admin`

**Description:**

Encapsulate all admin options and functionality for a given model.

**Base classes:** `ModelAdmin`

### ImageMetadataMixin

**Module:** `waldur_openstack.admin`

**Description:**

Encapsulate all admin options and functionality for a given model.

**Base classes:** `ModelAdmin`

### MetadataMixin

**Module:** `waldur_openstack.admin`

**Description:**

Encapsulate all admin options and functionality for a given model.

**Base classes:** `ModelAdmin`

### TenantQuotaMixin

**Module:** `waldur_openstack.models`

**Description:**

It allows to update both service settings and shared tenant quotas.

**Base classes:** `SharedQuotaMixin`

### LimitedPerTypeThrottleMixin

**Module:** `waldur_openstack.tasks`

**Description:** No description available.

### TenantMixin

**Module:** `waldur_openstack.tests.factories`

**Description:** No description available.

### ExternalShareMixin

**Module:** `waldur_openstack.tests.test_external_share_ports`

**Description:**

The owner's network, shared with the consumer's tenant in one cloud.

### SubnetOnTwoRoutersMixin

**Module:** `waldur_openstack.tests.test_floating_ip_subnet_router`

**Description:** No description available.

### TwoProjectsMixin

**Module:** `waldur_openstack.tests.test_port_token_bindings`

**Description:**

A user who administers projects A and B, each with a tenant.

### SharedSubnetMixin

**Module:** `waldur_openstack.tests.test_rbac_shared_subnet_actions`

**Description:** No description available.

### UnmanagedOwnerShareMixin

**Module:** `waldur_openstack.tests.test_unmanaged_owner_share`

**Description:** No description available.

### FederatedAccessBackendTestMixin

**Module:** `waldur_openstack.tests.unittests.test_federated_access`

**Description:** No description available.

### LBaaSAuditMixin

**Module:** `waldur_openstack.views`

**Description:**

Emit lifecycle audit events for LBaaS resources on create/update/delete.

Designed to be mixed into ViewSets that also use ExecutorMixin. The events
fire from the API request thread, so they carry actor context (user, IP,
request id) auto-attached by CaptureEventContextMiddleware.

### UnmanagedOwnerReadOnlyMixin

**Module:** `waldur_openstack.views`

**Description:**

Refuse write actions on a tenant Waldur does not manage, and on its networks.

Such a tenant is an OpenStack project that only shares networks with
managed tenants. Waldur holds no credentials for it, and the project and its
networks are not Waldur's to change, so it is only ever read.

### RoleMixin

**Module:** `waldur_rancher.models`

**Description:**

Make subclasses preserve the alters_data attribute on overridden methods.

**Base classes:** `Model`

### SettingsMixin

**Module:** `waldur_rancher.models`

**Description:**

Make subclasses preserve the alters_data attribute on overridden methods.

**Base classes:** `Model`

### SyncDestroyMixin

**Module:** `waldur_rancher.views`

**Description:** No description available.

### YamlMixin

**Module:** `waldur_rancher.views`

**Description:** No description available.

### SramIntegrationEnabledMixin

**Module:** `waldur_sram.rest_views`

**Description:** No description available.

### VirtualMachineMixin

**Module:** `waldur_vmware.models`

**Description:**

Make subclasses preserve the alters_data attribute on overridden methods.

**Base classes:** `Model`
