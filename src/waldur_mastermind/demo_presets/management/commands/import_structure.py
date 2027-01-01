import calendar
import json
import os
import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import cast
from uuid import UUID

from django.apps import apps
from django.contrib.auth.hashers import identify_hasher
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldError
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F, Field, Model
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import ValidationError as DRFValidationError

from waldur_core.checklist import hidden_answers
from waldur_core.checklist.enums import (
    ChecklistTypes,
    ConditionOperators,
    DependencyLogicOperators,
    QuestionTypes,
)
from waldur_core.checklist.models import (
    Answer,
    Checklist,
    ChecklistCompletion,
    Question,
    QuestionDependency,
    QuestionOption,
)
from waldur_core.checklist.serializers import (
    dependency_error,
    required_when_error,
    sum_of_error,
    validate_prefill_from,
)
from waldur_core.configuration.models import Source
from waldur_core.core import encryption
from waldur_core.core.features import all_feature_keys
from waldur_core.core.middleware import skip_side_effects
from waldur_core.core.models import Feature, SshPublicKey, User
from waldur_core.core.serializers import ConstanceSettingsSerializer
from waldur_core.logging.models import Event, Feed
from waldur_core.permissions.enums import ROLE_DESCRIPTIONS, RoleEnum
from waldur_core.permissions.models import (
    Role,
    RoleAvailability,
    RolePermission,
    UserRole,
)
from waldur_core.permissions.tasks import sync_user_deactivation_status
from waldur_core.structure.enums import ProjectKind
from waldur_core.structure.models import (
    AffiliatedOrganization,
    Customer,
    Project,
    ScienceDomain,
    ScienceSubDomain,
    ServiceSettings,
    UserAgreement,
)
from waldur_core.users.models import GroupInvitation, Invitation, PermissionRequest
from waldur_mastermind.demo_presets import (
    existing_rows,
    infosystem_sections,
    media,
    settings_reset,
    strict_checks,
)
from waldur_mastermind.demo_presets.management.commands.cleanup_structure import (
    ROLES_RESTART_WARNING,
)
from waldur_mastermind.feedback.models import (
    FeedbackAudienceRule,
    FeedbackCollector,
    FeedbackReport,
)
from waldur_mastermind.invoices import ledger, lots
from waldur_mastermind.invoices.models import (
    AffiliateFeeAccrual,
    CreditTransaction,
    CustomerAffiliate,
    CustomerCredit,
    Invoice,
    InvoiceItem,
    Payment,
    PaymentProfile,
    ProjectCredit,
)
from waldur_mastermind.marketplace.accounts.models import (
    CourseAccount,
    CustomerServiceAccount,
    OfferingUser,
    OfferingUserGroup,
    ProjectServiceAccount,
    RobotAccount,
)
from waldur_mastermind.marketplace.catalog import services as catalog_services
from waldur_mastermind.marketplace.catalog.models import (
    Category,
    CategoryComponent,
    CategoryGroup,
    Offering,
    OfferingAccessEndpoint,
    OfferingComponent,
    OfferingFile,
    OfferingGroup,
    OfferingTermsOfService,
    Plan,
    PlanComponent,
    Screenshot,
    ServiceProvider,
    UserOfferingConsent,
)
from waldur_mastermind.marketplace.catalog.plugin_options import LifecyclePluginOptions
from waldur_mastermind.marketplace.enums import (
    SITE_AGENT_OFFERING,
    BillingModes,
    BillingTypes,
    DiscountAggregations,
    LimitPeriods,
    MissingUsagePolicies,
    RobotAccountStates,
    normalize_offering_type,
)
from waldur_mastermind.marketplace.maintenance.models import (
    MaintenanceAnnouncement,
    MaintenanceAnnouncementOffering,
)
from waldur_mastermind.marketplace.orders.models import Order
from waldur_mastermind.marketplace.posix import ids as posix_ids
from waldur_mastermind.marketplace.posix.models import (
    PosixIdPool,
    ServiceProviderProjectGroup,
)
from waldur_mastermind.marketplace.resource_projects.models import ResourceProject
from waldur_mastermind.marketplace.resources.models import Resource, ResourcePlanPeriod
from waldur_mastermind.marketplace.site_agent import (
    agent_configuration as site_agent_configuration,
)
from waldur_mastermind.marketplace.slurm_qos.models import (
    OfferingPartition,
    SlurmOfferingQoS,
    SlurmPartitionQoS,
)
from waldur_mastermind.marketplace.software_catalog.models import (
    OfferingSoftwareCatalog,
    SoftwareCatalog,
)
from waldur_mastermind.marketplace.software_catalog.services import (
    forget_installation,
    lock_link,
)
from waldur_mastermind.marketplace.usage.models import (
    ComponentUsage,
    ComponentUserUsage,
)
from waldur_mastermind.matrix_chat.settings_groups import MatrixSettings
from waldur_mastermind.policy.models import (
    CustomerEstimatedCostPolicy,
    OfferingComponentLimit,
    ProjectEstimatedCostPolicy,
    SlurmCommandHistory,
    SlurmPeriodicUsagePolicy,
)
from waldur_mastermind.proposal import (
    call_team,
    call_templates,
    coi_detection,
    contributions,
    notification_rules,
    proposal_roles,
    review_scale,
    reviewer_membership,
    science_fields,
    workflow_service,
    workflow_versions,
)
from waldur_mastermind.proposal import panels as proposal_panels
from waldur_mastermind.proposal.enums import (
    DEFAULT_CALL_STEPS_MAP,
    AssignmentBatchStatuses,
    AssignmentItemStatuses,
    AssignmentSources,
    CallStates,
    ChangeRequestParts,
    COIDetectionMethods,
    COIStatuses,
    COITypes,
    ContributorSources,
    ExpertiseProficiencyLevels,
    MatchingAffinityMethods,
    MatchingAlgorithms,
    PanelReads,
    ProposalDisclosureLevels,
    ProposalRunStates,
    ProposalStates,
    PublicationVenueTypes,
    RequestedOfferingStates,
    ReviewerAffiliationTypes,
    ReviewerBidChoices,
    ReviewerPoolInvitationStatuses,
    ReviewerStandings,
    ReviewerSuggestionStatuses,
    ReviewStates,
    StepContributionStatuses,
    TeamScopes,
    WorkflowPhases,
    WorkflowStepInstanceStatuses,
    canonical_proposal_field,
    parse_contributor_source,
)
from waldur_mastermind.proposal.models import (
    AssignmentBatch,
    AssignmentItem,
    AwardedResource,
    Call,
    CallAssignmentConfiguration,
    CallCOIConfiguration,
    CallDocument,
    CallManagingOrganisation,
    CallOfferingComponent,
    CallOwnedForm,
    CallPanel,
    CallPanelRoundChair,
    CallProposalRole,
    CallResourcePool,
    CallResourceTemplate,
    CallReviewerPool,
    CallTemplate,
    CallWorkflowStep,
    COIDisclosureForm,
    ConflictOfInterest,
    ExpertContract,
    ExpertiseCategory,
    MatchingConfiguration,
    Proposal,
    ProposalChangeRequest,
    ProposalDocumentation,
    ProposalProjectRoleMapping,
    ProposalRoleAssignment,
    ProposalRun,
    ProposalWorkflowStepInstance,
    RequestedOffering,
    RequestedResource,
    Review,
    ReviewerAffiliation,
    ReviewerBid,
    ReviewerExpertise,
    ReviewerProfile,
    ReviewerProposalAffinity,
    ReviewerPublication,
    ReviewerSuggestion,
    Round,
    RoundStep,
    StepContribution,
    WorkflowCriterion,
)
from waldur_mastermind.proposal.serializers import (
    CallAssignmentConfigurationSerializer,
)
from waldur_openstack.models import (
    Flavor,
    FloatingIP,
    Image,
    Instance,
    Network,
    Port,
    SecurityGroup,
    SecurityGroupRule,
    SubNet,
    Tenant,
    Volume,
    VolumeType,
)
from waldur_sram.settings_groups import SramSettings

OPENSTACK_TENANT_OFFERING = "OpenStack.Tenant"
VOLUME_TYPE_COMPONENT_PREFIX = "gigabytes_"


# The settings of a call workflow step an entry may carry; export_structure
# writes the same fields.
CALL_WORKFLOW_STEP_FIELDS = (
    "kind",
    "name",
    "description",
    "order",
    "outcome_set",
    "on_negative",
    "is_allocation_decision",
    "is_enabled",
    "duration_in_days",
    "blind_review",
    "requires_coi_confirmation",
    "checklist_required",
    "contributor_source",
    "per_requested_offering",
    "contributors_lead_only",
    "min_contributions",
    "max_contributions",
    "completes_on_contributions",
    "on_deadline",
    "min_score_threshold",
    "passing_score_total",
    "passing_score_per_criterion",
    "applicant_visible",
    "applicant_visibility_timing",
    "completer",
    "transition_mode",
    "display_order",
    "include_award_response",
    "decides_automatically",
    "automatic_decision_guard",
    "allocation_time",
    "release_to_applicant",
    "collects_reviewer_suggestions",
    "collects_recommended_amounts",
    "allows_additional_assessments",
    "phase",
    "project_end_offset_days",
)


def is_plugin_provided_component(offering_type, component_type):
    """The rule ``OfferingComponent.billed_per_plan`` replaced.

    Used only for dumps taken before the field existed, so that importing one
    reproduces what the offering would have resolved to at the time.
    """
    from waldur_mastermind.marketplace import plugins

    if component_type in plugins.manager.get_component_types(offering_type):
        return True
    return offering_type == OPENSTACK_TENANT_OFFERING and component_type.startswith(
        VOLUME_TYPE_COMPONENT_PREFIX
    )


def _without_delegated(defaults: dict, offering_user) -> dict:
    """Drop the columns a provider account owns, when this row is backed by one.

    These two updates go through ``QuerySet.update()``, which bypasses
    ``Model.save()`` and so bypasses the refusal there. They are the only paths
    that could leave a backed account's cached username diverged from its
    parent in the database, and a dump is exactly where a stale one would come
    from.
    """
    if not offering_user.is_provider_backed:
        return defaults
    return {
        key: value
        for key, value in defaults.items()
        if key not in ("username", "backend_metadata")
    }


# Answers are written and looked up in batches of this size.
ANSWER_BATCH_SIZE = 2000

# Question settings an import sets only when the file names them.
QUESTION_SETTINGS = (
    "user_guidance",
    "review_answer_value",
    "operator",
    "always_show_guidance",
    "guidance_answer_value",
    "guidance_operator",
    "rich_text_char_limit",
    "rich_text_toolbar_level",
    "likert_scale_length",
    "likert_low_label",
    "likert_high_label",
    "likert_allow_na",
    "step_value",
    "integer_only",
    "min_length",
    "max_length",
    "export_alias",
    "autofill_source",
    "hidden_from_applicant",
)


def _current_part_names(parts):
    """Change-request parts as named now: a dump written before a form field
    was renamed unlocks it under its former name."""
    prefix = ChangeRequestParts.FIELD_PREFIX
    return [
        prefix + canonical_proposal_field(part[len(prefix) :])
        if part.startswith(prefix)
        else part
        for part in parts
    ]


class Command(infosystem_sections.InfosystemSections, BaseCommand):
    help = """
    Import comprehensive Waldur structure data from JSON format.

    This command imports a complete Waldur system structure including:
    - Users, Customers, Service Providers, Projects
    - Marketplace: Categories, Offering Groups, Offerings with their Screenshots
      and Files, Plans, Components, Resources, Orders
    - Permissions: Roles, User Roles, Role Permissions
    - Accounts: Project/Customer Service Accounts, Course Accounts
    - Billing: Invoices, Invoice Items, Component Usages, Resource Plan Periods,
      Payment Profiles, Payments
    - Feedback: Collectors and their audience rules, Reports
    - Checklists: Categories, Checklists, Questions, Completions, Answers
    - System: Authentication Tokens, Offering Users
    - User Management: Invitations, Group Invitations, Permission Requests

    The import maintains dependency order and uses transaction isolation for safety.
    RabbitMQ messages are automatically disabled during import to prevent billing issues.

    Uploaded files are read from the folder export_structure wrote beside the
    JSON (--media-dir to point elsewhere) and stored with their uuid, name, type
    and content as exported. A file whose content does not match its SHA-256,
    size or type, or an SVG with a script, is refused and reported, never
    changed. A row naming a file that is neither in the export nor stored is
    reported, not given an empty file.

    Usage:
        waldur import_structure -i structure.json
        waldur import_structure --input structure.json --update
        waldur import_structure -i structure.json --skip-users --dry-run
        waldur import_structure -i structure.json --skip-rabbitmq-messages --skip-roles
        waldur import_structure -i structure.json --strict --dry-run
    """

    ASSIGNMENT_CONFIGURATION_FIELDS = (
        "auto_reassign_on_decline",
        "max_auto_reassign_attempts",
        "assignment_expiration_days",
        "send_reminder_before_expiry_days",
    )

    @staticmethod
    def _normalize_uuid(uuid_str):
        """Normalize a UUID string by removing hyphens.

        Waldur uses StringUUID whose __str__ returns hex (no hyphens),
        but exported data may contain hyphenated UUIDs. This ensures
        consistent dict key format for pre-fetched lookup maps.
        """
        if uuid_str is None:
            return None
        return str(uuid_str).replace("-", "")

    @classmethod
    def _collect_invalid_uuids(cls, data):
        """Find identity uuids in the payload that UUIDField cannot parse.

        core.fields.UUIDField._parse_uuid returns None for anything UUID() rejects,
        so a malformed identity uuid is silently coerced to NULL and only surfaces
        as "null value in column uuid violates not-null constraint" -- an error
        naming neither the offending value nor the row it came from. Checking up
        front turns that into an actionable message.

        Only the object's own "uuid" is checked. Reference fields ("customer_uuid",
        "component_usage_uuid", ...) are deliberately left alone: an unresolvable
        reference is already handled by each importer, which skips the row and says
        which target was not found. Rejecting those here would break that path.

        Returns a list of (path, key, value) tuples.
        """
        invalid = []

        def visit(node, path):
            if isinstance(node, dict):
                for key, value in node.items():
                    child = f"{path}.{key}"
                    if key == "uuid" and isinstance(value, str) and value:
                        try:
                            UUID(cls._normalize_uuid(value))
                        except (ValueError, AttributeError, TypeError):
                            invalid.append((path, key, value))
                    else:
                        visit(value, child)
            elif isinstance(node, list):
                for index, item in enumerate(node):
                    visit(item, f"{path}[{index}]")

        visit(data, "$")
        return invalid

    @classmethod
    def _collect_file_uuids(cls, data):
        """The ``uuid`` of every object in the payload, as hex. An event's
        ``scopes`` name objects by uuid rather than carry them, so they are
        left out."""
        found = set()

        def visit(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key == "uuid" and isinstance(value, str) and value:
                        found.add(cls._normalize_uuid(value).lower())
                    elif key != "scopes":
                        visit(value)
            elif isinstance(node, list):
                for item in node:
                    visit(item)

        visit(data)
        return found

    def _known_on_dry_run(self, model, uuid):
        """Whether a dry run finds the ``model`` row ``uuid`` names: in the
        portal, or among the objects of the file, which a dry run does not
        write and so cannot look up."""
        if self._normalize_uuid(uuid).lower() in self.file_uuids:
            return True
        try:
            return model._base_manager.filter(uuid=uuid).exists()
        except (ValueError, DjangoValidationError):
            return False

    def _validate_uuids(self, data):
        """Report malformed uuids in the payload. Returns True when the data is usable."""
        invalid = self._collect_invalid_uuids(data)
        if not invalid:
            return True

        self.stdout.write(
            self.style.ERROR(
                f"Found {len(invalid)} malformed UUID value(s) in the input. "
                "These would be silently stored as NULL and fail on insert."
            )
        )
        # Group by collection and key so a systematic generator bug reads as one
        # problem rather than hundreds of identical lines.
        grouped = {}
        for path, key, value in invalid:
            collection = path.split("[")[0]
            grouped.setdefault((collection, key), []).append(value)

        for (collection, key), values in sorted(grouped.items()):
            sample = values[0]
            self.stdout.write(
                self.style.ERROR(
                    f"  {collection}.{key}: {len(values)} value(s), "
                    f"e.g. {sample!r} ({len(str(sample))} chars)"
                )
            )
        return False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Organization credits whose value this run wrote past the ledger
        # handler, so their lots need rebuilding (`resplit_credit_lots`).
        self.credits_written = set()
        # Organization credits this run created or updated: only those are
        # drawn down (`apply_customer_credit_drawdown`).
        self.customer_credits_imported = set()
        # Criterion scores of the reviews this run wrote, by review UUID:
        # written once the step contributions say which step each review is
        # in (`import_review_criteria_scores`).
        self.review_scores_to_write = {}
        # Criteria a step entry did not list: removed once the reviews' scores
        # are in, unless a review is still scored on them
        # (`remove_unlisted_criteria`).
        self.unlisted_criteria = set()
        self.stats = {
            "features": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "users": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "auth_tokens": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "customers": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "service_providers": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "projects": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "category_groups": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "categories": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "category_components": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "offerings": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "project_estimated_cost_policies": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "customer_estimated_cost_policies": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "slurm_periodic_policies": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "slurm_command_history": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "roles": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "role_permissions": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "user_roles": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "resource_projects": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "posix_id_pools": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "service_provider_project_groups": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "project_service_accounts": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "customer_service_accounts": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "course_accounts": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "plans": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "offering_components": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "plan_components": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "resources": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "resource_plan_periods": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "component_usages": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "component_user_usages": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "orders": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "invoices": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "invoice_items": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "offering_users": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "robot_accounts": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "offering_user_groups": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "checklists": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "call_owned_forms": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "questions": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "question_options": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "question_dependencies": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "checklist_completions": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "answers": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "invitations": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "group_invitations": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "permission_requests": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "customer_credits": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "project_credits": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "customer_affiliates": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "credit_transactions": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "affiliate_fee_accruals": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "events": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "ssh_public_keys": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "offering_endpoints": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "user_agreements": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "constance_settings": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "call_managing_organisations": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "calls": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "call_templates": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "call_documents": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "proposal_documentation": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            **{
                section: {"created": 0, "updated": 0, "skipped": 0, "errors": 0}
                for section in (
                    "offering_groups",
                    "screenshots",
                    "offering_files",
                    "affiliated_organizations",
                    "offering_terms_of_service",
                    "user_offering_consents",
                    "payment_profiles",
                    "payments",
                    "feedback_collectors",
                    "feedback_audience_rules",
                    "feedback_reports",
                )
            },
            # The files of the export, and the rows pointed at them ("updated")
            # or pointing at a file neither the export nor the portal holds
            # ("errors").
            "media_files": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "media_references": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "requested_offerings": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "call_resource_templates": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "call_offering_components": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "call_resource_pools": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "rounds": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "call_proposal_roles": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "call_workflow_steps": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "proposals": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "proposal_workflow_step_instances": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "requested_resources": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "awarded_resources": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "reviews": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "reviewer_profiles": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "reviewer_affiliations": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "science_domains": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "expertise_categories": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "reviewer_expertise": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "reviewer_publications": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "call_coi_configurations": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "call_assignment_configurations": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "conflicts_of_interest": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "coi_disclosure_forms": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "call_reviewer_pools": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "call_panel_chairs": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "expert_contracts": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "call_panels": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "matching_configurations": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "reviewer_proposal_affinities": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "reviewer_bids": {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
            "reviewer_suggestions": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "role_mappings": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "assignment_batches": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "assignment_items": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "step_contributions": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "proposal_runs": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "round_steps": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "proposal_role_assignments": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "proposal_panels": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "proposal_change_requests": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "maintenance_announcements": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "maintenance_announcement_offerings": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "software_catalogs": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "offering_partitions": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "slurm_offering_qos": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "slurm_partition_qos": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "offering_software_catalogs": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "openstack_service_settings": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "openstack_flavors": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "openstack_images": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "openstack_tenants": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "openstack_instances": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "openstack_volumes": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "openstack_volume_types": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "openstack_networks": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "openstack_subnets": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "openstack_security_groups": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "openstack_ports": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
            "openstack_floating_ips": {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            },
        }
        for section in infosystem_sections.SECTIONS:
            self.stats[section] = {
                "created": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
            }
        self.dry_run = False
        # Every object uuid the input file carries: on a dry run, what a row
        # refers to may be in the file rather than in the portal.
        self.file_uuids = set()
        self.update_existing = False
        self.complete_workflow_calls = set()
        self.protect_owned_settings = False

    def add_arguments(self, parser):
        parser.add_argument(
            "-i",
            "--input",
            dest="input",
            type=str,
            help="Path to the input JSON file.",
            required=True,
        )
        parser.add_argument(
            "--media-dir",
            dest="media_dir",
            help=(
                "Where the content of the export's files is. Defaults to the "
                "input path with .media for its extension."
            ),
        )
        parser.add_argument(
            "--update",
            action="store_true",
            help="Update existing objects instead of skipping them.",
        )
        parser.add_argument(
            "--skip-users",
            action="store_true",
            help="Skip importing users.",
        )
        parser.add_argument(
            "--skip-roles",
            action="store_true",
            help="Skip importing roles and role permissions.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be imported without making changes.",
        )
        parser.add_argument(
            "--skip-rabbitmq-messages",
            action="store_true",
            help="Skip sending RabbitMQ messages during import (recommended for large imports).",
        )
        parser.add_argument(
            "--skip-user-sync",
            action="store_true",
            help="Skip syncing user activation status after import.",
        )
        parser.add_argument(
            "--protect-owned-settings",
            action="store_true",
            help="Skip settings the deployment owns: locked or deployment-managed "
            "ones, secrets and settings Waldur changes while it runs.",
        )
        parser.add_argument(
            "--strict",
            action="store_true",
            help="Import the whole file or nothing: any error rolls everything "
            "back and fails the command. With --dry-run the rows are written "
            "and rolled back, so errors only the database finds show up too.",
        )

    def handle(self, **options):
        input_path = options["input"]
        self.media_dir = options.get("media_dir") or media.media_dir_for(input_path)
        self.accepted_media = media.References()
        self.update_existing = options["update"]
        self.strict = options["strict"]
        self.failed_sections = 0
        # A strict dry run writes like a real one; _perform_strict_import rolls it back.
        dry_run = options["dry_run"]
        self.dry_run = dry_run and not self.strict
        skip_users = options["skip_users"]
        skip_roles = options["skip_roles"]
        self.skip_user_sync = options["skip_user_sync"]
        self.protect_owned_settings = options["protect_owned_settings"]

        # Validate input file
        if not os.path.exists(input_path):
            if self.strict:
                raise CommandError(f"Input file does not exist: {input_path}")
            self.stdout.write(
                self.style.ERROR(f"Input file does not exist: {input_path}")
            )
            return

        # Load data
        try:
            with open(input_path, encoding="utf-8") as f:
                data = json.load(f)
        except json.JSONDecodeError as e:
            if self.strict:
                raise CommandError(f"Invalid JSON file: {e}") from e
            self.stdout.write(self.style.ERROR(f"Invalid JSON file: {e}"))
            return
        except Exception as e:
            if self.strict:
                raise CommandError(f"Failed to read file: {e}") from e
            self.stdout.write(self.style.ERROR(f"Failed to read file: {e}"))
            return

        if not self._validate_uuids(data):
            self.stdout.write(
                self.style.ERROR("Aborting import: fix the UUID values above first.")
            )
            raise CommandError("Input contains malformed UUID values")

        if self.dry_run:
            self.file_uuids = self._collect_file_uuids(data)
        if dry_run:
            self.stdout.write(
                self.style.WARNING("DRY RUN MODE - No changes will be made")
            )

        self.stdout.write(
            self.style.WARNING(
                "IMPORT MODE - Billing and RabbitMQ messages will be disabled during import"
            )
        )

        self.stdout.write("Starting structure import...")

        if self.strict:
            self._perform_strict_import(data, skip_users, skip_roles, rollback=dry_run)
        else:
            try:
                # Always use skip_side_effects context to prevent side effects during import
                # This prevents ComponentUsage imports from triggering billing signals before PlanComponents are ready
                with skip_side_effects():
                    self._perform_import(data, skip_users, skip_roles)

            except Exception as e:
                self.stdout.write(self.style.ERROR(f"Import failed: {e}"))
                return

        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run completed - no changes made"))
        else:
            # After successful import, sync user activation status to match current policy
            if not self.skip_user_sync:
                self._sync_user_activation_status()
            else:
                self.stdout.write(
                    self.style.WARNING("Skipping user activation status sync")
                )

        # Print summary
        self.print_summary()
        if not dry_run and self.stats["roles"]["created"]:
            self.stdout.write(self.style.WARNING(ROLES_RESTART_WARNING))

    def _refuse(self, problems):
        for problem in problems:
            self.stdout.write(self.style.WARNING(problem))
        if problems:
            raise CommandError(f"{len(problems)} errors, nothing was imported")

    @staticmethod
    def _refuse_live_integrations():
        """These act on each saved project whatever skip_side_effects says: one
        grants roles the file doesn't have, the other queues chat rooms that a
        rollback would leave behind."""
        if SramSettings.load().integration_enabled:
            raise CommandError(
                "SRAM_INTEGRATION_ENABLED is on; switch it off for the import"
            )
        matrix = MatrixSettings.load()
        if matrix.enabled and matrix.auto_create_project_rooms:
            raise CommandError(
                "MATRIX_AUTO_CREATE_PROJECT_ROOMS is on; switch it off for the import"
            )

    def _perform_strict_import(self, data, skip_users, skip_roles, rollback):
        """Import everything in one transaction, kept only if nothing failed.

        The sections still run to the end, so one run reports every error.
        """
        self._refuse_live_integrations()
        self._refuse(strict_checks.find_problems(data, set(self.stats)))
        data, matches, problems = existing_rows.match_existing_rows(data)
        self._refuse(problems)
        for match in matches:
            self.stdout.write(match)
        # skip_side_effects outside the transaction: handlers that queue work
        # on commit read the flag then.
        with skip_side_effects(), Role.objects.uncached(), transaction.atomic():
            self._perform_import(data, skip_users, skip_roles)
            errors = self.failed_sections + sum(
                stats["errors"] for stats in self.stats.values()
            )
            if errors:
                self.print_summary()
                raise CommandError(f"{errors} errors, nothing was imported")
            if rollback:
                transaction.set_rollback(True)

    def _perform_import(self, data, skip_users, skip_roles):
        """Perform the actual import operations."""
        # Import in dependency order, each operation in its own transaction
        # to prevent one failed import from affecting others

        # Features have no entity dependencies; import first so that the
        # rest of the load (and the running API) sees the right flags.
        self._safe_import(
            "features", lambda: self.import_features(data.get("features", []))
        )

        # Files first: every row that points at one may then find it.
        self._safe_import(
            "media_files",
            lambda: self.import_media_files(data.get("media_files", [])),
        )

        # Science domains have no dependencies; calls created from a
        # template map their panels onto them by code.
        self._safe_import(
            "science_domains",
            lambda: self.import_science_domains(data.get("science_domains", [])),
        )

        if not skip_users:
            self._safe_import("users", lambda: self.import_users(data.get("users", [])))
            self._safe_import(
                "auth_tokens",
                lambda: self.import_auth_tokens(data.get("auth_tokens", [])),
            )
            self._safe_import(
                "ssh_public_keys",
                lambda: self.import_ssh_public_keys(data.get("ssh_public_keys", [])),
            )

            # Import expertise categories early (no dependencies)
            self._safe_import(
                "expertise_categories",
                lambda: self.import_expertise_categories(
                    data.get("expertise_categories", [])
                ),
            )

            # Import reviewer profiles (depends on users)
            self._safe_import(
                "reviewer_profiles",
                lambda: self.import_reviewer_profiles(
                    data.get("reviewer_profiles", [])
                ),
            )

        self._safe_import(
            "customers", lambda: self.import_customers(data.get("customers", []))
        )
        self._safe_import(
            "service_providers",
            lambda: self.import_service_providers(data.get("service_providers", [])),
        )
        self._safe_import(
            "affiliated_organizations",
            lambda: self.import_affiliated_organizations(
                data.get("affiliated_organizations", [])
            ),
        )
        self._safe_import(
            "projects", lambda: self.import_projects(data.get("projects", []))
        )

        # Import reviewer-related entities (depends on users, customers, expertise_categories)
        self._safe_import(
            "reviewer_affiliations",
            lambda: self.import_reviewer_affiliations(
                data.get("reviewer_affiliations", [])
            ),
        )
        self._safe_import(
            "reviewer_expertise",
            lambda: self.import_reviewer_expertise(data.get("reviewer_expertise", [])),
        )
        self._safe_import(
            "reviewer_publications",
            lambda: self.import_reviewer_publications(
                data.get("reviewer_publications", [])
            ),
        )

        self._safe_import(
            "category_groups",
            lambda: self.import_category_groups(data.get("category_groups", [])),
        )
        self._safe_import(
            "categories", lambda: self.import_categories(data.get("categories", []))
        )
        self._safe_import(
            "category_components",
            lambda: self.import_category_components(
                data.get("category_components", [])
            ),
        )

        # Import OpenStack backend models (before offerings, so offering scope linking works)
        self._safe_import(
            "openstack_service_settings",
            lambda: self.import_openstack_service_settings(
                data.get("openstack_service_settings", [])
            ),
        )
        # Tenants come before flavors, images and volume types, which list the
        # tenants they are available to.
        self._safe_import(
            "openstack_tenants",
            lambda: self.import_openstack_tenants(data.get("openstack_tenants", [])),
        )
        self._safe_import(
            "openstack_flavors",
            lambda: self.import_openstack_flavors(data.get("openstack_flavors", [])),
        )
        self._safe_import(
            "openstack_images",
            lambda: self.import_openstack_images(data.get("openstack_images", [])),
        )
        self._safe_import(
            "openstack_volume_types",
            lambda: self.import_openstack_volume_types(
                data.get("openstack_volume_types", [])
            ),
        )
        self._safe_import(
            "openstack_networks",
            lambda: self.import_openstack_networks(data.get("openstack_networks", [])),
        )
        self._safe_import(
            "openstack_subnets",
            lambda: self.import_openstack_subnets(data.get("openstack_subnets", [])),
        )
        self._safe_import(
            "openstack_security_groups",
            lambda: self.import_openstack_security_groups(
                data.get("openstack_security_groups", [])
            ),
        )

        self._safe_import(
            "offering_groups",
            lambda: self.import_offering_groups(data.get("offering_groups", [])),
        )
        self._safe_import(
            "offerings", lambda: self.import_offerings(data.get("offerings", []))
        )
        self._safe_import(
            "screenshots", lambda: self.import_screenshots(data.get("screenshots", []))
        )
        self._safe_import(
            "offering_files",
            lambda: self.import_offering_files(data.get("offering_files", [])),
        )
        self._safe_import(
            "offering_terms_of_service",
            lambda: self.import_offering_terms_of_service(
                data.get("offering_terms_of_service", [])
            ),
        )
        self._safe_import(
            "user_offering_consents",
            lambda: self.import_user_offering_consents(
                data.get("user_offering_consents", [])
            ),
        )
        self._safe_import(
            "offering_endpoints",
            lambda: self.import_offering_endpoints(data.get("offering_endpoints", [])),
        )

        # Import maintenance announcements (depends on service_providers and users)
        self._safe_import(
            "maintenance_announcements",
            lambda: self.import_maintenance_announcements(
                data.get("maintenance_announcements", [])
            ),
        )
        # Import maintenance announcement offerings (depends on maintenance_announcements and offerings)
        self._safe_import(
            "maintenance_announcement_offerings",
            lambda: self.import_maintenance_announcement_offerings(
                data.get("maintenance_announcement_offerings", [])
            ),
        )

        # Import software catalogs
        self._safe_import(
            "software_catalogs",
            lambda: self.import_software_catalogs(data.get("software_catalogs", [])),
        )

        # Import offering partitions
        self._safe_import(
            "offering_partitions",
            lambda: self.import_offering_partitions(
                data.get("offering_partitions", [])
            ),
        )

        # Import SLURM QoS profiles (depends on offerings)
        self._safe_import(
            "slurm_offering_qos",
            lambda: self.import_slurm_offering_qos(data.get("slurm_offering_qos", [])),
        )

        # Import partition QoS allow-list links (depends on partitions and QoS)
        self._safe_import(
            "slurm_partition_qos",
            lambda: self.import_slurm_partition_qos(
                data.get("slurm_partition_qos", [])
            ),
        )

        # Import offering-software-catalog links
        self._safe_import(
            "offering_software_catalogs",
            lambda: self.import_offering_software_catalogs(
                data.get("offering_software_catalogs", [])
            ),
        )

        # Import cost policies (depends on projects and customers)
        self._safe_import(
            "project_estimated_cost_policies",
            lambda: self.import_project_estimated_cost_policies(
                data.get("project_estimated_cost_policies", [])
            ),
        )
        self._safe_import(
            "customer_estimated_cost_policies",
            lambda: self.import_customer_estimated_cost_policies(
                data.get("customer_estimated_cost_policies", [])
            ),
        )

        # Import marketplace components and plans
        self._safe_import("plans", lambda: self.import_plans(data.get("plans", [])))
        self._safe_import(
            "offering_components",
            lambda: self.import_offering_components(
                data.get("offering_components", [])
            ),
        )
        self._safe_import(
            "plan_components",
            lambda: self.import_plan_components(data.get("plan_components", [])),
        )

        # Import SLURM periodic policies after offering components: a policy's
        # component limits are resolved by component type against the offering,
        # so importing it earlier silently dropped every limit and left the
        # policy with no thresholds at all.
        self._safe_import(
            "slurm_periodic_policies",
            lambda: self.import_slurm_periodic_policies(
                data.get("slurm_periodic_policies", [])
            ),
        )

        # Import OpenStack instances and volumes (before resources, so resource scope linking works)
        self._safe_import(
            "openstack_instances",
            lambda: self.import_openstack_instances(
                data.get("openstack_instances", [])
            ),
        )
        self._safe_import(
            "openstack_volumes",
            lambda: self.import_openstack_volumes(data.get("openstack_volumes", [])),
        )
        # Ports attach instances to subnets; floating IPs then point at ports.
        self._safe_import(
            "openstack_ports",
            lambda: self.import_openstack_ports(data.get("openstack_ports", [])),
        )
        self._safe_import(
            "openstack_floating_ips",
            lambda: self.import_openstack_floating_ips(
                data.get("openstack_floating_ips", [])
            ),
        )

        # Import resources (depends on offerings, plans, projects)
        self._safe_import(
            "resources", lambda: self.import_resources(data.get("resources", []))
        )

        # Import resource projects (sub-projects of a resource; depends on resources)
        self._safe_import(
            "resource_projects",
            lambda: self.import_resource_projects(data.get("resource_projects", [])),
        )

        # Import POSIX ID pools (depends on offerings / service providers)
        self._safe_import(
            "posix_id_pools",
            lambda: self.import_posix_id_pools(data.get("posix_id_pools", [])),
        )

        # Import provider project groups (depends on pools and projects)
        self._safe_import(
            "service_provider_project_groups",
            lambda: self.import_service_provider_project_groups(
                data.get("service_provider_project_groups", [])
            ),
        )

        # Import resource plan periods (depends on resources and plans)
        self._safe_import(
            "resource_plan_periods",
            lambda: self.import_resource_plan_periods(
                data.get("resource_plan_periods", [])
            ),
        )

        # Import component usages (depends on resources and components)
        self._safe_import(
            "component_usages",
            lambda: self.import_component_usages(data.get("component_usages", [])),
        )
        self._safe_import(
            "component_user_usages",
            lambda: self.import_component_user_usages(
                data.get("component_user_usages", [])
            ),
        )

        # Import SLURM command history (depends on resources and slurm_periodic_policies)
        self._safe_import(
            "slurm_command_history",
            lambda: self.import_slurm_command_history(
                data.get("slurm_command_history", [])
            ),
        )

        # Import orders (depends on resources, projects, users, plans)
        self._safe_import("orders", lambda: self.import_orders(data.get("orders", [])))

        # Infosystems, after the resources their components bind to.
        self.import_infosystem_sections(data)

        if not skip_roles:
            self._safe_import("roles", lambda: self.import_roles(data.get("roles", [])))
            self._safe_import(
                "role_permissions",
                lambda: self.import_role_permissions(data.get("role_permissions", [])),
            )

        # Import checklist data BEFORE calls (calls may reference compliance checklists)
        # Dependency order: checklists -> questions -> options -> dependencies
        self._safe_import(
            "checklists", lambda: self.import_checklists(data.get("checklists", []))
        )
        self._safe_import(
            "questions", lambda: self.import_questions(data.get("questions", []))
        )
        self._safe_import(
            "question_options",
            lambda: self.import_question_options(data.get("question_options", [])),
        )
        self._safe_import(
            "question_dependencies",
            lambda: self.import_question_dependencies(
                data.get("question_dependencies", [])
            ),
        )
        # Offerings are imported before checklists, so their compliance
        # checklist could not be resolved then. Link it now, before offering
        # users are imported, so each gets its checklist completion.
        self._safe_import(
            "offerings",
            lambda: self.link_offering_compliance_checklists(data.get("offerings", [])),
        )

        # Import proposal/call management data BEFORE user_roles (user_roles may scope to Calls)
        # Dependency order: CMO -> calls -> offerings -> templates -> rounds -> proposals -> resources -> reviews
        self._safe_import(
            "call_managing_organisations",
            lambda: self.import_call_managing_organisations(
                data.get("call_managing_organisations", [])
            ),
        )
        self._safe_import(
            "calls",
            lambda: self.import_calls(data.get("calls", [])),
        )
        # Calls configured from a shipped call template (depends on call
        # managing organisations); rounds, requested offerings and roles
        # below may refer to them by the uuid the preset gives them.
        self._safe_import(
            "call_templates",
            lambda: self.import_call_templates(data.get("call_templates", [])),
        )
        # Documentation files attached to calls (depends on calls)
        self._safe_import(
            "call_documents",
            lambda: self.import_call_documents(data.get("call_documents", [])),
        )

        # Import call configurations (depends on calls)
        self._safe_import(
            "call_coi_configurations",
            lambda: self.import_call_coi_configurations(
                data.get("call_coi_configurations", [])
            ),
        )
        self._safe_import(
            "call_assignment_configurations",
            lambda: self.import_call_assignment_configurations(
                data.get("call_assignment_configurations", [])
            ),
        )
        self._safe_import(
            "matching_configurations",
            lambda: self.import_matching_configurations(
                data.get("matching_configurations", [])
            ),
        )

        self._safe_import(
            "requested_offerings",
            lambda: self.import_requested_offerings(
                data.get("requested_offerings", [])
            ),
        )
        self._safe_import(
            "call_resource_templates",
            lambda: self.import_call_resource_templates(
                data.get("call_resource_templates", [])
            ),
        )
        self._safe_import(
            "call_offering_components",
            lambda: self.import_call_offering_components(
                data.get("call_offering_components", [])
            ),
        )
        self._safe_import(
            "rounds",
            lambda: self.import_rounds(data.get("rounds", [])),
        )
        # Contracts before anything grants a role on a call requiring them.
        self._safe_import(
            "expert_contracts",
            lambda: self.import_expert_contracts(data.get("expert_contracts", [])),
        )
        # Import call reviewer pools (depends on calls, reviewer_profiles and,
        # for a round's pool, rounds)
        self._safe_import(
            "call_reviewer_pools",
            lambda: self.import_call_reviewer_pools(
                data.get("call_reviewer_pools", [])
            ),
        )
        # A pool names its round, or none for the whole call.
        self._safe_import(
            "call_resource_pools",
            lambda: self.import_call_resource_pools(
                data.get("call_resource_pools", [])
            ),
        )
        # The evaluator roles a call gives on its proposals; workflow steps
        # name them by key, so they come first.
        self._safe_import(
            "call_proposal_roles",
            lambda: self.import_call_proposal_roles(
                data.get("call_proposal_roles", [])
            ),
        )
        # Configure the per-call workflow steps. Every call already gets the
        # default CallWorkflowStep rows auto-seeded by a post-save signal on
        # creation; this overrides their enable/transition/blind-review config
        # for calls that want a non-default workflow (e.g. enabling the review
        # steps) and adds steps of their own. Matched by (call, key), not uuid.
        self._safe_import(
            "call_workflow_steps",
            lambda: self.import_call_workflow_steps(
                data.get("call_workflow_steps", [])
            ),
        )
        # The forms calls own (depends on calls and checklists).
        self._safe_import(
            "call_owned_forms",
            lambda: self.import_call_owned_forms(data.get("call_owned_forms", [])),
        )
        # A step's due date and opening in each round (depends on rounds and
        # the call's steps).
        self._safe_import(
            "round_steps",
            lambda: self.import_round_steps(data.get("round_steps", [])),
        )
        self._safe_import(
            "proposals",
            lambda: self.import_proposals(data.get("proposals", [])),
        )
        self._safe_import(
            "proposal_documentation",
            lambda: self.import_proposal_documentation(
                data.get("proposal_documentation", [])
            ),
        )
        self._safe_import(
            "requested_resources",
            lambda: self.import_requested_resources(
                data.get("requested_resources", [])
            ),
        )
        self._safe_import(
            "awarded_resources",
            lambda: self.import_awarded_resources(data.get("awarded_resources", [])),
        )
        self._safe_import(
            "reviews",
            lambda: self.import_reviews(data.get("reviews", [])),
        )
        # The post-award runs of accepted proposals (extensions, the final
        # report); their steps below name them.
        self._safe_import(
            "proposal_runs",
            lambda: self.import_proposal_runs(data.get("proposal_runs", [])),
        )
        # Per-proposal workflow engine state. Created only by the submit action
        # at runtime, so preset proposals (imported directly into their target
        # state) have none — seed them here so the engine is demonstrable.
        # Depends on proposals (FK) and users (completed_by FK).
        self._safe_import(
            "proposal_workflow_step_instances",
            lambda: self.import_proposal_workflow_step_instances(
                data.get("proposal_workflow_step_instances", [])
            ),
        )

        # Import COI and matching data (depends on reviewer_profiles, proposals, calls)
        self._safe_import(
            "conflicts_of_interest",
            lambda: self.import_conflicts_of_interest(
                data.get("conflicts_of_interest", [])
            ),
        )
        self._safe_import(
            "coi_disclosure_forms",
            lambda: self.import_coi_disclosure_forms(
                data.get("coi_disclosure_forms", [])
            ),
        )
        self._safe_import(
            "reviewer_proposal_affinities",
            lambda: self.import_reviewer_proposal_affinities(
                data.get("reviewer_proposal_affinities", [])
            ),
        )
        self._safe_import(
            "reviewer_bids",
            lambda: self.import_reviewer_bids(data.get("reviewer_bids", [])),
        )
        self._safe_import(
            "reviewer_suggestions",
            lambda: self.import_reviewer_suggestions(
                data.get("reviewer_suggestions", [])
            ),
        )

        # Import assignment batches and items (Stage 2 of two-stage reviewer workflow)
        # Depends on: call_reviewer_pools, proposals
        self._safe_import(
            "assignment_batches",
            lambda: self.import_assignment_batches(data.get("assignment_batches", [])),
        )
        self._safe_import(
            "assignment_items",
            lambda: self.import_assignment_items(data.get("assignment_items", [])),
        )
        # After the steps, reviews and assignment items they belong to, and
        # before the completions holding their answers.
        self._safe_import(
            "step_contributions",
            lambda: self.import_step_contributions(data.get("step_contributions", [])),
        )
        # A review's scores name the criteria of its step, known once its
        # contribution is in.
        self._safe_import("review_criteria_scores", self.import_review_criteria_scores)
        # After the scores: a review the dump scores on other criteria no
        # longer holds on to the ones its step dropped.
        self._safe_import("unlisted_criteria", self.remove_unlisted_criteria)
        # Requests for changes name the step, and a reopened contribution.
        self._safe_import(
            "proposal_change_requests",
            lambda: self.import_proposal_change_requests(
                data.get("proposal_change_requests", [])
            ),
        )

        # Import user_roles AFTER proposal entities (user_roles may scope to Calls)
        self._safe_import(
            "user_roles", lambda: self.import_user_roles(data.get("user_roles", []))
        )

        # Panel seats AFTER user_roles: a chair and every panel member must
        # hold the panel member role on the call.
        self._safe_import(
            "call_panel_chairs",
            lambda: self.import_call_panel_chairs(data.get("call_panel_chairs", [])),
        )
        self._safe_import(
            "call_panels",
            lambda: self.import_call_panels(data.get("call_panels", [])),
        )
        # The panel evaluating each proposal, once the call's panels exist.
        self._safe_import(
            "proposal_panels",
            lambda: self.link_proposal_panels(data.get("proposals", [])),
        )

        # Who holds the call's evaluator roles on each proposal: after the
        # steps they were assigned in, and after the call roles and panels
        # that make a holder eligible.
        self._safe_import(
            "proposal_role_assignments",
            lambda: self.import_proposal_role_assignments(
                data.get("proposal_role_assignments", [])
            ),
        )

        # Import role mappings AFTER user_roles (user_roles import triggers
        # creation of PROPOSAL.MEMBER and other roles via post-save signals)
        self._safe_import(
            "role_mappings",
            lambda: self.import_role_mappings(data.get("role_mappings", [])),
        )

        # Roles and pool entries are written around the signals that keep a
        # call's reviewer role and its reviewer pool as one list.
        if not self.dry_run:
            self._safe_import(
                "call_reviewers",
                lambda: reviewer_membership.sync_call_reviewers(Call.objects.all()),
            )

        # Import account types
        self._safe_import(
            "project_service_accounts",
            lambda: self.import_project_service_accounts(
                data.get("project_service_accounts", [])
            ),
        )
        self._safe_import(
            "customer_service_accounts",
            lambda: self.import_customer_service_accounts(
                data.get("customer_service_accounts", [])
            ),
        )
        self._safe_import(
            "course_accounts",
            lambda: self.import_course_accounts(data.get("course_accounts", [])),
        )

        # Import invoicing (depends on customers, resources, projects).
        # Credits are imported BEFORE invoice items so that compensation rows
        # (InvoiceItem.credit_uuid → CustomerCredit) can resolve the FK during
        # invoice-item creation. Without this order the credit FK ends up null,
        # which makes the loader misclassify compensations as manual refunds.
        self._safe_import(
            "customer_credits",
            lambda: self.import_customer_credits(data.get("customer_credits", [])),
        )
        self._safe_import(
            "project_credits",
            lambda: self.import_project_credits(data.get("project_credits", [])),
        )

        self._safe_import(
            "customer_credit_drawdown",
            lambda: self.apply_customer_credit_drawdown(
                data.get("customer_credits", [])
            ),
        )
        self._safe_import(
            "invoices", lambda: self.import_invoices(data.get("invoices", []))
        )
        self._safe_import(
            "invoice_items",
            lambda: self.import_invoice_items(data.get("invoice_items", [])),
        )
        self._safe_import(
            "payment_profiles",
            lambda: self.import_payment_profiles(data.get("payment_profiles", [])),
        )
        self._safe_import(
            "payments", lambda: self.import_payments(data.get("payments", []))
        )

        # Affiliate program (depends on customers, credits and invoices).
        self._safe_import(
            "customer_affiliates",
            lambda: self.import_customer_affiliates(
                data.get("customer_affiliates", [])
            ),
        )
        self._safe_import(
            "credit_transactions",
            lambda: self.import_credit_transactions(
                data.get("credit_transactions", [])
            ),
        )
        self._safe_import(
            "affiliate_fee_accruals",
            lambda: self.import_affiliate_fee_accruals(
                data.get("affiliate_fee_accruals", [])
            ),
        )
        # Last of the credit steps: an updated credit's drawdown and the ledger
        # import write credit values with queryset updates, past the handler
        # that keeps lots.
        self._safe_import(
            "credit_lots",
            self.resplit_credit_lots,
        )

        # Import offering users (depends on offerings and users)
        self._safe_import(
            "offering_users",
            lambda: self.import_offering_users(data.get("offering_users", [])),
        )

        # Import robot accounts (depends on resources and users)
        self._safe_import(
            "robot_accounts",
            lambda: self.import_robot_accounts(data.get("robot_accounts", [])),
        )

        # Import offering user groups (depends on offerings and projects)
        self._safe_import(
            "offering_user_groups",
            lambda: self.import_offering_user_groups(
                data.get("offering_user_groups", [])
            ),
        )

        # Import checklist data (dependency order: checklists -> questions -> completions -> answers)
        self._safe_import(
            "checklists", lambda: self.import_checklists(data.get("checklists", []))
        )
        self._safe_import(
            "questions", lambda: self.import_questions(data.get("questions", []))
        )
        self._safe_import(
            "question_options",
            lambda: self.import_question_options(data.get("question_options", [])),
        )
        self._safe_import(
            "question_dependencies",
            lambda: self.import_question_dependencies(
                data.get("question_dependencies", [])
            ),
        )
        self._safe_import(
            "checklist_completions",
            lambda: self.import_checklist_completions(
                data.get("checklist_completions", [])
            ),
        )
        self._safe_import(
            "answers", lambda: self.import_answers(data.get("answers", []))
        )
        # Answers to a step's form are kept per contribution; data written
        # before then has them on the proposal.
        self._safe_import(
            "step_contribution_answers", self.adopt_step_contribution_answers
        )

        # Import user management data (after roles and users are ready)
        self._safe_import(
            "group_invitations",
            lambda: self.import_group_invitations(data.get("group_invitations", [])),
        )
        self._safe_import(
            "invitations", lambda: self.import_invitations(data.get("invitations", []))
        )
        self._safe_import(
            "permission_requests",
            lambda: self.import_permission_requests(
                data.get("permission_requests", [])
            ),
        )

        # (customer_credits / project_credits already imported above so
        # invoice_items can resolve the credit FK on compensation rows.)

        # Import events last (after all entities exist)
        self._safe_import(
            "events",
            lambda: self.import_events(data.get("events", [])),
        )

        # Import constance settings (system configuration)
        self._safe_import(
            "constance_settings",
            lambda: self.import_constance_settings(data.get("constance_settings", {})),
        )

        # Feedback: collectors, who they ask, and what people sent
        self._safe_import(
            "feedback_collectors",
            lambda: self.import_feedback_collectors(
                data.get("feedback_collectors", [])
            ),
        )
        self._safe_import(
            "feedback_audience_rules",
            lambda: self.import_feedback_audience_rules(
                data.get("feedback_audience_rules", [])
            ),
        )
        self._safe_import(
            "feedback_reports",
            lambda: self.import_feedback_reports(data.get("feedback_reports", [])),
        )

        # Import user agreements (terms of service, privacy policy)
        self._safe_import(
            "user_agreements",
            lambda: self.import_user_agreements(data.get("user_agreements", [])),
        )

        # Every row is in: point their file fields at the files, and report
        # each reference no file answers.
        self._safe_import(
            "media_references",
            lambda: self.link_media_files(data, skip_users),
        )

        # Re-apply authored resource state flags LAST. Importing usages and
        # invoices fires policy re-evaluation, which can clear a resource's
        # paused/downscaled flag when the mid-import spend snapshot differs
        # from the fully-loaded state the preset author intended. A signal-
        # free update at the very end restores the authored values.
        self._safe_import(
            "resource_state_flags",
            lambda: self._apply_resource_state_flags(data.get("resources", [])),
        )

    def _apply_resource_state_flags(self, resources_data):
        """Force authored paused/downscaled/restrict_member_access onto resources.

        Uses queryset ``.update()`` so no post_save signals fire (no policy
        re-evaluation). Only touches resources whose preset entry actually
        carries one of the flags.
        """
        if self.dry_run:
            return
        for resource_data in resources_data:
            uuid = resource_data.get("uuid")
            if not uuid:
                continue
            flags = {
                key: resource_data[key]
                for key in ("paused", "downscaled", "restrict_member_access")
                if key in resource_data
            }
            if not flags:
                continue
            Resource.objects.filter(uuid=uuid).update(**flags)

    def _parse_date(self, value):
        """Parse a date, supporting ISO dates and relative offsets.

        Beyond `relative:+30days`, a date may be expressed in months and
        anchored to the start of a month:

            relative:+2months            same day of month, two months out
            relative:+0months@month_start  the 1st of the current month

        Scenario presets need this: a credit that expires "this month" or a
        project that ends "in twelve days" is only that if it moves with the
        clock. Hard-coded dates make such a preset wrong within weeks.
        """
        if not value or not isinstance(value, str):
            return None

        if value.startswith("relative:"):
            spec = value[9:]
            anchor_month_start = spec.endswith("@month_start")
            if anchor_month_start:
                spec = spec[: -len("@month_start")]
            match = re.match(r"([+-]?\d+)(day|month)s?$", spec)
            if not match:
                return None
            amount = int(match.group(1))
            today = timezone.localtime(timezone.now()).date()
            if match.group(2) == "day":
                result = today + timedelta(days=amount)
            else:
                month_index = today.month - 1 + amount
                year = today.year + month_index // 12
                month = month_index % 12 + 1
                day = min(today.day, calendar.monthrange(year, month)[1])
                result = date(year, month, day)
            return result.replace(day=1) if anchor_month_start else result

        try:
            return datetime.fromisoformat(value).date()
        except (ValueError, TypeError):
            return None

    def _parse_datetime(self, value):
        """Parse a datetime string, supporting both ISO format and relative offsets.

        Relative offsets use format 'relative:+30days' or 'relative:-15days'.
        Returns a timezone-aware datetime or None if parsing fails.
        """
        if not value or not isinstance(value, str):
            return None

        if value.startswith("relative:"):
            offset_str = value[9:]  # Remove 'relative:' prefix
            try:
                import re

                match = re.match(r"([+-]?\d+)(days?|hours?|minutes?)", offset_str)
                if match:
                    amount = int(match.group(1))
                    unit = match.group(2).rstrip("s")  # Normalize to singular

                    now = timezone.now()
                    if unit == "day":
                        return now + timedelta(days=amount)
                    elif unit == "hour":
                        return now + timedelta(hours=amount)
                    elif unit == "minute":
                        return now + timedelta(minutes=amount)
            except (ValueError, TypeError):
                pass
            return None

        # Try to parse as ISO format
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if timezone.is_naive(dt):
                dt = timezone.make_aware(dt)
            return dt
        except (ValueError, TypeError):
            return None

    def _safe_import(self, import_type, import_func):
        """Safely execute an import function with proper transaction handling."""
        try:
            if self.dry_run:
                # For dry run, wrap in atomic block and rollback at the end
                with transaction.atomic():
                    import_func()
                    # Force rollback in dry run mode
                    raise Exception("Dry run - rolling back transaction")
            else:
                # For actual import, each operation in its own transaction
                with transaction.atomic():
                    import_func()
        except Exception as e:
            if self.dry_run and "Dry run - rolling back transaction" in str(e):
                # This is expected in dry run mode, don't treat as error
                pass
            else:
                self.failed_sections += 1
                # Log the error but continue with other imports
                self.stdout.write(
                    self.style.WARNING(f"Import of {import_type} failed: {e}")
                )

    def import_features(self, features_data):
        """Import feature flag values into the Feature model.

        Each entry is ``{"key": "<section>.<feature>", "value": <bool>}``.
        Unknown keys are reported and skipped. After writes, the cached
        ``/api/configuration/`` payload is invalidated so a running API
        picks up the new values immediately.
        """
        if not features_data:
            return

        self.stdout.write("Importing features...")

        valid_keys = set(all_feature_keys())
        for entry in features_data:
            key = entry.get("key")
            if key is None or "value" not in entry:
                self.stdout.write(
                    self.style.WARNING("Skipping feature without key/value")
                )
                self.stats["features"]["errors"] += 1
                continue
            if key not in valid_keys:
                self.stdout.write(self.style.WARNING(f"Unknown feature key: {key}"))
                self.stats["features"]["errors"] += 1
                continue
            value = bool(entry["value"])
            obj, created = Feature.objects.get_or_create(
                key=key, defaults={"value": value}
            )
            if created:
                self.stats["features"]["created"] += 1
            elif obj.value != value:
                obj.value = value
                obj.save(update_fields=["value"])
                self.stats["features"]["updated"] += 1
            else:
                self.stats["features"]["skipped"] += 1

    def import_users(self, users_data):
        """Import user data including system_robot."""
        self.stdout.write("Importing users...")

        # Pre-fetch lookup maps to avoid N+1 queries
        user_by_uuid = {str(u.uuid): u for u in User.all_objects.all()}
        user_by_username = {u.username: u for u in user_by_uuid.values()}

        for user_data in users_data:
            try:
                uuid = user_data.get("uuid")
                if not uuid:
                    self.stdout.write(self.style.WARNING("Skipping user without UUID"))
                    self.stats["users"]["errors"] += 1
                    continue

                username = user_data.get("username")
                email = user_data.get("email")

                if not username:
                    self.stdout.write(
                        self.style.WARNING(f"Skipping user {uuid}: missing username")
                    )
                    self.stats["users"]["errors"] += 1
                    continue

                # Use pre-fetched maps instead of per-item DB queries
                existing_user = user_by_uuid.get(self._normalize_uuid(uuid))

                # Also check if username already exists (even with different UUID)
                if not existing_user:
                    username_conflict = user_by_username.get(username)
                    if username_conflict:
                        # For system_robot, use the existing one if UUID matches or update it
                        if username == "system_robot":
                            existing_user = username_conflict
                            self.stdout.write(
                                self.style.WARNING(
                                    f"Using existing system_robot user with UUID {username_conflict.uuid}"
                                )
                            )
                        else:
                            # Use existing user with same username but different UUID
                            existing_user = username_conflict
                            self.stdout.write(
                                self.style.WARNING(
                                    f"User {uuid}: username '{username}' already exists with UUID {username_conflict.uuid}, will update existing user"
                                )
                            )

                if existing_user:
                    if self.update_existing:
                        # Update existing user
                        existing_user.username = username
                        existing_user.email = email
                        existing_user.first_name = user_data.get("first_name", "")
                        existing_user.last_name = user_data.get("last_name", "")
                        existing_user.native_name = user_data.get("native_name", "")
                        existing_user.phone_number = user_data.get("phone_number", "")
                        existing_user.organization = user_data.get("organization", "")
                        existing_user.job_title = user_data.get("job_title", "")
                        existing_user.description = user_data.get("description", "")
                        existing_user.is_staff = user_data.get("is_staff", False)
                        existing_user.is_support = user_data.get("is_support", False)
                        existing_user.is_active = user_data.get("is_active", True)
                        existing_user.deactivation_reason = user_data.get(
                            "deactivation_reason", ""
                        )

                        # Additional fields
                        if "token_lifetime" in user_data:
                            token_lifetime = user_data.get("token_lifetime")
                            existing_user.token_lifetime = (
                                None if token_lifetime == -1 else token_lifetime
                            )
                        existing_user.details = user_data.get("details", {})
                        existing_user.notifications_enabled = user_data.get(
                            "notifications_enabled", True
                        )
                        existing_user.is_identity_manager = user_data.get(
                            "is_identity_manager", False
                        )
                        existing_user.managed_isds = user_data.get("managed_isds", [])
                        existing_user.registration_method = user_data.get(
                            "registration_method", "default"
                        )
                        existing_user.identity_source = user_data.get(
                            "identity_source", ""
                        )
                        existing_user.preferred_language = user_data.get(
                            "preferred_language", ""
                        )
                        existing_user.backend_id = user_data.get("backend_id", "")
                        existing_user.affiliations = user_data.get("affiliations", [])
                        existing_user.slug = user_data.get("slug", "")

                        # AAI (Authentication and Authorization Infrastructure) attributes
                        if "gender" in user_data:
                            existing_user.gender = user_data.get("gender")
                        existing_user.personal_title = user_data.get(
                            "personal_title", ""
                        )
                        existing_user.place_of_birth = user_data.get(
                            "place_of_birth", ""
                        )
                        existing_user.country_of_residence = user_data.get(
                            "country_of_residence", ""
                        )
                        existing_user.nationality = user_data.get("nationality", "")
                        existing_user.nationalities = user_data.get("nationalities", [])
                        existing_user.organization_country = user_data.get(
                            "organization_country", ""
                        )
                        existing_user.organization_type = user_data.get(
                            "organization_type", ""
                        )
                        existing_user.organization_registry_code = user_data.get(
                            "organization_registry_code", ""
                        )
                        existing_user.organization_vat_code = user_data.get(
                            "organization_vat_code", ""
                        )
                        existing_user.organization_address = user_data.get(
                            "organization_address", ""
                        )
                        existing_user.eduperson_assurance = user_data.get(
                            "eduperson_assurance", []
                        )
                        existing_user.query_field = user_data.get("query_field", "")
                        existing_user.is_superuser = user_data.get(
                            "is_superuser", False
                        )

                        if user_data.get("civil_number"):
                            existing_user.civil_number = user_data.get("civil_number")

                        # Parse date fields
                        if user_data.get("agreement_date"):
                            try:
                                agreement_date = datetime.fromisoformat(
                                    user_data["agreement_date"]
                                )
                                existing_user.agreement_date = agreement_date
                                if timezone.is_naive(agreement_date):
                                    existing_user.agreement_date = timezone.make_aware(
                                        agreement_date
                                    )
                            except (ValueError, TypeError):
                                pass

                        if user_data.get("birth_date"):
                            try:
                                existing_user.birth_date = datetime.fromisoformat(
                                    user_data["birth_date"]
                                ).date()
                            except (ValueError, TypeError):
                                pass

                        if not self.dry_run:
                            with transaction.atomic():
                                existing_user.save()

                        self.stats["users"]["updated"] += 1
                    else:
                        self.stats["users"]["skipped"] += 1
                else:
                    # Parse date fields
                    agreement_date = None
                    if user_data.get("agreement_date"):
                        try:
                            agreement_date = datetime.fromisoformat(
                                user_data["agreement_date"]
                            )
                            if timezone.is_naive(agreement_date):
                                agreement_date = timezone.make_aware(agreement_date)
                        except (ValueError, TypeError):
                            pass

                    birth_date = None
                    if user_data.get("birth_date"):
                        try:
                            birth_date = datetime.fromisoformat(
                                user_data["birth_date"]
                            ).date()
                        except (ValueError, TypeError):
                            pass

                    # Create new user
                    user = User(
                        uuid=uuid,
                        username=username,
                        email=email,
                        first_name=user_data.get("first_name", ""),
                        last_name=user_data.get("last_name", ""),
                        native_name=user_data.get("native_name", ""),
                        phone_number=user_data.get("phone_number", ""),
                        organization=user_data.get("organization", ""),
                        job_title=user_data.get("job_title", ""),
                        description=user_data.get("description", ""),
                        is_staff=user_data.get("is_staff", False),
                        is_support=user_data.get("is_support", False),
                        is_active=user_data.get("is_active", True),
                        deactivation_reason=user_data.get("deactivation_reason", ""),
                        # Additional fields
                        details=user_data.get("details", {}),
                        notifications_enabled=user_data.get(
                            "notifications_enabled", True
                        ),
                        is_identity_manager=user_data.get("is_identity_manager", False),
                        managed_isds=user_data.get("managed_isds", []),
                        registration_method=user_data.get(
                            "registration_method", "default"
                        ),
                        identity_source=user_data.get("identity_source", ""),
                        preferred_language=user_data.get("preferred_language", ""),
                        backend_id=user_data.get("backend_id", ""),
                        affiliations=user_data.get("affiliations", []),
                        agreement_date=agreement_date,
                        birth_date=birth_date,
                        slug=user_data.get("slug", ""),
                        query_field=user_data.get("query_field", ""),
                        is_superuser=user_data.get("is_superuser", False),
                        # AAI attributes
                        gender=user_data.get("gender"),
                        personal_title=user_data.get("personal_title", ""),
                        place_of_birth=user_data.get("place_of_birth", ""),
                        country_of_residence=user_data.get("country_of_residence", ""),
                        nationality=user_data.get("nationality", ""),
                        nationalities=user_data.get("nationalities", []),
                        organization_country=user_data.get("organization_country", ""),
                        organization_type=user_data.get("organization_type", ""),
                        organization_registry_code=user_data.get(
                            "organization_registry_code", ""
                        ),
                        organization_vat_code=user_data.get(
                            "organization_vat_code", ""
                        ),
                        organization_address=user_data.get("organization_address", ""),
                        eduperson_assurance=user_data.get("eduperson_assurance", []),
                    )
                    if user_data.get("civil_number"):
                        user.civil_number = user_data.get("civil_number")
                    user.is_admin_deactivated = user_data.get(
                        "is_admin_deactivated", False
                    )
                    if user_data.get("date_joined"):
                        user.date_joined = self._parse_datetime(
                            user_data["date_joined"]
                        )
                    if user_data.get("last_login"):
                        user.last_login = self._parse_datetime(user_data["last_login"])

                    # Handle token_lifetime - only set if provided in data
                    # -1 means endless (None in DB), mark instance to prevent signal override
                    if "token_lifetime" in user_data:
                        token_lifetime = user_data.get("token_lifetime")
                        user.token_lifetime = (
                            None if token_lifetime == -1 else token_lifetime
                        )
                        user._token_lifetime_explicitly_set = True

                    # Set password if provided, otherwise set unusable password
                    password = user_data.get("password")
                    password_hash = user_data.get("password_hash")
                    if password and password_hash:
                        raise ValueError("password and password_hash are both set")
                    if password_hash:
                        try:
                            identify_hasher(password_hash).decode(password_hash)
                        except Exception:
                            # The message can quote the value, here a secret.
                            raise ValueError(
                                "password_hash is no hash Waldur can check"
                            ) from None
                        user.password = password_hash
                    elif password:
                        user.set_password(password)
                    else:
                        user.set_unusable_password()

                    if not self.dry_run:
                        with transaction.atomic():
                            user.save()

                    # Update maps for subsequent lookups
                    user_by_uuid[self._normalize_uuid(uuid)] = user
                    user_by_username[username] = user

                    self.stats["users"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import user {user_data.get('uuid')}: {e}"
                    )
                )
                self.stats["users"]["errors"] += 1

    def import_auth_tokens(self, tokens_data):
        """Import user authentication tokens."""
        self.stdout.write("Importing auth tokens...")

        # Pre-fetch lookup maps to avoid N+1 queries
        user_map = {str(u.uuid): u for u in User.all_objects.all()}
        token_by_key = {t.key: t for t in Token.objects.all()}
        token_by_user_id = {t.user_id: t for t in token_by_key.values()}

        for token_data in tokens_data:
            try:
                key = token_data.get("key")
                user_uuid = token_data.get("user_uuid")

                if not key or not user_uuid:
                    self.stdout.write(
                        self.style.WARNING("Skipping token without key or user_uuid")
                    )
                    self.stats["auth_tokens"]["errors"] += 1
                    continue

                # Find user
                user = user_map.get(self._normalize_uuid(user_uuid))
                if not user:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping token {key}: user {user_uuid} not found"
                        )
                    )
                    self.stats["auth_tokens"]["errors"] += 1
                    continue

                # Parse created date
                created = None
                if token_data.get("created"):
                    try:
                        created = datetime.fromisoformat(token_data["created"])
                        if timezone.is_naive(created):
                            created = timezone.make_aware(created)
                    except (ValueError, TypeError):
                        pass

                if not self.dry_run:
                    existing_token = token_by_key.get(key)

                    if existing_token:
                        if self.update_existing:
                            # Update existing token
                            existing_token.user = user
                            if created:
                                existing_token.created = created
                            with transaction.atomic():
                                existing_token.save()
                            self.stats["auth_tokens"]["updated"] += 1
                        else:
                            self.stats["auth_tokens"]["skipped"] += 1
                    else:
                        # Check if user already has a token. Importing users
                        # auto-creates a token for each of them, so a token
                        # explicitly declared in the input is authoritative
                        # and replaces the auto-generated one even without
                        # the update flag.
                        user_token = token_by_user_id.get(user.id)
                        if user_token:
                            with transaction.atomic():
                                user_token.delete()
                                # Remove old token from maps
                                token_by_key.pop(user_token.key, None)
                                token_by_user_id.pop(user.id, None)
                                token = Token(key=key, user=user)
                                if created:
                                    token.created = created
                                token.save()
                            # Update maps
                            token_by_key[key] = token
                            token_by_user_id[user.id] = token
                            self.stats["auth_tokens"]["updated"] += 1
                        else:
                            # Create new token
                            token = Token(key=key, user=user)
                            if created:
                                token.created = created
                            with transaction.atomic():
                                token.save()
                            # Update maps
                            token_by_key[key] = token
                            token_by_user_id[user.id] = token
                            self.stats["auth_tokens"]["created"] += 1
                else:
                    # Dry run
                    existing = key in token_by_key
                    if existing:
                        if self.update_existing:
                            self.stats["auth_tokens"]["updated"] += 1
                        else:
                            self.stats["auth_tokens"]["skipped"] += 1
                    else:
                        # Check for user token conflict; explicitly declared
                        # tokens replace the user's existing token
                        user_has_token = user.id in token_by_user_id
                        if user_has_token:
                            self.stats["auth_tokens"]["updated"] += 1
                        else:
                            self.stats["auth_tokens"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import auth token {token_data.get('key')}: {e}"
                    )
                )
                self.stats["auth_tokens"]["errors"] += 1

    def import_ssh_public_keys(self, keys_data):
        """Import user SSH public keys."""
        self.stdout.write("Importing SSH public keys...")

        for key_data in keys_data:
            try:
                uuid = key_data.get("uuid")
                user_uuid = key_data.get("user_uuid")
                public_key = key_data.get("public_key")

                if not uuid or not user_uuid or not public_key:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping SSH key without UUID, user_uuid, or public_key"
                        )
                    )
                    self.stats["ssh_public_keys"]["errors"] += 1
                    continue

                # Find user
                user = User.all_objects.filter(uuid=user_uuid).first()
                if not user:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping SSH key {uuid}: user {user_uuid} not found"
                        )
                    )
                    self.stats["ssh_public_keys"]["errors"] += 1
                    continue

                defaults = {
                    "user": user,
                    "name": key_data.get("name", ""),
                    "public_key": public_key,
                    "is_shared": key_data.get("is_shared", False),
                }

                if not self.dry_run:
                    existing_key = SshPublicKey.objects.filter(uuid=uuid).first()

                    if existing_key:
                        if self.update_existing:
                            with transaction.atomic():
                                SshPublicKey.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["ssh_public_keys"]["updated"] += 1
                        else:
                            self.stats["ssh_public_keys"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            SshPublicKey.objects.create(uuid=uuid, **defaults)
                        self.stats["ssh_public_keys"]["created"] += 1
                else:
                    # Dry run
                    existing = SshPublicKey.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["ssh_public_keys"]["updated"] += 1
                        else:
                            self.stats["ssh_public_keys"]["skipped"] += 1
                    else:
                        self.stats["ssh_public_keys"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import SSH key {key_data.get('uuid')}: {e}"
                    )
                )
                self.stats["ssh_public_keys"]["errors"] += 1

    def import_customers(self, customers_data):
        """Import customer/organization data."""
        self.stdout.write("Importing customers...")

        for customer_data in customers_data:
            try:
                uuid = customer_data.get("uuid")
                name = customer_data.get("name")

                if not uuid or not name:
                    self.stdout.write(
                        self.style.WARNING("Skipping customer without UUID or name")
                    )
                    self.stats["customers"]["errors"] += 1
                    continue

                # Parse accounting start date
                accounting_start_date = None
                if customer_data.get("accounting_start_date"):
                    try:
                        accounting_start_date = datetime.fromisoformat(
                            customer_data["accounting_start_date"]
                        )
                        if timezone.is_naive(accounting_start_date):
                            accounting_start_date = timezone.make_aware(
                                accounting_start_date
                            )
                    except (ValueError, TypeError):
                        pass

                # Parse coordinates
                latitude = None
                if customer_data.get("latitude"):
                    try:
                        latitude = Decimal(customer_data["latitude"])
                    except (ValueError, TypeError, InvalidOperation):
                        pass

                longitude = None
                if customer_data.get("longitude"):
                    try:
                        longitude = Decimal(customer_data["longitude"])
                    except (ValueError, TypeError, InvalidOperation):
                        pass

                # Parse tax percent
                default_tax_percent = None
                if customer_data.get("default_tax_percent"):
                    try:
                        default_tax_percent = Decimal(
                            customer_data["default_tax_percent"]
                        )
                    except (ValueError, TypeError, InvalidOperation):
                        pass

                defaults = {
                    "name": name,
                    "native_name": customer_data.get("native_name", ""),
                    "abbreviation": customer_data.get("abbreviation", ""),
                    "description": customer_data.get("description", ""),
                    "email": customer_data.get("email", ""),
                    "phone_number": customer_data.get("phone_number", ""),
                    "country": customer_data.get("country", ""),
                    "vat_code": customer_data.get("vat_code", ""),
                    "vat_name": customer_data.get("vat_name", ""),
                    "vat_address": customer_data.get("vat_address", ""),
                    "contact_details": customer_data.get("contact_details", ""),
                    "agreement_number": customer_data.get("agreement_number", ""),
                    "registration_code": customer_data.get("registration_code", ""),
                    "homepage": customer_data.get("homepage", ""),
                    "domain": customer_data.get("domain", ""),
                    "address": customer_data.get("address", ""),
                    "postal": customer_data.get("postal", ""),
                    "blocked": customer_data.get("blocked", False),
                    "archived": customer_data.get("archived", False),
                    "slug": customer_data.get("slug", ""),
                    # Enhanced fields
                    "sponsor_number": customer_data.get("sponsor_number"),
                    "access_subnets": customer_data.get("access_subnets", ""),
                    "notification_emails": customer_data.get("notification_emails", ""),
                    "invoice_emails": customer_data.get("invoice_emails", ""),
                    # Older exports carry only the on/off flag.
                    "project_billing_visibility": customer_data.get(
                        "project_billing_visibility",
                        "all"
                        if customer_data.get("display_billing_info_in_projects", True)
                        else "none",
                    ),
                    "grace_period_days": customer_data.get("grace_period_days"),
                    "allow_project_invitations_before_start": customer_data.get(
                        "allow_project_invitations_before_start", False
                    ),
                    "bank_name": customer_data.get("bank_name", ""),
                    "bank_account": customer_data.get("bank_account", ""),
                    "is_private_person": customer_data.get("is_private_person", False),
                    "latitude": latitude,
                    "longitude": longitude,
                }

                # Add optional fields only if they have values
                if accounting_start_date:
                    defaults["accounting_start_date"] = accounting_start_date
                if default_tax_percent is not None:
                    defaults["default_tax_percent"] = default_tax_percent

                if not self.dry_run:
                    existing_customer = Customer.objects.filter(uuid=uuid).first()

                    if existing_customer:
                        if self.update_existing:
                            with transaction.atomic():
                                Customer.objects.filter(uuid=uuid).update(**defaults)
                            self.stats["customers"]["updated"] += 1
                        else:
                            self.stats["customers"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            Customer.objects.create(uuid=uuid, **defaults)
                        self.stats["customers"]["created"] += 1
                else:
                    # Dry run
                    existing = Customer.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["customers"]["updated"] += 1
                        else:
                            self.stats["customers"]["skipped"] += 1
                    else:
                        self.stats["customers"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import customer {customer_data.get('uuid')}: {e}"
                    )
                )
                self.stats["customers"]["errors"] += 1

    def import_service_providers(self, service_providers_data):
        """Import service provider data."""
        self.stdout.write("Importing service providers...")

        for sp_data in service_providers_data:
            try:
                uuid = sp_data.get("uuid")
                customer_uuid = sp_data.get("customer_uuid")

                if not uuid or not customer_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping service provider without UUID or customer_uuid"
                        )
                    )
                    self.stats["service_providers"]["errors"] += 1
                    continue

                # Find customer
                customer = Customer.objects.filter(uuid=customer_uuid).first()
                if not customer:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping service provider {uuid}: customer {customer_uuid} not found"
                        )
                    )
                    self.stats["service_providers"]["errors"] += 1
                    continue

                defaults = {
                    "customer": customer,
                    "description": sp_data.get("description", ""),
                    "enable_notifications": sp_data.get("enable_notifications", True),
                    "api_secret_code": sp_data.get("api_secret_code"),
                    "lead_email": sp_data.get("lead_email"),
                    "lead_subject": sp_data.get("lead_subject", ""),
                    "lead_body": sp_data.get("lead_body", ""),
                }

                if not self.dry_run:
                    # Check by UUID first
                    existing_sp = ServiceProvider.objects.filter(uuid=uuid).first()

                    # Also check if customer already has a service provider
                    if not existing_sp:
                        customer_conflict = ServiceProvider.objects.filter(
                            customer=customer
                        ).first()
                        if customer_conflict:
                            self.stdout.write(
                                self.style.WARNING(
                                    f"Skipping service provider {uuid}: customer already has service provider with UUID {customer_conflict.uuid}"
                                )
                            )
                            self.stats["service_providers"]["errors"] += 1
                            continue

                    if existing_sp:
                        if self.update_existing:
                            with transaction.atomic():
                                ServiceProvider.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["service_providers"]["updated"] += 1
                        else:
                            self.stats["service_providers"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            ServiceProvider.objects.create(uuid=uuid, **defaults)
                        self.stats["service_providers"]["created"] += 1
                else:
                    # Dry run
                    existing = ServiceProvider.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["service_providers"]["updated"] += 1
                        else:
                            self.stats["service_providers"]["skipped"] += 1
                    else:
                        # Check for customer conflict in dry run
                        customer_has_sp = ServiceProvider.objects.filter(
                            customer=customer
                        ).exists()
                        if customer_has_sp:
                            self.stats["service_providers"]["errors"] += 1
                        else:
                            self.stats["service_providers"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import service provider {sp_data.get('uuid')}: {e}"
                    )
                )
                self.stats["service_providers"]["errors"] += 1

    def import_maintenance_announcements(self, announcements_data):
        """Import maintenance announcement data."""
        self.stdout.write("Importing maintenance announcements...")

        for announcement_data in announcements_data:
            try:
                uuid = announcement_data.get("uuid")
                service_provider_uuid = announcement_data.get("service_provider_uuid")

                if not uuid or not service_provider_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping maintenance announcement without UUID or service_provider_uuid"
                        )
                    )
                    self.stats["maintenance_announcements"]["errors"] += 1
                    continue

                # Find service provider
                service_provider = ServiceProvider.objects.filter(
                    uuid=service_provider_uuid
                ).first()
                if not service_provider:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping maintenance announcement {uuid}: service provider {service_provider_uuid} not found"
                        )
                    )
                    self.stats["maintenance_announcements"]["errors"] += 1
                    continue

                # Find created_by user (optional)
                created_by = None
                created_by_uuid = announcement_data.get("created_by_uuid")
                if created_by_uuid:
                    created_by = User.all_objects.filter(uuid=created_by_uuid).first()

                # Parse datetime fields
                scheduled_start = self._parse_datetime(
                    announcement_data.get("scheduled_start")
                )
                scheduled_end = self._parse_datetime(
                    announcement_data.get("scheduled_end")
                )
                actual_start = self._parse_datetime(
                    announcement_data.get("actual_start")
                )
                actual_end = self._parse_datetime(announcement_data.get("actual_end"))

                if not scheduled_start or not scheduled_end:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping maintenance announcement {uuid}: missing scheduled_start or scheduled_end"
                        )
                    )
                    self.stats["maintenance_announcements"]["errors"] += 1
                    continue

                defaults = {
                    "name": announcement_data.get("name", ""),
                    "message": announcement_data.get("message", ""),
                    "internal_notes": announcement_data.get("internal_notes", ""),
                    "maintenance_type": announcement_data.get("maintenance_type", 1),
                    "state": announcement_data.get("state", 1),
                    "scheduled_start": scheduled_start,
                    "scheduled_end": scheduled_end,
                    "actual_start": actual_start,
                    "actual_end": actual_end,
                    "service_provider": service_provider,
                    "created_by": created_by,
                    "external_reference_url": announcement_data.get(
                        "external_reference_url", ""
                    ),
                }

                if not self.dry_run:
                    existing = MaintenanceAnnouncement.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                MaintenanceAnnouncement.objects.filter(
                                    uuid=uuid
                                ).update(**defaults)
                            self.stats["maintenance_announcements"]["updated"] += 1
                        else:
                            self.stats["maintenance_announcements"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            MaintenanceAnnouncement.objects.create(
                                uuid=uuid, **defaults
                            )
                        self.stats["maintenance_announcements"]["created"] += 1
                else:
                    existing = MaintenanceAnnouncement.objects.filter(
                        uuid=uuid
                    ).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["maintenance_announcements"]["updated"] += 1
                        else:
                            self.stats["maintenance_announcements"]["skipped"] += 1
                    else:
                        self.stats["maintenance_announcements"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import maintenance announcement {announcement_data.get('uuid')}: {e}"
                    )
                )
                self.stats["maintenance_announcements"]["errors"] += 1

    def import_maintenance_announcement_offerings(self, offerings_data):
        """Import maintenance announcement offering data."""
        self.stdout.write("Importing maintenance announcement offerings...")

        for offering_data in offerings_data:
            try:
                uuid = offering_data.get("uuid")
                maintenance_uuid = offering_data.get("maintenance_uuid")
                offering_uuid = offering_data.get("offering_uuid")

                if not uuid or not maintenance_uuid or not offering_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping maintenance announcement offering without UUID, maintenance_uuid, or offering_uuid"
                        )
                    )
                    self.stats["maintenance_announcement_offerings"]["errors"] += 1
                    continue

                # Find maintenance announcement
                maintenance = MaintenanceAnnouncement.objects.filter(
                    uuid=maintenance_uuid
                ).first()
                if not maintenance:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping maintenance announcement offering {uuid}: maintenance {maintenance_uuid} not found"
                        )
                    )
                    self.stats["maintenance_announcement_offerings"]["errors"] += 1
                    continue

                # Find offering
                offering = Offering.objects.filter(uuid=offering_uuid).first()
                if not offering:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping maintenance announcement offering {uuid}: offering {offering_uuid} not found"
                        )
                    )
                    self.stats["maintenance_announcement_offerings"]["errors"] += 1
                    continue

                defaults = {
                    "maintenance": maintenance,
                    "offering": offering,
                    "impact_level": offering_data.get("impact_level", 2),
                    "impact_description": offering_data.get("impact_description", ""),
                }

                if not self.dry_run:
                    existing = MaintenanceAnnouncementOffering.objects.filter(
                        uuid=uuid
                    ).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                MaintenanceAnnouncementOffering.objects.filter(
                                    uuid=uuid
                                ).update(**defaults)
                            self.stats["maintenance_announcement_offerings"][
                                "updated"
                            ] += 1
                        else:
                            self.stats["maintenance_announcement_offerings"][
                                "skipped"
                            ] += 1
                    else:
                        with transaction.atomic():
                            MaintenanceAnnouncementOffering.objects.create(
                                uuid=uuid, **defaults
                            )
                        self.stats["maintenance_announcement_offerings"]["created"] += 1
                else:
                    existing = MaintenanceAnnouncementOffering.objects.filter(
                        uuid=uuid
                    ).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["maintenance_announcement_offerings"][
                                "updated"
                            ] += 1
                        else:
                            self.stats["maintenance_announcement_offerings"][
                                "skipped"
                            ] += 1
                    else:
                        self.stats["maintenance_announcement_offerings"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import maintenance announcement offering {offering_data.get('uuid')}: {e}"
                    )
                )
                self.stats["maintenance_announcement_offerings"]["errors"] += 1

    def import_software_catalogs(self, catalogs_data):
        """Import software catalog definitions (not package content)."""
        self.stdout.write("Importing software catalogs...")

        for catalog_data in catalogs_data:
            try:
                uuid = catalog_data.get("uuid")
                name = catalog_data.get("name")
                catalog_type = catalog_data.get("catalog_type")

                if not uuid or not name:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping software catalog without UUID or name"
                        )
                    )
                    self.stats["software_catalogs"]["errors"] += 1
                    continue

                defaults = {
                    "name": name,
                    "version": catalog_data.get("version", ""),
                    "catalog_type": catalog_type or "binary_runtime",
                    "source_url": catalog_data.get("source_url", ""),
                    "description": catalog_data.get("description", ""),
                    "metadata": catalog_data.get("metadata", {}),
                    "auto_update_enabled": catalog_data.get(
                        "auto_update_enabled", True
                    ),
                    "update_errors": catalog_data.get("update_errors", ""),
                }
                if "pushed" in catalog_data:
                    # An older export has no key: leave an existing row's flag.
                    defaults["pushed"] = catalog_data["pushed"]
                if "owner_customer_uuid" in catalog_data:
                    # Likewise for the owner. Customers import first. A
                    # catalog goes with its organization, so one whose
                    # organization is missing is not imported.
                    owner_uuid = catalog_data["owner_customer_uuid"]
                    owner = (
                        Customer.objects.filter(uuid=owner_uuid).first()
                        if owner_uuid
                        else None
                    )
                    if owner_uuid and owner is None:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Software catalog {uuid}: owner organization "
                                f"{owner_uuid} not found, skipping it"
                            )
                        )
                        self.stats["software_catalogs"]["skipped"] += 1
                        continue
                    defaults["owner"] = owner

                if not self.dry_run:
                    existing = SoftwareCatalog.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                SoftwareCatalog.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["software_catalogs"]["updated"] += 1
                        else:
                            self.stats["software_catalogs"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            SoftwareCatalog.objects.create(uuid=uuid, **defaults)
                        self.stats["software_catalogs"]["created"] += 1
                else:
                    existing = SoftwareCatalog.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["software_catalogs"]["updated"] += 1
                        else:
                            self.stats["software_catalogs"]["skipped"] += 1
                    else:
                        self.stats["software_catalogs"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import software catalog {catalog_data.get('uuid')}: {e}"
                    )
                )
                self.stats["software_catalogs"]["errors"] += 1

    def import_offering_partitions(self, partitions_data):
        """Import offering partition data (SLURM partitions)."""
        self.stdout.write("Importing offering partitions...")

        for partition_data in partitions_data:
            try:
                uuid = partition_data.get("uuid")
                offering_uuid = partition_data.get("offering_uuid")
                partition_name = partition_data.get("partition_name")

                if not uuid or not offering_uuid or not partition_name:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping offering partition without UUID, offering_uuid, or partition_name"
                        )
                    )
                    self.stats["offering_partitions"]["errors"] += 1
                    continue

                # Find offering
                offering = Offering.objects.filter(uuid=offering_uuid).first()
                if not offering:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping partition {uuid}: Offering {offering_uuid} not found"
                        )
                    )
                    self.stats["offering_partitions"]["errors"] += 1
                    continue

                defaults = {
                    "offering": offering,
                    "partition_name": partition_name,
                    "cpu_arch": partition_data.get("cpu_arch", ""),
                    "gpu_arch": partition_data.get("gpu_arch", ""),
                    "cpu_bind": partition_data.get("cpu_bind"),
                    "def_cpu_per_gpu": partition_data.get("def_cpu_per_gpu"),
                    "max_cpus_per_node": partition_data.get("max_cpus_per_node"),
                }

                if not self.dry_run:
                    existing = OfferingPartition.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                OfferingPartition.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["offering_partitions"]["updated"] += 1
                        else:
                            self.stats["offering_partitions"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            OfferingPartition.objects.create(uuid=uuid, **defaults)
                        self.stats["offering_partitions"]["created"] += 1
                else:
                    existing = OfferingPartition.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["offering_partitions"]["updated"] += 1
                        else:
                            self.stats["offering_partitions"]["skipped"] += 1
                    else:
                        self.stats["offering_partitions"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import offering partition {partition_data.get('uuid')}: {e}"
                    )
                )
                self.stats["offering_partitions"]["errors"] += 1

    def import_slurm_offering_qos(self, qos_data):
        """Import SLURM QoS profiles (offering-scoped QoS catalog)."""
        self.stdout.write("Importing SLURM QoS profiles...")

        for profile in qos_data:
            try:
                uuid = profile.get("uuid")
                offering_uuid = profile.get("offering_uuid")
                name = profile.get("name")

                if not uuid or not offering_uuid or not name:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping SLURM QoS without UUID, offering_uuid, or name"
                        )
                    )
                    self.stats["slurm_offering_qos"]["errors"] += 1
                    continue

                offering = Offering.objects.filter(uuid=offering_uuid).first()
                if not offering:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping QoS {uuid}: Offering {offering_uuid} not found"
                        )
                    )
                    self.stats["slurm_offering_qos"]["errors"] += 1
                    continue

                defaults = {
                    "offering": offering,
                    "name": name,
                    "description": profile.get("description", ""),
                    "max_nodes": profile.get("max_nodes"),
                    "min_nodes": profile.get("min_nodes"),
                    "default_time": profile.get("default_time"),
                    "max_time": profile.get("max_time"),
                    "grace_time": profile.get("grace_time"),
                    "priority": profile.get("priority"),
                    "grp_tres": profile.get("grp_tres", ""),
                    "max_tres_per_job": profile.get("max_tres_per_job", ""),
                    "max_tres_per_node": profile.get("max_tres_per_node", ""),
                    "max_tres_per_user": profile.get("max_tres_per_user", ""),
                    "min_tres_per_job": profile.get("min_tres_per_job", ""),
                    "max_tres_mins_per_job": profile.get("max_tres_mins_per_job", ""),
                    "flags": profile.get("flags", ""),
                }

                if not self.dry_run:
                    existing = SlurmOfferingQoS.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                SlurmOfferingQoS.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["slurm_offering_qos"]["updated"] += 1
                        else:
                            self.stats["slurm_offering_qos"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            SlurmOfferingQoS.objects.create(uuid=uuid, **defaults)
                        self.stats["slurm_offering_qos"]["created"] += 1
                else:
                    existing = SlurmOfferingQoS.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["slurm_offering_qos"]["updated"] += 1
                        else:
                            self.stats["slurm_offering_qos"]["skipped"] += 1
                    else:
                        self.stats["slurm_offering_qos"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import SLURM QoS {profile.get('uuid')}: {e}"
                    )
                )
                self.stats["slurm_offering_qos"]["errors"] += 1

    def import_slurm_partition_qos(self, links_data):
        """Import partition QoS allow-list links (SLURM AllowQos gate)."""
        self.stdout.write("Importing partition QoS links...")

        for link_data in links_data:
            try:
                uuid = link_data.get("uuid")
                partition_uuid = link_data.get("partition_uuid")
                qos_uuid = link_data.get("qos_uuid")

                if not uuid or not partition_uuid or not qos_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping partition QoS link without UUID, partition_uuid, or qos_uuid"
                        )
                    )
                    self.stats["slurm_partition_qos"]["errors"] += 1
                    continue

                partition = OfferingPartition.objects.filter(
                    uuid=partition_uuid
                ).first()
                if not partition:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping link {uuid}: Partition {partition_uuid} not found"
                        )
                    )
                    self.stats["slurm_partition_qos"]["errors"] += 1
                    continue

                qos = SlurmOfferingQoS.objects.filter(uuid=qos_uuid).first()
                if not qos:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping link {uuid}: QoS {qos_uuid} not found"
                        )
                    )
                    self.stats["slurm_partition_qos"]["errors"] += 1
                    continue

                defaults = {
                    "partition": partition,
                    "qos": qos,
                    "is_default": link_data.get("is_default", False),
                }

                if not self.dry_run:
                    existing = SlurmPartitionQoS.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                SlurmPartitionQoS.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["slurm_partition_qos"]["updated"] += 1
                        else:
                            self.stats["slurm_partition_qos"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            SlurmPartitionQoS.objects.create(uuid=uuid, **defaults)
                        self.stats["slurm_partition_qos"]["created"] += 1
                else:
                    existing = SlurmPartitionQoS.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["slurm_partition_qos"]["updated"] += 1
                        else:
                            self.stats["slurm_partition_qos"]["skipped"] += 1
                    else:
                        self.stats["slurm_partition_qos"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import partition QoS link {link_data.get('uuid')}: {e}"
                    )
                )
                self.stats["slurm_partition_qos"]["errors"] += 1

    def import_offering_software_catalogs(self, links_data):
        """Import offering-to-software-catalog links."""
        self.stdout.write("Importing offering software catalog links...")

        for link_data in links_data:
            try:
                uuid = link_data.get("uuid")
                offering_uuid = link_data.get("offering_uuid")
                catalog_uuid = link_data.get("catalog_uuid")

                if not uuid or not offering_uuid or not catalog_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping offering software catalog link without UUID, offering_uuid, or catalog_uuid"
                        )
                    )
                    self.stats["offering_software_catalogs"]["errors"] += 1
                    continue

                # Find offering
                offering = Offering.objects.filter(uuid=offering_uuid).first()
                if not offering:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping link {uuid}: Offering {offering_uuid} not found"
                        )
                    )
                    self.stats["offering_software_catalogs"]["errors"] += 1
                    continue

                # Find catalog
                catalog = SoftwareCatalog.objects.filter(uuid=catalog_uuid).first()
                if not catalog:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping link {uuid}: SoftwareCatalog {catalog_uuid} not found"
                        )
                    )
                    self.stats["offering_software_catalogs"]["errors"] += 1
                    continue

                # Find partition if specified
                partition = None
                partition_uuid = link_data.get("partition_uuid")
                if partition_uuid:
                    partition = OfferingPartition.objects.filter(
                        uuid=partition_uuid
                    ).first()

                defaults = {
                    "offering": offering,
                    "catalog": catalog,
                    "enabled_cpu_family": link_data.get("enabled_cpu_family", []),
                    "enabled_cpu_microarchitectures": link_data.get(
                        "enabled_cpu_microarchitectures", []
                    ),
                    "partition": partition,
                    # Installed versions are not exported, as package content
                    # is not: the site agent records them again.
                    "tracks_installation": link_data.get("tracks_installation", False),
                }

                if not self.dry_run:
                    existing = OfferingSoftwareCatalog.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                # The catalog before the link, as a load of a
                                # pushed catalog takes them.
                                existing = lock_link(existing)
                                OfferingSoftwareCatalog.objects.filter(
                                    uuid=uuid
                                ).update(**defaults)
                                if (
                                    not defaults["tracks_installation"]
                                    or existing.catalog_id != catalog.id
                                ):
                                    # No state without tracking, nor for the
                                    # versions of a catalog no longer linked.
                                    forget_installation(existing)
                            self.stats["offering_software_catalogs"]["updated"] += 1
                        else:
                            self.stats["offering_software_catalogs"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            OfferingSoftwareCatalog.objects.create(
                                uuid=uuid, **defaults
                            )
                        self.stats["offering_software_catalogs"]["created"] += 1
                else:
                    existing = OfferingSoftwareCatalog.objects.filter(
                        uuid=uuid
                    ).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["offering_software_catalogs"]["updated"] += 1
                        else:
                            self.stats["offering_software_catalogs"]["skipped"] += 1
                    else:
                        self.stats["offering_software_catalogs"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import offering software catalog link {link_data.get('uuid')}: {e}"
                    )
                )
                self.stats["offering_software_catalogs"]["errors"] += 1

    def import_projects(self, projects_data):
        """Import project data."""
        self.stdout.write("Importing projects...")

        for project_data in projects_data:
            try:
                uuid = project_data.get("uuid")
                name = project_data.get("name")
                customer_uuid = project_data.get("customer_uuid")

                if not uuid or not name or not customer_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping project without UUID, name, or customer_uuid"
                        )
                    )
                    self.stats["projects"]["errors"] += 1
                    continue

                # Find customer
                customer = Customer.objects.filter(uuid=customer_uuid).first()
                if not customer:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping project {uuid}: customer {customer_uuid} not found"
                        )
                    )
                    self.stats["projects"]["errors"] += 1
                    continue

                # Parse dates
                start_date = None
                end_date = None
                if project_data.get("start_date"):
                    start_date = self._parse_date(project_data["start_date"])

                if project_data.get("end_date"):
                    try:
                        end_date = self._parse_date(project_data["end_date"])
                    except (ValueError, TypeError):
                        pass

                defaults = {
                    "name": name,
                    "description": project_data.get("description", ""),
                    "customer": customer,
                    "start_date": start_date,
                    "end_date": end_date,
                    # Anything that is not a ProjectKind choice would be stored
                    # as is and break clients generated from the API schema.
                    "kind": project_data.get("kind")
                    if project_data.get("kind") in ProjectKind.values
                    else ProjectKind.DEFAULT,
                    "oecd_fos_2007_code": project_data.get("oecd_fos_2007_code", ""),
                    "slug": project_data.get("slug", ""),
                    "backend_id": project_data.get("backend_id", ""),
                    # Opt-in for the credit dashboards. A preset built to
                    # demonstrate them cannot do so without it.
                }

                if "affiliation_uuid" in project_data:
                    defaults["affiliation"] = (
                        self._row_of(
                            AffiliatedOrganization,
                            project_data["affiliation_uuid"],
                            "affiliation",
                        )
                        if project_data["affiliation_uuid"]
                        else None
                    )

                # Kept out of the defaults: creating a row as removed, or with its
                # own creation date, takes an update after the insert.
                late = {}
                if "is_removed" in project_data:
                    late["is_removed"] = bool(project_data["is_removed"])
                if project_data.get("created"):
                    late["created"] = self._parse_datetime(project_data["created"])

                if not self.dry_run:
                    existing_project = Project.objects.filter(uuid=uuid).first()

                    if existing_project:
                        if self.update_existing:
                            with transaction.atomic():
                                Project.objects.filter(uuid=uuid).update(
                                    **defaults, **late
                                )
                            self.stats["projects"]["updated"] += 1
                        else:
                            self.stats["projects"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            Project.objects.create(uuid=uuid, **defaults)
                            if late:
                                Project.objects.filter(uuid=uuid).update(**late)
                            if late.get("is_removed"):
                                # The insert counted it, as it counts any project.
                                customer.add_quota_usage("nc_project_count", -1)
                        self.stats["projects"]["created"] += 1
                else:
                    existing = Project.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["projects"]["updated"] += 1
                        else:
                            self.stats["projects"]["skipped"] += 1
                    else:
                        self.stats["projects"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import project {project_data.get('uuid')}: {e}"
                    )
                )
                self.stats["projects"]["errors"] += 1

    def import_category_groups(self, category_groups_data):
        """Import marketplace category group data."""
        self.stdout.write("Importing category groups...")

        for group_data in category_groups_data:
            try:
                uuid = group_data.get("uuid")
                title = group_data.get("title")

                if not uuid or not title:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping category group without UUID or title"
                        )
                    )
                    self.stats["category_groups"]["errors"] += 1
                    continue

                defaults = {
                    "title": title,
                    "description": group_data.get("description", ""),
                }

                if not self.dry_run:
                    existing_group = CategoryGroup.objects.filter(uuid=uuid).first()

                    if existing_group:
                        if self.update_existing:
                            with transaction.atomic():
                                CategoryGroup.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["category_groups"]["updated"] += 1
                        else:
                            self.stats["category_groups"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            CategoryGroup.objects.create(uuid=uuid, **defaults)
                        self.stats["category_groups"]["created"] += 1
                else:
                    existing = CategoryGroup.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["category_groups"]["updated"] += 1
                        else:
                            self.stats["category_groups"]["skipped"] += 1
                    else:
                        self.stats["category_groups"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import category group {group_data.get('uuid')}: {e}"
                    )
                )
                self.stats["category_groups"]["errors"] += 1

    def import_categories(self, categories_data):
        """Import marketplace category data."""
        self.stdout.write("Importing categories...")

        for category_data in categories_data:
            try:
                uuid = category_data.get("uuid")
                title = category_data.get("title")

                if not uuid or not title:
                    self.stdout.write(
                        self.style.WARNING("Skipping category without UUID or title")
                    )
                    self.stats["categories"]["errors"] += 1
                    continue

                # Resolve category group reference
                group = None
                group_uuid = category_data.get("group_uuid")
                if group_uuid:
                    group = CategoryGroup.objects.filter(uuid=group_uuid).first()
                    if not group:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Category group {group_uuid} not found for category {uuid}"
                            )
                        )

                defaults = {
                    "title": title,
                    "description": category_data.get("description", ""),
                    "backend_id": category_data.get("backend_id", ""),
                    "default_vm_category": category_data.get(
                        "default_vm_category", False
                    ),
                    "default_volume_category": category_data.get(
                        "default_volume_category", False
                    ),
                    "group": group,
                }

                if not self.dry_run:
                    existing_category = Category.objects.filter(uuid=uuid).first()

                    if existing_category:
                        if self.update_existing:
                            with transaction.atomic():
                                Category.objects.filter(uuid=uuid).update(**defaults)
                            self.stats["categories"]["updated"] += 1
                        else:
                            self.stats["categories"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            Category.objects.create(uuid=uuid, **defaults)
                        self.stats["categories"]["created"] += 1
                else:
                    existing = Category.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["categories"]["updated"] += 1
                        else:
                            self.stats["categories"]["skipped"] += 1
                    else:
                        self.stats["categories"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import category {category_data.get('uuid')}: {e}"
                    )
                )
                self.stats["categories"]["errors"] += 1

    def import_category_components(self, components_data):
        """Import the components a category defines, which offering
        components of any category may link to (``parent_uuid``) so their
        offerings are priced as that category's."""
        self.stdout.write("Importing category components...")
        stats = self.stats["category_components"]

        for component_data in components_data:
            try:
                uuid = component_data.get("uuid")
                component_type = component_data.get("type")
                category = Category.objects.filter(
                    uuid=component_data.get("category_uuid")
                ).first()
                if not uuid or not component_type or category is None:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping category component {uuid}: no type or "
                            "no such category"
                        )
                    )
                    stats["errors"] += 1
                    continue

                defaults = {
                    "category": category,
                    "type": component_type,
                    "name": component_data.get("name", component_type),
                    "description": component_data.get("description", ""),
                    "measured_unit": component_data.get("measured_unit", ""),
                }
                existing = CategoryComponent.objects.filter(uuid=uuid).exists()
                if existing and not self.update_existing:
                    stats["skipped"] += 1
                    continue
                if not self.dry_run:
                    # A savepoint per row: a failed row must not abort the
                    # section's transaction for the rows after it.
                    with transaction.atomic():
                        if existing:
                            CategoryComponent.objects.filter(uuid=uuid).update(
                                **defaults
                            )
                        else:
                            CategoryComponent.objects.create(uuid=uuid, **defaults)
                stats["updated" if existing else "created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import category component "
                        f"{component_data.get('uuid')}: {e}"
                    )
                )
                stats["errors"] += 1

    def _imported_agent_configuration(self, uuid, offering_data):
        """The agent configuration to store for an imported offering.

        The column is not nullable, only site agent offerings have one, and
        Waldur never holds a secret of the agent: a configuration that breaks
        either rule is left out with a warning rather than stored.
        """
        configuration = offering_data.get("agent_configuration") or {}
        if not configuration:
            return {}
        problem = None
        if not isinstance(configuration, dict):
            problem = "it is not a mapping"
        elif normalize_offering_type(offering_data.get("type", "")) != (
            SITE_AGENT_OFFERING
        ):
            problem = "only site agent offerings have one"
        else:
            secrets = site_agent_configuration.configuration_secret_paths(configuration)
            if secrets:
                problem = "it holds secrets ({})".format(", ".join(secrets))
            else:
                # Checked against the plugin catalogue as the API does. Its
                # backend_components are not checked against the offering's
                # components: those are imported later, by
                # import_offering_components.
                serializer = site_agent_configuration.AgentConfigurationSerializer(
                    data=configuration
                )
                if not serializer.is_valid():
                    problem = f"it is not valid ({json.dumps(serializer.errors, sort_keys=True)})"
                else:
                    configuration = serializer.validated_data
        if problem:
            self.stdout.write(
                self.style.WARNING(
                    f"Agent configuration of offering {uuid} not imported: {problem}"
                )
            )
            return {}
        return configuration

    def import_offerings(self, offerings_data):
        """Import marketplace offering data."""
        self.stdout.write("Importing offerings...")

        for offering_data in offerings_data:
            try:
                uuid = offering_data.get("uuid")
                name = offering_data.get("name")

                if not uuid or not name:
                    self.stdout.write(
                        self.style.WARNING("Skipping offering without UUID or name")
                    )
                    self.stats["offerings"]["errors"] += 1
                    continue

                # Resolve customer
                customer = None
                customer_uuid = offering_data.get("customer_uuid")
                if customer_uuid:
                    customer = Customer.objects.filter(uuid=customer_uuid).first()
                    if not customer:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping offering {uuid}: customer {customer_uuid} not found"
                            )
                        )
                        self.stats["offerings"]["errors"] += 1
                        continue

                # Resolve category reference
                category = None
                category_uuid = offering_data.get("category_uuid")
                if category_uuid:
                    category = Category.objects.filter(uuid=category_uuid).first()
                    if not category:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping offering {uuid}: category {category_uuid} not found"
                            )
                        )
                        self.stats["offerings"]["errors"] += 1
                        continue

                # Resolve parent offering reference (optional)
                parent = None
                parent_uuid = offering_data.get("parent_uuid")
                if parent_uuid:
                    parent = Offering.objects.filter(uuid=parent_uuid).first()

                # Resolve project reference (optional)
                project = None
                project_uuid = offering_data.get("project_uuid")
                if project_uuid:
                    project = Project.objects.filter(uuid=project_uuid).first()

                # Resolve compliance checklist reference (optional)
                compliance_checklist = None
                compliance_checklist_uuid = offering_data.get(
                    "compliance_checklist_uuid"
                )
                if compliance_checklist_uuid:
                    compliance_checklist = Checklist.objects.filter(
                        uuid=compliance_checklist_uuid
                    ).first()

                defaults = {
                    "name": name,
                    "description": offering_data.get("description", ""),
                    # Exports and fixtures may carry a legacy type name.
                    "type": normalize_offering_type(offering_data.get("type", "")),
                    "state": offering_data.get("state", 1),
                    "customer": customer,
                    "shared": offering_data.get("shared", False),
                    "billable": offering_data.get("billable", True),
                    "attributes": offering_data.get("attributes", {}),
                    "options": offering_data.get("options", {}),
                    "resource_options": offering_data.get("resource_options", {}),
                    "plugin_options": offering_data.get("plugin_options", {}),
                    "agent_configuration": self._imported_agent_configuration(
                        uuid, offering_data
                    ),
                    "slug": offering_data.get("slug", ""),
                    # Additional fields
                    "backend_id": offering_data.get("backend_id", ""),
                    "full_description": offering_data.get("full_description", ""),
                    "vendor_details": offering_data.get("vendor_details", ""),
                    "getting_started": offering_data.get("getting_started", ""),
                    "integration_guide": offering_data.get("integration_guide", ""),
                    "privacy_policy_link": offering_data.get("privacy_policy_link", ""),
                    "helpdesk_url": offering_data.get("helpdesk_url", ""),
                    "documentation_url": offering_data.get("documentation_url", ""),
                    "access_url": offering_data.get("access_url", ""),
                    "country": offering_data.get("country", ""),
                    "paused_reason": offering_data.get("paused_reason", ""),
                    "secret_options": offering_data.get("secret_options", {}),
                    "support_per_user_consumption_limitation": offering_data.get(
                        "support_per_user_consumption_limitation", False
                    ),
                    "parent": parent,
                    "project": project,
                    "compliance_checklist": compliance_checklist,
                }
                if "offering_group_uuid" in offering_data:
                    defaults["offering_group"] = (
                        OfferingGroup.objects.filter(
                            uuid=offering_data["offering_group_uuid"]
                        ).first()
                        if offering_data["offering_group_uuid"]
                        else None
                    )
                defaults = catalog_services.normalize_offering_options(defaults)

                if defaults["type"] == SITE_AGENT_OFFERING:
                    # A file written before the SLURM settings moved to the
                    # agent configuration still carries them in plugin_options.
                    (
                        defaults["plugin_options"],
                        defaults["agent_configuration"],
                    ) = site_agent_configuration.move_legacy_plugin_options(
                        defaults["plugin_options"], defaults["agent_configuration"]
                    )

                # Resolve scope (for offerings linked to backend objects)
                scope_type = offering_data.get("scope_type")
                scope_uuid = offering_data.get("scope_uuid")
                if scope_type and scope_uuid:
                    try:
                        app_label, model_name = scope_type.split(".")
                        ct = ContentType.objects.get(
                            app_label=app_label, model=model_name
                        )
                        # A stale content type has none: that error is reported below.
                        scope_model = cast(type[Model], ct.model_class())
                        scope_obj = scope_model.objects.filter(uuid=scope_uuid).first()
                        if scope_obj:
                            defaults["content_type"] = ct
                            defaults["object_id"] = scope_obj.pk
                    except Exception as e:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Could not resolve scope for offering {uuid}: {e}"
                            )
                        )

                if category:
                    defaults["category"] = category

                if not self.dry_run:
                    existing_offering = Offering.objects.filter(uuid=uuid).first()

                    if existing_offering:
                        if self.update_existing:
                            with transaction.atomic():
                                # .update() never calls pre_save, so secret_options
                                # would be stored as the imported plaintext; encrypt
                                # it here. Saving through the instance instead would
                                # also encrypt, but it would fire the whole Offering
                                # post_save chain (event log, reversion revision,
                                # OpenStack IP re-sync, Google Calendar rename,
                                # Celery fan-out) for every row of a bulk import,
                                # which this command has never done.
                                Offering.objects.filter(uuid=uuid).update(
                                    **encryption.encrypt_defaults_for_update(
                                        Offering, defaults
                                    )
                                )
                            self.stats["offerings"]["updated"] += 1
                        else:
                            self.stats["offerings"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            Offering.objects.create(uuid=uuid, **defaults)
                            self._keep_created(Offering, offering_data, uuid=uuid)
                        self.stats["offerings"]["created"] += 1
                else:
                    existing = Offering.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["offerings"]["updated"] += 1
                        else:
                            self.stats["offerings"]["skipped"] += 1
                    else:
                        self.stats["offerings"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import offering {offering_data.get('uuid')}: {e}"
                    )
                )
                self.stats["offerings"]["errors"] += 1

    def link_offering_compliance_checklists(self, offerings_data):
        """Attach compliance checklists that did not exist when offerings were imported."""
        for offering_data in offerings_data:
            checklist_uuid = offering_data.get("compliance_checklist_uuid")
            if not checklist_uuid or self.dry_run:
                continue
            checklist = Checklist.objects.filter(uuid=checklist_uuid).first()
            if not checklist:
                self.stdout.write(
                    self.style.WARNING(
                        f"Offering {offering_data.get('uuid')}: compliance checklist "
                        f"{checklist_uuid} not found"
                    )
                )
                continue
            Offering.objects.filter(
                uuid=offering_data.get("uuid"), compliance_checklist__isnull=True
            ).update(compliance_checklist=checklist)

    def import_offering_endpoints(self, endpoints_data):
        """Import offering access endpoints."""
        self.stdout.write("Importing offering endpoints...")

        for endpoint_data in endpoints_data:
            try:
                uuid = endpoint_data.get("uuid")
                offering_uuid = endpoint_data.get("offering_uuid")
                name = endpoint_data.get("name")
                url = endpoint_data.get("url")

                if not uuid or not offering_uuid or not name or not url:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping endpoint without UUID, offering_uuid, name, or url"
                        )
                    )
                    self.stats["offering_endpoints"]["errors"] += 1
                    continue

                # Find offering
                offering = Offering.objects.filter(uuid=offering_uuid).first()
                if not offering:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping endpoint {uuid}: offering {offering_uuid} not found"
                        )
                    )
                    self.stats["offering_endpoints"]["errors"] += 1
                    continue

                defaults = {
                    "offering": offering,
                    "name": name,
                    "url": url,
                }

                if not self.dry_run:
                    existing_endpoint = OfferingAccessEndpoint.objects.filter(
                        uuid=uuid
                    ).first()

                    if existing_endpoint:
                        if self.update_existing:
                            with transaction.atomic():
                                OfferingAccessEndpoint.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["offering_endpoints"]["updated"] += 1
                        else:
                            self.stats["offering_endpoints"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            OfferingAccessEndpoint.objects.create(uuid=uuid, **defaults)
                        self.stats["offering_endpoints"]["created"] += 1
                else:
                    # Dry run
                    existing = OfferingAccessEndpoint.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["offering_endpoints"]["updated"] += 1
                        else:
                            self.stats["offering_endpoints"]["skipped"] += 1
                    else:
                        self.stats["offering_endpoints"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import endpoint {endpoint_data.get('uuid')}: {e}"
                    )
                )
                self.stats["offering_endpoints"]["errors"] += 1

    def import_project_estimated_cost_policies(self, policies_data):
        """Import project estimated cost policies."""
        self.stdout.write("Importing project estimated cost policies...")

        for policy_data in policies_data:
            try:
                uuid = policy_data.get("uuid")
                project_uuid = policy_data.get("project_uuid")

                if not uuid or not project_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping project cost policy without UUID or project_uuid"
                        )
                    )
                    self.stats["project_estimated_cost_policies"]["errors"] += 1
                    continue

                project = Project.objects.filter(uuid=project_uuid).first()
                if not project:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping project cost policy {uuid}: project {project_uuid} not found"
                        )
                    )
                    self.stats["project_estimated_cost_policies"]["errors"] += 1
                    continue

                defaults = {
                    "scope": project,
                    "limit_cost": policy_data.get("limit_cost", 0),
                    "period": policy_data.get("period", 2),
                    "actions": policy_data.get("actions", "notify_project_team"),
                    "options": policy_data.get("options", {}),
                    "has_fired": policy_data.get("has_fired", False),
                }

                if not self.dry_run:
                    existing = ProjectEstimatedCostPolicy.objects.filter(
                        uuid=uuid
                    ).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                ProjectEstimatedCostPolicy.objects.filter(
                                    uuid=uuid
                                ).update(**defaults)
                            self.stats["project_estimated_cost_policies"][
                                "updated"
                            ] += 1
                        else:
                            self.stats["project_estimated_cost_policies"][
                                "skipped"
                            ] += 1
                    else:
                        with transaction.atomic():
                            ProjectEstimatedCostPolicy.objects.create(
                                uuid=uuid, **defaults
                            )
                        self.stats["project_estimated_cost_policies"]["created"] += 1
                else:
                    existing = ProjectEstimatedCostPolicy.objects.filter(
                        uuid=uuid
                    ).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["project_estimated_cost_policies"][
                                "updated"
                            ] += 1
                        else:
                            self.stats["project_estimated_cost_policies"][
                                "skipped"
                            ] += 1
                    else:
                        self.stats["project_estimated_cost_policies"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import project cost policy {policy_data.get('uuid')}: {e}"
                    )
                )
                self.stats["project_estimated_cost_policies"]["errors"] += 1

    def import_customer_estimated_cost_policies(self, policies_data):
        """Import customer estimated cost policies."""
        self.stdout.write("Importing customer estimated cost policies...")

        for policy_data in policies_data:
            try:
                uuid = policy_data.get("uuid")
                customer_uuid = policy_data.get("customer_uuid")

                if not uuid or not customer_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping customer cost policy without UUID or customer_uuid"
                        )
                    )
                    self.stats["customer_estimated_cost_policies"]["errors"] += 1
                    continue

                customer = Customer.objects.filter(uuid=customer_uuid).first()
                if not customer:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping customer cost policy {uuid}: customer {customer_uuid} not found"
                        )
                    )
                    self.stats["customer_estimated_cost_policies"]["errors"] += 1
                    continue

                defaults = {
                    "scope": customer,
                    "limit_cost": policy_data.get("limit_cost", 0),
                    "period": policy_data.get("period", 2),
                    "actions": policy_data.get("actions", "notify_organization_owners"),
                    "options": policy_data.get("options", {}),
                    "has_fired": policy_data.get("has_fired", False),
                }

                if not self.dry_run:
                    existing = CustomerEstimatedCostPolicy.objects.filter(
                        uuid=uuid
                    ).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                CustomerEstimatedCostPolicy.objects.filter(
                                    uuid=uuid
                                ).update(**defaults)
                            self.stats["customer_estimated_cost_policies"][
                                "updated"
                            ] += 1
                        else:
                            self.stats["customer_estimated_cost_policies"][
                                "skipped"
                            ] += 1
                    else:
                        with transaction.atomic():
                            CustomerEstimatedCostPolicy.objects.create(
                                uuid=uuid, **defaults
                            )
                        self.stats["customer_estimated_cost_policies"]["created"] += 1
                else:
                    existing = CustomerEstimatedCostPolicy.objects.filter(
                        uuid=uuid
                    ).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["customer_estimated_cost_policies"][
                                "updated"
                            ] += 1
                        else:
                            self.stats["customer_estimated_cost_policies"][
                                "skipped"
                            ] += 1
                    else:
                        self.stats["customer_estimated_cost_policies"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import customer cost policy {policy_data.get('uuid')}: {e}"
                    )
                )
                self.stats["customer_estimated_cost_policies"]["errors"] += 1

    def import_slurm_periodic_policies(self, policies_data):
        """Import SLURM periodic usage policies."""
        self.stdout.write("Importing SLURM periodic usage policies...")

        for policy_data in policies_data:
            try:
                uuid = policy_data.get("uuid")
                offering_uuid = policy_data.get("offering_uuid")

                if not uuid or not offering_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping SLURM policy without UUID or offering_uuid"
                        )
                    )
                    self.stats["slurm_periodic_policies"]["errors"] += 1
                    continue

                # Find offering
                offering = Offering.objects.filter(uuid=offering_uuid).first()
                if not offering:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping SLURM policy {uuid}: offering {offering_uuid} not found"
                        )
                    )
                    self.stats["slurm_periodic_policies"]["errors"] += 1
                    continue

                defaults = {
                    "scope": offering,
                    "apply_to_all": policy_data.get("apply_to_all", True),
                    "actions": policy_data.get("actions", "notify_organization_owners"),
                    "limit_type": policy_data.get("limit_type", "GrpTRESMins"),
                    "tres_billing_enabled": policy_data.get(
                        "tres_billing_enabled", True
                    ),
                    "tres_billing_weights": policy_data.get("tres_billing_weights", {}),
                    "carryover_factor": policy_data.get("carryover_factor", 50),
                    "grace_ratio": policy_data.get("grace_ratio", 0.2),
                    "carryover_enabled": policy_data.get("carryover_enabled", True),
                    "raw_usage_reset": policy_data.get("raw_usage_reset", True),
                    "qos_strategy": policy_data.get("qos_strategy", "threshold"),
                }

                if not self.dry_run:
                    existing_policy = SlurmPeriodicUsagePolicy.objects.filter(
                        uuid=uuid
                    ).first()

                    if existing_policy:
                        if self.update_existing:
                            with transaction.atomic():
                                SlurmPeriodicUsagePolicy.objects.filter(
                                    uuid=uuid
                                ).update(**defaults)
                            self.stats["slurm_periodic_policies"]["updated"] += 1
                        else:
                            self.stats["slurm_periodic_policies"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            policy = SlurmPeriodicUsagePolicy.objects.create(
                                uuid=uuid, **defaults
                            )

                            # Handle component limits if provided
                            component_limits = policy_data.get("component_limits", [])
                            for limit_data in component_limits:
                                component_type = limit_data.get("type")
                                limit_value = limit_data.get("limit")
                                component = offering.components.filter(
                                    type=component_type
                                ).first()
                                if component and limit_value is not None:
                                    OfferingComponentLimit.objects.update_or_create(
                                        policy=policy,
                                        component=component,
                                        defaults={"limit": limit_value},
                                    )

                        self.stats["slurm_periodic_policies"]["created"] += 1
                else:
                    # Dry run
                    existing = SlurmPeriodicUsagePolicy.objects.filter(
                        uuid=uuid
                    ).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["slurm_periodic_policies"]["updated"] += 1
                        else:
                            self.stats["slurm_periodic_policies"]["skipped"] += 1
                    else:
                        self.stats["slurm_periodic_policies"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import SLURM policy {policy_data.get('uuid')}: {e}"
                    )
                )
                self.stats["slurm_periodic_policies"]["errors"] += 1

    def import_slurm_command_history(self, history_data):
        """Import SLURM command history records."""
        self.stdout.write("Importing SLURM command history...")

        for record_data in history_data:
            try:
                uuid = record_data.get("uuid")
                resource_uuid = record_data.get("resource_uuid")
                policy_uuid = record_data.get("policy_uuid")

                if not uuid or not resource_uuid or not policy_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping command history without UUID, resource_uuid, or policy_uuid"
                        )
                    )
                    self.stats["slurm_command_history"]["errors"] += 1
                    continue

                # Find resource
                resource = Resource.objects.filter(uuid=resource_uuid).first()
                if not resource:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping command history {uuid}: resource {resource_uuid} not found"
                        )
                    )
                    self.stats["slurm_command_history"]["errors"] += 1
                    continue

                # Find policy
                policy = SlurmPeriodicUsagePolicy.objects.filter(
                    uuid=policy_uuid
                ).first()
                if not policy:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping command history {uuid}: policy {policy_uuid} not found"
                        )
                    )
                    self.stats["slurm_command_history"]["errors"] += 1
                    continue

                # Parse billing_period
                billing_period_str = record_data.get("billing_period")
                if billing_period_str:
                    billing_period = datetime.strptime(
                        billing_period_str, "%Y-%m-%d"
                    ).date()
                else:
                    billing_period = timezone.now().date().replace(day=1)

                # Parse executed_at
                executed_at_str = record_data.get("executed_at")
                if executed_at_str:
                    executed_at = datetime.fromisoformat(
                        executed_at_str.replace("Z", "+00:00")
                    )
                else:
                    executed_at = timezone.now()

                defaults = {
                    "policy": policy,
                    "resource": resource,
                    "billing_period": billing_period,
                    "command_type": record_data.get("command_type", "fairshare"),
                    "description": record_data.get("description", ""),
                    "shell_command": record_data.get("shell_command", ""),
                    "parameters": record_data.get("parameters", {}),
                    "execution_mode": record_data.get("execution_mode", "emulator"),
                    "success": record_data.get("success", True),
                    "error_message": record_data.get("error_message", ""),
                }

                if not self.dry_run:
                    existing = SlurmCommandHistory.objects.filter(uuid=uuid).first()

                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                SlurmCommandHistory.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["slurm_command_history"]["updated"] += 1
                        else:
                            self.stats["slurm_command_history"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            # Create with specific executed_at (can't use auto_now_add)
                            history = SlurmCommandHistory(uuid=uuid, **defaults)
                            history.save()
                            # Update executed_at since auto_now_add overrides it
                            SlurmCommandHistory.objects.filter(uuid=uuid).update(
                                executed_at=executed_at
                            )
                        self.stats["slurm_command_history"]["created"] += 1
                else:
                    # Dry run
                    existing = SlurmCommandHistory.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["slurm_command_history"]["updated"] += 1
                        else:
                            self.stats["slurm_command_history"]["skipped"] += 1
                    else:
                        self.stats["slurm_command_history"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import command history {record_data.get('uuid')}: {e}"
                    )
                )
                self.stats["slurm_command_history"]["errors"] += 1

    def import_roles(self, roles_data):
        """Import role definitions."""
        self.stdout.write("Importing roles...")

        for role_data in roles_data:
            try:
                uuid = role_data.get("uuid")
                name = role_data.get("name")
                content_type_str = role_data.get("content_type")

                if not uuid or not name or not content_type_str:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping role without UUID, name, or content_type"
                        )
                    )
                    self.stats["roles"]["errors"] += 1
                    continue

                # Parse content type
                try:
                    app_label, model = content_type_str.split(".")
                    content_type = ContentType.objects.get(
                        app_label=app_label, model=model
                    )
                except (ValueError, ContentType.DoesNotExist):
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping role {name}: invalid content_type {content_type_str}"
                        )
                    )
                    self.stats["roles"]["errors"] += 1
                    continue

                defaults = {
                    "name": name,
                    "description": role_data.get("description", ""),
                    "is_system_role": role_data.get("is_system_role", False),
                    "is_active": role_data.get("is_active", True),
                    "content_type": content_type,
                }

                if not self.dry_run:
                    # Check by UUID first
                    existing_role = Role.objects.filter(uuid=uuid).first()

                    # Also check if name already exists with different UUID
                    if not existing_role:
                        name_conflict = Role.objects.filter(name=name).first()
                        if name_conflict:
                            self.stdout.write(
                                self.style.WARNING(
                                    f"Skipping role {uuid}: name '{name}' already exists with UUID {name_conflict.uuid}"
                                )
                            )
                            self.stats["roles"]["errors"] += 1
                            continue

                    if existing_role:
                        if self.update_existing:
                            with transaction.atomic():
                                Role.objects.filter(uuid=uuid).update(**defaults)
                            self.stats["roles"]["updated"] += 1
                        else:
                            self.stats["roles"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            Role.objects.create(uuid=uuid, **defaults)
                        self.stats["roles"]["created"] += 1

                    self._import_role_availability(
                        uuid, role_data.get("offering_uuids") or []
                    )
                else:
                    # Dry run
                    existing = Role.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["roles"]["updated"] += 1
                        else:
                            self.stats["roles"]["skipped"] += 1
                    else:
                        # Check for name conflict in dry run
                        name_exists = Role.objects.filter(name=name).exists()
                        if name_exists:
                            self.stats["roles"]["errors"] += 1
                        else:
                            self.stats["roles"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import role {role_data.get('name')}: {e}"
                    )
                )
                self.stats["roles"]["errors"] += 1

    def _import_role_availability(self, role_uuid, offering_uuids):
        """Make an offering role assignable on the given offerings.

        Offering-scoped roles (on resources and resource projects) are listed
        by the offering roles API only through their RoleAvailability rows, so
        a role imported without them has nowhere to be picked from.
        """
        if not offering_uuids:
            return
        role = Role.objects.get(uuid=role_uuid)
        offering_ct = ContentType.objects.get_for_model(Offering)
        for offering_uuid in offering_uuids:
            offering = Offering.objects.filter(
                uuid=self._normalize_uuid(offering_uuid)
            ).first()
            if not offering:
                self.stdout.write(
                    self.style.WARNING(
                        f"Role {role.name}: offering {offering_uuid} not found"
                    )
                )
                self.stats["roles"]["errors"] += 1
                continue
            RoleAvailability.objects.get_or_create(
                role=role, content_type=offering_ct, object_id=offering.id
            )

    def import_role_permissions(self, role_permissions_data):
        """Import role permission mappings."""
        self.stdout.write("Importing role permissions...")

        # Group permissions by role
        role_perms = {}
        for perm_data in role_permissions_data:
            role_name = perm_data.get("role_name")
            permission = perm_data.get("permission")

            if not role_name or not permission:
                continue

            if role_name not in role_perms:
                role_perms[role_name] = []
            role_perms[role_name].append(permission)

        # Import permissions for each role
        for role_name, permissions in role_perms.items():
            try:
                role = Role.objects.filter(name=role_name).first()
                if not role:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping permissions for role {role_name}: role not found"
                        )
                    )
                    self.stats["role_permissions"]["errors"] += len(permissions)
                    continue

                if not self.dry_run:
                    # Get current permissions
                    current_permissions = set(
                        RolePermission.objects.filter(role=role).values_list(
                            "permission", flat=True
                        )
                    )
                    new_permissions = set(permissions)

                    # Remove permissions not in new set
                    with transaction.atomic():
                        RolePermission.objects.filter(
                            role=role,
                            permission__in=current_permissions - new_permissions,
                        ).delete()

                    # Add new permissions
                    for permission in new_permissions - current_permissions:
                        with transaction.atomic():
                            RolePermission.objects.create(
                                role=role, permission=permission
                            )
                        self.stats["role_permissions"]["created"] += 1

                    # Count unchanged
                    self.stats["role_permissions"]["skipped"] += len(
                        current_permissions & new_permissions
                    )
                else:
                    self.stats["role_permissions"]["created"] += len(permissions)

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import permissions for role {role_name}: {e}"
                    )
                )
                self.stats["role_permissions"]["errors"] += len(permissions)

    def import_posix_id_pools(self, pools_data):
        """Import POSIX ID pools (offering- or service-provider-scoped), by uuid."""
        if not pools_data:
            return
        self.stdout.write("Importing POSIX ID pools...")
        offering_map = {str(o.uuid): o for o in Offering.objects.all()}
        sp_map = {str(sp.uuid): sp for sp in ServiceProvider.objects.all()}
        for item in pools_data:
            try:
                uuid = item.get("uuid")
                if not uuid:
                    self.stats["posix_id_pools"]["errors"] += 1
                    continue
                offering = (
                    offering_map.get(self._normalize_uuid(item["offering_uuid"]))
                    if item.get("offering_uuid")
                    else None
                )
                service_provider = (
                    sp_map.get(self._normalize_uuid(item["service_provider_uuid"]))
                    if item.get("service_provider_uuid")
                    else None
                )
                if not offering and not service_provider:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping POSIX ID pool {uuid}: scope not found"
                        )
                    )
                    self.stats["posix_id_pools"]["errors"] += 1
                    continue
                _, created = PosixIdPool.objects.update_or_create(
                    uuid=self._normalize_uuid(uuid),
                    defaults={
                        "offering": offering,
                        "service_provider": service_provider,
                        "min_uid": item.get("min_uid"),
                        "max_uid": item.get("max_uid"),
                        "next_uid": item.get("next_uid"),
                        "min_gid": item.get("min_gid"),
                        "max_gid": item.get("max_gid"),
                        "next_gid": item.get("next_gid"),
                        "min_group_gid": item.get("min_group_gid"),
                        "max_group_gid": item.get("max_group_gid"),
                        "next_group_gid": item.get("next_group_gid"),
                        "description": item.get("description", ""),
                    },
                )
                self.stats["posix_id_pools"]["created" if created else "updated"] += 1
            except Exception as e:
                self.stats["posix_id_pools"]["errors"] += 1
                self.stdout.write(
                    self.style.ERROR(f"Error importing POSIX ID pool: {e}")
                )

    def import_service_provider_project_groups(self, groups_data):
        """Import provider project groups by uuid and pin their GIDs again.

        The GID is recorded as the group's identity in the provider's pool, so
        the allocator never hands it out; a GID another consumer already holds
        is imported on the group but reported and left unreserved.
        """
        if not groups_data:
            return
        self.stdout.write("Importing provider project groups...")
        stats = self.stats["service_provider_project_groups"]
        sp_map = {str(sp.uuid): sp for sp in ServiceProvider.objects.all()}
        for item in groups_data:
            try:
                provider = sp_map.get(
                    self._normalize_uuid(item.get("service_provider_uuid") or "")
                )
                if provider is None or not item.get("uuid"):
                    stats["errors"] += 1
                    continue
                project = None
                if item.get("project_uuid"):
                    project = Project.objects.filter(
                        uuid=self._normalize_uuid(item["project_uuid"])
                    ).first()
                group, created = ServiceProviderProjectGroup.objects.update_or_create(
                    uuid=self._normalize_uuid(item["uuid"]),
                    defaults={
                        "service_provider": provider,
                        "project": project,
                        "name": item["name"],
                    },
                )
                stats["created" if created else "updated"] += 1
                gid = item.get("gid")
                if gid is None or group.gid == gid:
                    continue
                try:
                    posix_ids.set_project_group_gid(
                        group, gid, allow_outside_range=True
                    )
                except (posix_ids.PosixIdValueConflict, DjangoValidationError) as e:
                    group.gid = gid
                    group.save(update_fields=["gid"])
                    self.stdout.write(
                        self.style.WARNING(
                            f"Project group {group.name} imported with GID {gid} "
                            f"but not reserved: {e}"
                        )
                    )
            except Exception as e:
                stats["errors"] += 1
                self.stdout.write(
                    self.style.ERROR(f"Error importing provider project group: {e}")
                )

    def import_resource_projects(self, resource_projects_data):
        """Import resource projects (sub-projects of a resource), matched by uuid."""
        if not resource_projects_data:
            return
        self.stdout.write("Importing resource projects...")
        resource_map = {str(r.uuid): r for r in Resource.objects.all()}
        for item in resource_projects_data:
            try:
                uuid = item.get("uuid")
                resource_uuid = item.get("resource_uuid")
                if not uuid or not resource_uuid:
                    self.stats["resource_projects"]["errors"] += 1
                    continue
                resource = resource_map.get(self._normalize_uuid(resource_uuid))
                if not resource:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping resource project {uuid}: "
                            f"resource {resource_uuid} not found"
                        )
                    )
                    self.stats["resource_projects"]["errors"] += 1
                    continue
                # A preset describes provisioned sub-projects, so default to OK
                # rather than the model's CREATING, which waits for an agent.
                _, created = ResourceProject.objects.update_or_create(
                    uuid=self._normalize_uuid(uuid),
                    defaults={
                        "resource": resource,
                        "name": item.get("name", ""),
                        "description": item.get("description", ""),
                        "backend_id": item.get("backend_id", ""),
                        "state": item.get("state", ResourceProject.States.OK),
                        "limits": item.get("limits") or {},
                        "current_usages": item.get("current_usages") or {},
                    },
                )
                self.stats["resource_projects"][
                    "created" if created else "updated"
                ] += 1
            except Exception as e:
                self.stats["resource_projects"]["errors"] += 1
                self.stdout.write(
                    self.style.ERROR(f"Error importing resource project: {e}")
                )

    # Scopes whose roles must be granted on that very scope.
    CALL_TEAM_SCOPES = frozenset({("proposal", "call"), ("proposal", "round")})

    # ``UserRole.source`` of a role that a person granted who is not in Waldur.
    UNKNOWN_GRANTER_SOURCE = "import:unknown-granter"

    def import_user_roles(self, user_roles_data):
        """Import user role assignments."""
        self.stdout.write("Importing user roles...")

        # Pre-fetch lookup maps to avoid N+1 queries
        # Note: str(obj.uuid) may return non-hyphenated hex (StringUUID),
        # but data UUIDs may have hyphens, so we normalize all keys by removing hyphens.
        user_map = {str(u.uuid): u for u in User.all_objects.all()}
        role_by_uuid = {str(r.uuid): r for r in Role.objects.all()}
        role_by_name = {r.name: r for r in role_by_uuid.values()}
        existing_user_roles = {str(ur.uuid): ur for ur in UserRole.objects.all()}

        # Pre-fetch ContentType map
        content_type_map = {
            (ct.app_label, ct.model): ct for ct in ContentType.objects.all()
        }

        # Pre-fetch common scope objects (Customer and Project cover >95% of scopes)
        customer_by_uuid = {str(c.uuid): c for c in Customer.objects.all()}
        project_by_uuid = {str(p.uuid): p for p in Project.objects.all()}
        scope_cache = {
            ("structure", "customer"): customer_by_uuid,
            ("structure", "project"): project_by_uuid,
        }

        for user_role_data in user_roles_data:
            try:
                uuid = user_role_data.get("uuid")
                user_uuid = user_role_data.get("user_uuid")
                role_uuid = user_role_data.get("role_uuid")
                role_name = user_role_data.get("role_name")
                scope_type = user_role_data.get("scope_type")
                scope_uuid = user_role_data.get("scope_uuid")

                if not uuid or not user_uuid or (not role_uuid and not role_name):
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping user role without UUID, user_uuid, or role_uuid/role_name"
                        )
                    )
                    self.stats["user_roles"]["errors"] += 1
                    continue

                # Find user
                user = user_map.get(self._normalize_uuid(user_uuid))
                if not user:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping user role {uuid}: user {user_uuid} not found"
                        )
                    )
                    self.stats["user_roles"]["errors"] += 1
                    continue

                # Resolve scope first (needed for system role creation)
                content_type = None
                object_id = None

                if scope_type and scope_uuid:
                    try:
                        app_label, model = scope_type.split(".")
                        content_type = content_type_map.get((app_label, model))
                        if not content_type:
                            raise ContentType.DoesNotExist
                    except (ValueError, ContentType.DoesNotExist):
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping user role {uuid}: invalid scope_type {scope_type}"
                            )
                        )
                        self.stats["user_roles"]["errors"] += 1
                        continue

                # Find role by UUID or by name (create system role if needed)
                role = None
                if role_uuid:
                    role = role_by_uuid.get(self._normalize_uuid(role_uuid))
                if not role and role_name:
                    role = role_by_name.get(role_name)
                    # If role not found and we have a content_type, create it as a system role
                    if not role and content_type:
                        role = Role.objects.get_system_role(role_name, content_type)
                        # Cache the newly created/fetched role
                        role_by_uuid[str(role.uuid)] = role
                        role_by_name[role.name] = role
                if not role:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping user role {uuid}: role {role_uuid or role_name} not found"
                        )
                    )
                    self.stats["user_roles"]["errors"] += 1
                    continue

                # A call's role on a round, or a round's on a call, would be
                # a grant nothing reads: a per-cut-off team is named with
                # the round roles, on the round.
                if (
                    content_type is not None
                    and role.content_type_id != content_type.id
                    and (role.content_type.app_label, role.content_type.model)
                    in self.CALL_TEAM_SCOPES
                ):
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping user role {uuid}: role {role.name} is "
                            f"granted on a {role.content_type.model}, not on "
                            f"a {content_type.model}"
                        )
                    )
                    self.stats["user_roles"]["errors"] += 1
                    continue

                # Resolve scope object
                if scope_type and scope_uuid and content_type:
                    # Get the model class and find the object by UUID
                    model_class = content_type.model_class()
                    if not model_class:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping user role {uuid}: could not get model class for {scope_type}"
                            )
                        )
                        self.stats["user_roles"]["errors"] += 1
                        continue
                    # Use pre-fetched scope maps for common types, fall back to DB for rare ones
                    app_label, model = scope_type.split(".")
                    scope_map = scope_cache.get((app_label, model))
                    if scope_map is not None:
                        scope_object = scope_map.get(self._normalize_uuid(scope_uuid))
                    else:
                        scope_object = model_class.objects.filter(
                            uuid=scope_uuid
                        ).first()
                    if not scope_object:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping user role {uuid}: scope object {scope_uuid} not found"
                            )
                        )
                        self.stats["user_roles"]["errors"] += 1
                        continue
                    # Use the id field instead of UUID
                    object_id = scope_object.pk

                # Parse expiration time
                expiration_time = None
                if user_role_data.get("expiration_time"):
                    try:
                        expiration_time = datetime.fromisoformat(
                            user_role_data["expiration_time"]
                        )
                        if timezone.is_naive(expiration_time):
                            expiration_time = timezone.make_aware(expiration_time)
                    except (ValueError, TypeError):
                        pass

                defaults = {
                    "user": user,
                    "role": role,
                    "content_type": content_type,
                    "object_id": object_id,
                    "expiration_time": expiration_time,
                    "is_active": user_role_data.get("is_active", True),
                    "grant_reason": user_role_data.get("grant_reason") or "",
                    "revoke_reason": user_role_data.get("revoke_reason") or "",
                }
                # Left out by a file, they stay as they are on an update.
                if "source" in user_role_data:
                    defaults["source"] = user_role_data["source"] or ""
                if "created_by_uuid" in user_role_data:
                    created_by_uuid = user_role_data["created_by_uuid"]
                    created_by = (
                        user_map.get(self._normalize_uuid(created_by_uuid))
                        if created_by_uuid
                        else None
                    )
                    if created_by or not created_by_uuid:
                        defaults["created_by"] = created_by
                    else:
                        self.stdout.write(
                            self.style.WARNING(
                                f"User role {uuid}: user {created_by_uuid}, "
                                "who granted it, not found"
                            )
                        )
                        # What an update finds is more than the file can tell.
                        existing = existing_user_roles.get(self._normalize_uuid(uuid))
                        source = defaults.get("source") or (
                            existing.source if existing else ""
                        )
                        # A role with neither is one that nobody granted.
                        if not source and not (existing and existing.created_by_id):
                            source = self.UNKNOWN_GRANTER_SOURCE
                        defaults["source"] = source

                if not self.dry_run:
                    # Check if already exists
                    normalized_uuid = self._normalize_uuid(uuid)
                    existing = existing_user_roles.get(normalized_uuid)

                    if existing:
                        if self.update_existing:
                            for key, value in defaults.items():
                                setattr(existing, key, value)
                            with transaction.atomic():
                                existing.save()
                            self.stats["user_roles"]["updated"] += 1
                        else:
                            self.stats["user_roles"]["skipped"] += 1
                    elif (
                        defaults["is_active"]
                        and UserRole.objects.filter(
                            user=user,
                            role=role,
                            content_type=content_type,
                            object_id=object_id,
                            is_active=True,
                        ).exists()
                    ):
                        # Granted already, by a signal of an earlier section
                        # (an accepted reviewer pool entry gives the role).
                        self.stats["user_roles"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            obj = UserRole.objects.create(uuid=uuid, **defaults)
                            if user_role_data.get("created"):
                                UserRole.objects.filter(pk=obj.pk).update(
                                    created=self._parse_datetime(
                                        user_role_data["created"]
                                    )
                                )
                        existing_user_roles[normalized_uuid] = obj
                        self.stats["user_roles"]["created"] += 1
                else:
                    existing = self._normalize_uuid(uuid) in existing_user_roles
                    if existing:
                        if self.update_existing:
                            self.stats["user_roles"]["updated"] += 1
                        else:
                            self.stats["user_roles"]["skipped"] += 1
                    else:
                        self.stats["user_roles"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import user role {user_role_data.get('uuid')}: {e}"
                    )
                )
                self.stats["user_roles"]["errors"] += 1

    def import_project_service_accounts(self, accounts_data):
        """Import project service account data."""
        self.stdout.write("Importing project service accounts...")

        for account_data in accounts_data:
            try:
                uuid = account_data.get("uuid")
                project_uuid = account_data.get("project_uuid")

                if not uuid or not project_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping project service account without UUID or project_uuid"
                        )
                    )
                    self.stats["project_service_accounts"]["errors"] += 1
                    continue

                # Find project
                project = Project.objects.filter(uuid=project_uuid).first()
                if not project:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping project service account {uuid}: project {project_uuid} not found"
                        )
                    )
                    self.stats["project_service_accounts"]["errors"] += 1
                    continue

                defaults = {
                    "username": account_data.get("username", ""),
                    "email": account_data.get("email", ""),
                    "preferred_identifier": account_data.get(
                        "preferred_identifier", ""
                    ),
                    "description": account_data.get("description", ""),
                    "state": account_data.get("state", 1),
                    "project": project,
                }

                if not self.dry_run:
                    existing_account = ProjectServiceAccount.objects.filter(
                        uuid=uuid
                    ).first()

                    if existing_account:
                        if self.update_existing:
                            with transaction.atomic():
                                ProjectServiceAccount.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["project_service_accounts"]["updated"] += 1
                        else:
                            self.stats["project_service_accounts"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            ProjectServiceAccount.objects.create(
                                uuid=UUID(uuid), **defaults
                            )
                        self.stats["project_service_accounts"]["created"] += 1
                else:
                    existing = ProjectServiceAccount.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["project_service_accounts"]["updated"] += 1
                        else:
                            self.stats["project_service_accounts"]["skipped"] += 1
                    else:
                        self.stats["project_service_accounts"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import project service account {account_data.get('uuid')}: {e}"
                    )
                )
                self.stats["project_service_accounts"]["errors"] += 1

    def import_customer_service_accounts(self, accounts_data):
        """Import customer service account data."""
        self.stdout.write("Importing customer service accounts...")

        for account_data in accounts_data:
            try:
                uuid = account_data.get("uuid")
                customer_uuid = account_data.get("customer_uuid")

                if not uuid or not customer_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping customer service account without UUID or customer_uuid"
                        )
                    )
                    self.stats["customer_service_accounts"]["errors"] += 1
                    continue

                # Find customer
                customer = Customer.objects.filter(uuid=customer_uuid).first()
                if not customer:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping customer service account {uuid}: customer {customer_uuid} not found"
                        )
                    )
                    self.stats["customer_service_accounts"]["errors"] += 1
                    continue

                defaults = {
                    "username": account_data.get("username", ""),
                    "email": account_data.get("email", ""),
                    "preferred_identifier": account_data.get(
                        "preferred_identifier", ""
                    ),
                    "description": account_data.get("description", ""),
                    "state": account_data.get("state", 1),
                    "customer": customer,
                }

                if not self.dry_run:
                    existing_account = CustomerServiceAccount.objects.filter(
                        uuid=uuid
                    ).first()

                    if existing_account:
                        if self.update_existing:
                            with transaction.atomic():
                                CustomerServiceAccount.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["customer_service_accounts"]["updated"] += 1
                        else:
                            self.stats["customer_service_accounts"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            CustomerServiceAccount.objects.create(uuid=uuid, **defaults)
                        self.stats["customer_service_accounts"]["created"] += 1
                else:
                    existing = CustomerServiceAccount.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["customer_service_accounts"]["updated"] += 1
                        else:
                            self.stats["customer_service_accounts"]["skipped"] += 1
                    else:
                        self.stats["customer_service_accounts"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import customer service account {account_data.get('uuid')}: {e}"
                    )
                )
                self.stats["customer_service_accounts"]["errors"] += 1

    def import_course_accounts(self, accounts_data):
        """Import course account data."""
        self.stdout.write("Importing course accounts...")

        for account_data in accounts_data:
            try:
                uuid = account_data.get("uuid")
                project_uuid = account_data.get("project_uuid")

                if not uuid or not project_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping course account without UUID or project_uuid"
                        )
                    )
                    self.stats["course_accounts"]["errors"] += 1
                    continue

                # Find project
                project = Project.objects.filter(uuid=project_uuid).first()
                if not project:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping course account {uuid}: project {project_uuid} not found"
                        )
                    )
                    self.stats["course_accounts"]["errors"] += 1
                    continue

                # Find user (optional)
                user = None
                user_uuid = account_data.get("user_uuid")
                if user_uuid:
                    user = User.all_objects.filter(uuid=user_uuid).first()
                    if not user:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping course account {uuid}: user {user_uuid} not found"
                            )
                        )
                        self.stats["course_accounts"]["errors"] += 1
                        continue

                defaults = {
                    "email": account_data.get("email", ""),
                    "description": account_data.get("description", ""),
                    "state": account_data.get("state", 1),
                    "project": project,
                    "user": user,
                    "error_message": account_data.get("error_message", ""),
                }

                if not self.dry_run:
                    existing_account = CourseAccount.objects.filter(uuid=uuid).first()

                    if existing_account:
                        if self.update_existing:
                            with transaction.atomic():
                                CourseAccount.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["course_accounts"]["updated"] += 1
                        else:
                            self.stats["course_accounts"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            CourseAccount.objects.create(uuid=UUID(uuid), **defaults)
                        self.stats["course_accounts"]["created"] += 1
                else:
                    existing = CourseAccount.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["course_accounts"]["updated"] += 1
                        else:
                            self.stats["course_accounts"]["skipped"] += 1
                    else:
                        self.stats["course_accounts"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import course account {account_data.get('uuid')}: {e}"
                    )
                )
                self.stats["course_accounts"]["errors"] += 1

    def import_plans(self, plans_data):
        """Import plan data."""
        self.stdout.write("Importing plans...")

        for plan_data in plans_data:
            try:
                uuid = plan_data.get("uuid")
                offering_uuid = plan_data.get("offering_uuid")
                name = plan_data.get("name")

                if not uuid or not offering_uuid or not name:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping plan without UUID, offering_uuid, or name"
                        )
                    )
                    self.stats["plans"]["errors"] += 1
                    continue

                # Find offering
                offering = Offering.objects.filter(uuid=offering_uuid).first()
                if not offering:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping plan {uuid}: offering {offering_uuid} not found"
                        )
                    )
                    self.stats["plans"]["errors"] += 1
                    continue

                defaults = {
                    "name": name,
                    "description": plan_data.get("description", ""),
                    "offering": offering,
                    "unit_price": plan_data.get("unit_price", 0),
                    "unit": plan_data.get("unit", ""),
                    "archived": plan_data.get("archived", False),
                    "max_amount": plan_data.get("max_amount"),
                    "article_code": plan_data.get("article_code", ""),
                    "backend_id": plan_data.get("backend_id", ""),
                    "billing_mode": plan_data.get("billing_mode", BillingModes.INHERIT),
                }

                if not self.dry_run:
                    existing_plan = Plan.objects.filter(uuid=uuid).first()

                    if existing_plan:
                        if self.update_existing:
                            with transaction.atomic():
                                Plan.objects.filter(uuid=uuid).update(**defaults)
                            self.stats["plans"]["updated"] += 1
                        else:
                            self.stats["plans"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            Plan.objects.create(uuid=uuid, **defaults)
                        self.stats["plans"]["created"] += 1
                else:
                    existing = Plan.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["plans"]["updated"] += 1
                        else:
                            self.stats["plans"]["skipped"] += 1
                    else:
                        self.stats["plans"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import plan {plan_data.get('uuid')}: {e}"
                    )
                )
                self.stats["plans"]["errors"] += 1

    def import_offering_components(self, components_data):
        """Import offering component data."""
        self.stdout.write("Importing offering components...")

        for component_data in components_data:
            try:
                uuid = component_data.get("uuid")
                offering_uuid = component_data.get("offering_uuid")
                component_type = component_data.get("type")

                if not uuid or not offering_uuid or not component_type:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping offering component without UUID, offering_uuid, or type"
                        )
                    )
                    self.stats["offering_components"]["errors"] += 1
                    continue

                # Find offering
                offering = Offering.objects.filter(uuid=offering_uuid).first()
                if not offering:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping offering component {uuid}: offering {offering_uuid} not found"
                        )
                    )
                    self.stats["offering_components"]["errors"] += 1
                    continue

                parent = None
                parent_uuid = component_data.get("parent_uuid")
                if parent_uuid:
                    parent = CategoryComponent.objects.filter(uuid=parent_uuid).first()
                    if parent is None:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Category component {parent_uuid} not found "
                                f"for offering component {uuid}"
                            )
                        )

                defaults = {
                    "offering": offering,
                    "parent": parent,
                    "type": component_type,
                    "name": component_data.get("name", ""),
                    "description": component_data.get("description", ""),
                    "billing_type": component_data.get(
                        "billing_type", BillingTypes.FIXED
                    ),
                    "measured_unit": component_data.get("measured_unit", ""),
                    "limit_period": component_data.get("limit_period")
                    or LimitPeriods.MONTH,
                    "limit_amount": component_data.get("limit_amount"),
                    "limit_decimal_places": component_data.get(
                        "limit_decimal_places", 0
                    ),
                    "min_value": component_data.get("min_value"),
                    "max_value": component_data.get("max_value"),
                    "limit_increase_only": component_data.get(
                        "limit_increase_only", False
                    ),
                    "min_prepaid_duration": component_data.get("min_prepaid_duration"),
                    "max_prepaid_duration": component_data.get("max_prepaid_duration"),
                    "prepaid_duration_step": component_data.get(
                        "prepaid_duration_step"
                    ),
                    "min_renewal_duration": component_data.get("min_renewal_duration"),
                    "max_renewal_duration": component_data.get("max_renewal_duration"),
                    "renewal_duration_step": component_data.get(
                        "renewal_duration_step"
                    ),
                    "is_prepaid": component_data.get("is_prepaid", False),
                    # A dump taken before this field existed has no value for
                    # it, and defaulting to False would leave an imported
                    # builtin component no longer following its plan's billing
                    # mode. Fall back to the rule the field replaced: a
                    # component the plugin provides for this offering type.
                    "billed_per_plan": component_data.get(
                        "billed_per_plan",
                        is_plugin_provided_component(offering.type, component_type),
                    ),
                    "article_code": component_data.get("article_code", ""),
                    "backend_id": component_data.get("backend_id", ""),
                }

                if not self.dry_run:
                    existing_component = OfferingComponent.objects.filter(
                        uuid=uuid
                    ).first()

                    if existing_component:
                        if self.update_existing:
                            with transaction.atomic():
                                OfferingComponent.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["offering_components"]["updated"] += 1
                        else:
                            self.stats["offering_components"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            OfferingComponent.objects.create(uuid=uuid, **defaults)
                        self.stats["offering_components"]["created"] += 1
                else:
                    existing = OfferingComponent.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["offering_components"]["updated"] += 1
                        else:
                            self.stats["offering_components"]["skipped"] += 1
                    else:
                        self.stats["offering_components"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import offering component {component_data.get('uuid')}: {e}"
                    )
                )
                self.stats["offering_components"]["errors"] += 1

    def import_plan_components(self, plan_components_data):
        """Import plan component data."""
        self.stdout.write("Importing plan components...")

        for pc_data in plan_components_data:
            try:
                plan_uuid = pc_data.get("plan_uuid")
                component_uuid = pc_data.get("component_uuid")

                if not plan_uuid or not component_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping plan component without plan_uuid or component_uuid"
                        )
                    )
                    self.stats["plan_components"]["errors"] += 1
                    continue

                # Find plan
                plan = Plan.objects.filter(uuid=plan_uuid).first()
                if not plan:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping plan component: plan {plan_uuid} not found"
                        )
                    )
                    self.stats["plan_components"]["errors"] += 1
                    continue

                # Find component
                component = OfferingComponent.objects.filter(
                    uuid=component_uuid
                ).first()
                if not component:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping plan component: component {component_uuid} not found"
                        )
                    )
                    self.stats["plan_components"]["errors"] += 1
                    continue

                defaults = {
                    "amount": pc_data.get("amount", 0),
                    "price": pc_data.get("price", 0),
                    "future_price": pc_data.get("future_price"),
                    "discount_formula": pc_data.get("discount_formula", ""),
                    "discount_aggregation": pc_data.get(
                        "discount_aggregation", DiscountAggregations.PER_CUSTOMER
                    ),
                }

                if not self.dry_run:
                    existing_pc = PlanComponent.objects.filter(
                        plan=plan, component=component
                    ).first()

                    if existing_pc:
                        if self.update_existing:
                            with transaction.atomic():
                                PlanComponent.objects.filter(
                                    plan=plan, component=component
                                ).update(**defaults)
                            self.stats["plan_components"]["updated"] += 1
                        else:
                            self.stats["plan_components"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            PlanComponent.objects.create(
                                plan=plan, component=component, **defaults
                            )
                        self.stats["plan_components"]["created"] += 1
                else:
                    existing = PlanComponent.objects.filter(
                        plan=plan, component=component
                    ).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["plan_components"]["updated"] += 1
                        else:
                            self.stats["plan_components"]["skipped"] += 1
                    else:
                        self.stats["plan_components"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import plan component for plan {pc_data.get('plan_uuid')}: {e}"
                    )
                )
                self.stats["plan_components"]["errors"] += 1

    def import_resources(self, resources_data):
        """Import marketplace resource data."""
        self.stdout.write("Importing resources...")

        for resource_data in resources_data:
            try:
                uuid = resource_data.get("uuid")
                offering_uuid = resource_data.get("offering_uuid")
                project_uuid = resource_data.get("project_uuid")

                if not uuid or not offering_uuid or not project_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping resource without UUID, offering_uuid, or project_uuid"
                        )
                    )
                    self.stats["resources"]["errors"] += 1
                    continue

                # Find offering
                offering = Offering.objects.filter(uuid=offering_uuid).first()
                if not offering:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping resource {uuid}: offering {offering_uuid} not found"
                        )
                    )
                    self.stats["resources"]["errors"] += 1
                    continue

                # Find project
                project = Project.objects.filter(uuid=project_uuid).first()
                if not project:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping resource {uuid}: project {project_uuid} not found"
                        )
                    )
                    self.stats["resources"]["errors"] += 1
                    continue

                # Find plan (optional)
                plan = None
                plan_uuid = resource_data.get("plan_uuid")
                if plan_uuid:
                    plan = Plan.objects.filter(uuid=plan_uuid).first()

                # Parse end_date (optional)
                end_date = None
                if resource_data.get("end_date"):
                    try:
                        end_date = datetime.fromisoformat(
                            resource_data["end_date"]
                        ).date()
                    except (ValueError, TypeError):
                        pass

                # Parse created date (optional)
                created = None
                if resource_data.get("created"):
                    try:
                        created = datetime.fromisoformat(resource_data["created"])
                        if timezone.is_naive(created):
                            created = timezone.make_aware(created)
                    except (ValueError, TypeError):
                        pass

                # Resolve scope (generic FK to backend object)
                scope_content_type = None
                scope_object_id = None
                scope_type = resource_data.get("scope_type")
                scope_uuid = resource_data.get("scope_uuid")
                if scope_type and scope_uuid:
                    try:
                        app_label, model_name = scope_type.split(".")
                        ct = ContentType.objects.get(
                            app_label=app_label, model=model_name
                        )
                        # A stale content type has none: that error is reported below.
                        scope_model = cast(type[Model], ct.model_class())
                        scope_obj = scope_model.objects.filter(uuid=scope_uuid).first()
                        if scope_obj:
                            scope_content_type = ct
                            scope_object_id = scope_obj.pk
                        else:
                            self.stdout.write(
                                self.style.WARNING(
                                    f"Resource {uuid}: scope {scope_type}:{scope_uuid} not found"
                                )
                            )
                    except (ValueError, ContentType.DoesNotExist):
                        self.stdout.write(
                            self.style.WARNING(
                                f"Resource {uuid}: invalid scope_type '{scope_type}'"
                            )
                        )

                defaults = {
                    "name": resource_data.get("name", ""),
                    "state": resource_data.get("state", 1),
                    "offering": offering,
                    "plan": plan,
                    "project": project,
                    "attributes": resource_data.get("attributes", {}),
                    "limits": resource_data.get("limits", {}),
                    "current_usages": resource_data.get("current_usages") or {},
                    "options": resource_data.get("options", {}),
                    "backend_id": resource_data.get("backend_id", ""),
                    "effective_id": resource_data.get("effective_id", ""),
                    "description": resource_data.get("description", ""),
                    "slug": resource_data.get("slug", ""),
                    "end_date": end_date,
                    "paused": resource_data.get("paused", False),
                    "downscaled": resource_data.get("downscaled", False),
                    "restrict_member_access": resource_data.get(
                        "restrict_member_access", False
                    ),
                }
                # These defaults also overwrite existing rows, bypassing what
                # Resource.save() does on a state change: a resource that is OK
                # has no date, and any other state keeps the one it has unless
                # the file gives one.
                if (
                    "terminated_at" in resource_data
                    or defaults["state"] == Resource.States.OK
                ):
                    defaults["terminated_at"] = self._parse_datetime(
                        resource_data.get("terminated_at")
                    )

                if scope_content_type and scope_object_id:
                    defaults["content_type"] = scope_content_type
                    defaults["object_id"] = scope_object_id

                if not self.dry_run:
                    existing_resource = Resource.objects.filter(uuid=uuid).first()

                    if existing_resource:
                        if self.update_existing:
                            with transaction.atomic():
                                Resource.objects.filter(uuid=uuid).update(**defaults)
                                # Update created date if provided (requires separate update)
                                if created:
                                    Resource.objects.filter(uuid=uuid).update(
                                        created=created
                                    )
                            self.stats["resources"]["updated"] += 1
                        else:
                            self.stats["resources"]["skipped"] += 1
                    else:
                        # Check if a resource with same scope was auto-created by signals
                        if scope_content_type and scope_object_id:
                            existing_by_scope = Resource.objects.filter(
                                content_type=scope_content_type,
                                object_id=scope_object_id,
                            ).first()
                            if existing_by_scope:
                                with transaction.atomic():
                                    Resource.objects.filter(
                                        pk=existing_by_scope.pk
                                    ).update(uuid=uuid, **defaults)
                                    if created:
                                        Resource.objects.filter(uuid=uuid).update(
                                            created=created
                                        )
                                self.stats["resources"]["updated"] += 1
                                continue

                        with transaction.atomic():
                            Resource.objects.create(uuid=uuid, **defaults)
                            # Update created date if provided (auto_now_add prevents setting during create)
                            if created:
                                Resource.objects.filter(uuid=uuid).update(
                                    created=created
                                )
                        self.stats["resources"]["created"] += 1
                else:
                    existing = Resource.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["resources"]["updated"] += 1
                        else:
                            self.stats["resources"]["skipped"] += 1
                    else:
                        self.stats["resources"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import resource {resource_data.get('uuid')}: {e}"
                    )
                )
                self.stats["resources"]["errors"] += 1

    def import_resource_plan_periods(self, periods_data):
        """Import resource plan period data."""

        self.stdout.write("Importing resource plan periods...")

        for period_data in periods_data:
            try:
                uuid = period_data.get("uuid")
                resource_uuid = period_data.get("resource_uuid")
                plan_uuid = period_data.get("plan_uuid")

                if not uuid or not resource_uuid or not plan_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping resource plan period without UUID, resource_uuid, or plan_uuid"
                        )
                    )
                    self.stats["resource_plan_periods"]["errors"] += 1
                    continue

                # Find resource
                resource = Resource.objects.filter(uuid=resource_uuid).first()
                if not resource:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping resource plan period {uuid}: resource {resource_uuid} not found"
                        )
                    )
                    self.stats["resource_plan_periods"]["errors"] += 1
                    continue

                # Find plan
                plan = Plan.objects.filter(uuid=plan_uuid).first()
                if not plan:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping resource plan period {uuid}: plan {plan_uuid} not found"
                        )
                    )
                    self.stats["resource_plan_periods"]["errors"] += 1
                    continue

                # Parse dates
                start = None
                if period_data.get("start"):
                    try:
                        start = datetime.fromisoformat(period_data["start"])
                        if timezone.is_naive(start):
                            start = timezone.make_aware(start)
                    except (ValueError, TypeError):
                        pass

                end = None
                if period_data.get("end"):
                    try:
                        end = datetime.fromisoformat(period_data["end"])
                        if timezone.is_naive(end):
                            end = timezone.make_aware(end)
                    except (ValueError, TypeError):
                        pass

                defaults = {
                    "resource": resource,
                    "plan": plan,
                    "start": start,
                    "end": end,
                }

                if not self.dry_run:
                    existing_period = ResourcePlanPeriod.objects.filter(
                        uuid=uuid
                    ).first()

                    if existing_period:
                        if self.update_existing:
                            with transaction.atomic():
                                ResourcePlanPeriod.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["resource_plan_periods"]["updated"] += 1
                        else:
                            self.stats["resource_plan_periods"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            ResourcePlanPeriod.objects.create(uuid=uuid, **defaults)
                        self.stats["resource_plan_periods"]["created"] += 1
                else:
                    existing = ResourcePlanPeriod.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["resource_plan_periods"]["updated"] += 1
                        else:
                            self.stats["resource_plan_periods"]["skipped"] += 1
                    else:
                        self.stats["resource_plan_periods"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.ERROR(
                        f"Failed to import resource plan period {period_data.get('uuid')}: {e}"
                    )
                )
                self.stats["resource_plan_periods"]["errors"] += 1

    def import_component_usages(self, usages_data):
        """Import component usage data."""
        self.stdout.write("Importing component usages...")

        # Pre-fetch lookup maps to avoid N+1 queries
        resource_map = {str(r.uuid): r for r in Resource.objects.all()}
        component_map = {str(c.uuid): c for c in OfferingComponent.objects.all()}
        plan_period_map = {str(pp.uuid): pp for pp in ResourcePlanPeriod.objects.all()}
        existing_usages = {str(cu.uuid): cu for cu in ComponentUsage.objects.all()}
        # Build duplicate check set: (resource_id, component_id, billing_period) for null plan_period
        duplicate_keys = set()
        for cu in existing_usages.values():
            if cu.plan_period_id is None:
                duplicate_keys.add((cu.resource_id, cu.component_id, cu.billing_period))

        for usage_data in usages_data:
            try:
                uuid = usage_data.get("uuid")
                resource_uuid = usage_data.get("resource_uuid")
                component_uuid = usage_data.get("component_uuid")

                if not uuid or not resource_uuid or not component_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping component usage without UUID, resource_uuid, or component_uuid"
                        )
                    )
                    self.stats["component_usages"]["errors"] += 1
                    continue

                # Find resource
                resource = resource_map.get(self._normalize_uuid(resource_uuid))
                if not resource:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping component usage {uuid}: resource {resource_uuid} not found"
                        )
                    )
                    self.stats["component_usages"]["errors"] += 1
                    continue

                # Find component
                component = component_map.get(self._normalize_uuid(component_uuid))
                if not component:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping component usage {uuid}: component {component_uuid} not found"
                        )
                    )
                    self.stats["component_usages"]["errors"] += 1
                    continue

                # Parse dates
                date = None
                if usage_data.get("date"):
                    try:
                        date = datetime.fromisoformat(usage_data["date"])
                        if timezone.is_naive(date):
                            date = timezone.make_aware(date)
                    except (ValueError, TypeError):
                        pass

                billing_period = None
                if usage_data.get("billing_period"):
                    try:
                        billing_period = datetime.fromisoformat(
                            usage_data["billing_period"]
                        ).date()
                    except (ValueError, TypeError):
                        pass

                # Find plan_period if provided
                plan_period = None
                plan_period_uuid = usage_data.get("plan_period")
                if plan_period_uuid:
                    plan_period = plan_period_map.get(
                        self._normalize_uuid(plan_period_uuid)
                    )
                    if not plan_period:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Plan period {plan_period_uuid} not found for component usage {uuid}"
                            )
                        )

                defaults = {
                    "resource": resource,
                    "component": component,
                    "usage": usage_data.get("usage", 0),
                    "date": date or timezone.now(),
                    "billing_period": billing_period or timezone.now().date(),
                    "plan_period": plan_period,
                    "missing_usage_policy": usage_data.get(
                        "missing_usage_policy",
                        # dumps produced before the policy field existed only
                        # carry the deprecated `recurring` boolean
                        MissingUsagePolicies.REUSE
                        if usage_data.get("recurring")
                        else MissingUsagePolicies.NONE,
                    ),
                    "description": usage_data.get("description", ""),
                    "backend_id": usage_data.get("backend_id", ""),
                }

                if not self.dry_run:
                    normalized_uuid = self._normalize_uuid(uuid)
                    existing_usage = existing_usages.get(normalized_uuid)

                    if existing_usage:
                        if self.update_existing:
                            with transaction.atomic():
                                ComponentUsage.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["component_usages"]["updated"] += 1
                        else:
                            self.stats["component_usages"]["skipped"] += 1
                    else:
                        # Check if a record with the same business key exists
                        # (unique constraint on resource, component, billing_period when plan_period is NULL)
                        biz_key = (
                            resource.id,
                            component.id,
                            billing_period or timezone.now().date(),
                        )
                        duplicate_exists = biz_key in duplicate_keys

                        if duplicate_exists:
                            if self.update_existing:
                                # Fall back to DB query to get the actual duplicate for update
                                duplicate_usage = ComponentUsage.objects.filter(
                                    resource=resource,
                                    component=component,
                                    billing_period=billing_period
                                    or timezone.now().date(),
                                    plan_period__isnull=True,
                                ).first()
                                if duplicate_usage:
                                    with transaction.atomic():
                                        ComponentUsage.objects.filter(
                                            pk=duplicate_usage.pk
                                        ).update(uuid=uuid, **defaults)
                                self.stats["component_usages"]["updated"] += 1
                            else:
                                self.stdout.write(
                                    self.style.WARNING(
                                        f"Skipping component usage {uuid}: duplicate exists"
                                    )
                                )
                                self.stats["component_usages"]["skipped"] += 1
                        else:
                            with transaction.atomic():
                                obj = ComponentUsage.objects.create(
                                    uuid=uuid, **defaults
                                )
                            existing_usages[normalized_uuid] = obj
                            if plan_period is None:
                                duplicate_keys.add(biz_key)
                            self.stats["component_usages"]["created"] += 1
                else:
                    existing = self._normalize_uuid(uuid) in existing_usages
                    if existing:
                        if self.update_existing:
                            self.stats["component_usages"]["updated"] += 1
                        else:
                            self.stats["component_usages"]["skipped"] += 1
                    else:
                        # Check for duplicate by business key
                        biz_key = (
                            resource.id,
                            component.id,
                            billing_period or timezone.now().date(),
                        )
                        duplicate_exists = biz_key in duplicate_keys

                        if duplicate_exists:
                            if self.update_existing:
                                self.stats["component_usages"]["updated"] += 1
                            else:
                                self.stats["component_usages"]["skipped"] += 1
                        else:
                            self.stats["component_usages"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import component usage {usage_data.get('uuid')}: {e}"
                    )
                )
                self.stats["component_usages"]["errors"] += 1

    def import_component_user_usages(self, user_usages_data):
        """Import component user usage data."""
        self.stdout.write("Importing component user usages...")

        for user_usage_data in user_usages_data:
            try:
                uuid = user_usage_data.get("uuid")
                component_usage_uuid = user_usage_data.get("component_usage_uuid")
                username = user_usage_data.get("username")

                if not uuid or not component_usage_uuid or not username:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping component user usage without UUID, component_usage_uuid, or username"
                        )
                    )
                    self.stats["component_user_usages"]["errors"] += 1
                    continue

                # Find component usage
                component_usage = ComponentUsage.objects.filter(
                    uuid=component_usage_uuid
                ).first()
                if not component_usage:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping component user usage {uuid}: component_usage {component_usage_uuid} not found"
                        )
                    )
                    self.stats["component_user_usages"]["errors"] += 1
                    continue

                # Find offering user if user_uuid provided
                offering_user = None
                user_uuid = user_usage_data.get("user_uuid")
                if user_uuid:
                    offering_user = OfferingUser.objects.filter(uuid=user_uuid).first()

                defaults = {
                    "component_usage": component_usage,
                    "username": username,
                    "usage": user_usage_data.get("usage", 0),
                    "user": offering_user,
                    "description": user_usage_data.get("description", ""),
                    "backend_id": user_usage_data.get("backend_id", ""),
                }

                if not self.dry_run:
                    existing_user_usage = ComponentUserUsage.objects.filter(
                        uuid=uuid
                    ).first()

                    if existing_user_usage:
                        if self.update_existing:
                            with transaction.atomic():
                                ComponentUserUsage.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["component_user_usages"]["updated"] += 1
                        else:
                            self.stats["component_user_usages"]["skipped"] += 1
                    else:
                        # Check for duplicate by unique constraint
                        duplicate = ComponentUserUsage.objects.filter(
                            username=username,
                            component_usage=component_usage,
                        ).first()

                        if duplicate:
                            if self.update_existing:
                                with transaction.atomic():
                                    ComponentUserUsage.objects.filter(
                                        pk=duplicate.pk
                                    ).update(uuid=uuid, **defaults)
                                self.stats["component_user_usages"]["updated"] += 1
                            else:
                                self.stdout.write(
                                    self.style.WARNING(
                                        f"Skipping component user usage {uuid}: duplicate exists with UUID {duplicate.uuid}"
                                    )
                                )
                                self.stats["component_user_usages"]["skipped"] += 1
                        else:
                            with transaction.atomic():
                                ComponentUserUsage.objects.create(uuid=uuid, **defaults)
                            self.stats["component_user_usages"]["created"] += 1
                else:
                    existing = ComponentUserUsage.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["component_user_usages"]["updated"] += 1
                        else:
                            self.stats["component_user_usages"]["skipped"] += 1
                    else:
                        duplicate_exists = ComponentUserUsage.objects.filter(
                            username=username,
                            component_usage=component_usage,
                        ).exists()

                        if duplicate_exists:
                            if self.update_existing:
                                self.stats["component_user_usages"]["updated"] += 1
                            else:
                                self.stats["component_user_usages"]["skipped"] += 1
                        else:
                            self.stats["component_user_usages"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import component user usage {user_usage_data.get('uuid')}: {e}"
                    )
                )
                self.stats["component_user_usages"]["errors"] += 1

    def import_invoices(self, invoices_data):
        """Import invoice data."""
        self.stdout.write("Importing invoices...")

        for invoice_data in invoices_data:
            try:
                uuid = invoice_data.get("uuid")
                customer_uuid = invoice_data.get("customer_uuid")
                month = invoice_data.get("month")
                year = invoice_data.get("year")

                if not uuid or not customer_uuid or not month or not year:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping invoice without UUID, customer_uuid, month, or year"
                        )
                    )
                    self.stats["invoices"]["errors"] += 1
                    continue

                # Find customer
                customer = Customer.objects.filter(uuid=customer_uuid).first()
                if not customer:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping invoice {uuid}: customer {customer_uuid} not found"
                        )
                    )
                    self.stats["invoices"]["errors"] += 1
                    continue

                # Parse invoice_date
                invoice_date = None
                if invoice_data.get("invoice_date"):
                    try:
                        invoice_date = datetime.fromisoformat(
                            invoice_data["invoice_date"]
                        ).date()
                    except (ValueError, TypeError):
                        pass

                # Parse created date
                created = None
                if invoice_data.get("created"):
                    try:
                        created = datetime.fromisoformat(invoice_data["created"]).date()
                    except (ValueError, TypeError):
                        pass

                defaults = {
                    "customer": customer,
                    "month": month,
                    "year": year,
                    "state": invoice_data.get("state", Invoice.States.PENDING),
                    "total_cost": invoice_data.get("total_cost", 0),
                    "total_price": invoice_data.get("total_price", 0),
                    "tax_percent": invoice_data.get("tax_percent", 0),
                    "invoice_date": invoice_date,
                    "created": created,
                }

                if not self.dry_run:
                    existing_invoice = Invoice.objects.filter(uuid=uuid).first()

                    if existing_invoice:
                        if self.update_existing:
                            with transaction.atomic():
                                Invoice.objects.filter(uuid=uuid).update(**defaults)
                            self.stats["invoices"]["updated"] += 1
                        else:
                            self.stats["invoices"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            Invoice.objects.create(uuid=uuid, **defaults)
                        self.stats["invoices"]["created"] += 1
                else:
                    existing = Invoice.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["invoices"]["updated"] += 1
                        else:
                            self.stats["invoices"]["skipped"] += 1
                    else:
                        self.stats["invoices"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import invoice {invoice_data.get('uuid')}: {e}"
                    )
                )
                self.stats["invoices"]["errors"] += 1

    def _derive_plan_component(self, item_data, resource, plan_component_by_type):
        """The plan component billing would have set on a charge or discount line.

        A preset cannot name it by id, which differs per database, but each
        line carries its resource and component type: the line's own
        `plan_uuid` when it records one, the resource's plan otherwise.
        Without it the volume discount pass skips the line, so an open
        invoice built from preset data never gets its estimate.
        """
        details = item_data.get("details") or {}
        component_type = details.get("offering_component_type")
        if not component_type or details.get("is_compensation"):
            return None
        plan_uuid = details.get("plan_uuid")
        if not plan_uuid and resource is not None and resource.plan_id:
            plan_uuid = str(resource.plan.uuid)
        if not plan_uuid:
            return None
        return plan_component_by_type.get(
            (self._normalize_uuid(plan_uuid), component_type)
        )

    def import_invoice_items(self, invoice_items_data):
        """Import invoice item data."""
        self.stdout.write("Importing invoice items...")

        # Pre-fetch lookup maps to avoid N+1 queries
        invoice_map = {str(i.uuid): i for i in Invoice.objects.all()}
        # With the plan: a charge line without its own plan_uuid takes the
        # resource's (see `_derive_plan_component`).
        resource_map = {str(r.uuid): r for r in Resource.objects.select_related("plan")}
        project_map = {str(p.uuid): p for p in Project.objects.all()}
        plan_component_map = {pc.id: pc for pc in PlanComponent.objects.all()}
        plan_component_by_type = {
            (str(pc.plan.uuid), pc.component.type): pc
            for pc in PlanComponent.objects.select_related("plan", "component")
            if pc.component
        }
        existing_items = {str(ii.uuid): ii for ii in InvoiceItem.objects.all()}

        for item_data in invoice_items_data:
            try:
                uuid = item_data.get("uuid")
                invoice_uuid = item_data.get("invoice_uuid")

                if not uuid or not invoice_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping invoice item without UUID or invoice_uuid"
                        )
                    )
                    self.stats["invoice_items"]["errors"] += 1
                    continue

                # Find invoice
                invoice = invoice_map.get(self._normalize_uuid(invoice_uuid))
                if not invoice:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping invoice item {uuid}: invoice {invoice_uuid} not found"
                        )
                    )
                    self.stats["invoice_items"]["errors"] += 1
                    continue

                # Find resource (optional)
                resource = None
                resource_uuid = item_data.get("resource_uuid")
                if resource_uuid:
                    resource = resource_map.get(self._normalize_uuid(resource_uuid))

                # Find project (optional)
                project = None
                project_uuid = item_data.get("project_uuid")
                if project_uuid:
                    project = project_map.get(self._normalize_uuid(project_uuid))

                # Parse dates
                start = None
                if item_data.get("start"):
                    try:
                        start = datetime.fromisoformat(item_data["start"])
                        if timezone.is_naive(start):
                            start = timezone.make_aware(start)
                    except (ValueError, TypeError):
                        pass

                end = None
                if item_data.get("end"):
                    try:
                        end = datetime.fromisoformat(item_data["end"])
                        if timezone.is_naive(end):
                            end = timezone.make_aware(end)
                    except (ValueError, TypeError):
                        pass

                # Find plan component (optional)
                plan_component = None
                plan_component_id = item_data.get("plan_component")
                if plan_component_id:
                    plan_component = plan_component_map.get(plan_component_id)
                elif not item_data.get("credit_uuid"):
                    plan_component = self._derive_plan_component(
                        item_data, resource, plan_component_by_type
                    )

                # Parse backend_uuid
                backend_uuid = None
                if item_data.get("backend_uuid"):
                    try:
                        backend_uuid = UUID(item_data["backend_uuid"])
                    except (ValueError, TypeError):
                        pass

                # Find optional credit FK (set on credit-compensation rows;
                # null on regular charges and manual cost adjustments).
                credit = None
                credit_uuid = item_data.get("credit_uuid")
                if credit_uuid:
                    credit = CustomerCredit.objects.filter(
                        uuid=self._normalize_uuid(credit_uuid)
                    ).first()

                defaults = {
                    "invoice": invoice,
                    "resource": resource,
                    "project": project,
                    "name": item_data.get("name", ""),
                    "quantity": item_data.get("quantity", 0),
                    "measured_unit": item_data.get("measured_unit", ""),
                    "unit_price": item_data.get("unit_price", 0),
                    "article_code": item_data.get("article_code", ""),
                    "backend_uuid": backend_uuid,
                    "details": item_data.get("details", {}),
                    "plan_component": plan_component,
                    "credit": credit,
                }

                # Only set unit/start/end if provided, otherwise let model use defaults
                if item_data.get("unit"):
                    defaults["unit"] = item_data["unit"]
                if start is not None:
                    defaults["start"] = start
                if end is not None:
                    defaults["end"] = end

                if not self.dry_run:
                    normalized_uuid = self._normalize_uuid(uuid)
                    existing_item = existing_items.get(normalized_uuid)

                    if existing_item:
                        if self.update_existing:
                            with transaction.atomic():
                                InvoiceItem.objects.filter(uuid=uuid).update(**defaults)
                            self.stats["invoice_items"]["updated"] += 1
                        else:
                            self.stats["invoice_items"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            obj = InvoiceItem.objects.create(uuid=uuid, **defaults)
                        existing_items[normalized_uuid] = obj
                        self.stats["invoice_items"]["created"] += 1
                else:
                    existing = self._normalize_uuid(uuid) in existing_items
                    if existing:
                        if self.update_existing:
                            self.stats["invoice_items"]["updated"] += 1
                        else:
                            self.stats["invoice_items"]["skipped"] += 1
                    else:
                        self.stats["invoice_items"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import invoice item {item_data.get('uuid')}: {e}"
                    )
                )
                self.stats["invoice_items"]["errors"] += 1

    def import_orders(self, orders_data):
        """Import order data."""
        self.stdout.write("Importing orders...")

        # Pre-fetch lookup maps to avoid N+1 queries
        project_map = {str(p.uuid): p for p in Project.objects.all()}
        resource_map = {str(r.uuid): r for r in Resource.objects.all()}
        offering_map = {str(o.uuid): o for o in Offering.objects.all()}
        user_map = {str(u.uuid): u for u in User.all_objects.all()}
        plan_map = {str(p.uuid): p for p in Plan.objects.all()}
        existing_orders = {str(o.uuid): o for o in Order.objects.all()}

        for order_data in orders_data:
            try:
                uuid = order_data.get("uuid")
                project_uuid = order_data.get("project_uuid")
                resource_uuid = order_data.get("resource_uuid")
                created_by_uuid = order_data.get("created_by_uuid")
                offering_uuid = order_data.get("offering_uuid")

                if (
                    not uuid
                    or not project_uuid
                    or not resource_uuid
                    or not offering_uuid
                ):
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping order without UUID, project_uuid, resource_uuid, or offering_uuid"
                        )
                    )
                    self.stats["orders"]["errors"] += 1
                    continue

                # Find project
                project = project_map.get(self._normalize_uuid(project_uuid))
                if not project:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping order {uuid}: project {project_uuid} not found"
                        )
                    )
                    self.stats["orders"]["errors"] += 1
                    continue

                # Find resource
                resource = resource_map.get(self._normalize_uuid(resource_uuid))
                if not resource:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping order {uuid}: resource {resource_uuid} not found"
                        )
                    )
                    self.stats["orders"]["errors"] += 1
                    continue

                # Find offering
                offering = offering_map.get(self._normalize_uuid(offering_uuid))
                if not offering:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping order {uuid}: offering {offering_uuid} not found"
                        )
                    )
                    self.stats["orders"]["errors"] += 1
                    continue

                # Find created_by user (empty once the user is deleted)
                created_by = None
                if created_by_uuid:
                    created_by = user_map.get(self._normalize_uuid(created_by_uuid))
                    if not created_by:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping order {uuid}: user {created_by_uuid} not found"
                            )
                        )
                        self.stats["orders"]["errors"] += 1
                        continue

                # Find plan (optional)
                plan = None
                plan_uuid = order_data.get("plan_uuid")
                if plan_uuid:
                    plan = plan_map.get(self._normalize_uuid(plan_uuid))

                # Find old_plan (optional)
                old_plan = None
                old_plan_uuid = order_data.get("old_plan_uuid")
                if old_plan_uuid:
                    old_plan = plan_map.get(self._normalize_uuid(old_plan_uuid))

                # Find consumer_reviewed_by (optional)
                consumer_reviewed_by = None
                consumer_reviewed_by_uuid = order_data.get("consumer_reviewed_by_uuid")
                if consumer_reviewed_by_uuid:
                    consumer_reviewed_by = user_map.get(
                        self._normalize_uuid(consumer_reviewed_by_uuid)
                    )

                # Find provider_reviewed_by (optional)
                provider_reviewed_by = None
                provider_reviewed_by_uuid = order_data.get("provider_reviewed_by_uuid")
                if provider_reviewed_by_uuid:
                    provider_reviewed_by = user_map.get(
                        self._normalize_uuid(provider_reviewed_by_uuid)
                    )

                # Parse datetime fields
                consumer_reviewed_at = None
                if order_data.get("consumer_reviewed_at"):
                    try:
                        consumer_reviewed_at = datetime.fromisoformat(
                            order_data["consumer_reviewed_at"]
                        )
                        if timezone.is_naive(consumer_reviewed_at):
                            consumer_reviewed_at = timezone.make_aware(
                                consumer_reviewed_at
                            )
                    except (ValueError, TypeError):
                        pass

                provider_reviewed_at = None
                if order_data.get("provider_reviewed_at"):
                    try:
                        provider_reviewed_at = datetime.fromisoformat(
                            order_data["provider_reviewed_at"]
                        )
                        if timezone.is_naive(provider_reviewed_at):
                            provider_reviewed_at = timezone.make_aware(
                                provider_reviewed_at
                            )
                    except (ValueError, TypeError):
                        pass

                completed_at = None
                if order_data.get("completed_at"):
                    try:
                        completed_at = datetime.fromisoformat(
                            order_data["completed_at"]
                        )
                        if timezone.is_naive(completed_at):
                            completed_at = timezone.make_aware(completed_at)
                    except (ValueError, TypeError):
                        pass

                # Parse created timestamp (for user actions detection)
                created = None
                if order_data.get("created"):
                    try:
                        created = datetime.fromisoformat(order_data["created"])
                        if timezone.is_naive(created):
                            created = timezone.make_aware(created)
                    except (ValueError, TypeError):
                        pass

                # Parse cost (Decimal field)
                cost = None
                if order_data.get("cost"):
                    try:
                        cost = Decimal(order_data["cost"])
                    except (ValueError, TypeError, InvalidOperation):
                        pass

                defaults = {
                    "type": order_data.get("type", 1),
                    "state": order_data.get("state", 1),
                    "project": project,
                    "resource": resource,
                    "offering": offering,
                    "plan": plan,
                    "old_plan": old_plan,
                    "created_by": created_by,
                    "consumer_reviewed_by": consumer_reviewed_by,
                    "provider_reviewed_by": provider_reviewed_by,
                    "output": order_data.get("output", ""),
                    "callback_url": order_data.get("callback_url", ""),
                    "termination_comment": order_data.get("termination_comment", ""),
                    "request_comment": order_data.get("request_comment", ""),
                    "consumer_rejection_comment": order_data.get(
                        "consumer_rejection_comment", ""
                    ),
                    "provider_rejection_comment": order_data.get(
                        "provider_rejection_comment", ""
                    ),
                    "error_message": order_data.get("error_message", ""),
                    "attributes": order_data.get("attributes", {}),
                    "limits": order_data.get("limits", {}),
                    "cost": cost,
                    "consumer_reviewed_at": consumer_reviewed_at,
                    "provider_reviewed_at": provider_reviewed_at,
                    "completed_at": completed_at,
                    "backend_id": order_data.get("backend_id", ""),
                }
                # Left out when the file has none: Order.save() stamps it then.
                if order_data.get("approved_at"):
                    defaults["approved_at"] = self._parse_datetime(
                        order_data["approved_at"]
                    )

                if not self.dry_run:
                    normalized_uuid = self._normalize_uuid(uuid)
                    existing_order = existing_orders.get(normalized_uuid)

                    if existing_order:
                        if self.update_existing:
                            with transaction.atomic():
                                Order.objects.filter(uuid=uuid).update(**defaults)
                                # Update created timestamp if provided
                                if created:
                                    Order.objects.filter(uuid=uuid).update(
                                        created=created
                                    )
                            self.stats["orders"]["updated"] += 1
                        else:
                            self.stats["orders"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            order = Order.objects.create(uuid=uuid, **defaults)
                            # Update created timestamp if provided
                            if created:
                                Order.objects.filter(pk=order.pk).update(
                                    created=created
                                )
                        existing_orders[normalized_uuid] = order
                        self.stats["orders"]["created"] += 1
                else:
                    existing = self._normalize_uuid(uuid) in existing_orders
                    if existing:
                        if self.update_existing:
                            self.stats["orders"]["updated"] += 1
                        else:
                            self.stats["orders"]["skipped"] += 1
                    else:
                        self.stats["orders"]["created"] += 1

            except Exception as e:
                import traceback

                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import order {order_data.get('uuid')}: {e}"
                    )
                )
                self.stdout.write(self.style.WARNING(traceback.format_exc()))
                self.stats["orders"]["errors"] += 1

    def import_offering_users(self, offering_users_data):
        """Import offering user data."""
        self.stdout.write("Importing offering users...")

        # Pre-fetch lookup maps to avoid N+1 queries
        offering_map = {str(o.uuid): o for o in Offering.objects.all()}
        user_map = {str(u.uuid): u for u in User.all_objects.all()}
        existing_map = {str(ou.uuid): ou for ou in OfferingUser.objects.all()}

        for offering_user_data in offering_users_data:
            try:
                uuid = offering_user_data.get("uuid")
                offering_uuid = offering_user_data.get("offering_uuid")
                user_uuid = offering_user_data.get("user_uuid")

                if not uuid or not offering_uuid or not user_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping offering user without UUID, offering_uuid, or user_uuid"
                        )
                    )
                    self.stats["offering_users"]["errors"] += 1
                    continue

                # Find offering
                offering = offering_map.get(self._normalize_uuid(offering_uuid))
                if not offering:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping offering user {uuid}: offering {offering_uuid} not found"
                        )
                    )
                    self.stats["offering_users"]["errors"] += 1
                    continue

                # Find user
                user = user_map.get(self._normalize_uuid(user_uuid))
                if not user:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping offering user {uuid}: user {user_uuid} not found"
                        )
                    )
                    self.stats["offering_users"]["errors"] += 1
                    continue

                defaults = {
                    "offering": offering,
                    "user": user,
                    "username": offering_user_data.get("username", ""),
                    "is_restricted": offering_user_data.get("is_restricted", False),
                    "state": offering_user_data.get("state", 1),
                    "backend_metadata": offering_user_data.get("backend_metadata", {}),
                    "service_provider_comment": offering_user_data.get(
                        "service_provider_comment", ""
                    ),
                    "service_provider_comment_url": offering_user_data.get(
                        "service_provider_comment_url", ""
                    ),
                }

                if not self.dry_run:
                    normalized_uuid = self._normalize_uuid(uuid)
                    existing_offering_user = existing_map.get(normalized_uuid)

                    if existing_offering_user:
                        if self.update_existing:
                            with transaction.atomic():
                                OfferingUser.objects.filter(uuid=uuid).update(
                                    **_without_delegated(
                                        defaults, existing_offering_user
                                    )
                                )
                            self.stats["offering_users"]["updated"] += 1
                        else:
                            self.stats["offering_users"]["skipped"] += 1
                    else:
                        # Check if an OfferingUser with the same (offering, user) already exists
                        existing_by_pair = OfferingUser.objects.filter(
                            offering=offering, user=user
                        ).first()
                        if existing_by_pair:
                            if self.update_existing:
                                with transaction.atomic():
                                    OfferingUser.objects.filter(
                                        pk=existing_by_pair.pk
                                    ).update(
                                        **_without_delegated(defaults, existing_by_pair)
                                    )
                                self.stats["offering_users"]["updated"] += 1
                            else:
                                self.stats["offering_users"]["skipped"] += 1
                        else:
                            with transaction.atomic():
                                obj = OfferingUser.objects.create(
                                    uuid=UUID(uuid), **defaults
                                )
                            existing_map[normalized_uuid] = obj
                            self.stats["offering_users"]["created"] += 1
                else:
                    existing = self._normalize_uuid(uuid) in existing_map
                    if existing:
                        if self.update_existing:
                            self.stats["offering_users"]["updated"] += 1
                        else:
                            self.stats["offering_users"]["skipped"] += 1
                    else:
                        self.stats["offering_users"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import offering user {offering_user_data.get('uuid')}: {e}"
                    )
                )
                self.stats["offering_users"]["errors"] += 1

    def import_robot_accounts(self, robot_accounts_data):
        """Import robot account data."""
        self.stdout.write("Importing robot accounts...")

        # Pre-fetch lookup maps to avoid N+1 queries
        resource_map = {str(r.uuid): r for r in Resource.objects.all()}
        user_map = {str(u.uuid): u for u in User.all_objects.all()}
        existing_map = {str(ra.uuid): ra for ra in RobotAccount.objects.all()}

        for robot_account_data in robot_accounts_data:
            try:
                uuid = robot_account_data.get("uuid")
                resource_uuid = robot_account_data.get("resource_uuid")

                if not uuid or not resource_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping robot account without UUID or resource_uuid"
                        )
                    )
                    self.stats["robot_accounts"]["errors"] += 1
                    continue

                # Find resource
                resource = resource_map.get(self._normalize_uuid(resource_uuid))
                if not resource:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping robot account {uuid}: resource {resource_uuid} not found"
                        )
                    )
                    self.stats["robot_accounts"]["errors"] += 1
                    continue

                defaults = {
                    "resource": resource,
                    "username": robot_account_data.get("username", ""),
                    "description": robot_account_data.get("description", ""),
                    "type": robot_account_data.get("type", ""),
                    "keys": robot_account_data.get("keys", []),
                    "state": robot_account_data.get(
                        "state", RobotAccountStates.REQUESTED
                    ),
                    "backend_metadata": robot_account_data.get("backend_metadata", {}),
                    "backend_id": robot_account_data.get("backend_id", ""),
                }

                responsible_user_uuid = robot_account_data.get("responsible_user_uuid")
                if responsible_user_uuid:
                    defaults["responsible_user"] = user_map.get(
                        self._normalize_uuid(responsible_user_uuid)
                    )

                users = [
                    user_map[self._normalize_uuid(user_uuid)]
                    for user_uuid in robot_account_data.get("user_uuids", [])
                    if self._normalize_uuid(user_uuid) in user_map
                ]

                if not self.dry_run:
                    normalized_uuid = self._normalize_uuid(uuid)
                    existing_robot_account = existing_map.get(normalized_uuid)

                    if existing_robot_account:
                        if self.update_existing:
                            with transaction.atomic():
                                RobotAccount.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                                existing_robot_account.users.set(users)
                            self.stats["robot_accounts"]["updated"] += 1
                        else:
                            self.stats["robot_accounts"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            obj = RobotAccount.objects.create(
                                uuid=UUID(uuid), **defaults
                            )
                            obj.users.set(users)
                        existing_map[normalized_uuid] = obj
                        self.stats["robot_accounts"]["created"] += 1
                else:
                    existing = self._normalize_uuid(uuid) in existing_map
                    if existing:
                        if self.update_existing:
                            self.stats["robot_accounts"]["updated"] += 1
                        else:
                            self.stats["robot_accounts"]["skipped"] += 1
                    else:
                        self.stats["robot_accounts"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import robot account {robot_account_data.get('uuid')}: {e}"
                    )
                )
                self.stats["robot_accounts"]["errors"] += 1

    def import_offering_user_groups(self, offering_user_groups_data):
        """Import offering user group data.

        OfferingUserGroup has no UUID field, so groups are matched by the
        natural key (offering, backend_metadata.gid).
        """
        self.stdout.write("Importing offering user groups...")

        # Pre-fetch lookup maps to avoid N+1 queries
        offering_map = {str(o.uuid): o for o in Offering.objects.all()}
        project_map = {str(p.uuid): p for p in Project.objects.all()}

        for group_data in offering_user_groups_data:
            try:
                offering_uuid = group_data.get("offering_uuid")
                backend_metadata = group_data.get("backend_metadata", {})
                gid = backend_metadata.get("gid")

                if not offering_uuid or gid is None:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping offering user group without offering_uuid or backend_metadata.gid"
                        )
                    )
                    self.stats["offering_user_groups"]["errors"] += 1
                    continue

                # Find offering
                offering = offering_map.get(self._normalize_uuid(offering_uuid))
                if not offering:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping offering user group with gid {gid}: offering {offering_uuid} not found"
                        )
                    )
                    self.stats["offering_user_groups"]["errors"] += 1
                    continue

                projects = [
                    project_map[self._normalize_uuid(project_uuid)]
                    for project_uuid in group_data.get("project_uuids", [])
                    if self._normalize_uuid(project_uuid) in project_map
                ]

                existing_group = OfferingUserGroup.objects.filter(
                    offering=offering, backend_metadata__gid=gid
                ).first()

                if not self.dry_run:
                    if existing_group:
                        if self.update_existing:
                            with transaction.atomic():
                                existing_group.backend_metadata = backend_metadata
                                existing_group.save(update_fields=["backend_metadata"])
                                existing_group.projects.set(projects)
                            self.stats["offering_user_groups"]["updated"] += 1
                        else:
                            self.stats["offering_user_groups"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            group = OfferingUserGroup.objects.create(
                                offering=offering, backend_metadata=backend_metadata
                            )
                            group.projects.set(projects)
                        self.stats["offering_user_groups"]["created"] += 1
                else:
                    if existing_group:
                        if self.update_existing:
                            self.stats["offering_user_groups"]["updated"] += 1
                        else:
                            self.stats["offering_user_groups"]["skipped"] += 1
                    else:
                        self.stats["offering_user_groups"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import offering user group for offering {group_data.get('offering_uuid')}: {e}"
                    )
                )
                self.stats["offering_user_groups"]["errors"] += 1

    def import_checklists(self, checklists_data):
        """Import checklist data."""
        self.stdout.write("Importing checklists...")

        for checklist_data in checklists_data:
            try:
                uuid = checklist_data.get("uuid")
                name = checklist_data.get("name")

                if not uuid or not name:
                    self.stdout.write(
                        self.style.WARNING("Skipping checklist without UUID or name")
                    )
                    self.stats["checklists"]["errors"] += 1
                    continue

                # Parse dates
                created = None
                if checklist_data.get("created"):
                    try:
                        created = datetime.fromisoformat(checklist_data["created"])
                        if timezone.is_naive(created):
                            created = timezone.make_aware(created)
                    except (ValueError, TypeError):
                        pass

                modified = None
                if checklist_data.get("modified"):
                    try:
                        modified = datetime.fromisoformat(checklist_data["modified"])
                        if timezone.is_naive(modified):
                            modified = timezone.make_aware(modified)
                    except (ValueError, TypeError):
                        pass

                defaults = {
                    "name": name,
                    "description": checklist_data.get("description", ""),
                    "checklist_type": checklist_data.get(
                        "checklist_type", ChecklistTypes.PROJECT_COMPLIANCE
                    ),
                }
                # An export from before organisations owned forms has no key:
                # an existing form keeps its organisation then.
                if "organization_uuid" in checklist_data:
                    organization_uuid = checklist_data["organization_uuid"]
                    organization = (
                        Customer.objects.filter(uuid=organization_uuid).first()
                        if organization_uuid
                        else None
                    )
                    if organization_uuid and organization is None:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping checklist {uuid}: organization "
                                f"{organization_uuid} not found"
                            )
                        )
                        self.stats["checklists"]["errors"] += 1
                        continue
                    defaults["organization"] = organization

                if not self.dry_run:
                    existing_checklist = Checklist.objects.filter(uuid=uuid).first()

                    if existing_checklist:
                        if self.update_existing:
                            with transaction.atomic():
                                Checklist.objects.filter(uuid=uuid).update(**defaults)
                            self.stats["checklists"]["updated"] += 1
                        else:
                            self.stats["checklists"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            checklist = Checklist.objects.create(
                                uuid=UUID(uuid), **defaults
                            )
                            # Set timestamps after creation
                            if created:
                                checklist.created = created
                            if modified:
                                checklist.modified = modified
                            if created or modified:
                                checklist.save()
                        self.stats["checklists"]["created"] += 1
                else:
                    existing = Checklist.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["checklists"]["updated"] += 1
                        else:
                            self.stats["checklists"]["skipped"] += 1
                    else:
                        self.stats["checklists"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import checklist {checklist_data.get('uuid')}: {e}"
                    )
                )
                self.stats["checklists"]["errors"] += 1

    def import_call_owned_forms(self, owned_forms_data):
        """Give calls their own forms. A call owns only a form of its own
        organisation, and a form has one owning call."""
        self.stdout.write("Importing call owned forms...")
        stats = self.stats["call_owned_forms"]

        for owned_data in owned_forms_data:
            call_uuid = owned_data.get("call_uuid")
            checklist_uuid = owned_data.get("checklist_uuid")
            call = Call.objects.filter(uuid=call_uuid).first() if call_uuid else None
            checklist = (
                Checklist.objects.filter(uuid=checklist_uuid).first()
                if checklist_uuid
                else None
            )
            if self.dry_run and (call is None or checklist is None):
                # Made earlier in this run, which a dry run does not keep.
                stats["created"] += 1
                continue
            if call is None or checklist is None:
                self.stdout.write(
                    self.style.WARNING(
                        f"Skipping owned form {checklist_uuid}: call {call_uuid} "
                        "or checklist not found"
                    )
                )
                stats["errors"] += 1
                continue
            if checklist.organization_id != call.manager.customer_id:
                self.stdout.write(
                    self.style.WARNING(
                        f"Skipping owned form {checklist_uuid}: it is not of the "
                        f"organization of call {call_uuid}"
                    )
                )
                stats["errors"] += 1
                continue

            existing = CallOwnedForm.objects.filter(checklist=checklist).first()
            if existing is None:
                CallOwnedForm.objects.create(call=call, checklist=checklist)
                stats["created"] += 1
            elif existing.call_id == call.pk:
                stats["skipped"] += 1
            elif self.update_existing:
                existing.call = call
                existing.save(update_fields=["call"])
                stats["updated"] += 1
            else:
                stats["skipped"] += 1

    def import_questions(self, questions_data):
        """Import question data."""
        self.stdout.write("Importing questions...")
        in_sections = []
        required_when = []
        sums = []
        prefills = []

        for question_data in questions_data:
            try:
                uuid = question_data.get("uuid")
                checklist_uuid = question_data.get("checklist_uuid")

                if not uuid or not checklist_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping question without UUID or checklist_uuid"
                        )
                    )
                    self.stats["questions"]["errors"] += 1
                    continue

                # Find checklist
                checklist = Checklist.objects.filter(uuid=checklist_uuid).first()
                if not checklist:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping question {uuid}: checklist {checklist_uuid} not found"
                        )
                    )
                    self.stats["questions"]["errors"] += 1
                    continue

                defaults = {
                    "checklist": checklist,
                    "description": question_data.get("description", ""),
                    "order": question_data.get("order", 0),
                    "required": question_data.get("required", False),
                    "question_type": question_data.get(
                        "question_type", QuestionTypes.BOOLEAN
                    ),
                    "min_value": question_data.get("min_value"),
                    "max_value": question_data.get("max_value"),
                    "dependency_logic_operator": question_data.get(
                        "dependency_logic_operator", DependencyLogicOperators.AND
                    ),
                    "always_requires_review": question_data.get(
                        "requires_review", False
                    ),
                    "max_files_count": question_data.get("max_files"),
                    "max_pdf_pages": question_data.get("max_pdf_pages"),
                    "allowed_file_types": question_data.get("allowed_file_types") or [],
                    "allowed_mime_types": question_data.get("allowed_mime_types") or [],
                    "max_file_size_mb": question_data.get("max_file_size_mb"),
                    "min_files_count": question_data.get("min_files"),
                    "min_selections": question_data.get("min_selections"),
                    "max_selections": question_data.get("max_selections"),
                    "parent": Question.objects.filter(
                        uuid=question_data["parent_uuid"]
                    ).first()
                    if question_data.get("parent_uuid")
                    else None,
                    "min_items": question_data.get("min_items"),
                    "max_items": question_data.get("max_items"),
                    "column_totals": question_data.get("column_totals") or [],
                    "unique_columns": question_data.get("unique_columns") or [],
                    # Set once every question exists, see below.
                    "section": None,
                }
                # A file written before these settings were exported leaves them
                # out: an update keeps those stored, a new question takes the
                # model's defaults.
                defaults.update(
                    {
                        name: question_data[name]
                        for name in QUESTION_SETTINGS
                        if name in question_data
                    }
                )

                if not self.dry_run:
                    existing_question = Question.objects.filter(uuid=uuid).first()
                    if question_data.get("section_uuid") and (
                        self.update_existing or not existing_question
                    ):
                        in_sections.append(question_data)
                    if "required_when_question_uuid" in question_data and (
                        self.update_existing or not existing_question
                    ):
                        required_when.append(question_data)
                    if "sum_of_uuids" in question_data and (
                        self.update_existing or not existing_question
                    ):
                        sums.append(question_data)
                    if "prefill_from_uuid" in question_data and (
                        self.update_existing or not existing_question
                    ):
                        prefills.append(question_data)

                    if existing_question:
                        if self.update_existing:
                            with transaction.atomic():
                                Question.objects.filter(uuid=uuid).update(**defaults)
                            self.stats["questions"]["updated"] += 1
                        else:
                            self.stats["questions"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            Question.objects.create(uuid=UUID(uuid), **defaults)
                        self.stats["questions"]["created"] += 1
                else:
                    existing = Question.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["questions"]["updated"] += 1
                        else:
                            self.stats["questions"]["skipped"] += 1
                    else:
                        self.stats["questions"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import question {question_data.get('uuid')}: {e}"
                    )
                )
                self.stats["questions"]["errors"] += 1

        self._place_in_sections(in_sections)
        self._set_required_when(required_when)
        self._set_sum_of(sums)
        self._set_prefill_from(prefills)

    def _set_prefill_from(self, questions_data):
        """Set the question of another form each imported question starts
        from, which the file may list later. Whether the call's steps can read
        it is for the call's checks: the calls are imported after the forms."""
        for question_data in questions_data:
            uuid = question_data["uuid"]
            source_uuid = question_data["prefill_from_uuid"]
            try:
                question = Question.objects.filter(uuid=uuid).first()
                if not question:
                    continue  # Its import failed and is reported.
                source = None
                if source_uuid:
                    source = Question.objects.filter(uuid=source_uuid).first()
                    if not source:
                        raise ValueError(f"question {source_uuid} not found")
                    validate_prefill_from(
                        {"prefill_from": source}, question, check_steps=False
                    )
                    error = hidden_answers.prefill_error(question, source)
                    if error:
                        raise ValueError(error)
                Question.objects.filter(pk=question.pk).update(prefill_from=source)
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Question {uuid} is left without its pre-fill: {e}"
                    )
                )
                self.stats["questions"]["errors"] += 1

    def _set_sum_of(self, questions_data):
        """Set the questions each imported sum adds up, which the file may
        list later. A file written before sums were exported names none, and
        leaves those stored. No stored answer is worked out again."""
        for question_data in questions_data:
            uuid = question_data["uuid"]
            try:
                question = Question.objects.filter(uuid=uuid).first()
                if not question:
                    continue  # Its import failed and is reported.
                wanted = question_data.get("sum_of_uuids") or []
                inputs = list(
                    Question.objects.filter(
                        uuid__in=wanted, checklist_id=question.checklist_id
                    )
                )
                if len(inputs) != len(set(wanted)):
                    raise ValueError("an input is not a question of its checklist")
                if inputs:
                    error = sum_of_error(
                        question,
                        inputs,
                        question.question_type,
                        question.parent,
                        question.checklist,
                        question.required
                        or question.required_when_question_id is not None,
                    ) or hidden_answers.sum_error(question, inputs)
                    if error:
                        raise ValueError(error)
                question.sum_of.set(inputs)
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(f"Question {uuid} is left without its sum: {e}")
                )
                self.stats["questions"]["errors"] += 1

    def _set_required_when(self, questions_data):
        """Set the condition under which each imported question is required,
        which may name a question the file lists later. A file written before
        such conditions were exported names none, and leaves those stored."""
        for question_data in questions_data:
            uuid = question_data["uuid"]
            other_uuid = question_data["required_when_question_uuid"]
            try:
                question = Question.objects.filter(uuid=uuid).first()
                if not question:
                    continue  # Its import failed and is reported.
                other, operator, value = None, "", []
                if other_uuid:
                    operator = question_data.get("required_when_operator") or ""
                    if operator != ConditionOperators.NOT_EMPTY:
                        value = question_data.get("required_when_value")
                    other = Question.objects.filter(
                        uuid=other_uuid, checklist_id=question.checklist_id
                    ).first()
                    if not other:
                        raise ValueError(
                            f"{other_uuid} is not a question of its checklist"
                        )
                    # The checks the API runs, as for a dependency.
                    error = (
                        "it is always required"
                        if question.required
                        else "it takes no answer"
                        if question.is_display_only
                        else required_when_error(question, other, operator, value)
                    )
                    if error:
                        raise ValueError(error)
                Question.objects.filter(pk=question.pk).update(
                    required_when_question=other,
                    required_when_operator=operator,
                    required_when_value=value,
                )
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Question {uuid} is left without the condition that "
                        f"makes it required: {e}"
                    )
                )
                self.stats["questions"]["errors"] += 1

    def _place_in_sections(self, questions_data):
        """Set the section of each imported question, which the file may list
        before the section."""
        for question_data in questions_data:
            uuid, section_uuid = question_data["uuid"], question_data["section_uuid"]
            try:
                question = Question.objects.filter(uuid=uuid).first()
                if not question:
                    continue  # Its import failed and is reported.
                section = Question.objects.filter(
                    uuid=section_uuid,
                    checklist_id=question.checklist_id,
                    question_type=QuestionTypes.SECTION,
                ).first()
                if not section:
                    raise ValueError(
                        f"{section_uuid} is not a section of its checklist"
                    )
                Question.objects.filter(pk=question.pk).update(section=section)
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Question {uuid} is left outside a section: {e}"
                    )
                )
                self.stats["questions"]["errors"] += 1

    def import_question_options(self, options_data):
        """Import question option data for select-type questions."""
        self.stdout.write("Importing question options...")

        for option_data in options_data:
            try:
                uuid = option_data.get("uuid")
                question_uuid = option_data.get("question_uuid")

                if not uuid or not question_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping question option without UUID or question_uuid"
                        )
                    )
                    self.stats["question_options"]["errors"] += 1
                    continue

                # Find question
                question = Question.objects.filter(uuid=question_uuid).first()
                if not question:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping option {uuid}: question {question_uuid} not found"
                        )
                    )
                    self.stats["question_options"]["errors"] += 1
                    continue

                defaults = {
                    "question": question,
                    "label": option_data.get("label", ""),
                    "order": option_data.get("order", 0),
                }

                if not self.dry_run:
                    existing_option = QuestionOption.objects.filter(uuid=uuid).first()

                    if existing_option:
                        if self.update_existing:
                            with transaction.atomic():
                                QuestionOption.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["question_options"]["updated"] += 1
                        else:
                            self.stats["question_options"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            QuestionOption.objects.create(uuid=UUID(uuid), **defaults)
                        self.stats["question_options"]["created"] += 1
                else:
                    existing = QuestionOption.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["question_options"]["updated"] += 1
                        else:
                            self.stats["question_options"]["skipped"] += 1
                    else:
                        self.stats["question_options"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import question option {option_data.get('uuid')}: {e}"
                    )
                )
                self.stats["question_options"]["errors"] += 1

    def import_question_dependencies(self, dependencies_data):
        """Import question dependency data for conditional visibility."""
        self.stdout.write("Importing question dependencies...")

        for dep_data in dependencies_data:
            try:
                uuid = dep_data.get("uuid")
                question_uuid = dep_data.get("question_uuid")
                depends_on_uuid = dep_data.get("depends_on_question_uuid")

                if not uuid or not question_uuid or not depends_on_uuid:
                    self.stdout.write(
                        self.style.WARNING("Skipping dependency without required UUIDs")
                    )
                    self.stats["question_dependencies"]["errors"] += 1
                    continue

                # Find both questions
                question = Question.objects.filter(uuid=question_uuid).first()
                depends_on = Question.objects.filter(uuid=depends_on_uuid).first()

                if not question:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping dependency {uuid}: question {question_uuid} not found"
                        )
                    )
                    self.stats["question_dependencies"]["errors"] += 1
                    continue

                if not depends_on:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping dependency {uuid}: depends_on question {depends_on_uuid} not found"
                        )
                    )
                    self.stats["question_dependencies"]["errors"] += 1
                    continue

                operator = dep_data.get("operator", ConditionOperators.EQUALS)
                required_answer_value = dep_data.get("required_answer_value")
                # The checks the API runs: a dependency it would refuse breaks
                # every replay of the call (its mail, dry run and scenarios).
                error = dependency_error(
                    question, depends_on, operator, required_answer_value
                )
                if error:
                    self.stdout.write(
                        self.style.WARNING(f"Skipping dependency {uuid}: {error}")
                    )
                    self.stats["question_dependencies"]["errors"] += 1
                    continue

                defaults = {
                    "question": question,
                    "depends_on_question": depends_on,
                    "required_answer_value": []
                    if operator == ConditionOperators.NOT_EMPTY
                    else required_answer_value,
                    "operator": operator,
                }

                if not self.dry_run:
                    existing_dep = QuestionDependency.objects.filter(uuid=uuid).first()

                    if existing_dep:
                        if self.update_existing:
                            with transaction.atomic():
                                QuestionDependency.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["question_dependencies"]["updated"] += 1
                        else:
                            self.stats["question_dependencies"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            QuestionDependency.objects.create(
                                uuid=UUID(uuid), **defaults
                            )
                        self.stats["question_dependencies"]["created"] += 1
                else:
                    existing = QuestionDependency.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["question_dependencies"]["updated"] += 1
                        else:
                            self.stats["question_dependencies"]["skipped"] += 1
                    else:
                        self.stats["question_dependencies"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import question dependency {dep_data.get('uuid')}: {e}"
                    )
                )
                self.stats["question_dependencies"]["errors"] += 1

    @staticmethod
    def _import_left_blank(completion, completion_data):
        """The questions saved blank, where the data names them."""
        if "left_blank" in completion_data:
            completion.left_blank.set(
                Question.objects.filter(
                    checklist_id=completion.checklist_id,
                    uuid__in=completion_data["left_blank"],
                )
            )

    def import_checklist_completions(self, completions_data):
        """Import checklist completion data."""
        self.stdout.write("Importing checklist completions...")

        for completion_data in completions_data:
            try:
                uuid = completion_data.get("uuid")
                checklist_uuid = completion_data.get("checklist_uuid")
                scope_content_type = completion_data.get("scope_content_type")
                scope_object_id = completion_data.get("scope_object_id")

                if not uuid or not checklist_uuid or not scope_content_type:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping completion without required fields"
                        )
                    )
                    self.stats["checklist_completions"]["errors"] += 1
                    continue

                # Find checklist
                checklist = Checklist.objects.filter(uuid=checklist_uuid).first()
                if not checklist:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping completion {uuid}: checklist {checklist_uuid} not found"
                        )
                    )
                    self.stats["checklist_completions"]["errors"] += 1
                    continue

                # Parse content type
                try:
                    app_label, model = scope_content_type.split(".")
                    content_type = ContentType.objects.get(
                        app_label=app_label, model=model
                    )
                except (ValueError, ContentType.DoesNotExist):
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping completion {uuid}: invalid scope_content_type {scope_content_type}"
                        )
                    )
                    self.stats["checklist_completions"]["errors"] += 1
                    continue

                # A scope named by its uuid is found by it: ids differ between
                # deployments, and an id taken over as is would attach the
                # answers to whatever object holds that id here.
                scope_uuid = completion_data.get("scope_object_uuid")
                scope_model = content_type.model_class()
                if (
                    scope_uuid
                    and model != "stepcontribution"
                    and scope_model is not None
                    and hasattr(scope_model, "uuid")
                ):
                    scope_object = scope_model.objects.filter(uuid=scope_uuid).first()
                    if scope_object is None:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping completion {uuid}: {model} {scope_uuid} not found"
                            )
                        )
                        self.stats["checklist_completions"]["errors"] += 1
                        continue
                    scope_object_id = scope_object.pk

                # A contribution's answers go to that contribution or nowhere:
                # an id from another deployment may be another proposal's.
                if model == "stepcontribution":
                    scope_uuid = completion_data.get("scope_object_uuid")
                    contribution = (
                        StepContribution.objects.filter(uuid=scope_uuid).first()
                        if scope_uuid
                        else None
                    )
                    if contribution is None:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping completion {uuid}: its contribution "
                                f"{scope_uuid or '(not named)'} not found"
                            )
                        )
                        self.stats["checklist_completions"]["errors"] += 1
                        continue
                    scope_object_id = contribution.id

                # For proposal scope, try to resolve by UUID if provided
                if model == "proposal" and completion_data.get("scope_object_uuid"):
                    try:
                        proposal = Proposal.objects.get(
                            uuid=completion_data["scope_object_uuid"]
                        )
                        scope_object_id = proposal.id
                    except Proposal.DoesNotExist:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping completion {uuid}: proposal {completion_data['scope_object_uuid']} not found"
                            )
                        )
                        self.stats["checklist_completions"]["errors"] += 1
                        continue

                # Parse dates
                created = None
                if completion_data.get("created"):
                    try:
                        created = datetime.fromisoformat(completion_data["created"])
                        if timezone.is_naive(created):
                            created = timezone.make_aware(created)
                    except (ValueError, TypeError):
                        pass

                modified = None
                if completion_data.get("modified"):
                    try:
                        modified = datetime.fromisoformat(completion_data["modified"])
                        if timezone.is_naive(modified):
                            modified = timezone.make_aware(modified)
                    except (ValueError, TypeError):
                        pass

                defaults = {
                    "checklist": checklist,
                    "scope_content_type": content_type,
                    "scope_object_id": scope_object_id,
                }

                if not self.dry_run:
                    # First check if completion with this UUID already exists
                    existing_completion = ChecklistCompletion.objects.filter(
                        uuid=uuid
                    ).first()

                    if existing_completion:
                        if self.update_existing:
                            with transaction.atomic():
                                ChecklistCompletion.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                                self._import_left_blank(
                                    existing_completion, completion_data
                                )
                            self.stats["checklist_completions"]["updated"] += 1
                        else:
                            self.stats["checklist_completions"]["skipped"] += 1
                    else:
                        # Check if a completion already exists for this scope+checklist
                        # (auto-created by proposal creation)
                        existing_by_scope = ChecklistCompletion.objects.filter(
                            scope_content_type=content_type,
                            scope_object_id=scope_object_id,
                            checklist=checklist,
                        ).first()

                        if existing_by_scope:
                            # Update the existing completion's UUID to match preset
                            existing_by_scope.uuid = UUID(uuid)
                            if created:
                                existing_by_scope.created = created
                            if modified:
                                existing_by_scope.modified = modified
                            with transaction.atomic():
                                existing_by_scope.save()
                                self._import_left_blank(
                                    existing_by_scope, completion_data
                                )
                            self.stats["checklist_completions"]["updated"] += 1
                        else:
                            with transaction.atomic():
                                completion = ChecklistCompletion.objects.create(
                                    uuid=UUID(uuid), **defaults
                                )
                                # Set timestamps after creation
                                if created:
                                    completion.created = created
                                if modified:
                                    completion.modified = modified
                                if created or modified:
                                    completion.save()
                                self._import_left_blank(completion, completion_data)
                            self.stats["checklist_completions"]["created"] += 1
                else:
                    existing = ChecklistCompletion.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["checklist_completions"]["updated"] += 1
                        else:
                            self.stats["checklist_completions"]["skipped"] += 1
                    else:
                        self.stats["checklist_completions"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import checklist completion {completion_data.get('uuid')}: {e}"
                    )
                )
                self.stats["checklist_completions"]["errors"] += 1

    def import_answers(self, answers_data):
        """Import answer data in bulk.

        Saving answers one by one recounts the whole form after each, which
        takes days at a million answers. Instead the references are resolved
        in batches, answers are written in bulk, and each touched form is
        recounted once. ``Answer.save`` side effects are kept: the review flag
        is recomputed and file answers are processed.
        """
        self.stdout.write("Importing answers...")
        stats = self.stats["answers"]

        def parse(value):
            if not value:
                return None
            try:
                parsed = datetime.fromisoformat(value)
            except (ValueError, TypeError):
                return None
            return timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed

        def by_uuid(queryset, uuids, value=lambda obj: obj):
            found, uuids = {}, list(uuids)
            for i in range(0, len(uuids), ANSWER_BATCH_SIZE):
                for obj in queryset.filter(uuid__in=uuids[i : i + ANSWER_BATCH_SIZE]):
                    found[obj.uuid.hex] = value(obj)
            return found

        def hex_of(value):
            try:
                return UUID(str(value)).hex
            except (ValueError, TypeError, AttributeError):
                return None

        rows = []
        for answer_data in answers_data:
            keys = {
                name: hex_of(answer_data.get(name))
                for name in (
                    "uuid",
                    "user_uuid",
                    "question_uuid",
                    "completion_uuid",
                    "reviewed_by_uuid",
                )
            }
            if not keys["uuid"] or not keys["user_uuid"] or not keys["question_uuid"]:
                self.stdout.write(
                    self.style.WARNING("Skipping answer without required fields")
                )
                stats["errors"] += 1
                continue
            rows.append((answer_data, keys))

        users = by_uuid(
            User.all_objects.only("id", "uuid"),
            {k["user_uuid"] for _, k in rows}
            | {k["reviewed_by_uuid"] for _, k in rows if k["reviewed_by_uuid"]},
        )
        questions = by_uuid(
            Question.objects.all(), {k["question_uuid"] for _, k in rows}
        )
        completions = by_uuid(
            ChecklistCompletion.objects.only("id", "uuid"),
            {k["completion_uuid"] for _, k in rows if k["completion_uuid"]},
        )
        existing = by_uuid(
            Answer.objects.only("id", "uuid"),
            {k["uuid"] for _, k in rows},
            lambda obj: obj.pk,
        )

        # A form holds one answer per question and user: the key's holder, by
        # answer id for stored answers and by uuid for ones in this file.
        holders = {}
        completion_ids = list({c.pk for c in completions.values()})
        for i in range(0, len(completion_ids), ANSWER_BATCH_SIZE):
            for pk, *key in Answer.objects.filter(
                completion_id__in=completion_ids[i : i + ANSWER_BATCH_SIZE]
            ).values_list("pk", "completion_id", "question_id", "user_id"):
                holders[tuple(key)] = pk

        new, changed, dated, touched = [], [], [], set()
        for answer_data, keys in rows:
            uuid = keys["uuid"]
            user = users.get(keys["user_uuid"])
            if not user:
                self.stdout.write(
                    self.style.WARNING(
                        f"Skipping answer {uuid}: user {keys['user_uuid']} not found"
                    )
                )
                stats["errors"] += 1
                continue
            question = questions.get(keys["question_uuid"])
            if not question:
                self.stdout.write(
                    self.style.WARNING(
                        f"Skipping answer {uuid}: question {keys['question_uuid']} not found"
                    )
                )
                stats["errors"] += 1
                continue
            if uuid in existing and not self.update_existing:
                stats["skipped"] += 1
                continue

            completion = completions.get(keys["completion_uuid"])
            if completion:
                key = (completion.pk, question.pk, user.pk)
                holder = holders.setdefault(key, existing.get(uuid, uuid))
                if holder != existing.get(uuid, uuid):
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping answer {uuid}: the form already has an "
                            "answer to this question by this user"
                        )
                    )
                    stats["errors"] += 1
                    continue
            answer = Answer(
                uuid=UUID(uuid),
                user=user,
                question=question,
                completion=completion,
                answer_data=answer_data.get("answer_data", []),
                reviewed_by=users.get(keys["reviewed_by_uuid"]),
                reviewed_at=parse(answer_data.get("reviewed_at")),
                review_notes=answer_data.get("review_notes", ""),
            )
            if uuid in existing:
                # An update keeps the flag as exported, as it always has.
                answer.pk = existing[uuid]
                answer.requires_review = answer_data.get("requires_review", False)
                changed.append(answer)
                stats["updated"] += 1
            else:
                # Processing stores the file, so a dry run leaves it alone.
                if not self.dry_run and question.question_type in [
                    "file",
                    "multiple_files",
                ]:
                    answer.answer_data = question.process_file_answer(
                        answer.answer_data
                    )
                answer.requires_review = bool(
                    question.should_trigger_review(answer.answer_data)
                )
                created = parse(answer_data.get("created"))
                modified = parse(answer_data.get("modified"))
                if created or modified:
                    dated.append((answer, created, modified))
                new.append(answer)
                stats["created"] += 1
            if completion:
                touched.add(completion.pk)

        if self.dry_run:
            return

        Answer.objects.bulk_create(new, batch_size=ANSWER_BATCH_SIZE)
        Answer.objects.bulk_update(
            changed,
            [
                "user",
                "question",
                "completion",
                "answer_data",
                "requires_review",
                "reviewed_by",
                "reviewed_at",
                "review_notes",
            ],
            batch_size=ANSWER_BATCH_SIZE,
        )
        # Timestamps are set on insert; the exported ones are written after.
        for answer, created, modified in dated:
            answer.created = created or answer.created
            answer.modified = modified or answer.modified
        Answer.objects.bulk_update(
            [answer for answer, _, _ in dated],
            ["created", "modified"],
            batch_size=ANSWER_BATCH_SIZE,
        )

        # What Answer.save does after each answer, once per form.
        visibility = {}
        for completion in ChecklistCompletion.objects.filter(
            pk__in=touched
        ).select_related("checklist"):
            if completion.checklist_id not in visibility:
                visibility[completion.checklist_id] = list(
                    completion.checklist.get_visibility_questions()
                )
            completion.is_completed, completion.requires_review = (
                completion.get_completion_status(visibility[completion.checklist_id])
            )
            completion.save(
                update_fields=["is_completed", "requires_review", "modified"]
            )

    def import_group_invitations(self, group_invitations_data):
        """Import group invitation data."""
        self.stdout.write("Importing group invitations...")
        for group_invitation_data in group_invitations_data:
            try:
                uuid = group_invitation_data.get("uuid")
                customer_uuid = group_invitation_data.get("customer_uuid")
                role_uuid = group_invitation_data.get("role_uuid")
                role_name = group_invitation_data.get("role_name")
                if not uuid or not customer_uuid or (not role_uuid and not role_name):
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping group invitation without required fields (uuid, customer_uuid, role_uuid/role_name)"
                        )
                    )
                    self.stats["group_invitations"]["errors"] += 1
                    continue

                # Find customer
                customer = Customer.objects.filter(uuid=customer_uuid).first()
                if not customer:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping group invitation {uuid}: customer {customer_uuid} not found"
                        )
                    )
                    self.stats["group_invitations"]["errors"] += 1
                    continue

                # Find role by UUID or by name (create system role if needed)
                role = None
                if role_uuid:
                    role = Role.objects.filter(uuid=role_uuid).first()
                if not role and role_name:
                    role = Role.objects.filter(name=role_name).first()
                    # If role not found, create it as a system role
                    if not role:
                        # Determine content_type from role name prefix
                        role_content_type = None
                        if role_name.startswith("CUSTOMER."):
                            role_content_type = ContentType.objects.get(
                                app_label="structure", model="customer"
                            )
                        elif role_name.startswith("PROJECT."):
                            role_content_type = ContentType.objects.get(
                                app_label="structure", model="project"
                            )
                        if role_content_type:
                            role = Role.objects.get_system_role(
                                role_name, role_content_type
                            )
                if not role:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping group invitation {uuid}: role {role_uuid or role_name} not found"
                        )
                    )
                    self.stats["group_invitations"]["errors"] += 1
                    continue

                # Find project role (optional) by UUID or by name
                project_role = None
                project_role_uuid = group_invitation_data.get("project_role_uuid")
                project_role_name = group_invitation_data.get("project_role_name")
                if project_role_uuid:
                    project_role = Role.objects.filter(uuid=project_role_uuid).first()
                if not project_role and project_role_name:
                    project_role = Role.objects.filter(name=project_role_name).first()
                    # If project role not found, create it as a system role
                    if not project_role:
                        project_role_ct = ContentType.objects.get(
                            app_label="structure", model="project"
                        )
                        project_role = Role.objects.get_system_role(
                            project_role_name, project_role_ct
                        )

                # Find created_by (optional)
                created_by = None
                created_by_uuid = group_invitation_data.get("created_by_uuid")
                if created_by_uuid:
                    created_by = User.all_objects.filter(uuid=created_by_uuid).first()

                # Parse dates
                created = None
                if group_invitation_data.get("created"):
                    try:
                        created = datetime.fromisoformat(
                            group_invitation_data["created"]
                        )
                        if timezone.is_naive(created):
                            created = timezone.make_aware(created)
                    except (ValueError, TypeError):
                        pass

                modified = None
                if group_invitation_data.get("modified"):
                    try:
                        modified = datetime.fromisoformat(
                            group_invitation_data["modified"]
                        )
                        if timezone.is_naive(modified):
                            modified = timezone.make_aware(modified)
                    except (ValueError, TypeError):
                        pass

                # Parse scope information
                scope_content_type = group_invitation_data.get("scope_content_type")
                scope_uuid = group_invitation_data.get("scope_uuid")
                content_type = None
                object_id = None
                if scope_content_type:
                    try:
                        app_label, model = scope_content_type.split(".")
                        content_type = ContentType.objects.get(
                            app_label=app_label, model=model
                        )
                    except (ValueError, ContentType.DoesNotExist):
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping group invitation {uuid}: invalid scope_content_type {scope_content_type}"
                            )
                        )
                        self.stats["group_invitations"]["errors"] += 1
                        continue

                    # Resolve scope object by UUID to get integer object_id
                    if scope_uuid and content_type:
                        model_class = content_type.model_class()
                        if model_class:
                            scope_object = model_class.objects.filter(
                                uuid=scope_uuid
                            ).first()
                            if scope_object:
                                object_id = scope_object.pk
                            else:
                                self.stdout.write(
                                    self.style.WARNING(
                                        f"Skipping group invitation {uuid}: scope object {scope_uuid} not found"
                                    )
                                )
                                self.stats["group_invitations"]["errors"] += 1
                                continue

                defaults = {
                    "customer": customer,
                    "role": role,
                    "project_role": project_role,
                    "created_by": created_by,
                    "is_active": group_invitation_data.get("is_active", True),
                    "is_public": group_invitation_data.get("is_public", False),
                    "auto_create_project": group_invitation_data.get(
                        "auto_create_project", False
                    ),
                    "content_type": content_type,
                    "object_id": object_id,
                }

                if not self.dry_run:
                    existing_group_invitation = GroupInvitation.objects.filter(
                        uuid=uuid
                    ).first()
                    if existing_group_invitation:
                        if self.update_existing:
                            with transaction.atomic():
                                GroupInvitation.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["group_invitations"]["updated"] += 1
                        else:
                            self.stats["group_invitations"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            group_invitation = GroupInvitation.objects.create(
                                uuid=UUID(uuid), **defaults
                            )
                            # Set timestamps after creation
                            if created:
                                group_invitation.created = created
                            if modified:
                                group_invitation.modified = modified
                            if created or modified:
                                group_invitation.save()
                        self.stats["group_invitations"]["created"] += 1
                else:
                    existing = GroupInvitation.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["group_invitations"]["updated"] += 1
                        else:
                            self.stats["group_invitations"]["skipped"] += 1
                    else:
                        self.stats["group_invitations"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import group invitation {group_invitation_data.get('uuid')}: {e}"
                    )
                )
                self.stats["group_invitations"]["errors"] += 1

    def import_invitations(self, invitations_data):
        """Import invitation data."""
        self.stdout.write("Importing invitations...")

        # Pre-fetch lookup maps to avoid N+1 queries
        customer_map = {str(c.uuid): c for c in Customer.objects.all()}
        role_by_uuid = {str(r.uuid): r for r in Role.objects.all()}
        role_by_name = {r.name: r for r in role_by_uuid.values()}
        user_map = {str(u.uuid): u for u in User.all_objects.all()}
        existing_invitations = {str(inv.uuid): inv for inv in Invitation.objects.all()}

        # Pre-fetch ContentType map
        content_type_map = {
            (ct.app_label, ct.model): ct for ct in ContentType.objects.all()
        }

        # Pre-fetch common scope objects for scope resolution
        project_by_uuid = {str(p.uuid): p for p in Project.objects.all()}
        scope_cache = {
            ("structure", "customer"): customer_map,
            ("structure", "project"): project_by_uuid,
        }

        for invitation_data in invitations_data:
            try:
                uuid = invitation_data.get("uuid")
                customer_uuid = invitation_data.get("customer_uuid")
                role_uuid = invitation_data.get("role_uuid")
                role_name = invitation_data.get("role_name")
                email = invitation_data.get("email")
                if (
                    not uuid
                    or not customer_uuid
                    or (not role_uuid and not role_name)
                    or not email
                ):
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping invitation without required fields (uuid, customer_uuid, role_uuid/role_name, email)"
                        )
                    )
                    self.stats["invitations"]["errors"] += 1
                    continue

                # Find customer
                customer = customer_map.get(self._normalize_uuid(customer_uuid))
                if not customer:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping invitation {uuid}: customer {customer_uuid} not found"
                        )
                    )
                    self.stats["invitations"]["errors"] += 1
                    continue

                # Find role by UUID or by name (create system role if needed)
                role = None
                if role_uuid:
                    role = role_by_uuid.get(self._normalize_uuid(role_uuid))
                if not role and role_name:
                    role = role_by_name.get(role_name)
                    # If role not found, create it as a system role
                    if not role:
                        # Determine content_type from role name prefix
                        role_content_type = None
                        if role_name.startswith("CUSTOMER."):
                            role_content_type = content_type_map.get(
                                ("structure", "customer")
                            )
                        elif role_name.startswith("PROJECT."):
                            role_content_type = content_type_map.get(
                                ("structure", "project")
                            )
                        if role_content_type:
                            role = Role.objects.get_system_role(
                                role_name, role_content_type
                            )
                            # Cache the newly created/fetched role
                            role_by_uuid[str(role.uuid)] = role
                            role_by_name[role.name] = role
                if not role:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping invitation {uuid}: role {role_uuid or role_name} not found"
                        )
                    )
                    self.stats["invitations"]["errors"] += 1
                    continue

                # Find created_by (optional)
                created_by = None
                created_by_uuid = invitation_data.get("created_by_uuid")
                if created_by_uuid:
                    created_by = user_map.get(self._normalize_uuid(created_by_uuid))

                # Find approved_by (optional)
                approved_by = None
                approved_by_uuid = invitation_data.get("approved_by_uuid")
                if approved_by_uuid:
                    approved_by = user_map.get(self._normalize_uuid(approved_by_uuid))

                # Parse dates
                created = None
                if invitation_data.get("created"):
                    try:
                        created = datetime.fromisoformat(invitation_data["created"])
                        if timezone.is_naive(created):
                            created = timezone.make_aware(created)
                    except (ValueError, TypeError):
                        pass

                modified = None
                if invitation_data.get("modified"):
                    try:
                        modified = datetime.fromisoformat(invitation_data["modified"])
                        if timezone.is_naive(modified):
                            modified = timezone.make_aware(modified)
                    except (ValueError, TypeError):
                        pass

                # Parse scope information
                scope_content_type = invitation_data.get("scope_content_type")
                scope_uuid = invitation_data.get("scope_uuid")
                content_type = None
                object_id = None
                if scope_content_type:
                    try:
                        app_label, model = scope_content_type.split(".")
                        content_type = content_type_map.get((app_label, model))
                        if not content_type:
                            raise ContentType.DoesNotExist
                    except (ValueError, ContentType.DoesNotExist):
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping invitation {uuid}: invalid scope_content_type {scope_content_type}"
                            )
                        )
                        self.stats["invitations"]["errors"] += 1
                        continue

                    # Resolve scope object by UUID to get integer object_id
                    if scope_uuid and content_type:
                        model_class = content_type.model_class()
                        if model_class:
                            # Use pre-fetched scope maps for common types, fall back to DB for rare ones
                            scope_map = scope_cache.get((app_label, model))
                            if scope_map is not None:
                                scope_object = scope_map.get(
                                    self._normalize_uuid(scope_uuid)
                                )
                            else:
                                scope_object = model_class.objects.filter(
                                    uuid=scope_uuid
                                ).first()
                            if scope_object:
                                object_id = scope_object.pk
                            else:
                                self.stdout.write(
                                    self.style.WARNING(
                                        f"Skipping invitation {uuid}: scope object {scope_uuid} not found"
                                    )
                                )
                                self.stats["invitations"]["errors"] += 1
                                continue

                defaults = {
                    "customer": customer,
                    "role": role,
                    "created_by": created_by,
                    "approved_by": approved_by,
                    "email": email,
                    "civil_number": invitation_data.get("civil_number", ""),
                    "full_name": invitation_data.get("full_name", ""),
                    "state": invitation_data.get("state", "pending"),
                    "execution_state": invitation_data.get(
                        "execution_state", "Scheduled"
                    ),
                    "extra_invitation_text": invitation_data.get(
                        "extra_invitation_text", ""
                    ),
                    "error_message": invitation_data.get("error_message", ""),
                    "error_traceback": invitation_data.get("error_traceback", ""),
                    "content_type": content_type,
                    "object_id": object_id,
                }

                if not self.dry_run:
                    normalized_uuid = self._normalize_uuid(uuid)
                    existing_invitation = existing_invitations.get(normalized_uuid)
                    if existing_invitation:
                        if self.update_existing:
                            with transaction.atomic():
                                Invitation.objects.filter(uuid=uuid).update(**defaults)
                            self.stats["invitations"]["updated"] += 1
                        else:
                            self.stats["invitations"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            invitation = Invitation.objects.create(
                                uuid=UUID(uuid), **defaults
                            )
                            # Set timestamps after creation
                            if created:
                                invitation.created = created
                            if modified:
                                invitation.modified = modified
                            if created or modified:
                                invitation.save()
                        existing_invitations[normalized_uuid] = invitation
                        self.stats["invitations"]["created"] += 1
                else:
                    existing = self._normalize_uuid(uuid) in existing_invitations
                    if existing:
                        if self.update_existing:
                            self.stats["invitations"]["updated"] += 1
                        else:
                            self.stats["invitations"]["skipped"] += 1
                    else:
                        self.stats["invitations"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import invitation {invitation_data.get('uuid')}: {e}"
                    )
                )
                self.stats["invitations"]["errors"] += 1

    def import_permission_requests(self, permission_requests_data):
        """Import permission request data."""
        self.stdout.write("Importing permission requests...")
        for permission_request_data in permission_requests_data:
            try:
                uuid = permission_request_data.get("uuid")
                invitation_uuid = permission_request_data.get("invitation_uuid")
                created_by_uuid = permission_request_data.get("created_by_uuid")
                if not uuid or not invitation_uuid or not created_by_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping permission request without required fields"
                        )
                    )
                    self.stats["permission_requests"]["errors"] += 1
                    continue

                # Find invitation
                invitation = GroupInvitation.objects.filter(
                    uuid=invitation_uuid
                ).first()
                if not invitation:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping permission request {uuid}: invitation {invitation_uuid} not found"
                        )
                    )
                    self.stats["permission_requests"]["errors"] += 1
                    continue

                # Find created_by
                created_by = User.all_objects.filter(uuid=created_by_uuid).first()
                if not created_by:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping permission request {uuid}: user {created_by_uuid} not found"
                        )
                    )
                    self.stats["permission_requests"]["errors"] += 1
                    continue

                # Find reviewed_by (optional)
                reviewed_by = None
                reviewed_by_uuid = permission_request_data.get("reviewed_by_uuid")
                if reviewed_by_uuid:
                    reviewed_by = User.all_objects.filter(uuid=reviewed_by_uuid).first()

                # Parse dates
                created = None
                if permission_request_data.get("created"):
                    try:
                        created = datetime.fromisoformat(
                            permission_request_data["created"]
                        )
                        if timezone.is_naive(created):
                            created = timezone.make_aware(created)
                    except (ValueError, TypeError):
                        pass

                modified = None
                if permission_request_data.get("modified"):
                    try:
                        modified = datetime.fromisoformat(
                            permission_request_data["modified"]
                        )
                        if timezone.is_naive(modified):
                            modified = timezone.make_aware(modified)
                    except (ValueError, TypeError):
                        pass

                reviewed_at = None
                if permission_request_data.get("reviewed_at"):
                    try:
                        reviewed_at = datetime.fromisoformat(
                            permission_request_data["reviewed_at"]
                        )
                        if timezone.is_naive(reviewed_at):
                            reviewed_at = timezone.make_aware(reviewed_at)
                    except (ValueError, TypeError):
                        pass

                defaults = {
                    "invitation": invitation,
                    "created_by": created_by,
                    "reviewed_by": reviewed_by,
                    "reviewed_at": reviewed_at,
                    "state": permission_request_data.get(
                        "state", 2
                    ),  # Default to PENDING
                    "review_comment": permission_request_data.get("review_comment", ""),
                }

                if not self.dry_run:
                    existing_permission_request = PermissionRequest.objects.filter(
                        uuid=uuid
                    ).first()
                    if existing_permission_request:
                        if self.update_existing:
                            with transaction.atomic():
                                PermissionRequest.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["permission_requests"]["updated"] += 1
                        else:
                            self.stats["permission_requests"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            permission_request = PermissionRequest.objects.create(
                                uuid=UUID(uuid), **defaults
                            )
                            # Set timestamps after creation
                            if created:
                                permission_request.created = created
                            if modified:
                                permission_request.modified = modified
                            if created or modified:
                                permission_request.save()
                        self.stats["permission_requests"]["created"] += 1
                else:
                    existing = PermissionRequest.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["permission_requests"]["updated"] += 1
                        else:
                            self.stats["permission_requests"]["skipped"] += 1
                    else:
                        self.stats["permission_requests"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import permission request {permission_request_data.get('uuid')}: {e}"
                    )
                )
                self.stats["permission_requests"]["errors"] += 1

    def resplit_credit_lots(self):
        """Rebuild the lots of the credits this run wrote from their ledger.

        Only those: a credit the run skipped keeps its lots, which carry what
        no rebuild can recover exactly.
        """
        if self.dry_run:
            return
        for credit in CustomerCredit.objects.filter(pk__in=self.credits_written):
            lots.resplit(credit)

    def apply_customer_credit_drawdown(self, customer_credits_data):
        """Lower an organization credit below what its projects already hold.

        `ProjectCredit.save()` refuses an allocation larger than the
        organization credit, so a fixture cannot create that state directly —
        yet it is a real one, and the one the dashboard warns about: the
        organization balance is drawn down *after* the allocation was made, and
        from then on only part of the allocation can be spent. A preset
        declares the end state with `value_after_allocations`, applied here once
        the allocations are in: as an adjustment in the ledger of a credit the
        run created, past the ledger, as the update itself, for one it updated.
        A credit the run skipped keeps its value.
        """
        for credit_data in customer_credits_data:
            uuid = credit_data.get("uuid")
            final_value = credit_data.get("value_after_allocations")
            if final_value is None:
                continue
            try:
                credit = CustomerCredit.objects.filter(
                    uuid=uuid, pk__in=self.customer_credits_imported
                ).first()
                if credit is None:
                    continue
                credit.value = self._credit_value_after_allocations(final_value)
                with transaction.atomic():
                    if credit.pk in self.credits_written:
                        # The update wrote its value past the ledger: a recorded
                        # drawdown would be measured from a value the ledger never
                        # held. Its lots are rebuilt from the ledger after.
                        CustomerCredit.objects.filter(pk=credit.pk).update(
                            value=credit.value
                        )
                    else:
                        modified = credit.modified
                        with ledger.credit_transaction_type(
                            CreditTransaction.Types.ADJUSTMENT,
                            comment="Drawn down below the project allocations",
                        ):
                            credit.save(update_fields=["value"])
                        # The save dates the credit now; it keeps the dump's date.
                        CustomerCredit.objects.filter(pk=credit.pk).update(
                            modified=modified
                        )
                self.stdout.write(
                    f"Drew organization credit {uuid} down to {final_value}"
                )
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import the drawdown of organization credit {uuid}: {e}"
                    )
                )
                self.stats["customer_credits"]["errors"] += 1

    @staticmethod
    def _credit_value_after_allocations(final_value):
        """``value_after_allocations`` as a credit value: an amount of 0 or
        more, as the credit's field accepts."""
        try:
            value = Decimal(str(final_value))
        except InvalidOperation:
            value = None
        if value is None or not value.is_finite() or value < 0:
            raise ValueError(
                f"value_after_allocations {final_value} is not an amount of 0 or more"
            )
        return value

    def import_customer_credits(self, customer_credits_data):
        """Import customer credit data."""
        self.stdout.write("Importing customer credits...")
        for credit_data in customer_credits_data:
            try:
                uuid = credit_data.get("uuid")
                customer_uuid = credit_data.get("customer_uuid")
                if not uuid or not customer_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping customer credit without required fields"
                        )
                    )
                    self.stats["customer_credits"]["errors"] += 1
                    continue

                # Find customer
                customer = Customer.objects.filter(uuid=customer_uuid).first()
                if not customer:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping customer credit {uuid}: customer {customer_uuid} not found"
                        )
                    )
                    self.stats["customer_credits"]["errors"] += 1
                    continue

                # Parse end_date
                end_date = None
                if credit_data.get("end_date"):
                    try:
                        end_date = self._parse_date(credit_data["end_date"])
                        if end_date.day != 1:
                            original = end_date
                            if end_date.month == 12:
                                end_date = end_date.replace(
                                    year=end_date.year + 1, month=1, day=1
                                )
                            else:
                                end_date = end_date.replace(
                                    month=end_date.month + 1, day=1
                                )
                            self.stdout.write(
                                self.style.WARNING(
                                    f"Customer credit {uuid}: end_date adjusted from {original} to {end_date} (must be first day of month)"
                                )
                            )
                    except (ValueError, TypeError):
                        self.stdout.write(
                            self.style.WARNING(
                                f"Invalid end_date for customer credit {uuid}"
                            )
                        )

                # Parse dates
                created = None
                if credit_data.get("created"):
                    try:
                        created = datetime.fromisoformat(
                            credit_data["created"]
                        ).replace(tzinfo=UTC)
                    except (ValueError, TypeError):
                        pass

                modified = None
                if credit_data.get("modified"):
                    try:
                        modified = datetime.fromisoformat(
                            credit_data["modified"]
                        ).replace(tzinfo=UTC)
                    except (ValueError, TypeError):
                        pass

                defaults = {
                    "customer": customer,
                    "value": Decimal(credit_data.get("value", "0")),
                    "expected_consumption": Decimal(
                        credit_data.get("expected_consumption", "0")
                    ),
                    "minimal_consumption_logic": credit_data.get(
                        "minimal_consumption_logic", "fixed"
                    ),
                    "grace_coefficient": Decimal(
                        credit_data.get("grace_coefficient", "0")
                    ),
                    "apply_as_minimal_consumption": credit_data.get(
                        "apply_as_minimal_consumption", True
                    ),
                    "end_date": end_date,
                }

                # Set timestamps if provided
                if created:
                    defaults["created"] = created
                if modified:
                    defaults["modified"] = modified

                if not self.dry_run:
                    existing_credit = CustomerCredit.objects.filter(uuid=uuid).first()
                    if existing_credit:
                        if self.update_existing:
                            with transaction.atomic():
                                CustomerCredit.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                                self.credits_written.add(existing_credit.pk)
                                self.customer_credits_imported.add(existing_credit.pk)

                                # Handle many-to-many offerings relationship
                                offering_uuids = credit_data.get("offering_uuids", [])
                                if offering_uuids:
                                    offerings = Offering.objects.filter(
                                        uuid__in=offering_uuids
                                    )
                                    existing_credit.offerings.set(offerings)
                            self.stats["customer_credits"]["updated"] += 1
                        else:
                            self.stats["customer_credits"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            credit = CustomerCredit.objects.create(
                                uuid=uuid, **defaults
                            )
                            self.customer_credits_imported.add(credit.pk)

                            # Handle many-to-many offerings relationship
                            offering_uuids = credit_data.get("offering_uuids", [])
                            if offering_uuids:
                                offerings = Offering.objects.filter(
                                    uuid__in=offering_uuids
                                )
                                credit.offerings.set(offerings)

                        self.stats["customer_credits"]["created"] += 1
                else:
                    existing = CustomerCredit.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["customer_credits"]["updated"] += 1
                        else:
                            self.stats["customer_credits"]["skipped"] += 1
                    else:
                        self.stats["customer_credits"]["created"] += 1
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import customer credit {credit_data.get('uuid')}: {e}"
                    )
                )
                self.stats["customer_credits"]["errors"] += 1

    @staticmethod
    def _parse_iso_date(value):
        if not value:
            return None
        try:
            return datetime.fromisoformat(value).date()
        except (ValueError, TypeError):
            return None

    def import_customer_affiliates(self, affiliates_data):
        """Import affiliate links (CustomerAffiliate)."""
        self.stdout.write("Importing customer affiliates...")
        for item in affiliates_data:
            uuid = item.get("uuid")
            try:
                customer = Customer.objects.filter(
                    uuid=item.get("customer_uuid")
                ).first()
                affiliate = Customer.objects.filter(
                    uuid=item.get("affiliate_uuid")
                ).first()
                if not uuid or not customer or not affiliate:
                    self.stats["customer_affiliates"]["errors"] += 1
                    continue
                defaults = {
                    "customer": customer,
                    "affiliate": affiliate,
                    "fee_percent": Decimal(str(item.get("fee_percent", "0"))),
                    "is_active": item.get("is_active", True),
                    "start_date": self._parse_iso_date(item.get("start_date")),
                    "end_date": self._parse_iso_date(item.get("end_date")),
                }
                if self.dry_run:
                    exists = CustomerAffiliate.objects.filter(uuid=uuid).exists()
                    key = (
                        "updated"
                        if exists and self.update_existing
                        else ("skipped" if exists else "created")
                    )
                    self.stats["customer_affiliates"][key] += 1
                    continue
                # A savepoint per link: a constraint violation (e.g. a second
                # active link for one customer) must not abort the step's
                # outer transaction and take every other link with it.
                with transaction.atomic():
                    existing = CustomerAffiliate.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            CustomerAffiliate.objects.filter(uuid=uuid).update(
                                **defaults
                            )
                            self.stats["customer_affiliates"]["updated"] += 1
                        else:
                            self.stats["customer_affiliates"]["skipped"] += 1
                    else:
                        CustomerAffiliate.objects.create(uuid=uuid, **defaults)
                        self.stats["customer_affiliates"]["created"] += 1
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(f"Failed to import affiliate {uuid}: {e}")
                )
                self.stats["customer_affiliates"]["errors"] += 1

    def import_credit_transactions(self, transactions_data):
        """Import credit-ledger transactions (CreditTransaction)."""
        self.stdout.write("Importing credit transactions...")
        for item in transactions_data:
            uuid = item.get("uuid")
            try:
                credit = CustomerCredit.objects.filter(
                    uuid=item.get("credit_uuid")
                ).first()
                if not uuid or not credit:
                    self.stats["credit_transactions"]["errors"] += 1
                    continue
                if self.dry_run or CreditTransaction.objects.filter(uuid=uuid).exists():
                    self.stats["credit_transactions"]["skipped"] += 1
                    continue
                amount = Decimal(str(item.get("amount", "0")))
                tx = CreditTransaction.objects.create(
                    uuid=uuid,
                    credit=credit,
                    amount=amount,
                    transaction_type=item.get(
                        "transaction_type", CreditTransaction.Types.STAFF_GRANT
                    ),
                    comment=item.get("comment", ""),
                )
                # Each transaction is a signed delta to the credit value. Apply it
                # via a queryset update so the post_save ledger handler does not
                # record a second (auto staff-grant) transaction for the change.
                CustomerCredit.objects.filter(pk=credit.pk).update(
                    value=F("value") + amount
                )
                self.credits_written.add(credit.pk)
                created = item.get("created")
                if created:
                    try:
                        CreditTransaction.objects.filter(pk=tx.pk).update(
                            created=datetime.fromisoformat(created).replace(tzinfo=UTC)
                        )
                    except (ValueError, TypeError):
                        pass
                self.stats["credit_transactions"]["created"] += 1
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import credit transaction {uuid}: {e}"
                    )
                )
                self.stats["credit_transactions"]["errors"] += 1

    def import_affiliate_fee_accruals(self, accruals_data):
        """Import affiliate fee accruals (AffiliateFeeAccrual)."""
        self.stdout.write("Importing affiliate fee accruals...")
        for item in accruals_data:
            uuid = item.get("uuid")
            try:
                link = CustomerAffiliate.objects.filter(
                    uuid=item.get("affiliate_link_uuid")
                ).first()
                invoice = Invoice.objects.filter(uuid=item.get("invoice_uuid")).first()
                if not uuid or not link or not invoice:
                    self.stats["affiliate_fee_accruals"]["errors"] += 1
                    continue
                if (
                    self.dry_run
                    or AffiliateFeeAccrual.objects.filter(uuid=uuid).exists()
                ):
                    self.stats["affiliate_fee_accruals"]["skipped"] += 1
                    continue
                AffiliateFeeAccrual.objects.create(
                    uuid=uuid,
                    affiliate_link=link,
                    invoice=invoice,
                    amount=Decimal(str(item.get("amount", "0"))),
                )
                self.stats["affiliate_fee_accruals"]["created"] += 1
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(f"Failed to import accrual {uuid}: {e}")
                )
                self.stats["affiliate_fee_accruals"]["errors"] += 1

    def import_project_credits(self, project_credits_data):
        """Import project credit data."""
        self.stdout.write("Importing project credits...")
        for credit_data in project_credits_data:
            project = None
            try:
                uuid = credit_data.get("uuid")
                project_uuid = credit_data.get("project_uuid")
                if not uuid or not project_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping project credit without required fields"
                        )
                    )
                    self.stats["project_credits"]["errors"] += 1
                    continue

                # Find project
                project = Project.objects.filter(uuid=project_uuid).first()
                if not project:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping project credit {uuid}: project {project_uuid} not found"
                        )
                    )
                    self.stats["project_credits"]["errors"] += 1
                    continue

                # Parse end_date
                end_date = None
                if credit_data.get("end_date"):
                    try:
                        end_date = self._parse_date(credit_data["end_date"])
                        if end_date.day != 1:
                            original = end_date
                            if end_date.month == 12:
                                end_date = end_date.replace(
                                    year=end_date.year + 1, month=1, day=1
                                )
                            else:
                                end_date = end_date.replace(
                                    month=end_date.month + 1, day=1
                                )
                            self.stdout.write(
                                self.style.WARNING(
                                    f"Project credit {uuid}: end_date adjusted from {original} to {end_date} (must be first day of month)"
                                )
                            )
                    except (ValueError, TypeError):
                        self.stdout.write(
                            self.style.WARNING(
                                f"Invalid end_date for project credit {uuid}"
                            )
                        )

                # The period of earlier invoices the credit pays names months,
                # stored as their first day.
                earlier_invoices_period = {}
                for field in ("earlier_invoices_from", "earlier_invoices_until"):
                    earlier_invoices_period[field] = None
                    if credit_data.get(field):
                        try:
                            earlier_invoices_period[field] = self._parse_date(
                                credit_data[field]
                            ).replace(day=1)
                        except (ValueError, TypeError):
                            self.stdout.write(
                                self.style.WARNING(
                                    f"Invalid {field} for project credit {uuid}"
                                )
                            )

                # Parse dates
                created = None
                if credit_data.get("created"):
                    try:
                        created = datetime.fromisoformat(
                            credit_data["created"]
                        ).replace(tzinfo=UTC)
                    except (ValueError, TypeError):
                        pass

                modified = None
                if credit_data.get("modified"):
                    try:
                        modified = datetime.fromisoformat(
                            credit_data["modified"]
                        ).replace(tzinfo=UTC)
                    except (ValueError, TypeError):
                        pass

                defaults = {
                    "project": project,
                    "value": Decimal(credit_data.get("value", "0")),
                    "expected_consumption": Decimal(
                        credit_data.get("expected_consumption", "0")
                    ),
                    "minimal_consumption_logic": credit_data.get(
                        "minimal_consumption_logic", "fixed"
                    ),
                    "grace_coefficient": Decimal(
                        credit_data.get("grace_coefficient", "0")
                    ),
                    "apply_as_minimal_consumption": credit_data.get(
                        "apply_as_minimal_consumption", True
                    ),
                    "end_date": end_date,
                    "mark_unused_credit_as_spent_on_project_termination": credit_data.get(
                        "mark_unused_credit_as_spent_on_project_termination", False
                    ),
                    "pay_earlier_invoices": credit_data.get(
                        "pay_earlier_invoices", False
                    ),
                    **earlier_invoices_period,
                    "earlier_invoices_compensate_in": credit_data.get(
                        "earlier_invoices_compensate_in", "current_month"
                    ),
                }

                # Set timestamps if provided
                if created:
                    defaults["created"] = created
                if modified:
                    defaults["modified"] = modified

                if not self.dry_run:
                    existing_credit = ProjectCredit.objects.filter(uuid=uuid).first()
                    if existing_credit:
                        if self.update_existing:
                            with transaction.atomic():
                                ProjectCredit.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["project_credits"]["updated"] += 1
                        else:
                            self.stats["project_credits"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            ProjectCredit.objects.create(uuid=uuid, **defaults)
                        self.stats["project_credits"]["created"] += 1
                else:
                    existing = ProjectCredit.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["project_credits"]["updated"] += 1
                        else:
                            self.stats["project_credits"]["skipped"] += 1
                    else:
                        self.stats["project_credits"]["created"] += 1
            except Exception as e:
                customer_name = project.customer.name if project else "N/A"
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import project credit {credit_data.get('uuid')}: {e}"
                        f" | customer: {customer_name}"
                        f" | project: {project.name if project else 'N/A'}"
                        f" | value: {credit_data.get('value')}"
                        f" | end_date: {credit_data.get('end_date')}"
                    )
                )
                self.stats["project_credits"]["errors"] += 1

    def import_events(self, events_data):
        """Import event log data."""
        self.stdout.write("Importing events...")
        for event_data in events_data:
            try:
                uuid = event_data.get("uuid")
                event_type = event_data.get("event_type")
                message = event_data.get("message")

                if not uuid or not event_type or not message:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping event without required fields (uuid, event_type, message)"
                        )
                    )
                    self.stats["events"]["errors"] += 1
                    continue

                # Parse created timestamp
                created = None
                if event_data.get("created"):
                    try:
                        created = datetime.fromisoformat(event_data["created"])
                        if timezone.is_naive(created):
                            created = timezone.make_aware(created)
                    except (ValueError, TypeError):
                        pass

                defaults = {
                    "event_type": event_type,
                    "message": message,
                    "context": event_data.get("context", {}),
                }

                if not self.dry_run:
                    existing_event = Event.objects.filter(uuid=uuid).first()
                    if existing_event:
                        if self.update_existing:
                            scopes = self._event_scopes(event_data.get("scopes"))
                            with transaction.atomic():
                                Event.objects.filter(uuid=uuid).update(**defaults)
                                self._set_event_feeds(existing_event, scopes)
                            self.stats["events"]["updated"] += 1
                        else:
                            self.stats["events"]["skipped"] += 1
                    else:
                        scopes = self._event_scopes(event_data.get("scopes"))
                        with transaction.atomic():
                            event = Event.objects.create(uuid=uuid, **defaults)
                            # Update created timestamp if provided
                            if created:
                                Event.objects.filter(pk=event.pk).update(
                                    created=created
                                )
                            self._set_event_feeds(event, scopes)
                        self.stats["events"]["created"] += 1
                else:
                    existing = Event.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self._check_event_scopes(event_data.get("scopes"))
                            self.stats["events"]["updated"] += 1
                        else:
                            self.stats["events"]["skipped"] += 1
                    else:
                        self._check_event_scopes(event_data.get("scopes"))
                        self.stats["events"]["created"] += 1
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import event {event_data.get('uuid')}: {e}"
                    )
                )
                self.stats["events"]["errors"] += 1

    def _event_scopes(self, scopes_data):
        """The objects an event is filed on, each given as ``{"type":
        "<app label>.<model>", "uuid"}``; None when the entry names none. A
        scope not found is left out with a warning, so the event still shows
        where the others put it."""
        if scopes_data is None:
            return None
        scopes = []
        for scope in scopes_data:
            try:
                model = apps.get_model(scope["type"])
                obj = model._base_manager.filter(uuid=scope.get("uuid")).first()
            except (KeyError, LookupError, ValueError, FieldError):
                # Not a model, or one without a uuid.
                obj = None
            if obj is None:
                self.stdout.write(
                    self.style.WARNING(
                        f"Event scope {scope.get('type')} {scope.get('uuid')} not found"
                    )
                )
                continue
            scopes.append(obj)
        return scopes

    def _check_event_scopes(self, scopes_data):
        """On a dry run, warn of each scope the portal and the file both lack,
        as ``_event_scopes`` would on a real run."""
        for scope in scopes_data or []:
            try:
                model = apps.get_model(scope["type"])
                known = bool(scope.get("uuid")) and self._known_on_dry_run(
                    model, scope["uuid"]
                )
            except (KeyError, LookupError, ValueError, FieldError):
                known = False
            if not known:
                self.stdout.write(
                    self.style.WARNING(
                        f"Event scope {scope.get('type')} {scope.get('uuid')} not found"
                    )
                )

    @staticmethod
    def _set_event_feeds(event, scopes):
        """File the event on exactly ``scopes``, the feeds its readers find it
        in; left alone when the entry names none. The file is the source: on
        an update every feed of the event is replaced, so a feed whose scope
        the file names but this portal lacks is removed."""
        if scopes is None:
            return
        Feed.objects.filter(event=event).delete()
        for scope in scopes:
            Feed.objects.create(scope=scope, event=event)

    def import_constance_settings(self, settings_data):
        """
        Import constance settings (system configuration).

        Settings are applied using the ConstanceSettingsSerializer which handles
        validation and type conversion for all supported setting types.
        """
        if not settings_data:
            self.stdout.write("No settings to import.")
            return

        self.stdout.write("Importing settings...")

        # Normalize keys to uppercase (constance uses uppercase keys)
        normalized_settings = {
            key.upper(): value for key, value in settings_data.items()
        }

        if self.protect_owned_settings:
            owned = settings_reset.owned_keys()
            for key in sorted(owned.intersection(normalized_settings)):
                self.stdout.write(
                    self.style.WARNING(
                        f"  Skipping {key}: the deployment owns this setting"
                    )
                )
                del normalized_settings[key]

        if not normalized_settings:
            self.stdout.write("No settings to import after normalization.")
            return

        try:
            serializer = ConstanceSettingsSerializer(data=normalized_settings)
            if serializer.is_valid():
                if not self.dry_run:
                    with transaction.atomic():
                        serializer.save(
                            source=Source.CLI, source_detail="import_structure"
                        )

                for key in normalized_settings:
                    # Count each setting as updated (constance always overwrites)
                    self.stats["constance_settings"]["updated"] += 1
                    value = normalized_settings[key]
                    # Redact sensitive values in output
                    if any(
                        s in key.lower() for s in ["password", "token", "secret", "key"]
                    ):
                        value = "<redacted>"
                    self.stdout.write(f"  Set {key} = {value}")
            else:
                # Handle validation errors - log each one but continue with valid settings
                valid_settings = {}
                for key, value in normalized_settings.items():
                    if key not in serializer.errors:
                        valid_settings[key] = value

                if valid_settings:
                    # Retry with valid settings only
                    retry_serializer = ConstanceSettingsSerializer(data=valid_settings)
                    if retry_serializer.is_valid():
                        if not self.dry_run:
                            with transaction.atomic():
                                retry_serializer.save(
                                    source=Source.CLI, source_detail="import_structure"
                                )

                        for key in valid_settings:
                            self.stats["constance_settings"]["updated"] += 1
                            value = valid_settings[key]
                            if any(
                                s in key.lower()
                                for s in ["password", "token", "secret", "key"]
                            ):
                                value = "<redacted>"
                            self.stdout.write(f"  Set {key} = {value}")

                # Log errors for invalid settings
                for key, errors in serializer.errors.items():
                    self.stats["constance_settings"]["errors"] += 1
                    self.stdout.write(
                        self.style.WARNING(f"  Failed to set {key}: {errors}")
                    )

        except Exception as e:
            self.stdout.write(self.style.WARNING(f"Failed to import settings: {e}"))
            self.stats["constance_settings"]["errors"] += 1

    def import_call_managing_organisations(self, cmo_data):
        """Import call managing organisation data."""
        self.stdout.write("Importing call managing organisations...")
        for org_data in cmo_data:
            try:
                uuid = org_data.get("uuid")
                customer_uuid = org_data.get("customer_uuid")

                if not uuid or not customer_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping call managing organisation without UUID or customer_uuid"
                        )
                    )
                    self.stats["call_managing_organisations"]["errors"] += 1
                    continue

                customer = Customer.objects.filter(uuid=customer_uuid).first()
                if not customer:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping call managing organisation {uuid}: customer {customer_uuid} not found"
                        )
                    )
                    self.stats["call_managing_organisations"]["errors"] += 1
                    continue

                # Note: 'name' is a read-only property that returns customer.name
                defaults = {
                    "customer": customer,
                    "description": org_data.get("description", ""),
                }

                if not self.dry_run:
                    existing = CallManagingOrganisation.objects.filter(
                        uuid=uuid
                    ).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                CallManagingOrganisation.objects.filter(
                                    uuid=uuid
                                ).update(**defaults)
                                self._keep_created(
                                    CallManagingOrganisation, org_data, uuid=uuid
                                )
                            self.stats["call_managing_organisations"]["updated"] += 1
                        else:
                            self.stats["call_managing_organisations"]["skipped"] += 1
                    else:
                        # Check if customer already has a CMO
                        existing_by_customer = CallManagingOrganisation.objects.filter(
                            customer=customer
                        ).first()
                        if existing_by_customer:
                            if self.update_existing:
                                with transaction.atomic():
                                    CallManagingOrganisation.objects.filter(
                                        customer=customer
                                    ).update(**defaults)
                                    self._keep_created(
                                        CallManagingOrganisation,
                                        org_data,
                                        customer=customer,
                                    )
                                self.stats["call_managing_organisations"][
                                    "updated"
                                ] += 1
                            else:
                                self.stats["call_managing_organisations"][
                                    "skipped"
                                ] += 1
                        else:
                            with transaction.atomic():
                                CallManagingOrganisation.objects.create(
                                    uuid=uuid, **defaults
                                )
                                self._keep_created(
                                    CallManagingOrganisation, org_data, uuid=uuid
                                )
                            self.stats["call_managing_organisations"]["created"] += 1
                else:
                    existing = CallManagingOrganisation.objects.filter(
                        uuid=uuid
                    ).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["call_managing_organisations"]["updated"] += 1
                        else:
                            self.stats["call_managing_organisations"]["skipped"] += 1
                    else:
                        self.stats["call_managing_organisations"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import call managing organisation {org_data.get('uuid')}: {e}"
                    )
                )
                self.stats["call_managing_organisations"]["errors"] += 1

    def import_calls(self, calls_data):
        """Import call data."""
        self.stdout.write("Importing calls...")
        for call_data in calls_data:
            # An exported call: its steps in the file are its whole workflow.
            if call_data.get("workflow_complete") and call_data.get("uuid"):
                self.complete_workflow_calls.add(
                    self._normalize_uuid(call_data["uuid"])
                )
            try:
                uuid = call_data.get("uuid")
                manager_uuid = call_data.get("manager_uuid")

                if not uuid or not manager_uuid:
                    self.stdout.write(
                        self.style.WARNING("Skipping call without UUID or manager_uuid")
                    )
                    self.stats["calls"]["errors"] += 1
                    continue

                manager = CallManagingOrganisation.objects.filter(
                    uuid=manager_uuid
                ).first()
                if not manager:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping call {uuid}: manager {manager_uuid} not found"
                        )
                    )
                    self.stats["calls"]["errors"] += 1
                    continue

                # Resolve created_by user
                created_by = None
                if call_data.get("created_by_uuid"):
                    created_by = User.objects.filter(
                        uuid=call_data["created_by_uuid"]
                    ).first()

                # Resolve compliance checklist (optional)
                compliance_checklist = None
                if call_data.get("compliance_checklist_uuid"):
                    compliance_checklist = Checklist.objects.filter(
                        uuid=call_data["compliance_checklist_uuid"]
                    ).first()

                defaults = {
                    "manager": manager,
                    "name": call_data.get("name", ""),
                    "description": call_data.get("description", ""),
                    "state": call_data.get("state", CallStates.DRAFT),
                    "created_by": created_by,
                    "external_url": call_data.get("external_url", ""),
                    "reviewer_identity_visible_to_submitters": call_data.get(
                        "reviewer_identity_visible_to_submitters", False
                    ),
                    "single_proposal_manager": call_data.get(
                        "single_proposal_manager", False
                    ),
                    "reviews_visible_to_submitters": call_data.get(
                        "reviews_visible_to_submitters", True
                    ),
                    # Before the call's roles (``user_roles``): where its
                    # team is named decides which of them it may hold.
                    "team_scope": call_data.get("team_scope", TeamScopes.CALL),
                    "requires_expert_contract": call_data.get(
                        "requires_expert_contract", False
                    ),
                    "panel_reads": call_data.get("panel_reads", PanelReads.ALL),
                    "fixed_duration_in_days": call_data.get("fixed_duration_in_days"),
                    "allowed_duration_months": call_data.get("allowed_duration_months")
                    or [],
                    "compliance_checklist": compliance_checklist,
                    **{
                        field: call_data[field]
                        for field in review_scale.FIELDS
                        if call_data.get(field) is not None
                    },
                }

                if not self.dry_run:
                    existing = Call.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                Call.objects.filter(uuid=uuid).update(**defaults)
                                self._keep_created(Call, call_data, uuid=uuid)
                            self.stats["calls"]["updated"] += 1
                        else:
                            self.stats["calls"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            Call.objects.create(uuid=uuid, **defaults)
                            self._keep_created(Call, call_data, uuid=uuid)
                        self.stats["calls"]["created"] += 1
                else:
                    existing = Call.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["calls"]["updated"] += 1
                        else:
                            self.stats["calls"]["skipped"] += 1
                    else:
                        self.stats["calls"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import call {call_data.get('uuid')}: {e}"
                    )
                )
                self.stats["calls"]["errors"] += 1

    def import_call_templates(self, entries):
        """Create calls from the call templates shipped with the call module.

        Each entry is ``{"uuid", "manager_uuid", "template"}`` with optional
        ``name``, ``created_by_uuid``, ``state`` and
        ``compliance_checklist_uuid``: the template is imported
        as a call manager would import it (``call_templates.import_template``)
        and the call then takes the preset's uuid, so the preset's rounds,
        requested offerings and user roles can refer to it. ``state`` is set
        afterwards, as for the preset's other calls; the import creates a
        draft. A template carries no compliance checklist, so the preset may
        give the call one of its own checklists.

        The call is linked to the template loaded from its preset, as a call
        created from a template is; with ``--update``, so is an existing call
        that has no template.

        The shipped presets are loaded as published call templates too, so
        the demo's call managers can start further calls from them.
        """
        if not entries:
            return
        self.stdout.write("Importing calls from call templates...")
        stats = self.stats["call_templates"]
        if not self.dry_run:
            # Keyed on the name a preset is loaded under: a template of that
            # name, loaded or not, is kept as it is.
            loaded = call_templates.load_presets(
                call_templates.names(), publish=True, skip_existing=True
            )
            if loaded["created"]:
                self.stdout.write(
                    f"Loaded call template presets: {', '.join(loaded['created'])}"
                )
        for entry in entries:
            uuid = entry.get("uuid")
            manager_uuid = entry.get("manager_uuid")
            template = entry.get("template")
            try:
                if not uuid or not manager_uuid or not template:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping call template entry without uuid, "
                            "manager_uuid or template"
                        )
                    )
                    stats["errors"] += 1
                    continue
                if template not in call_templates.names():
                    raise ValueError(f"no call template named '{template}'")
                manager = CallManagingOrganisation.objects.filter(
                    uuid=manager_uuid
                ).first()
                if manager is None:
                    raise ValueError(f"manager {manager_uuid} not found")
                existing = Call.objects.filter(uuid=uuid).first()
                if existing is not None:
                    if (
                        self.update_existing
                        and existing.template_id is None
                        and not self.dry_run
                    ):
                        call_template = self._loaded_call_template(template)
                        if call_template is not None:
                            Call.objects.filter(pk=existing.pk).update(
                                template=call_template,
                                template_version=call_template.version,
                            )
                            stats["updated"] += 1
                            continue
                    stats["skipped"] += 1
                    continue
                if self.dry_run:
                    stats["created"] += 1
                    continue
                created_by = None
                if entry.get("created_by_uuid"):
                    created_by = User.objects.filter(
                        uuid=entry["created_by_uuid"]
                    ).first()
                with transaction.atomic():
                    call, _, warnings = call_templates.import_template(
                        template, manager, created_by, call_name=entry.get("name")
                    )
                    compliance_checklist = None
                    if entry.get("compliance_checklist_uuid"):
                        compliance_checklist = Checklist.objects.get(
                            uuid=entry["compliance_checklist_uuid"]
                        )
                    call_template = self._loaded_call_template(template)
                    Call.objects.filter(pk=call.pk).update(
                        uuid=uuid,
                        state=entry.get("state", call.state),
                        compliance_checklist=compliance_checklist,
                        template=call_template,
                        template_version=call_template and call_template.version,
                    )
                    if call_template is not None:
                        call.refresh_from_db()
                        workflow_versions.record_created_from_template(
                            call, call_template, created_by
                        )
                for warning in warnings:
                    self.stdout.write(
                        self.style.WARNING(f"Call template {template}: {warning}")
                    )
                stats["created"] += 1
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(f"Failed to import call template {uuid}: {e}")
                )
                stats["errors"] += 1

    def _loaded_call_template(self, preset):
        """The call template loaded from the shipped preset ``preset``."""
        return CallTemplate.objects.filter(
            name=call_templates.template_name(preset)
        ).first()

    def import_requested_offerings(self, requested_offerings_data):
        """Import requested offering data."""
        self.stdout.write("Importing requested offerings...")
        for ro_data in requested_offerings_data:
            try:
                uuid = ro_data.get("uuid")
                call_uuid = ro_data.get("call_uuid")
                offering_uuid = ro_data.get("offering_uuid")

                if not uuid or not call_uuid or not offering_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping requested offering without UUID, call_uuid, or offering_uuid"
                        )
                    )
                    self.stats["requested_offerings"]["errors"] += 1
                    continue

                call = Call.objects.filter(uuid=call_uuid).first()
                if not call:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping requested offering {uuid}: call {call_uuid} not found"
                        )
                    )
                    self.stats["requested_offerings"]["errors"] += 1
                    continue

                offering = Offering.objects.filter(uuid=offering_uuid).first()
                if not offering:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping requested offering {uuid}: offering {offering_uuid} not found"
                        )
                    )
                    self.stats["requested_offerings"]["errors"] += 1
                    continue

                # Resolve optional foreign keys
                plan = None
                if ro_data.get("plan_uuid"):
                    plan = Plan.objects.filter(uuid=ro_data["plan_uuid"]).first()

                created_by = None
                if ro_data.get("created_by_uuid"):
                    created_by = User.objects.filter(
                        uuid=ro_data["created_by_uuid"]
                    ).first()

                approved_by = None
                if ro_data.get("approved_by_uuid"):
                    approved_by = User.objects.filter(
                        uuid=ro_data["approved_by_uuid"]
                    ).first()

                defaults = {
                    "call": call,
                    "offering": offering,
                    "plan": plan,
                    "state": ro_data.get("state", RequestedOfferingStates.REQUESTED),
                    "created_by": created_by,
                    "approved_by": approved_by,
                    "description": ro_data.get("description", ""),
                    "single_request_per_proposal": ro_data.get(
                        "single_request_per_proposal", False
                    ),
                    # Omitted means "whatever the offering asks for": the model
                    # seeds it from require_purchase_order_upload on create, and
                    # the call manager owns it from then on.
                    "require_purchase_order": ro_data.get(
                        "require_purchase_order",
                        LifecyclePluginOptions.of(
                            offering
                        ).require_purchase_order_upload,
                    ),
                }

                if not self.dry_run:
                    existing = RequestedOffering.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                RequestedOffering.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                                self._keep_created(
                                    RequestedOffering, ro_data, uuid=uuid
                                )
                            self.stats["requested_offerings"]["updated"] += 1
                        else:
                            self.stats["requested_offerings"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            RequestedOffering.objects.create(uuid=uuid, **defaults)
                            self._keep_created(RequestedOffering, ro_data, uuid=uuid)
                        self.stats["requested_offerings"]["created"] += 1
                else:
                    existing = RequestedOffering.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["requested_offerings"]["updated"] += 1
                        else:
                            self.stats["requested_offerings"]["skipped"] += 1
                    else:
                        self.stats["requested_offerings"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import requested offering {ro_data.get('uuid')}: {e}"
                    )
                )
                self.stats["requested_offerings"]["errors"] += 1

    def import_call_resource_templates(self, templates_data):
        """Import call resource template data."""
        self.stdout.write("Importing call resource templates...")
        for template_data in templates_data:
            try:
                uuid = template_data.get("uuid")
                call_uuid = template_data.get("call_uuid")
                requested_offering_uuid = template_data.get("requested_offering_uuid")

                if not uuid or not call_uuid or not requested_offering_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping call resource template without UUID, call_uuid, or requested_offering_uuid"
                        )
                    )
                    self.stats["call_resource_templates"]["errors"] += 1
                    continue

                call = Call.objects.filter(uuid=call_uuid).first()
                if not call:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping call resource template {uuid}: call {call_uuid} not found"
                        )
                    )
                    self.stats["call_resource_templates"]["errors"] += 1
                    continue

                requested_offering = RequestedOffering.objects.filter(
                    uuid=requested_offering_uuid
                ).first()
                if not requested_offering:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping call resource template {uuid}: requested offering {requested_offering_uuid} not found"
                        )
                    )
                    self.stats["call_resource_templates"]["errors"] += 1
                    continue

                created_by = None
                if template_data.get("created_by_uuid"):
                    created_by = User.objects.filter(
                        uuid=template_data["created_by_uuid"]
                    ).first()

                defaults = {
                    "call": call,
                    "requested_offering": requested_offering,
                    "name": template_data.get("name", ""),
                    "description": template_data.get("description", ""),
                    "attributes": template_data.get("attributes", {}),
                    "limits": template_data.get("limits", {}),
                    "is_required": template_data.get("is_required", False),
                    "created_by": created_by,
                }

                if not self.dry_run:
                    existing = CallResourceTemplate.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                CallResourceTemplate.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                                self._keep_created(
                                    CallResourceTemplate, template_data, uuid=uuid
                                )
                            self.stats["call_resource_templates"]["updated"] += 1
                        else:
                            self.stats["call_resource_templates"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            CallResourceTemplate.objects.create(uuid=uuid, **defaults)
                            self._keep_created(
                                CallResourceTemplate, template_data, uuid=uuid
                            )
                        self.stats["call_resource_templates"]["created"] += 1
                else:
                    existing = CallResourceTemplate.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["call_resource_templates"]["updated"] += 1
                        else:
                            self.stats["call_resource_templates"]["skipped"] += 1
                    else:
                        self.stats["call_resource_templates"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import call resource template {template_data.get('uuid')}: {e}"
                    )
                )
                self.stats["call_resource_templates"]["errors"] += 1

    def _created_of(self, entry):
        """The ``created`` time an entry carries. A value that is not a date
        and time is reported, and the row keeps the time of the import."""
        value = entry.get("created")
        created = self._parse_datetime(value)
        if value and created is None:
            self.stdout.write(
                self.style.WARNING(
                    f"Entry {entry.get('uuid') or entry.get('key')}: created "
                    f"{value!r} is not a date and time, keeping the import time"
                )
            )
        return created

    def _keep_recorded_times(self, model, entry, uuid, stamped=()):
        """Give the row with ``uuid`` the times its entry records: its
        ``created``, and the ``stamped`` fields the model sets itself on save
        (``auto_now_add`` / ``auto_now``), which a create would overwrite."""
        self._keep_created(model, entry, uuid=uuid)
        times = {}
        for field in stamped:
            value = self._parse_datetime(entry.get(field))
            if value:
                times[field] = value
        if times and not self.dry_run:
            model.objects.filter(uuid=uuid).update(**times)

    def _keep_created(self, model, entry, **lookup):
        """Give the row found by ``lookup`` the ``created`` time its entry
        carries: for migrated history it is part of the record."""
        created = self._created_of(entry)
        if created and not self.dry_run:
            model.objects.filter(**lookup).update(created=created)

    def _upsert(self, section, model, uuid, defaults, entry, quiet=False):
        """Create or, with update_existing, update the ``model`` row ``uuid``,
        giving it the ``created`` time of its ``entry``. A ``quiet`` create
        skips the row's save signals. Returns whether the row was (or, in a
        dry run, would be) written."""
        existing = model.objects.filter(uuid=uuid).exists()
        if existing and not self.update_existing:
            self.stats[section]["skipped"] += 1
            return False
        if not self.dry_run:
            if existing:
                model.objects.filter(uuid=uuid).update(**defaults)
            elif quiet:
                model.objects.bulk_create([model(uuid=uuid, **defaults)])
            else:
                model.objects.create(uuid=uuid, **defaults)
            self._keep_created(model, entry, uuid=uuid)
        self.stats[section]["updated" if existing else "created"] += 1
        return True

    def import_call_offering_components(self, components_data):
        """What a proposal may request of each component of a call offering."""
        self.stdout.write("Importing call offering components...")
        for data in components_data:
            try:
                requested_offering = RequestedOffering.objects.filter(
                    uuid=data.get("requested_offering_uuid")
                ).first()
                if not data.get("uuid") or requested_offering is None:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping call offering component {data.get('uuid')}: "
                            "no UUID or requested offering not found"
                        )
                    )
                    self.stats["call_offering_components"]["errors"] += 1
                    continue
                default = data.get("default_amount")
                is_fixed = data.get("is_fixed", False)
                with transaction.atomic():
                    self._upsert(
                        "call_offering_components",
                        CallOfferingComponent,
                        data["uuid"],
                        {
                            "requested_offering": requested_offering,
                            "component_type": data["component_type"],
                            "min_per_proposal": default
                            if is_fixed
                            else data.get("min_per_proposal"),
                            "max_per_proposal": default
                            if is_fixed
                            else data.get("max_per_proposal"),
                            "default_amount": default,
                            "is_fixed": is_fixed,
                        },
                        data,
                    )
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import call offering component {data.get('uuid')}: {e}"
                    )
                )
                self.stats["call_offering_components"]["errors"] += 1

    def import_call_resource_pools(self, pools_data):
        """How much of each call offering component a call awards, over the
        whole call or one round."""
        self.stdout.write("Importing call resource pools...")
        for data in pools_data:
            try:
                rule = CallOfferingComponent.objects.filter(
                    uuid=data.get("offering_component_uuid")
                ).first()
                call_round = (
                    Round.objects.filter(uuid=data["round_uuid"]).first()
                    if data.get("round_uuid")
                    else None
                )
                if (
                    not data.get("uuid")
                    or rule is None
                    or (data.get("round_uuid") and call_round is None)
                ):
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping call resource pool {data.get('uuid')}: "
                            "no UUID, or component rule or round not found"
                        )
                    )
                    self.stats["call_resource_pools"]["errors"] += 1
                    continue
                with transaction.atomic():
                    self._upsert(
                        "call_resource_pools",
                        CallResourcePool,
                        data["uuid"],
                        {
                            "offering_component": rule,
                            "round": call_round,
                            "offered_total": data["offered_total"],
                        },
                        data,
                    )
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import call resource pool {data.get('uuid')}: {e}"
                    )
                )
                self.stats["call_resource_pools"]["errors"] += 1

    def import_rounds(self, rounds_data):
        """Import round data."""
        self.stdout.write("Importing rounds...")
        for round_data in rounds_data:
            try:
                uuid = round_data.get("uuid")
                call_uuid = round_data.get("call_uuid")

                if not uuid or not call_uuid:
                    self.stdout.write(
                        self.style.WARNING("Skipping round without UUID or call_uuid")
                    )
                    self.stats["rounds"]["errors"] += 1
                    continue

                call = Call.objects.filter(uuid=call_uuid).first()
                if not call:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping round {uuid}: call {call_uuid} not found"
                        )
                    )
                    self.stats["rounds"]["errors"] += 1
                    continue

                # Parse datetime fields (supports ISO format and relative offsets)
                start_time = self._parse_datetime(round_data.get("start_time"))
                cutoff_time = self._parse_datetime(round_data.get("cutoff_time"))
                allocation_date = self._parse_datetime(
                    round_data.get("allocation_date")
                )

                # A null cut-off is a round open until closed; only a cut-off
                # that was given but cannot be read is an error.
                if not start_time or (
                    round_data.get("cutoff_time") and not cutoff_time
                ):
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping round {uuid}: missing start_time or cutoff_time"
                        )
                    )
                    self.stats["rounds"]["errors"] += 1
                    continue

                defaults = {
                    "call": call,
                    "start_time": start_time,
                    "cutoff_time": cutoff_time,
                    "review_duration_in_days": round_data.get(
                        "review_duration_in_days"
                    ),
                    "allocation_date": allocation_date,
                }
                # Kept when given: new proposal slugs are built from it.
                if round_data.get("slug"):
                    defaults["slug"] = round_data["slug"]
                # Where a round stands after its cut-off, for a round shown as
                # already decided (results published, closed). Imported as is:
                # nothing of the transitions that lead there is replayed.
                lifecycle_state = round_data.get("lifecycle_state")
                if lifecycle_state:
                    defaults["lifecycle_state"] = lifecycle_state
                    for field in (
                        "evaluation_started_at",
                        "deciding_started_at",
                        "results_published_at",
                        "closed_at",
                    ):
                        if round_data.get(field):
                            defaults[field] = self._parse_datetime(round_data[field])

                if not self.dry_run:
                    existing = Round.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                Round.objects.filter(uuid=uuid).update(**defaults)
                                self._keep_created(Round, round_data, uuid=uuid)
                            self.stats["rounds"]["updated"] += 1
                        else:
                            self.stats["rounds"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            Round.objects.create(uuid=uuid, **defaults)
                            self._keep_created(Round, round_data, uuid=uuid)
                        self.stats["rounds"]["created"] += 1
                else:
                    existing = Round.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["rounds"]["updated"] += 1
                        else:
                            self.stats["rounds"]["skipped"] += 1
                    else:
                        self.stats["rounds"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import round {round_data.get('uuid')}: {e}"
                    )
                )
                self.stats["rounds"]["errors"] += 1

    def _proposal_science_fields(self, uuid, proposal_data):
        """The proposal's science fields as ``{"sub_domain", "share"}`` entries,
        or None when the dump carries none, so that an update from it keeps
        those stored.

        Sub-domains are matched by code, as import_science_domains does. A dump
        written before proposals had several fields names one sub-domain in
        ``science_sub_domain_code``: it becomes one field at 100%. A field whose
        sub-domain is unknown is left out rather than the proposal skipped:
        the proposal itself is still whole.
        """
        if "science_fields" in proposal_data:
            entries = proposal_data["science_fields"] or []
        elif "science_sub_domain_code" in proposal_data:
            code = proposal_data["science_sub_domain_code"]
            entries = (
                [{"code": code, "share": science_fields.FULL_SHARE}] if code else []
            )
        else:
            return None
        fields = []
        for entry in entries:
            code = entry.get("code")
            sub_domain = (
                ScienceSubDomain.objects.filter(code=code).first() if code else None
            )
            if sub_domain is None:
                self.stdout.write(
                    self.style.WARNING(
                        f"Proposal {uuid}: science sub-domain {code} not found, "
                        "importing it without that field"
                    )
                )
                continue
            try:
                # A missing share is a TypeError, reported below.
                share = int(cast(int | str, entry.get("share")))
            except (TypeError, ValueError):
                self.stdout.write(
                    self.style.WARNING(
                        f"Proposal {uuid}: science field {code} has no valid "
                        "share, importing it without that field"
                    )
                )
                continue
            fields.append({"sub_domain": sub_domain, "share": share})
        try:
            return science_fields.validate_entries(fields)
        except DRFValidationError as error:
            self.stdout.write(
                self.style.WARNING(
                    f"Proposal {uuid}: science fields refused ({error.detail}), "
                    "importing it without them"
                )
            )
            return []

    def import_proposals(self, proposals_data):
        """Import proposal data."""
        self.stdout.write("Importing proposals...")
        for proposal_data in proposals_data:
            try:
                uuid = proposal_data.get("uuid")
                round_uuid = proposal_data.get("round_uuid")

                if not uuid or not round_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping proposal without UUID or round_uuid"
                        )
                    )
                    self.stats["proposals"]["errors"] += 1
                    continue

                round_obj = Round.objects.filter(uuid=round_uuid).first()
                if not round_obj:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping proposal {uuid}: round {round_uuid} not found"
                        )
                    )
                    self.stats["proposals"]["errors"] += 1
                    continue

                # Resolve optional foreign keys
                project = None
                if proposal_data.get("project_uuid"):
                    project = Project.objects.filter(
                        uuid=proposal_data["project_uuid"]
                    ).first()

                created_by = None
                if proposal_data.get("created_by_uuid"):
                    created_by = User.objects.filter(
                        uuid=proposal_data["created_by_uuid"]
                    ).first()

                approved_by = None
                if proposal_data.get("approved_by_uuid"):
                    approved_by = User.objects.filter(
                        uuid=proposal_data["approved_by_uuid"]
                    ).first()

                defaults = {
                    "round": round_obj,
                    "name": proposal_data.get("name", ""),
                    "description": proposal_data.get("description", ""),
                    "state": proposal_data.get("state", ProposalStates.DRAFT),
                    "project": project,
                    "created_by": created_by,
                    "approved_by": approved_by,
                    # Older dumps may carry "duration_in_days" or
                    # "project_duration"; the columns are gone, so the keys
                    # are ignored.
                    "project_summary": proposal_data.get("project_summary", ""),
                    "allocation_comment": proposal_data.get("allocation_comment", ""),
                    "awarded_resources_prefilled_at": self._parse_datetime(
                        proposal_data.get("awarded_resources_prefilled_at")
                    ),
                    "requested_duration_months": proposal_data.get(
                        "requested_duration_months"
                    ),
                    "awarded_duration_months": proposal_data.get(
                        "awarded_duration_months"
                    ),
                    "completed_at": self._parse_datetime(
                        proposal_data.get("completed_at")
                    ),
                }
                # Set only when the dump carries them, so an update from an
                # older dump does not blank what is stored. A given slug is
                # the proposal's public ID and is kept as is.
                if proposal_data.get("slug"):
                    defaults["slug"] = proposal_data["slug"]
                if "submitted_at" in proposal_data:
                    defaults["submitted_at"] = self._parse_datetime(
                        proposal_data["submitted_at"]
                    )
                if "decision_held" in proposal_data:
                    defaults["decision_held"] = bool(proposal_data["decision_held"])
                if "completed_by_uuid" in proposal_data:
                    defaults["completed_by"] = (
                        User.objects.filter(
                            uuid=proposal_data["completed_by_uuid"]
                        ).first()
                        if proposal_data["completed_by_uuid"]
                        else None
                    )
                fields = self._proposal_science_fields(uuid, proposal_data)

                if not self.dry_run:
                    existing = Proposal.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                Proposal.objects.filter(uuid=uuid).update(**defaults)
                                if fields is not None:
                                    science_fields.replace(existing, fields)
                                self._keep_created(Proposal, proposal_data, uuid=uuid)
                            self.stats["proposals"]["updated"] += 1
                        else:
                            self.stats["proposals"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            proposal = Proposal.objects.create(uuid=uuid, **defaults)
                            if fields:
                                science_fields.replace(proposal, fields)
                            self._keep_created(Proposal, proposal_data, uuid=uuid)
                        self.stats["proposals"]["created"] += 1
                else:
                    existing = Proposal.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["proposals"]["updated"] += 1
                        else:
                            self.stats["proposals"]["skipped"] += 1
                    else:
                        self.stats["proposals"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import proposal {proposal_data.get('uuid')}: {e}"
                    )
                )
                self.stats["proposals"]["errors"] += 1

    def import_requested_resources(self, requested_resources_data):
        """Import requested resource data."""
        self.stdout.write("Importing requested resources...")
        for rr_data in requested_resources_data:
            try:
                uuid = rr_data.get("uuid")
                proposal_uuid = rr_data.get("proposal_uuid")
                requested_offering_uuid = rr_data.get("requested_offering_uuid")

                if not uuid or not proposal_uuid or not requested_offering_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping requested resource without UUID, proposal_uuid, or requested_offering_uuid"
                        )
                    )
                    self.stats["requested_resources"]["errors"] += 1
                    continue

                proposal = Proposal.objects.filter(uuid=proposal_uuid).first()
                if not proposal:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping requested resource {uuid}: proposal {proposal_uuid} not found"
                        )
                    )
                    self.stats["requested_resources"]["errors"] += 1
                    continue

                requested_offering = RequestedOffering.objects.filter(
                    uuid=requested_offering_uuid
                ).first()
                if not requested_offering:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping requested resource {uuid}: requested offering {requested_offering_uuid} not found"
                        )
                    )
                    self.stats["requested_resources"]["errors"] += 1
                    continue

                # Resolve optional foreign keys
                call_resource_template = None
                if rr_data.get("call_resource_template_uuid"):
                    call_resource_template = CallResourceTemplate.objects.filter(
                        uuid=rr_data["call_resource_template_uuid"]
                    ).first()

                created_by = None
                if rr_data.get("created_by_uuid"):
                    created_by = User.objects.filter(
                        uuid=rr_data["created_by_uuid"]
                    ).first()

                resource = None
                if rr_data.get("resource_uuid"):
                    resource = Resource.objects.filter(
                        uuid=rr_data["resource_uuid"]
                    ).first()

                defaults = {
                    "proposal": proposal,
                    "requested_offering": requested_offering,
                    "call_resource_template": call_resource_template,
                    "created_by": created_by,
                    "resource": resource,
                    "description": rr_data.get("description", ""),
                    "attributes": rr_data.get("attributes", {}),
                    "limits": rr_data.get("limits", {}),
                }

                if not self.dry_run:
                    existing = RequestedResource.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                RequestedResource.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                                self._keep_created(
                                    RequestedResource, rr_data, uuid=uuid
                                )
                            self.stats["requested_resources"]["updated"] += 1
                        else:
                            self.stats["requested_resources"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            RequestedResource.objects.create(uuid=uuid, **defaults)
                            self._keep_created(RequestedResource, rr_data, uuid=uuid)
                        self.stats["requested_resources"]["created"] += 1
                else:
                    existing = RequestedResource.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["requested_resources"]["updated"] += 1
                        else:
                            self.stats["requested_resources"]["skipped"] += 1
                    else:
                        self.stats["requested_resources"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import requested resource {rr_data.get('uuid')}: {e}"
                    )
                )
                self.stats["requested_resources"]["errors"] += 1

    def import_awarded_resources(self, awarded_resources_data):
        """Import what allocation decisions award.

        A proposal imported at the allocation decision without this section
        has its award copied from its request when it is first read, edited or
        allocated, so older dumps and presets need nothing here.
        """
        self.stdout.write("Importing awarded resources...")
        stats = self.stats["awarded_resources"]
        for awarded_data in awarded_resources_data:
            try:
                uuid = awarded_data.get("uuid")
                proposal_uuid = awarded_data.get("proposal_uuid")
                requested_offering_uuid = awarded_data.get("requested_offering_uuid")
                if not uuid or not proposal_uuid or not requested_offering_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping awarded resource without UUID, proposal_uuid, or requested_offering_uuid"
                        )
                    )
                    stats["errors"] += 1
                    continue

                proposal = Proposal.objects.filter(uuid=proposal_uuid).first()
                requested_offering = RequestedOffering.objects.filter(
                    uuid=requested_offering_uuid
                ).first()
                if not proposal or not requested_offering:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping awarded resource {uuid}: proposal {proposal_uuid} "
                            f"or requested offering {requested_offering_uuid} not found"
                        )
                    )
                    stats["errors"] += 1
                    continue

                def optional(model, key):
                    value = awarded_data.get(key)
                    if not value:
                        return None
                    found = model.objects.filter(uuid=value).first()
                    if found is None:
                        # Imported without it rather than skipped: the award
                        # still says what was granted.
                        self.stdout.write(
                            self.style.WARNING(
                                f"Awarded resource {uuid}: {key} {value} not "
                                "found, importing it without one"
                            )
                        )
                    return found

                defaults = {
                    "proposal": proposal,
                    "requested_offering": requested_offering,
                    "requested_resource": optional(
                        RequestedResource, "requested_resource_uuid"
                    ),
                    "plan": optional(Plan, "plan_uuid"),
                    "created_by": optional(User, "created_by_uuid"),
                    "resource": optional(Resource, "resource_uuid"),
                    "description": awarded_data.get("description", ""),
                    "attributes": awarded_data.get("attributes", {}),
                    "limits": awarded_data.get("limits", {}),
                }

                existing = AwardedResource.objects.filter(uuid=uuid).exists()
                if existing and not self.update_existing:
                    stats["skipped"] += 1
                    continue
                if not self.dry_run:
                    with transaction.atomic():
                        if existing:
                            AwardedResource.objects.filter(uuid=uuid).update(**defaults)
                        else:
                            AwardedResource.objects.create(uuid=uuid, **defaults)
                        self._keep_created(AwardedResource, awarded_data, uuid=uuid)
                        # An award in the dump is the award: never refill it
                        # from the request afterwards.
                        Proposal.objects.filter(
                            pk=proposal.pk, awarded_resources_prefilled_at=None
                        ).update(awarded_resources_prefilled_at=timezone.now())
                stats["updated" if existing else "created"] += 1
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import awarded resource {awarded_data.get('uuid')}: {e}"
                    )
                )
                stats["errors"] += 1

    def import_media_files(self, entries):
        """Store the export's files with their uuid, name, type and content
        as exported, or refuse each that does not check out."""
        if not entries:
            return
        self.stdout.write(f"Importing media files from {self.media_dir}...")
        result = media.import_media(
            entries,
            self.media_dir,
            update=self.update_existing,
            dry_run=self.dry_run,
        )
        stats = self.stats["media_files"]
        stats["created"] += result.created
        stats["updated"] += result.updated
        stats["skipped"] += result.skipped
        stats["errors"] += len(result.errors)
        self.accepted_media.names |= result.accepted.names
        self.accepted_media.uuids |= result.accepted.uuids
        for error in result.errors:
            self.stdout.write(self.style.WARNING(f"Refused file {error}"))

    def link_media_files(self, data, skip_users):
        """Point imported rows' file fields at the files the import stored
        (or found stored) as the export describes them, and report each
        reference (file field, checklist answer, markdown link) no such file
        answers: it reads as empty, or as another file of this portal."""
        stats = self.stats["media_references"]
        if not self.dry_run:
            stats["updated"] += media.restore_file_names(
                data,
                self.accepted_media,
                update=self.update_existing,
                skip={"users"} if skip_users else (),
            )
        missing = media.unanswered(media.references_in(data), self.accepted_media)
        stats["errors"] += len(missing)
        for reference in missing:
            self.stdout.write(
                self.style.WARNING(f"No file from the export for reference {reference}")
            )

    def _import_plain_rows(self, section, model, rows, build, quiet=False):
        """Upsert each of ``rows`` as a ``model`` row, with the defaults
        ``build(row)`` gives, and return the rows written. ``build`` raises
        ValueError naming why a row cannot be imported (a missing parent,
        say); that row is skipped. Each row has its own savepoint: a database
        error in one would otherwise abort the section's transaction, and
        every row after it, without a word."""
        written = []
        if not rows:
            return written
        self.stdout.write(f"Importing {section.replace('_', ' ')}...")
        for row in rows:
            try:
                if not row.get("uuid"):
                    raise ValueError("no uuid")
                with transaction.atomic():
                    if self._upsert(
                        section, model, row["uuid"], build(row), row, quiet
                    ):
                        written.append(row)
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(f"Skipping {section} {row.get('uuid')}: {e}")
                )
                self.stats[section]["errors"] += 1
        return written

    @staticmethod
    def _row_of(model, uuid, what, manager=None):
        """The ``model`` row ``uuid``, or ValueError naming the ``what``."""
        row = (manager or model.objects).filter(uuid=uuid).first() if uuid else None
        if row is None:
            raise ValueError(f"{what} {uuid} not found")
        return row

    @staticmethod
    def _optional_row(model, uuid, manager=None):
        return (manager or model.objects).filter(uuid=uuid).first() if uuid else None

    def import_offering_groups(self, rows):
        """Import offering groups. Icons are linked once every row is in."""
        self._import_plain_rows(
            "offering_groups",
            OfferingGroup,
            rows,
            lambda row: {
                "customer": self._row_of(
                    Customer, row.get("customer_uuid"), "customer"
                ),
                "title": row.get("title", ""),
                "description": row.get("description", ""),
            },
        )

    def import_screenshots(self, rows):
        """Import offerings' screenshots. They are written without their save
        signals, which would make a new thumbnail in place of the exported
        one."""
        self._import_plain_rows(
            "screenshots",
            Screenshot,
            rows,
            lambda row: {
                "offering": self._row_of(
                    Offering, row.get("offering_uuid"), "offering"
                ),
                "name": row.get("name", ""),
                "description": row.get("description", ""),
                "backend_id": row.get("backend_id", ""),
            },
            quiet=True,
        )

    def import_offering_files(self, rows):
        """Import the files attached to offerings."""
        self._import_plain_rows(
            "offering_files",
            OfferingFile,
            rows,
            lambda row: {
                "offering": self._row_of(
                    Offering, row.get("offering_uuid"), "offering"
                ),
                "name": row.get("name", ""),
            },
        )

    @staticmethod
    def _free_affiliation_code(row):
        """The row's code, numbered if another organization has it already."""
        others = AffiliatedOrganization.objects.exclude(uuid=row["uuid"])
        limit = cast(
            "int",
            cast("Field", AffiliatedOrganization._meta.get_field("code")).max_length,
        )
        code, number = row["code"], 1
        while others.filter(code=code).exists():
            number += 1
            code = f"{row['code'][: limit - len(str(number))]}{number}"
        return code

    def import_affiliated_organizations(self, rows):
        """Import the organizations projects can be affiliated with."""
        self._import_plain_rows(
            "affiliated_organizations",
            AffiliatedOrganization,
            rows,
            lambda row: {
                "name": row["name"],
                "code": self._free_affiliation_code(row),
                "abbreviation": row.get("abbreviation", ""),
                "description": row.get("description", ""),
                "email": row.get("email", ""),
                "homepage": row.get("homepage", ""),
                "country": row.get("country", ""),
                "address": row.get("address", ""),
            },
        )

    def import_offering_terms_of_service(self, rows):
        """Import offerings' terms of service. Without their save signals: active
        terms that ask for a new consent mail every user of the offering."""
        self._import_plain_rows(
            "offering_terms_of_service",
            OfferingTermsOfService,
            rows,
            lambda row: {
                "offering": self._row_of(
                    Offering, row.get("offering_uuid"), "offering"
                ),
                "terms_of_service": row.get("terms_of_service", ""),
                "terms_of_service_link": row.get("terms_of_service_link", ""),
                "version": row.get("version", ""),
                "is_active": row.get("is_active", False),
                "requires_reconsent": row.get("requires_reconsent", False),
                "grace_period_days": row.get("grace_period_days", 60),
            },
            quiet=True,
        )

    def import_user_offering_consents(self, rows):
        """Import who accepted which offering's terms of service, and when."""
        written = self._import_plain_rows(
            "user_offering_consents",
            UserOfferingConsent,
            rows,
            lambda row: {
                "user": self._row_of(
                    User, row.get("user_uuid"), "user", User.all_objects
                ),
                "offering": self._row_of(
                    Offering, row.get("offering_uuid"), "offering"
                ),
                "version": row.get("version", ""),
                "revocation_date": self._parse_datetime(row.get("revocation_date")),
            },
            quiet=True,
        )
        if self.dry_run:
            return
        for row in written:
            # auto_now_add stamps the import's own time on the insert.
            if row.get("agreement_date"):
                UserOfferingConsent.objects.filter(uuid=row["uuid"]).update(
                    agreement_date=self._parse_datetime(row["agreement_date"])
                )

    def import_payment_profiles(self, rows):
        """Import organizations' payment profiles."""
        self._import_plain_rows(
            "payment_profiles",
            PaymentProfile,
            rows,
            lambda row: {
                "organization": self._row_of(
                    Customer, row.get("organization_uuid"), "organization"
                ),
                "name": row.get("name", ""),
                "payment_type": row.get("payment_type"),
                "attributes": row.get("attributes", {}),
                "is_active": row.get("is_active", True),
            },
        )

    def import_payments(self, rows):
        """Import payments. Proofs of payment are linked once every row is in."""
        self._import_plain_rows(
            "payments",
            Payment,
            rows,
            lambda row: {
                "profile": self._row_of(
                    PaymentProfile, row.get("profile_uuid"), "payment profile"
                ),
                "invoice": self._optional_row(Invoice, row.get("invoice_uuid")),
                "sum": Decimal(row.get("sum") or 0),
                "date_of_payment": self._parse_date(row.get("date_of_payment")),
            },
        )

    def import_feedback_collectors(self, rows):
        """Import the feedback collectors."""
        self._import_plain_rows(
            "feedback_collectors",
            FeedbackCollector,
            rows,
            lambda row: {
                "name": row.get("name", ""),
                "description": row.get("description", ""),
                "intro": row.get("intro", ""),
                "is_active": row.get("is_active", True),
                "starts_at": self._parse_datetime(row.get("starts_at")),
                "ends_at": self._parse_datetime(row.get("ends_at")),
                "allow_screenshots": row.get("allow_screenshots", True),
                "show_launcher": row.get("show_launcher", False),
                "priority": row.get("priority", 0),
            },
        )

    AUDIENCE_RULE_RELATIONS = (
        ("roles", Role, "role_uuids", None),
        ("customers", Customer, "customer_uuids", None),
        ("offerings", Offering, "offering_uuids", None),
        ("users", User, "user_uuids", "all_objects"),
    )

    def _audience_rule_relations(self, row):
        """The roles, organizations, offerings and users a rule names, or
        ValueError if one is not here. A rule with fewer of them is not a
        narrower rule but a wider one: an empty list matches everybody."""
        relations = {}
        for relation, model, key, manager in self.AUDIENCE_RULE_RELATIONS:
            if key not in row:
                continue
            wanted = {str(uuid).replace("-", "").lower() for uuid in row[key]}
            found = list(getattr(model, manager or "objects").filter(uuid__in=wanted))
            absent = wanted - {item.uuid.hex for item in found}
            if absent:
                raise ValueError(
                    f"{relation} {', '.join(sorted(absent))} not found; "
                    "without them the rule would ask more people"
                )
            relations[relation] = found
        return relations

    def import_feedback_audience_rules(self, rows):
        """Import who each feedback collector asks, with the roles,
        organizations, offerings and users a rule names. A rule naming one
        that is not here is refused. A rule left out narrows a collector: a
        collector with no rules asks nobody."""
        match_fields = (
            "user_affiliations",
            "user_email_patterns",
            "user_identity_sources",
            "user_nationalities",
            "user_organization_types",
            "user_assurance_levels",
            "user_kinds",
            "user_claims",
        )
        relations = {}

        def build(row):
            relations[row["uuid"]] = self._audience_rule_relations(row)
            return {
                "collector": self._row_of(
                    FeedbackCollector, row.get("collector_uuid"), "collector"
                ),
                **{name: row[name] for name in match_fields if name in row},
            }

        written = self._import_plain_rows(
            "feedback_audience_rules", FeedbackAudienceRule, rows, build
        )
        if self.dry_run:
            return
        for row in written:
            rule = FeedbackAudienceRule.objects.get(uuid=row["uuid"])
            for relation, items in relations[row["uuid"]].items():
                getattr(rule, relation).set(items)

    def import_feedback_reports(self, rows):
        """Import feedback reports. Screenshots are linked once every row is
        in; a report marked as a duplicate is pointed at the other report
        once both are."""
        written = self._import_plain_rows(
            "feedback_reports",
            FeedbackReport,
            rows,
            lambda row: {
                "user": self._row_of(
                    User, row.get("user_uuid"), "user", User.all_objects
                ),
                "collector": self._optional_row(
                    FeedbackCollector, row.get("collector_uuid")
                ),
                "organization_names": row.get("organization_names", []),
                "organization_uuids": row.get("organization_uuids", []),
                "sentiment": row.get("sentiment"),
                "comment": row.get("comment", ""),
                "context": row.get("context", {}),
                "backend_version": row.get("backend_version", ""),
                "state": row.get("state", FeedbackReport.States.NEW),
                "assignee": self._optional_row(
                    User, row.get("assignee_uuid"), User.all_objects
                ),
                "tags": row.get("tags", []),
                "internal_note": row.get("internal_note", ""),
                "resolution_message": row.get("resolution_message", ""),
                "closed_at": self._parse_datetime(row.get("closed_at")),
            },
        )
        if self.dry_run:
            return
        for row in written:
            if not row.get("duplicate_of_uuid"):
                continue
            original = FeedbackReport.objects.filter(
                uuid=row["duplicate_of_uuid"]
            ).first()
            if original is None:
                self.stdout.write(
                    self.style.WARNING(
                        f"Feedback report {row['uuid']}: the report it "
                        f"duplicates, {row['duplicate_of_uuid']}, is not here"
                    )
                )
                continue
            FeedbackReport.objects.filter(uuid=row["uuid"]).update(
                duplicate_of=original
            )

    def import_proposal_documentation(self, documents_data):
        """Import the supporting documents of proposals. Their files are
        linked once every row is in (``link_media_files``)."""
        if not documents_data:
            return
        self.stdout.write("Importing proposal documentation...")
        for item in documents_data:
            try:
                uuid = item.get("uuid")
                proposal = Proposal.objects.filter(
                    uuid=item.get("proposal_uuid")
                ).first()
                if not uuid or not proposal:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping proposal document {uuid}: "
                            f"proposal {item.get('proposal_uuid')} not found"
                        )
                    )
                    self.stats["proposal_documentation"]["errors"] += 1
                    continue
                uploaded_by = (
                    User.all_objects.filter(uuid=item["uploaded_by_uuid"]).first()
                    if item.get("uploaded_by_uuid")
                    else None
                )
                self._upsert(
                    "proposal_documentation",
                    ProposalDocumentation,
                    uuid,
                    {"proposal": proposal, "uploaded_by": uploaded_by},
                    item,
                )
            except Exception as e:
                self.stdout.write(
                    self.style.ERROR(f"Error importing proposal document: {e}")
                )
                self.stats["proposal_documentation"]["errors"] += 1

    def import_call_documents(self, documents_data):
        """Import documentation files attached to calls.

        A document whose entry names its file gets it once every row is in
        (``link_media_files``). One without (a preset's) is given a
        placeholder file, so the public call's Documents tab shows it."""
        from django.core.files.base import ContentFile

        self.stdout.write("Importing call documents...")
        for item in documents_data:
            try:
                uuid = item.get("uuid")
                call_uuid = item.get("call_uuid")
                if not uuid or not call_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping call document without UUID or call_uuid"
                        )
                    )
                    self.stats["call_documents"]["errors"] += 1
                    continue

                call = Call.objects.filter(uuid=call_uuid).first()
                if not call:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping call document {uuid}: call {call_uuid} not found"
                        )
                    )
                    self.stats["call_documents"]["errors"] += 1
                    continue

                document, created = CallDocument.objects.update_or_create(
                    uuid=uuid,
                    defaults={
                        "call": call,
                        "description": item.get("description", ""),
                    },
                )
                if not document.file and "file" not in item:
                    content = item.get(
                        "content",
                        f"{item.get('description') or 'Call document'}\n\n"
                        "Sample document for this call for proposals.\n",
                    ).encode()
                    document.file.save(
                        item.get("file_name", "document.txt"),
                        ContentFile(content),
                        save=True,
                    )
                # The call exposes documents via the M2M relation (what the
                # serializer/UI read), in addition to the CallDocument.call FK.
                call.documents.add(document)

                self.stats["call_documents"]["created" if created else "updated"] += 1
            except Exception as e:
                self.stdout.write(
                    self.style.ERROR(f"Error importing call document: {e}")
                )
                self.stats["call_documents"]["errors"] += 1

    def import_reviews(self, reviews_data):
        """Import review data."""
        self.stdout.write("Importing reviews...")
        for review_data in reviews_data:
            try:
                uuid = review_data.get("uuid")
                proposal_uuid = review_data.get("proposal_uuid")
                reviewer_uuid = review_data.get("reviewer_uuid")

                if not uuid or not proposal_uuid or not reviewer_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping review without UUID, proposal_uuid, or reviewer_uuid"
                        )
                    )
                    self.stats["reviews"]["errors"] += 1
                    continue

                proposal = Proposal.objects.filter(uuid=proposal_uuid).first()
                if not proposal:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping review {uuid}: proposal {proposal_uuid} not found"
                        )
                    )
                    self.stats["reviews"]["errors"] += 1
                    continue

                reviewer = User.objects.filter(uuid=reviewer_uuid).first()
                if not reviewer:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping review {uuid}: reviewer {reviewer_uuid} not found"
                        )
                    )
                    self.stats["reviews"]["errors"] += 1
                    continue

                state = review_data.get("state", ReviewStates.IN_REVIEW)
                if state not in ReviewStates.values:
                    # Stored as written, an unknown state reaches the
                    # pages unlabelled.
                    raise ValueError(f"review state '{state}' is not one of ours")
                defaults = {
                    "proposal": proposal,
                    "reviewer": reviewer,
                    "state": state,
                    "summary_score": self._review_summary_score(proposal, review_data),
                    "summary_public_comment": review_data.get(
                        "summary_public_comment", ""
                    ),
                    "summary_private_comment": review_data.get(
                        "summary_private_comment", ""
                    ),
                    "comment_project_title": review_data.get("comment_project_title"),
                    "comment_project_summary": review_data.get(
                        "comment_project_summary"
                    ),
                    "comment_project_description": review_data.get(
                        "comment_project_description"
                    ),
                    # Older dumps may carry "comment_project_duration"; the
                    # column is gone, so the key is ignored.
                    "comment_project_supporting_documentation": review_data.get(
                        "comment_project_supporting_documentation"
                    ),
                    "comment_resource_requests": review_data.get(
                        "comment_resource_requests"
                    ),
                    "comment_team": review_data.get("comment_team"),
                }

                if not self.dry_run:
                    existing = Review.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                Review.objects.filter(uuid=uuid).update(**defaults)
                                self._keep_created(Review, review_data, uuid=uuid)
                            self.stats["reviews"]["updated"] += 1
                        else:
                            self.stats["reviews"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            Review.objects.create(uuid=uuid, **defaults)
                            self._keep_created(Review, review_data, uuid=uuid)
                        self.stats["reviews"]["created"] += 1
                    if review_data.get("criteria_scores") and (
                        not existing or self.update_existing
                    ):
                        self.review_scores_to_write[uuid] = review_data[
                            "criteria_scores"
                        ]
                else:
                    existing = Review.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["reviews"]["updated"] += 1
                        else:
                            self.stats["reviews"]["skipped"] += 1
                    else:
                        self.stats["reviews"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import review {review_data.get('uuid')}: {e}"
                    )
                )
                self.stats["reviews"]["errors"] += 1

    def _review_summary_score(self, proposal, review_data):
        """The review's summary score; none for the 0 older dumps wrote for
        an unrated review, unless the call's scale starts at 0."""
        score = review_data.get("summary_score")
        if score is None or (
            not score and proposal.round.call.review_scale.score(score) is None
        ):
            return None
        return score

    def import_review_criteria_scores(self):
        """Write the criterion scores of the reviews this run wrote."""
        self.stdout.write("Importing review criteria scores...")
        for uuid, scores_by_name in self.review_scores_to_write.items():
            try:
                review = Review.objects.get(uuid=uuid)
                # Not saved: saving sets the review's contribution from its
                # state, over the one the dump gives. A savepoint keeps a
                # refused write from ending the other reviews' transaction.
                with transaction.atomic():
                    Review.objects.filter(pk=review.pk).update(
                        criteria_scores=self._review_criteria_scores(
                            review, scores_by_name
                        )
                    )
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(f"Failed to import review {uuid}: {e}")
                )
                self.stats["reviews"]["errors"] += 1

    def _review_criteria_scores(self, review, scores_by_name):
        """``scores_by_name`` keyed by criterion UUID, as the review stores them.

        A dump names the criteria: their UUIDs are minted when the call's
        workflow is imported, so they differ from one load to the next.
        """
        criteria = {
            criterion.name: UUID(str(criterion.uuid)).hex
            for criterion in contributions.review_criteria(review)
        }
        unknown = sorted(set(scores_by_name) - set(criteria))
        if unknown:
            raise ValueError(f"its step has no criterion named {', '.join(unknown)}")
        return {criteria[name]: score for name, score in scores_by_name.items()}

    def import_call_proposal_roles(self, roles_data):
        """Configure the evaluator roles of a call, matched by ``(call, key)``.

        Like workflow steps, the configuration is always applied: an existing
        role is updated rather than skipped.
        """
        self.stdout.write("Importing call evaluator roles...")
        config_fields = (
            "name",
            "description",
            "eligible_from",
            "min_holders",
            "max_holders",
            "allows_lead",
        )
        for role_data in roles_data:
            key = role_data.get("key")
            try:
                call = Call.objects.filter(uuid=role_data.get("call_uuid")).first()
                if not call or not key:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping evaluator role {key}: no call or key"
                        )
                    )
                    self.stats["call_proposal_roles"]["errors"] += 1
                    continue
                values = {
                    field: role_data[field]
                    for field in config_fields
                    if field in role_data
                }
                existing = CallProposalRole.objects.filter(call=call, key=key).first()
                if not self.dry_run:
                    if existing:
                        for field, value in values.items():
                            setattr(existing, field, value)
                        existing.full_clean()
                        existing.save()
                    else:
                        if role_data.get("uuid"):
                            values["uuid"] = role_data["uuid"]
                        role = CallProposalRole(call=call, key=key, **values)
                        role.full_clean()
                        role.save()
                    self._keep_created(CallProposalRole, role_data, call=call, key=key)
                self.stats["call_proposal_roles"][
                    "updated" if existing else "created"
                ] += 1
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(f"Failed to import evaluator role {key}: {e}")
                )
                self.stats["call_proposal_roles"]["errors"] += 1

    @staticmethod
    def _call_proposal_role(call, key):
        role = CallProposalRole.objects.filter(call=call, key=key).first()
        if role is None:
            raise ValueError(f"call has no evaluator role {key}")
        return role

    @staticmethod
    def _contributor_source(call, contributor_source):
        """A ``proposal_role:`` source pointed at the call's evaluator role,
        which the entry may name by id, uuid or key."""
        try:
            kind, _ = parse_contributor_source(contributor_source)
        except ValueError:
            # clean() reports it.
            return contributor_source
        if kind != ContributorSources.PROPOSAL_ROLE:
            return contributor_source
        role = proposal_roles.resolve_role(call, contributor_source)
        if role is None:
            raise ValueError(
                f"call has no evaluator role {contributor_source.partition(':')[2]}"
            )
        return f"{proposal_roles.ROLE_REF_PREFIX}{role.pk}"

    @staticmethod
    def _clean_step(step):
        """The checks the API runs on a step: which steps collect reviewer
        suggestions or release their report, who completes and contributes."""
        try:
            step.clean()
        except DjangoValidationError as exc:
            raise ValueError(
                "; ".join(
                    f"{field}: {' '.join(messages)}"
                    for field, messages in exc.message_dict.items()
                )
                if hasattr(exc, "error_dict")
                else " ".join(exc.messages)
            )

    def _import_step_criteria(self, step, criteria_data):
        """The criteria ``step``'s reviews are scored on, matched by name, as a
        review's scores name them. Those the entry does not list are removed
        once the reviews' scores are in, unless a review is still scored on them
        (`remove_unlisted_criteria`). The API, unlike the import, refuses any
        change but a reorder once a review on the step is scored."""
        existing = {criterion.name: criterion for criterion in step.criteria.all()}
        listed = set()
        for criterion_data in criteria_data:
            name = criterion_data.get("name")
            if not name:
                raise ValueError("a criterion has no name")
            criterion = existing.get(name) or WorkflowCriterion(
                workflow_step=step, name=name
            )
            # A field the entry leaves out keeps its value; the API does so
            # for weight only, but an export always lists order.
            for field in ("order", "weight"):
                if field in criterion_data:
                    setattr(criterion, field, criterion_data[field])
            criterion.full_clean()
            criterion.save()
            # A name listed again updates the same criterion, as in the API.
            existing[name] = criterion
            listed.add(name)
        for name, criterion in existing.items():
            if name in listed:
                # A later entry for the step stands over an earlier one.
                self.unlisted_criteria.discard(criterion.pk)
            else:
                self.unlisted_criteria.add(criterion.pk)

    def remove_unlisted_criteria(self):
        """Remove the criteria a step entry did not list, unless a review is
        scored on them."""
        self.stdout.write("Removing unlisted criteria...")
        for criterion in WorkflowCriterion.objects.filter(
            pk__in=self.unlisted_criteria
        ):
            if not Review.objects.filter(
                criteria_scores__has_key=contributions.criterion_key(criterion)
            ).exists():
                criterion.delete()

    def import_call_workflow_steps(self, steps_data):
        """Configure per-call workflow steps.

        Every call auto-seeds the default ``CallWorkflowStep`` rows via a
        post-save signal on creation; an entry matched by ``(call, key)``
        overrides such a row's settings for calls that want a non-default
        workflow (e.g. enabling the review steps). A missing ``(call, key)`` is
        created: as the default step of that key (such as ``award_response``,
        which the signal skips) unless the entry gives its ``kind``, so a call
        can hold several steps of one kind under names of its own. Entries
        written before steps had a kind name the step in ``step`` and its
        actor in ``responsible_role``; both are still read. The configuration
        is always applied — unlike most entities these are never "skipped" on
        re-import, since the point is to override defaults.
        """
        self.stdout.write("Importing call workflow steps...")
        listed_keys = defaultdict(set)
        for step_data in steps_data:
            key = step_data.get("key") or step_data.get("step")
            if step_data.get("call_uuid") and key:
                listed_keys[self._normalize_uuid(step_data["call_uuid"])].add(key)
            try:
                call_uuid = step_data.get("call_uuid")
                if not call_uuid or not key:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping call workflow step without call_uuid or key"
                        )
                    )
                    self.stats["call_workflow_steps"]["errors"] += 1
                    continue

                call = Call.objects.filter(uuid=call_uuid).first()
                if not call:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping call workflow step {key}: call {call_uuid} not found"
                        )
                    )
                    self.stats["call_workflow_steps"]["errors"] += 1
                    continue

                values = {
                    field: step_data[field]
                    for field in CALL_WORKFLOW_STEP_FIELDS
                    if field in step_data
                }
                if "completer" not in values and "responsible_role" in step_data:
                    values["completer"] = step_data["responsible_role"]
                # Written before steps counted contributions.
                if "min_contributions" not in values and "min_reviewers" in step_data:
                    values["min_contributions"] = step_data["min_reviewers"]

                # Evaluator roles of the call, named by key.
                if "completer_proposal_role" in step_data:
                    role_key = step_data["completer_proposal_role"]
                    values["completer_proposal_role"] = (
                        self._call_proposal_role(call, role_key) if role_key else None
                    )
                if "contributor_source" in values:
                    values["contributor_source"] = self._contributor_source(
                        call, values["contributor_source"]
                    )
                assigns_roles = None
                if "assigns_roles" in step_data:
                    assigns_roles = [
                        self._call_proposal_role(call, role_key)
                        for role_key in step_data["assigns_roles"] or []
                    ]

                # Resolve the optional workflow-step checklist (a WORKFLOW_STEP
                # checklist the completer fills in during the step).
                checklist_uuid = step_data.get("checklist_uuid")
                if checklist_uuid:
                    checklist = Checklist.objects.filter(uuid=checklist_uuid).first()
                    if checklist:
                        values["checklist"] = checklist
                    else:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Call workflow step {key}: "
                                f"checklist {checklist_uuid} not found"
                            )
                        )

                existing = CallWorkflowStep.objects.filter(call=call, key=key).first()
                if self.dry_run:
                    self.stats["call_workflow_steps"][
                        "updated" if existing else "created"
                    ] += 1
                    continue

                with transaction.atomic():
                    if existing:
                        order = values.get("order")
                        if order is not None and order != existing.order:
                            CallWorkflowStep.make_room(
                                call.pk, order, exclude_pk=existing.pk
                            )
                        for field, value in values.items():
                            setattr(existing, field, value)
                        self._clean_step(existing)
                        existing.save()
                        step = existing
                    elif "kind" in values or key not in DEFAULT_CALL_STEPS_MAP:
                        order = values.pop("order", None)
                        if order is None:
                            order = CallWorkflowStep.next_order(call.pk)
                        else:
                            CallWorkflowStep.make_room(call.pk, order)
                        step = CallWorkflowStep(
                            call=call, key=key, order=order, **values
                        )
                        step.apply_kind_defaults()
                        self._clean_step(step)
                        step.save()
                        notification_rules.seed_default_rules(step)
                    else:
                        step = CallWorkflowStep.create_default(call, key, **values)
                        self._clean_step(step)
                        notification_rules.seed_default_rules(step)
                    self._keep_created(CallWorkflowStep, step_data, pk=step.pk)
                    if assigns_roles is not None:
                        CallWorkflowStep.check_assigned_roles(
                            step.kind, call.pk, assigns_roles
                        )
                        step.assigns_roles.set(assigns_roles)
                    if "input_steps" in step_data:
                        # Earlier steps of the call, named by key: an entry
                        # comes after the steps it reads.
                        input_keys = step_data["input_steps"] or []
                        inputs = list(
                            CallWorkflowStep.objects.filter(
                                call=call, key__in=input_keys
                            )
                        )
                        missing = set(input_keys) - {s.key for s in inputs}
                        if missing:
                            raise ValueError(
                                f"input steps not found: {', '.join(sorted(missing))}"
                            )
                        CallWorkflowStep.check_input_steps(
                            step.pk, call.pk, step.order, inputs, phase=step.phase
                        )
                        step.input_steps.set(inputs)
                    if "approved_by_step" in step_data:
                        approving_key = step_data["approved_by_step"]
                        step.approved_by_step = (
                            CallWorkflowStep.objects.get(call=call, key=approving_key)
                            if approving_key
                            else None
                        )
                        step.check_approval(step.input_steps.all())
                        step.save(update_fields=["approved_by_step"])
                    if "criteria" in step_data:
                        self._import_step_criteria(step, step_data["criteria"] or [])
                self.stats["call_workflow_steps"][
                    "updated" if existing else "created"
                ] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import call workflow step {key}: {e}"
                    )
                )
                self.stats["call_workflow_steps"]["errors"] += 1

        # A call created from an export holds the steps its creation seeds by
        # default; those its workflow does not have go, as importing a call
        # document drops the steps it does not list. A step a proposal has
        # walked is kept.
        if not self.dry_run:
            for call_uuid in self.complete_workflow_calls & set(listed_keys):
                CallWorkflowStep.objects.filter(call__uuid=call_uuid).exclude(
                    key__in=listed_keys[call_uuid]
                ).filter(proposal_instances__isnull=True).delete()

    def _instance_input_steps(self, inst, call, call_step):
        """The call steps an imported instance reads. The runtime fixes them
        with the proposal's path, when it is submitted
        (``workflow_service``): as the row names them, by key, when it does,
        as an export writes them; otherwise as its call step has them now,
        the path a proposal submitted today would get.

        Named inputs are checked as a call step's are, but for their order:
        the call's steps may have moved since the proposal was submitted, so
        an export of such a proposal names an input the call now orders after
        the step. The row then imports, with the input kept, instead of
        failing and the preset with it. The engine reads an input only when
        it comes before the step in the proposal's path
        (``contributions.input_instances``), and the importer orders an
        instance by its call step's current order: such an input is kept,
        not read."""
        if "input_steps" not in inst:
            return list(call_step.input_steps.all())
        input_keys = inst["input_steps"] or []
        inputs = list(CallWorkflowStep.objects.filter(call=call, key__in=input_keys))
        missing = set(input_keys) - {step.key for step in inputs}
        if missing:
            raise ValueError(f"input steps not found: {', '.join(sorted(missing))}")
        CallWorkflowStep.check_input_steps(
            call_step.pk, call.pk, None, inputs, phase=call_step.phase
        )
        return inputs

    def import_proposal_workflow_step_instances(self, instances_data):
        """Seed per-proposal workflow step instances (engine state).

        These are normally created only by the ``submit`` action at runtime, so
        preset proposals — imported directly into their target state — have
        none, leaving the workflow engine invisible. This mirrors the shape
        ``submit`` / ``workflow_service`` produce: exactly one ``active``
        instance per proposal (enforced by a DB constraint), ``pending`` for
        enabled-but-not-yet-reached steps, ``skipped`` for disabled steps, and
        ``completed`` (with an ``outcome``) for finished ones. ``step`` is the
        key of the call step; a default step the call lacks is added disabled,
        as the migration to call steps did for skipped instances. Each
        instance reads the steps its row names in ``input_steps``, or its call
        step's inputs, as ``submit`` fixes them; an existing instance updated
        by a row that names none keeps its own, unless the row moves it to
        another call step. When an instance is ``active`` the parent
        proposal's current step is set to it.
        """
        self.stdout.write("Importing proposal workflow step instances...")
        touched_proposals = set()
        for inst in instances_data:
            try:
                uuid = inst.get("uuid")
                proposal_uuid = inst.get("proposal_uuid")
                step = inst.get("step")
                if not uuid or not proposal_uuid or not step:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping workflow step instance without uuid, proposal_uuid, or step"
                        )
                    )
                    self.stats["proposal_workflow_step_instances"]["errors"] += 1
                    continue

                proposal = (
                    Proposal.objects.select_related("round__call")
                    .filter(uuid=proposal_uuid)
                    .first()
                )
                if not proposal:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping workflow step instance {uuid}: proposal {proposal_uuid} not found"
                        )
                    )
                    self.stats["proposal_workflow_step_instances"]["errors"] += 1
                    continue

                status = inst.get("status", WorkflowStepInstanceStatuses.PENDING)
                defaults = {
                    "proposal": proposal,
                    "step": step,
                    "status": status,
                    "outcome": inst.get("outcome"),
                    "outcome_reason": inst.get("outcome_reason", ""),
                    "started_at": self._parse_datetime(inst.get("started_at")),
                    "deadline": self._parse_datetime(inst.get("deadline")),
                    "completed_at": self._parse_datetime(inst.get("completed_at")),
                    "internal_notes": inst.get("internal_notes", ""),
                }

                if not self.dry_run:
                    existing = ProposalWorkflowStepInstance.objects.filter(
                        uuid=uuid
                    ).first()
                    if existing and not self.update_existing:
                        self.stats["proposal_workflow_step_instances"]["skipped"] += 1
                        continue
                    # Who completed it, and the post-award run of a step of
                    # one: looked up only when writing, as in a dry run the
                    # users and runs of the same file are not there.
                    defaults["completed_by"] = self._user_or_none(
                        inst, "completed_by_uuid"
                    )
                    run = None
                    if inst.get("run_uuid"):
                        run = self._by_uuid(
                            ProposalRun, inst["run_uuid"], "run", proposal=proposal
                        )
                    defaults["run"] = run
                    with transaction.atomic():
                        call = proposal.round.call
                        call_step = CallWorkflowStep.objects.filter(
                            call=call, key=step
                        ).first()
                        if call_step is None:
                            if step not in DEFAULT_CALL_STEPS_MAP:
                                raise ValueError(
                                    f"call {call.uuid.hex} has no step {step}"
                                )
                            call_step = CallWorkflowStep.create_default(
                                call, step, is_enabled=False
                            )
                        if run is not None and call_step.phase != run.phase:
                            raise ValueError(
                                f"step {step} is not of its run's phase {run.phase}"
                            )
                        defaults["call_step"] = call_step
                        defaults["order"] = call_step.order
                        defaults["is_allocation_decision"] = (
                            call_step.is_allocation_decision
                        )
                        if existing:
                            ProposalWorkflowStepInstance.objects.filter(
                                uuid=uuid
                            ).update(**defaults)
                            instance = ProposalWorkflowStepInstance.objects.get(
                                uuid=uuid
                            )
                            self.stats["proposal_workflow_step_instances"][
                                "updated"
                            ] += 1
                        else:
                            instance = ProposalWorkflowStepInstance.objects.create(
                                uuid=uuid, **defaults
                            )
                            self.stats["proposal_workflow_step_instances"][
                                "created"
                            ] += 1
                        self._keep_created(
                            ProposalWorkflowStepInstance, inst, uuid=uuid
                        )
                        # An instance already there keeps the inputs fixed
                        # when its proposal was submitted, unless the row
                        # names them or moves it to another call step, whose
                        # inputs those are not.
                        if (
                            "input_steps" in inst
                            or not existing
                            or existing.call_step_id != call_step.pk
                        ):
                            instance.input_steps.set(
                                self._instance_input_steps(inst, call, call_step)
                            )
                        # Keep the proposal's pointer consistent with its
                        # active step (the submit/advance actions do this).
                        if (
                            status == WorkflowStepInstanceStatuses.ACTIVE
                            and proposal.current_step_id != instance.pk
                        ):
                            proposal.current_step = instance
                            proposal.save(update_fields=["current_step"])
                        # An active step is due when the engine would have
                        # made it due on starting it, and has the
                        # contributions known then, due with it.
                        if status == WorkflowStepInstanceStatuses.ACTIVE:
                            if instance.deadline is None:
                                instance.deadline = workflow_service.step_deadline(
                                    instance,
                                    RoundStep.objects.filter(
                                        round_id=proposal.round_id,
                                        call_step=call_step,
                                    ).first(),
                                )
                                instance.save(update_fields=["deadline"])
                            contributions.create_contributions(instance)
                        touched_proposals.add(proposal.pk)
                else:
                    existing = ProposalWorkflowStepInstance.objects.filter(
                        uuid=uuid
                    ).exists()
                    if existing and not self.update_existing:
                        self.stats["proposal_workflow_step_instances"]["skipped"] += 1
                    else:
                        self.stats["proposal_workflow_step_instances"][
                            "updated" if existing else "created"
                        ] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import workflow step instance {inst.get('uuid')}: {e}"
                    )
                )
                self.stats["proposal_workflow_step_instances"]["errors"] += 1

        # Reviews are imported before the steps they contribute to exist.
        for review in Review.objects.filter(
            proposal_id__in=touched_proposals, contribution__isnull=True
        ):
            contributions.attach_review(review)

    @staticmethod
    def _by_uuid(model, uuid, what, **owner):
        """The row of ``model`` with ``uuid``, which must belong to ``owner``
        when given; a ``ValueError`` naming ``what`` when there is none.
        Read past the default manager: history names people who have left
        since, and ``User.objects`` has active users only."""
        row = model._base_manager.filter(uuid=uuid, **owner).first()
        if row is None:
            raise ValueError(f"{what} {uuid} not found")
        return row

    def _user_or_none(self, data, key):
        """The user ``data[key]`` names, or None when it names none."""
        return self._by_uuid(User, data[key], key) if data.get(key) else None

    @staticmethod
    def _user_references(*keys):
        """The ``_import_rows`` references of the optional user ``keys``,
        named by key as ``_user_or_none`` reports them."""
        return tuple((key, User, key) for key in keys)

    def _write_history_row(
        self, model, section, uuid, values, created=None, existing=None
    ):
        """Create the row, or with ``--update`` update the row found by
        ``uuid`` (or the ``existing`` one given). A ``created`` time from the
        file is kept, as history needs it."""
        stats = self.stats[section]
        if existing is None:
            existing = model.objects.filter(uuid=uuid).first()
        if existing and not self.update_existing:
            stats["skipped"] += 1
            return
        if not self.dry_run:
            with transaction.atomic():
                if existing:
                    for field, value in values.items():
                        setattr(existing, field, value)
                    existing.save()
                    row = existing
                else:
                    row = model.objects.create(uuid=uuid, **values)
                if created:
                    model.objects.filter(pk=row.pk).update(created=created)
        stats["updated" if existing else "created"] += 1

    def _import_rows(
        self, model, section, rows, required, import_row, references=(), existing=None
    ):
        """Import each row on its own: a row that fails is reported and
        counted, and the others are still imported.

        A dry run does not write, and each section is rolled back on its own,
        so the rows of the same file a row names are not there to resolve.
        It checks instead that each of the row's ``references``, given as
        ``(key, model, what)``, names a row the portal or the file has, and
        reports the row as a real run would when one names neither. Whether
        the row exists is ``existing(row)``, by default a row of ``model``
        with its uuid."""
        self.stdout.write(f"Importing {section.replace('_', ' ')}...")
        for row in rows:
            try:
                missing = [key for key in required if not row.get(key)]
                if missing:
                    raise ValueError(f"missing {', '.join(missing)}")
                if self.dry_run:
                    for key, target, what in references:
                        if row.get(key) and not self._known_on_dry_run(
                            target, row[key]
                        ):
                            raise ValueError(f"{what} {row[key]} not found")
                    if existing is not None:
                        exists = existing(row)
                    else:
                        exists = model._base_manager.filter(uuid=row["uuid"]).exists()
                    if exists and not self.update_existing:
                        self.stats[section]["skipped"] += 1
                    else:
                        self.stats[section]["updated" if exists else "created"] += 1
                    continue
                import_row(row)
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import {section} entry {row.get('uuid')}: {e}"
                    )
                )
                self.stats[section]["errors"] += 1

    def import_round_steps(self, rows):
        """A call step in one round: its due date there and, for a step run
        once per round, when and by whom it was opened. Matched by uuid, or
        by round and step, as the round may have the row already."""

        def import_row(data):
            call_round = self._by_uuid(Round, data["round_uuid"], "round")
            call_step = CallWorkflowStep.objects.filter(
                call_id=call_round.call_id, key=data["step"]
            ).first()
            if call_step is None:
                raise ValueError(f"the round's call has no step {data['step']}")
            self._write_history_row(
                RoundStep,
                "round_steps",
                data["uuid"],
                {
                    "round": call_round,
                    "call_step": call_step,
                    "due_at": self._parse_datetime(data.get("due_at")),
                    "opened_at": self._parse_datetime(data.get("opened_at")),
                    "opened_by": self._user_or_none(data, "opened_by_uuid"),
                    "opened_reason": data.get("opened_reason", ""),
                    "sent_notifications": data.get("sent_notifications", []),
                },
                created=self._created_of(data),
                existing=RoundStep.objects.filter(uuid=data["uuid"]).first()
                or RoundStep.objects.filter(
                    round=call_round, call_step=call_step
                ).first(),
            )

        def existing(data):
            return (
                RoundStep.objects.filter(uuid=data["uuid"]).exists()
                or RoundStep.objects.filter(
                    round__uuid=data["round_uuid"], call_step__key=data["step"]
                ).exists()
            )

        self._import_rows(
            RoundStep,
            "round_steps",
            rows,
            ("uuid", "round_uuid", "step"),
            import_row,
            references=(
                ("round_uuid", Round, "round"),
                *self._user_references("opened_by_uuid"),
            ),
            existing=existing,
        )

    def import_proposal_runs(self, rows):
        """The post-award runs of a proposal: each extension asked for, and
        the closing run for its final report."""

        def import_row(data):
            proposal = self._by_uuid(Proposal, data["proposal_uuid"], "proposal")
            if data["phase"] not in (WorkflowPhases.EXTENSION, WorkflowPhases.CLOSING):
                raise ValueError(f"a run is post-award, not {data['phase']}")
            self._write_history_row(
                ProposalRun,
                "proposal_runs",
                data["uuid"],
                {
                    "proposal": proposal,
                    "phase": data["phase"],
                    "state": data.get("state", ProposalRunStates.OPEN),
                    "opened_by": self._user_or_none(data, "opened_by_uuid"),
                    "closed_at": self._parse_datetime(data.get("closed_at")),
                    "requested_end_date": self._parse_date(
                        data.get("requested_end_date")
                    ),
                    "requested_limits": data.get("requested_limits", {}),
                    "granted_end_date": self._parse_date(data.get("granted_end_date")),
                    "granted_by": self._user_or_none(data, "granted_by_uuid"),
                    "granted_limits": data.get("granted_limits", {}),
                    "applied_changes": data.get("applied_changes", {}),
                },
                created=self._created_of(data),
            )

        self._import_rows(
            ProposalRun,
            "proposal_runs",
            rows,
            ("uuid", "proposal_uuid", "phase"),
            import_row,
            references=(
                ("proposal_uuid", Proposal, "proposal"),
                *self._user_references("opened_by_uuid", "granted_by_uuid"),
            ),
        )

    def import_proposal_role_assignments(self, rows):
        """Who held which of the call's evaluator roles on a proposal, lead or
        not, revoked or not: written as recorded, not assigned anew, so the
        checks of assigning today do not apply to the history."""

        def import_row(data):
            proposal = self._by_uuid(Proposal, data["proposal_uuid"], "proposal")
            assigned_in = None
            if data.get("assigned_in_uuid"):
                assigned_in = self._by_uuid(
                    ProposalWorkflowStepInstance,
                    data["assigned_in_uuid"],
                    "step instance",
                    proposal=proposal,
                )
            role = self._call_proposal_role(proposal.round.call, data["role"])
            user = self._by_uuid(User, data["user_uuid"], "user")
            if not data.get("revoked_at"):
                self._check_active_holder(proposal, role, user, data)
            self._write_history_row(
                ProposalRoleAssignment,
                "proposal_role_assignments",
                data["uuid"],
                {
                    "proposal": proposal,
                    "role": role,
                    "user": user,
                    "is_lead": data.get("is_lead", False),
                    "assigned_by": self._user_or_none(data, "assigned_by_uuid"),
                    "assigned_in": assigned_in,
                    "revoked_at": self._parse_datetime(data.get("revoked_at")),
                    "revoked_by": self._user_or_none(data, "revoked_by_uuid"),
                    "revoked_reason": data.get("revoked_reason", ""),
                    "coi_confirmation_required": data.get(
                        "coi_confirmation_required", False
                    ),
                    "coi_confirmed_at": self._parse_datetime(
                        data.get("coi_confirmed_at")
                    ),
                    "coi_declaration_text": data.get("coi_declaration_text", ""),
                    "coi_declaration_only": data.get("coi_declaration_only", False),
                },
                created=self._created_of(data),
            )

        self._import_rows(
            ProposalRoleAssignment,
            "proposal_role_assignments",
            rows,
            ("uuid", "proposal_uuid", "role", "user_uuid"),
            import_row,
            references=(
                ("proposal_uuid", Proposal, "proposal"),
                ("assigned_in_uuid", ProposalWorkflowStepInstance, "step instance"),
                ("user_uuid", User, "user"),
                *self._user_references("assigned_by_uuid", "revoked_by_uuid"),
            ),
        )
        if not self.dry_run:
            self._create_holder_slots({row.get("proposal_uuid") for row in rows})

    @staticmethod
    def _check_active_holder(proposal, role, user, data):
        """A holder who still holds the role must be one who may hold it
        today; a revoked one is history and kept as recorded."""
        if proposal_roles.is_on_applicant_team(user, proposal):
            raise ValueError(
                f"user {user.uuid.hex} is on the applicant team of the proposal"
            )
        if not proposal_roles.is_eligible(user, role, proposal):
            raise ValueError(
                f"user {user.uuid.hex} may not hold the role {role.key}: it is for "
                f"{role.get_eligible_from_display().lower()}"
            )
        if data.get("is_lead") and not role.allows_lead:
            raise ValueError(f"the role {role.key} has no lead")

    @staticmethod
    def _create_holder_slots(proposal_uuids):
        """The slots of the active steps whose contributors are an evaluator
        role's holders: the steps were imported before the holders, so they
        have none for them yet."""
        for instance in ProposalWorkflowStepInstance.objects.filter(
            proposal__uuid__in=[u for u in proposal_uuids if u],
            status=WorkflowStepInstanceStatuses.ACTIVE,
            call_step__contributor_source__startswith=(
                f"{ContributorSources.PROPOSAL_ROLE}:"
            ),
        ).select_related("call_step", "proposal"):
            contributions.create_contributions(instance)

    def import_proposal_change_requests(self, rows):
        """Each round of changes asked for: of the applicant at a step, or of
        a contributor whose contribution was reopened."""

        def import_row(data):
            proposal = self._by_uuid(Proposal, data["proposal_uuid"], "proposal")
            step_instance = self._by_uuid(
                ProposalWorkflowStepInstance,
                data["step_instance_uuid"],
                "step instance",
                proposal=proposal,
            )
            contribution = None
            if data.get("contribution_uuid"):
                contribution = self._by_uuid(
                    StepContribution,
                    data["contribution_uuid"],
                    "contribution",
                    proposal_step=step_instance,
                )
            self._write_history_row(
                ProposalChangeRequest,
                "proposal_change_requests",
                data["uuid"],
                {
                    "proposal": proposal,
                    "step_instance": step_instance,
                    "contribution": contribution,
                    "requested_by": self._user_or_none(data, "requested_by_uuid"),
                    "message": data["message"],
                    "unlocked_parts": _current_part_names(
                        data.get("unlocked_parts", [])
                    ),
                    "due_at": self._parse_datetime(data.get("due_at")),
                    "closed_at": self._parse_datetime(data.get("closed_at")),
                    "closed_by": self._user_or_none(data, "closed_by_uuid"),
                    "resolution": data.get("resolution", ""),
                },
                created=self._created_of(data),
            )

        self._import_rows(
            ProposalChangeRequest,
            "proposal_change_requests",
            rows,
            ("uuid", "proposal_uuid", "step_instance_uuid", "message"),
            import_row,
            references=(
                ("proposal_uuid", Proposal, "proposal"),
                ("step_instance_uuid", ProposalWorkflowStepInstance, "step instance"),
                ("contribution_uuid", StepContribution, "contribution"),
                *self._user_references("requested_by_uuid", "closed_by_uuid"),
            ),
        )

    def adopt_step_contribution_answers(self):
        """Move answers to step forms kept on proposals into contributions."""
        proposal_ids = (
            ChecklistCompletion.objects.filter(
                scope_content_type=ContentType.objects.get_for_model(Proposal),
                checklist_id__in=CallWorkflowStep.objects.filter(
                    checklist__isnull=False
                ).values("checklist_id"),
            )
            .values_list("scope_object_id", flat=True)
            .distinct()
        )
        moved = 0
        for proposal in Proposal.objects.filter(id__in=proposal_ids).select_related(
            "round__call"
        ):
            moved += contributions.adopt_proposal_answers(proposal)
        if moved:
            self.stdout.write(
                f"Moved {moved} answers to step forms into contributions."
            )

    def import_user_agreements(self, user_agreements_data):
        """Import user agreement data (Terms of Service, Privacy Policy)."""
        self.stdout.write("Importing user agreements...")

        for agreement_data in user_agreements_data:
            try:
                uuid = agreement_data.get("uuid")
                agreement_type = agreement_data.get("agreement_type")

                if not uuid or not agreement_type:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping user agreement without UUID or agreement_type"
                        )
                    )
                    self.stats["user_agreements"]["errors"] += 1
                    continue

                # Validate agreement_type
                valid_types = UserAgreement.UserAgreements.values
                if agreement_type not in valid_types:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping user agreement {uuid}: invalid agreement_type '{agreement_type}'"
                        )
                    )
                    self.stats["user_agreements"]["errors"] += 1
                    continue

                defaults = {
                    "content": agreement_data.get("content", ""),
                    "agreement_type": agreement_type,
                }

                if not self.dry_run:
                    # Check if agreement with this type already exists
                    existing_by_type = UserAgreement.objects.filter(
                        agreement_type=agreement_type
                    ).first()
                    existing_by_uuid = UserAgreement.objects.filter(uuid=uuid).first()

                    if existing_by_uuid:
                        if self.update_existing:
                            with transaction.atomic():
                                UserAgreement.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self.stats["user_agreements"]["updated"] += 1
                        else:
                            self.stats["user_agreements"]["skipped"] += 1
                    elif existing_by_type:
                        # Agreement type already exists with different UUID
                        if self.update_existing:
                            with transaction.atomic():
                                UserAgreement.objects.filter(
                                    agreement_type=agreement_type
                                ).update(**defaults)
                            self.stats["user_agreements"]["updated"] += 1
                        else:
                            self.stats["user_agreements"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            UserAgreement.objects.create(uuid=uuid, **defaults)
                        self.stats["user_agreements"]["created"] += 1
                else:
                    existing = UserAgreement.objects.filter(uuid=uuid).exists()
                    existing_type = UserAgreement.objects.filter(
                        agreement_type=agreement_type
                    ).exists()
                    if existing or existing_type:
                        if self.update_existing:
                            self.stats["user_agreements"]["updated"] += 1
                        else:
                            self.stats["user_agreements"]["skipped"] += 1
                    else:
                        self.stats["user_agreements"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import user agreement {agreement_data.get('uuid')}: {e}"
                    )
                )
                self.stats["user_agreements"]["errors"] += 1

    def import_science_domains(self, domains_data):
        """Import science domains with their sub-domains, matched by code.

        Each entry is ``{"code", "name", "description", "sub_domains":
        [{"code", "name"}]}``, the shape of the taxonomies in
        ``waldur_core.structure.presets``; files written before domains had a
        description leave it out, and an update then keeps the one the portal
        has. A domain or sub-domain whose code the portal already has is left
        alone unless ``--update`` is given.
        """
        if not domains_data:
            return
        self.stdout.write("Importing science domains...")
        stats = self.stats["science_domains"]

        def upsert(model, code, defaults):
            existing = model.objects.filter(code=code).first()
            if existing is None:
                if not self.dry_run:
                    existing = model.objects.create(code=code, **defaults)
                stats["created"] += 1
            elif self.update_existing:
                if not self.dry_run:
                    model.objects.filter(pk=existing.pk).update(**defaults)
                stats["updated"] += 1
            else:
                stats["skipped"] += 1
            return existing

        for domain_data in domains_data:
            code = domain_data.get("code")
            try:
                if not code or not domain_data.get("name"):
                    raise ValueError("a science domain needs a code and a name")
                with transaction.atomic():
                    domain_values = {"name": domain_data["name"]}
                    if "description" in domain_data:
                        domain_values["description"] = domain_data["description"] or ""
                    domain = upsert(ScienceDomain, code, domain_values)
                    for sub_data in domain_data.get("sub_domains", []):
                        sub_code = sub_data.get("code")
                        if not sub_code or not sub_data.get("name"):
                            raise ValueError(
                                f"a sub-domain of {code} needs a code and a name"
                            )
                        if domain is None:
                            # Dry run of a new domain: nothing to attach to.
                            stats["created"] += 1
                            continue
                        upsert(
                            ScienceSubDomain,
                            sub_code,
                            {"name": sub_data["name"], "domain": domain},
                        )
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(f"Failed to import science domain {code}: {e}")
                )
                stats["errors"] += 1

    def import_expertise_categories(self, categories_data):
        """Import expertise category data."""
        self.stdout.write("Importing expertise categories...")
        for cat_data in categories_data:
            try:
                uuid = cat_data.get("uuid")
                code = cat_data.get("code")

                if not uuid or not code:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping expertise category without UUID or code"
                        )
                    )
                    self.stats["expertise_categories"]["errors"] += 1
                    continue

                parent_uuid = cat_data.get("parent_uuid")
                parent = None
                if parent_uuid:
                    parent = ExpertiseCategory.objects.filter(uuid=parent_uuid).first()

                defaults = {
                    "name": cat_data.get("name", ""),
                    "description": cat_data.get("description", ""),
                    "code": code,
                    "parent": parent,
                    "level": cat_data.get("level", 0),
                }

                if not self.dry_run:
                    existing = ExpertiseCategory.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                ExpertiseCategory.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self._keep_recorded_times(ExpertiseCategory, cat_data, uuid)
                            self.stats["expertise_categories"]["updated"] += 1
                        else:
                            self.stats["expertise_categories"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            ExpertiseCategory.objects.create(uuid=uuid, **defaults)
                        self._keep_recorded_times(ExpertiseCategory, cat_data, uuid)
                        self.stats["expertise_categories"]["created"] += 1
                else:
                    existing = ExpertiseCategory.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["expertise_categories"]["updated"] += 1
                        else:
                            self.stats["expertise_categories"]["skipped"] += 1
                    else:
                        self.stats["expertise_categories"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import expertise category {cat_data.get('uuid')}: {e}"
                    )
                )
                self.stats["expertise_categories"]["errors"] += 1

    def import_reviewer_profiles(self, profiles_data):
        """Import reviewer profile data."""
        self.stdout.write("Importing reviewer profiles...")
        for profile_data in profiles_data:
            try:
                uuid = profile_data.get("uuid")
                user_uuid = profile_data.get("user_uuid")

                if not uuid or not user_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping reviewer profile without UUID or user_uuid"
                        )
                    )
                    self.stats["reviewer_profiles"]["errors"] += 1
                    continue

                user = User.all_objects.filter(uuid=user_uuid).first()
                if not user:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping reviewer profile {uuid}: user {user_uuid} not found"
                        )
                    )
                    self.stats["reviewer_profiles"]["errors"] += 1
                    continue

                defaults = {
                    "user": user,
                    # Stored as none when missing: orcid_id is unique, and
                    # the update below bypasses ReviewerProfile.save().
                    "orcid_id": profile_data.get("orcid_id") or None,
                    "biography": profile_data.get("biography", ""),
                    "alternative_names": profile_data.get("alternative_names", []),
                    "description": profile_data.get("description", ""),
                    "is_published": profile_data.get("is_published", False),
                    "available_for_reviews": profile_data.get(
                        "available_for_reviews", True
                    ),
                    "standing": profile_data.get("standing", ReviewerStandings.ACTIVE),
                    "standing_reason": profile_data.get("standing_reason", ""),
                    "standing_changed_by": User.all_objects.filter(
                        uuid=profile_data["standing_changed_by_uuid"]
                    ).first()
                    if profile_data.get("standing_changed_by_uuid")
                    else None,
                    "standing_changed_at": self._parse_datetime(
                        profile_data.get("standing_changed_at")
                    ),
                }

                # Parse published_at if provided
                published_at = profile_data.get("published_at")
                if published_at:
                    defaults["published_at"] = self._parse_datetime(published_at)

                if not self.dry_run:
                    existing = ReviewerProfile.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                ReviewerProfile.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self._keep_recorded_times(
                                ReviewerProfile, profile_data, uuid
                            )
                            self.stats["reviewer_profiles"]["updated"] += 1
                        else:
                            self.stats["reviewer_profiles"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            ReviewerProfile.objects.create(uuid=uuid, **defaults)
                        self._keep_recorded_times(ReviewerProfile, profile_data, uuid)
                        self.stats["reviewer_profiles"]["created"] += 1
                else:
                    existing = ReviewerProfile.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["reviewer_profiles"]["updated"] += 1
                        else:
                            self.stats["reviewer_profiles"]["skipped"] += 1
                    else:
                        self.stats["reviewer_profiles"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import reviewer profile {profile_data.get('uuid')}: {e}"
                    )
                )
                self.stats["reviewer_profiles"]["errors"] += 1

    def import_reviewer_affiliations(self, affiliations_data):
        """Import reviewer affiliation data."""
        self.stdout.write("Importing reviewer affiliations...")
        for aff_data in affiliations_data:
            try:
                uuid = aff_data.get("uuid")
                reviewer_uuid = aff_data.get("reviewer_profile_uuid")

                if not uuid or not reviewer_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping reviewer affiliation without UUID or reviewer_profile_uuid"
                        )
                    )
                    self.stats["reviewer_affiliations"]["errors"] += 1
                    continue

                reviewer = ReviewerProfile.objects.filter(uuid=reviewer_uuid).first()
                if not reviewer:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping affiliation {uuid}: reviewer {reviewer_uuid} not found"
                        )
                    )
                    self.stats["reviewer_affiliations"]["errors"] += 1
                    continue

                organization = None
                org_uuid = aff_data.get("organization_uuid")
                if org_uuid:
                    organization = Customer.objects.filter(uuid=org_uuid).first()

                defaults = {
                    "reviewer_profile": reviewer,
                    "organization": organization,
                    "organization_name": aff_data.get("organization_name", ""),
                    "organization_identifier": aff_data.get(
                        "organization_identifier", ""
                    ),
                    "department": aff_data.get("department", ""),
                    "position_title": aff_data.get("position_title", ""),
                    "start_date": aff_data.get("start_date"),
                    "end_date": aff_data.get("end_date"),
                    "is_primary": aff_data.get("is_primary", False),
                    "affiliation_type": aff_data.get(
                        "affiliation_type", ReviewerAffiliationTypes.EMPLOYMENT
                    ),
                }

                if not self.dry_run:
                    existing = ReviewerAffiliation.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                ReviewerAffiliation.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self._keep_recorded_times(
                                ReviewerAffiliation, aff_data, uuid
                            )
                            self.stats["reviewer_affiliations"]["updated"] += 1
                        else:
                            self.stats["reviewer_affiliations"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            ReviewerAffiliation.objects.create(uuid=uuid, **defaults)
                        self._keep_recorded_times(ReviewerAffiliation, aff_data, uuid)
                        self.stats["reviewer_affiliations"]["created"] += 1
                else:
                    existing = ReviewerAffiliation.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["reviewer_affiliations"]["updated"] += 1
                        else:
                            self.stats["reviewer_affiliations"]["skipped"] += 1
                    else:
                        self.stats["reviewer_affiliations"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import reviewer affiliation {aff_data.get('uuid')}: {e}"
                    )
                )
                self.stats["reviewer_affiliations"]["errors"] += 1

    def import_reviewer_expertise(self, expertise_data):
        """Import reviewer expertise data."""
        self.stdout.write("Importing reviewer expertise...")
        for exp_data in expertise_data:
            try:
                uuid = exp_data.get("uuid")
                reviewer_uuid = exp_data.get("reviewer_profile_uuid")

                if not uuid or not reviewer_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping reviewer expertise without UUID or reviewer_profile_uuid"
                        )
                    )
                    self.stats["reviewer_expertise"]["errors"] += 1
                    continue

                reviewer = ReviewerProfile.objects.filter(uuid=reviewer_uuid).first()
                if not reviewer:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping expertise {uuid}: reviewer {reviewer_uuid} not found"
                        )
                    )
                    self.stats["reviewer_expertise"]["errors"] += 1
                    continue

                category = None
                cat_uuid = exp_data.get("expertise_category_uuid")
                if cat_uuid:
                    category = ExpertiseCategory.objects.filter(uuid=cat_uuid).first()

                defaults = {
                    "reviewer_profile": reviewer,
                    "expertise_keyword": exp_data.get("expertise_keyword", ""),
                    "expertise_category": category,
                    "proficiency_level": exp_data.get(
                        "proficiency_level", ExpertiseProficiencyLevels.FAMILIAR
                    ),
                    "years_experience": exp_data.get("years_experience"),
                    "last_active_date": exp_data.get("last_active_date"),
                }

                if not self.dry_run:
                    existing = ReviewerExpertise.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                ReviewerExpertise.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self._keep_recorded_times(ReviewerExpertise, exp_data, uuid)
                            self.stats["reviewer_expertise"]["updated"] += 1
                        else:
                            self.stats["reviewer_expertise"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            ReviewerExpertise.objects.create(uuid=uuid, **defaults)
                        self._keep_recorded_times(ReviewerExpertise, exp_data, uuid)
                        self.stats["reviewer_expertise"]["created"] += 1
                else:
                    existing = ReviewerExpertise.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["reviewer_expertise"]["updated"] += 1
                        else:
                            self.stats["reviewer_expertise"]["skipped"] += 1
                    else:
                        self.stats["reviewer_expertise"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import reviewer expertise {exp_data.get('uuid')}: {e}"
                    )
                )
                self.stats["reviewer_expertise"]["errors"] += 1

    def import_reviewer_publications(self, publications_data):
        """Import reviewer publication data."""
        self.stdout.write("Importing reviewer publications...")
        for pub_data in publications_data:
            try:
                uuid = pub_data.get("uuid")
                reviewer_uuid = pub_data.get("reviewer_profile_uuid")

                if not uuid or not reviewer_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping reviewer publication without UUID or reviewer_profile_uuid"
                        )
                    )
                    self.stats["reviewer_publications"]["errors"] += 1
                    continue

                reviewer = ReviewerProfile.objects.filter(uuid=reviewer_uuid).first()
                if not reviewer:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping publication {uuid}: reviewer {reviewer_uuid} not found"
                        )
                    )
                    self.stats["reviewer_publications"]["errors"] += 1
                    continue

                defaults = {
                    "reviewer_profile": reviewer,
                    "title": pub_data.get("title", ""),
                    "doi": pub_data.get("doi"),
                    "publication_year": pub_data.get("publication_year", 2024),
                    "venue": pub_data.get("venue", ""),
                    "venue_type": pub_data.get(
                        "venue_type", PublicationVenueTypes.JOURNAL
                    ),
                    "abstract": pub_data.get("abstract", ""),
                    "coauthors": pub_data.get("coauthors", []),
                    "external_ids": pub_data.get("external_ids", {}),
                    "is_excluded_from_matching": pub_data.get(
                        "is_excluded_from_matching", False
                    ),
                }

                if not self.dry_run:
                    existing = ReviewerPublication.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                ReviewerPublication.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self._keep_recorded_times(
                                ReviewerPublication, pub_data, uuid
                            )
                            self.stats["reviewer_publications"]["updated"] += 1
                        else:
                            self.stats["reviewer_publications"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            ReviewerPublication.objects.create(uuid=uuid, **defaults)
                        self._keep_recorded_times(ReviewerPublication, pub_data, uuid)
                        self.stats["reviewer_publications"]["created"] += 1
                else:
                    existing = ReviewerPublication.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["reviewer_publications"]["updated"] += 1
                        else:
                            self.stats["reviewer_publications"]["skipped"] += 1
                    else:
                        self.stats["reviewer_publications"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import reviewer publication {pub_data.get('uuid')}: {e}"
                    )
                )
                self.stats["reviewer_publications"]["errors"] += 1

    def import_call_coi_configurations(self, configs_data):
        """Import call COI configuration data."""
        self.stdout.write("Importing call COI configurations...")
        for config_data in configs_data:
            try:
                uuid = config_data.get("uuid")
                call_uuid = config_data.get("call_uuid")

                if not uuid or not call_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping call COI config without UUID or call_uuid"
                        )
                    )
                    self.stats["call_coi_configurations"]["errors"] += 1
                    continue

                call = Call.objects.filter(uuid=call_uuid).first()
                if not call:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping COI config {uuid}: call {call_uuid} not found"
                        )
                    )
                    self.stats["call_coi_configurations"]["errors"] += 1
                    continue

                # This path writes the type-handling rules straight to the ORM,
                # so the serializer's checks never run. Apply the model's own
                # invariant here too, otherwise an imported preset can produce a
                # configuration the API would have rejected.
                rules = {
                    field: config_data.get(field, [])
                    for field in CallCOIConfiguration.RULE_FIELDS
                }
                problems = []
                unknown = CallCOIConfiguration.find_unknown_types(rules)
                if unknown:
                    listed = "; ".join(
                        f"{field}: {', '.join(types)}"
                        for field, types in sorted(unknown.items())
                    )
                    problems.append(f"unknown conflict types ({listed})")
                overlaps = CallCOIConfiguration.find_rule_overlaps(rules)
                if overlaps:
                    listed = "; ".join(
                        f"{coi_type} in {', '.join(sorted(fields))}"
                        for coi_type, fields in sorted(overlaps.items())
                    )
                    problems.append(
                        f"each conflict type may only be assigned to one rule ({listed})"
                    )
                disclosure = config_data.get(
                    "invitation_proposal_disclosure",
                    ProposalDisclosureLevels.TITLES_ONLY,
                )
                known_levels = ProposalDisclosureLevels.values
                if disclosure not in known_levels:
                    problems.append(
                        f"unknown invitation disclosure level {disclosure!r} "
                        f"(expected one of {', '.join(known_levels)})"
                    )
                if problems:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping COI config {uuid}: {'; '.join(problems)}"
                        )
                    )
                    self.stats["call_coi_configurations"]["errors"] += 1
                    continue

                defaults = {
                    "call": call,
                    **rules,
                    "coauthorship_lookback_years": config_data.get(
                        "coauthorship_lookback_years", 3
                    ),
                    "coauthorship_threshold_papers": config_data.get(
                        "coauthorship_threshold_papers", 1
                    ),
                    "institutional_lookback_years": config_data.get(
                        "institutional_lookback_years", 2
                    ),
                    "include_same_department": config_data.get(
                        "include_same_department", True
                    ),
                    "include_same_institution": config_data.get(
                        "include_same_institution", True
                    ),
                    "auto_detect_coauthorship": config_data.get(
                        "auto_detect_coauthorship", True
                    ),
                    "auto_detect_institutional": config_data.get(
                        "auto_detect_institutional", True
                    ),
                    "auto_detect_named_personnel": config_data.get(
                        "auto_detect_named_personnel", True
                    ),
                    "invitation_proposal_disclosure": disclosure,
                }

                if not self.dry_run:
                    existing = CallCOIConfiguration.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                CallCOIConfiguration.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                                self._keep_created(
                                    CallCOIConfiguration, config_data, uuid=uuid
                                )
                            self.stats["call_coi_configurations"]["updated"] += 1
                        else:
                            self.stats["call_coi_configurations"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            CallCOIConfiguration.objects.create(uuid=uuid, **defaults)
                            self._keep_created(
                                CallCOIConfiguration, config_data, uuid=uuid
                            )
                        self.stats["call_coi_configurations"]["created"] += 1
                else:
                    existing = CallCOIConfiguration.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["call_coi_configurations"]["updated"] += 1
                        else:
                            self.stats["call_coi_configurations"]["skipped"] += 1
                    else:
                        self.stats["call_coi_configurations"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import call COI config {config_data.get('uuid')}: {e}"
                    )
                )
                self.stats["call_coi_configurations"]["errors"] += 1

    def import_call_assignment_configurations(self, configs_data):
        """Import per-call reviewer assignment configuration data."""
        self.stdout.write("Importing call assignment configurations...")
        stats = self.stats["call_assignment_configurations"]
        for config_data in configs_data:
            try:
                uuid = config_data.get("uuid")
                call_uuid = config_data.get("call_uuid")

                if not uuid or not call_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping call assignment config without UUID or call_uuid"
                        )
                    )
                    stats["errors"] += 1
                    continue

                call = Call.objects.filter(uuid=call_uuid).first()
                if not call:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping assignment config {uuid}: call {call_uuid} not found"
                        )
                    )
                    stats["errors"] += 1
                    continue

                # Written straight to the ORM, so run the values through the
                # API serializer's validation to reject what the API would.
                serializer = CallAssignmentConfigurationSerializer(
                    data={
                        field: config_data[field]
                        for field in self.ASSIGNMENT_CONFIGURATION_FIELDS
                        if field in config_data
                    }
                )
                if not serializer.is_valid():
                    listed = "; ".join(
                        f"{field}: {' '.join(str(e) for e in errors)}"
                        for field, errors in sorted(serializer.errors.items())
                    )
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping assignment config {uuid}: {listed}"
                        )
                    )
                    stats["errors"] += 1
                    continue

                defaults = {
                    "call": call,
                    **{
                        field: serializer.validated_data.get(
                            field,
                            cast(
                                Field,
                                CallAssignmentConfiguration._meta.get_field(field),
                            ).get_default(),
                        )
                        for field in self.ASSIGNMENT_CONFIGURATION_FIELDS
                    },
                }

                existing = CallAssignmentConfiguration.objects.filter(
                    uuid=uuid
                ).exists()
                if existing:
                    if self.update_existing:
                        if not self.dry_run:
                            with transaction.atomic():
                                CallAssignmentConfiguration.objects.filter(
                                    uuid=uuid
                                ).update(**defaults)
                                self._keep_created(
                                    CallAssignmentConfiguration, config_data, uuid=uuid
                                )
                        stats["updated"] += 1
                    else:
                        stats["skipped"] += 1
                else:
                    if not self.dry_run:
                        with transaction.atomic():
                            CallAssignmentConfiguration.objects.create(
                                uuid=uuid, **defaults
                            )
                            self._keep_created(
                                CallAssignmentConfiguration, config_data, uuid=uuid
                            )
                    stats["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import call assignment config {config_data.get('uuid')}: {e}"
                    )
                )
                stats["errors"] += 1

    def import_matching_configurations(self, configs_data):
        """Import matching configuration data."""
        self.stdout.write("Importing matching configurations...")
        for config_data in configs_data:
            try:
                uuid = config_data.get("uuid")
                call_uuid = config_data.get("call_uuid")

                if not uuid or not call_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping matching config without UUID or call_uuid"
                        )
                    )
                    self.stats["matching_configurations"]["errors"] += 1
                    continue

                call = Call.objects.filter(uuid=call_uuid).first()
                if not call:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping matching config {uuid}: call {call_uuid} not found"
                        )
                    )
                    self.stats["matching_configurations"]["errors"] += 1
                    continue

                defaults = {
                    "call": call,
                    "affinity_method": config_data.get(
                        "affinity_method", MatchingAffinityMethods.COMBINED
                    ),
                    "keyword_weight": config_data.get("keyword_weight", 0.4),
                    "text_weight": config_data.get("text_weight", 0.6),
                    "min_reviewers_per_proposal": config_data.get(
                        "min_reviewers_per_proposal", 3
                    ),
                    "max_reviewers_per_proposal": config_data.get(
                        "max_reviewers_per_proposal", 5
                    ),
                    "min_proposals_per_reviewer": config_data.get(
                        "min_proposals_per_reviewer", 3
                    ),
                    "max_proposals_per_reviewer": config_data.get(
                        "max_proposals_per_reviewer", 10
                    ),
                    "algorithm": config_data.get(
                        "algorithm", MatchingAlgorithms.MINMAX
                    ),
                    "min_affinity_threshold": config_data.get(
                        "min_affinity_threshold", 0.1
                    ),
                    "use_reviewer_bids": config_data.get("use_reviewer_bids", True),
                    "bid_weight": config_data.get("bid_weight", 0.3),
                }

                if not self.dry_run:
                    existing = MatchingConfiguration.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                MatchingConfiguration.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self._keep_recorded_times(
                                MatchingConfiguration, config_data, uuid
                            )
                            self.stats["matching_configurations"]["updated"] += 1
                        else:
                            self.stats["matching_configurations"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            MatchingConfiguration.objects.create(uuid=uuid, **defaults)
                        self._keep_recorded_times(
                            MatchingConfiguration, config_data, uuid
                        )
                        self.stats["matching_configurations"]["created"] += 1
                else:
                    existing = MatchingConfiguration.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["matching_configurations"]["updated"] += 1
                        else:
                            self.stats["matching_configurations"]["skipped"] += 1
                    else:
                        self.stats["matching_configurations"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import matching config {config_data.get('uuid')}: {e}"
                    )
                )
                self.stats["matching_configurations"]["errors"] += 1

    def _call_panel_members(self, call, uuids, stats, label):
        """The users ``uuids`` names, each a panel member of ``call``; None,
        with a warning, if one is not."""
        wanted = {self._normalize_uuid(uuid) for uuid in uuids if uuid}
        found = {
            self._normalize_uuid(str(user.uuid)): user
            for user in proposal_panels.call_panel_members(call)
        }
        missing = sorted(wanted - set(found))
        if missing:
            self.stdout.write(
                self.style.WARNING(
                    f"Skipping {label} of call {call.uuid.hex}: not a panel "
                    f"member of the call: {', '.join(missing)}"
                )
            )
            stats["errors"] += 1
            return None
        return [found[uuid] for uuid in wanted]

    def _round_panel_members(self, call_round, uuids, stats):
        """The users ``uuids`` names, each a panel member for
        ``call_round``; None, with a warning, if one is not."""
        wanted = {self._normalize_uuid(uuid) for uuid in uuids if uuid}
        found = {
            self._normalize_uuid(str(user.uuid)): user
            for user in call_team.holders(call_round, RoleEnum.CALL_PANEL_MEMBER)
        }
        missing = sorted(wanted - set(found))
        if missing:
            self.stdout.write(
                self.style.WARNING(
                    f"Skipping the panel chairs of round {call_round.uuid.hex}: "
                    f"not a panel member for the round: {', '.join(missing)}"
                )
            )
            stats["errors"] += 1
            return None
        return [found[uuid] for uuid in wanted]

    def import_call_panel_chairs(self, entries):
        """Seat a call's panel chair and vice-chair.

        Each entry is ``{"call_uuid", "chair_uuid", "vice_chair_uuid"}``,
        either seat optional. Both must hold the panel member role on the
        call, as the API requires; the seats are set on every import. An
        entry naming a ``round_uuid`` seats that round's chairs instead, on a
        call whose team is per round: both must hold the panel member role
        for the round.
        """
        if not entries:
            return
        self.stdout.write("Importing call panel chairs...")
        stats = self.stats["call_panel_chairs"]
        for entry in entries:
            call = Call.objects.filter(uuid=entry.get("call_uuid") or None).first()
            if call is None:
                self.stdout.write(
                    self.style.WARNING(
                        f"Skipping panel chairs: call {entry.get('call_uuid')} "
                        "not found"
                    )
                )
                stats["errors"] += 1
                continue
            seats = {
                field: entry.get(key)
                for field, key in (
                    ("panel_chair", "chair_uuid"),
                    ("panel_vice_chair", "vice_chair_uuid"),
                )
                if entry.get(key)
            }
            seated = Call.objects.filter(pk=call.pk)
            if entry.get("round_uuid"):
                call_round = Round.objects.filter(
                    uuid=entry["round_uuid"], call=call
                ).first()
                if call_round is None:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping panel chairs: round {entry['round_uuid']} "
                            f"of call {call.uuid.hex} not found"
                        )
                    )
                    stats["errors"] += 1
                    continue
                seated = Round.objects.filter(pk=call_round.pk)
                users = self._round_panel_members(call_round, seats.values(), stats)
            else:
                users = self._call_panel_members(
                    call, seats.values(), stats, "the panel chairs"
                )
            if users is None:
                continue
            if self.dry_run:
                stats["updated"] += 1
                continue
            by_uuid = {self._normalize_uuid(str(u.uuid)): u for u in users}
            seated.update(
                **{
                    field: by_uuid[self._normalize_uuid(uuid)]
                    for field, uuid in seats.items()
                }
            )
            stats["updated"] += 1

    def import_expert_contracts(self, entries):
        """Experts' contracts: ``{"uuid", "call_uuid", "round_uuid",
        "user_uuid", "expert_signed_on", "ju_signed_on", "signed_on",
        "reference", "notes"}``, with no round for a contract for the whole
        call. Without the parties' dates, ``signed_on`` is both."""
        if not entries:
            return
        self.stdout.write("Importing expert contracts...")
        stats = self.stats["expert_contracts"]
        for entry in entries:
            call = Call.objects.filter(uuid=entry.get("call_uuid") or None).first()
            user = User.all_objects.filter(uuid=entry.get("user_uuid") or None).first()
            call_round = None
            if entry.get("round_uuid"):
                call_round = Round.objects.filter(
                    uuid=entry["round_uuid"], call=call
                ).first()
            if (
                not entry.get("uuid")
                or call is None
                or user is None
                or (entry.get("round_uuid") and call_round is None)
            ):
                self.stdout.write(
                    self.style.WARNING(
                        f"Skipping expert contract {entry.get('uuid')}: its call, "
                        "round or expert is not found"
                    )
                )
                stats["errors"] += 1
                continue
            created_by = (
                User.all_objects.filter(uuid=entry["created_by_uuid"]).first()
                if entry.get("created_by_uuid")
                else None
            )
            values = {
                "call": call,
                "round": call_round,
                "user": user,
                "reference": entry.get("reference", ""),
                "notes": entry.get("notes", ""),
                "created_by": created_by,
            }
            # Written with update() on an existing row, so all three dates
            # are set here: fully signed on the later signature, once both
            # parties' are in. An export from before the parties' dates was
            # signed by both on the day it was fully signed.
            if "expert_signed_on" in entry or "ju_signed_on" in entry:
                expert_signed_on = self._parse_date(entry.get("expert_signed_on"))
                ju_signed_on = self._parse_date(entry.get("ju_signed_on"))
                signed_on = (
                    max(expert_signed_on, ju_signed_on)
                    if expert_signed_on and ju_signed_on
                    else None
                )
            else:
                signed_on = self._parse_date(entry.get("signed_on"))
                expert_signed_on = ju_signed_on = signed_on
            values.update(
                expert_signed_on=expert_signed_on,
                ju_signed_on=ju_signed_on,
                signed_on=signed_on,
            )
            try:
                with transaction.atomic():
                    self._upsert(
                        "expert_contracts",
                        ExpertContract,
                        entry["uuid"],
                        values,
                        entry,
                    )
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Skipping expert contract {entry.get('uuid')}: {e}"
                    )
                )
                stats["errors"] += 1

    def import_call_panels(self, entries):
        """Seat the members and the chair of a call's panels.

        Each entry is ``{"call_uuid", "key", "member_uuids", "chair_uuid"}``
        and names a panel the call already has -- one its template brought,
        say. An entry that also gives the panel's ``name`` (with its
        ``description``, ``order``, ``created`` time and the codes of the
        science domains and sub-domains it covers, as an export writes them)
        creates the panel when the call lacks it, and sets those on it.
        Members must hold the panel member role on the call and the chair
        must be one of them, as the API requires. The seats are set on every
        import, replacing the panel's members.
        """
        if not entries:
            return
        self.stdout.write("Importing call panels...")
        stats = self.stats["call_panels"]
        for entry in entries:
            panel = (
                CallPanel.objects.filter(
                    call__uuid=entry.get("call_uuid") or None, key=entry.get("key")
                )
                .select_related("call")
                .first()
            )
            if entry.get("name") and self.dry_run:
                # The panel is defined here; in a dry run neither it nor its
                # call is there to check the seats against.
                stats["updated" if panel else "created"] += 1
                continue
            if entry.get("name"):
                try:
                    panel = self._define_call_panel(panel, entry)
                    self._keep_created(CallPanel, entry, pk=panel.pk)
                except Exception as e:
                    self.stdout.write(
                        self.style.WARNING(f"Skipping panel {entry.get('key')}: {e}")
                    )
                    stats["errors"] += 1
                    continue
            if panel is None:
                self.stdout.write(
                    self.style.WARNING(
                        f"Skipping panel {entry.get('key')}: no such panel on call "
                        f"{entry.get('call_uuid')}"
                    )
                )
                stats["errors"] += 1
                continue
            members = self._call_panel_members(
                panel.call, entry.get("member_uuids") or [], stats, f"panel {panel.key}"
            )
            if members is None:
                continue
            chair = None
            if entry.get("chair_uuid"):
                chair = next(
                    (
                        m
                        for m in members
                        if self._normalize_uuid(str(m.uuid))
                        == self._normalize_uuid(entry["chair_uuid"])
                    ),
                    None,
                )
                if chair is None:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping panel {panel.key}: its chair is not one of "
                            "its members"
                        )
                    )
                    stats["errors"] += 1
                    continue
            if self.dry_run:
                stats["updated"] += 1
                continue
            per_round = call_team.is_per_round(panel.call)
            with transaction.atomic():
                panel.members.set(members)
                panel.chair = None if per_round else chair
                panel.save(update_fields=["chair"])
                if per_round:
                    self._seat_round_chairs(panel, members, chair, entry)
            stats["updated"] += 1

    def _seat_round_chairs(self, panel, members, chair, entry):
        """Seat the panel's chair round by round, on a call whose team is
        per round: those ``round_chairs`` names, or else ``chair`` in every
        round they hold the panel member role for, as an upgrade moves a
        panel's chair. A chair must be one of the panel's members and hold
        the role for the round; one who does not is skipped with a warning.
        The seats are replaced on every import."""
        member_ids = {member.pk for member in members}
        rounds = {
            call_round.uuid.hex: call_round
            for call_round in Round.objects.filter(call=panel.call)
        }
        wanted = []
        if entry.get("round_chairs"):
            by_uuid = {member.uuid.hex: member for member in members}
            for seat in entry["round_chairs"]:
                call_round = rounds.get(
                    self._normalize_uuid(seat.get("round_uuid") or "")
                )
                user = by_uuid.get(self._normalize_uuid(seat.get("chair_uuid") or ""))
                if call_round is None or user is None:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping a round chair of panel {panel.key}: no "
                            "such round of the call, or the chair is not one of "
                            "the panel's members"
                        )
                    )
                    continue
                wanted.append((call_round, user))
        elif chair is not None:
            wanted = [(call_round, chair) for call_round in rounds.values()]
        # Only the seats that change: deleting one ends the evaluator roles
        # held as the panel's chair, which an import of the same seats must
        # not do.
        kept = set()
        for call_round, user in wanted:
            if user.pk not in member_ids or not call_team.holds(
                user, call_round, RoleEnum.CALL_PANEL_MEMBER
            ):
                if entry.get("round_chairs"):
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping the chair of panel {panel.key} for round "
                            f"{call_round.uuid.hex}: they do not hold the panel "
                            "member role on the round"
                        )
                    )
                continue
            CallPanelRoundChair.objects.update_or_create(
                panel=panel, round=call_round, defaults={"chair": user}
            )
            kept.add(call_round.pk)
        CallPanelRoundChair.objects.filter(panel=panel).exclude(
            round_id__in=kept
        ).delete()

    @staticmethod
    def _define_call_panel(panel, entry):
        """Create or update the panel an entry defines; its domains are
        matched by code."""
        if panel is None:
            call = Call.objects.filter(uuid=entry.get("call_uuid") or None).first()
            if call is None:
                raise ValueError(f"call {entry.get('call_uuid')} not found")
            panel = CallPanel(call=call, key=entry["key"])
        panel.name = entry["name"]
        panel.description = entry.get("description", "")
        if entry.get("order") is not None:
            panel.order = entry["order"]
        with transaction.atomic():
            panel.save()
            for field, model, key in (
                ("science_domains", ScienceDomain, "science_domain_codes"),
                ("science_sub_domains", ScienceSubDomain, "science_sub_domain_codes"),
            ):
                if key in entry:
                    getattr(panel, field).set(
                        model.objects.filter(code__in=entry[key] or [])
                    )
        return panel

    def link_proposal_panels(self, proposals_data):
        """Put each proposal on the panel evaluating it, which an entry names
        by ``panel_key``: set as recorded, not routed, so no event or mail
        comes of it. Entries without the key leave the proposal as it is."""
        rows = [p for p in proposals_data if p.get("panel_key")]
        if not rows:
            return
        self.stdout.write("Linking proposals to their panels...")
        stats = self.stats["proposal_panels"]
        if self.dry_run:
            # The proposals and panels of the same file are not there.
            stats["updated"] += len(rows)
            return
        for row in rows:
            try:
                proposal = self._by_uuid(Proposal, row.get("uuid"), "proposal")
                panel = CallPanel.objects.filter(
                    call_id=proposal.round.call_id, key=row["panel_key"]
                ).first()
                if panel is None:
                    raise ValueError(f"the call has no panel {row['panel_key']}")
                if proposal.panel_id == panel.pk:
                    stats["skipped"] += 1
                    continue
                Proposal.objects.filter(pk=proposal.pk).update(panel=panel)
                stats["updated"] += 1
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to link proposal {row.get('uuid')} to its panel: {e}"
                    )
                )
                stats["errors"] += 1

    def import_call_reviewer_pools(self, pools_data):
        """Import call reviewer pool data."""
        self.stdout.write("Importing call reviewer pools...")
        for pool_data in pools_data:
            try:
                uuid = pool_data.get("uuid")
                call_uuid = pool_data.get("call_uuid")
                reviewer_uuid = pool_data.get("reviewer_uuid")
                invited_email = pool_data.get("invited_email", "")

                # Require either reviewer_uuid or invited_email (for email-only invitations)
                if not uuid or not call_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping call reviewer pool without UUID or call_uuid"
                        )
                    )
                    self.stats["call_reviewer_pools"]["errors"] += 1
                    continue

                if not reviewer_uuid and not invited_email:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping pool {uuid}: requires either reviewer_uuid or invited_email"
                        )
                    )
                    self.stats["call_reviewer_pools"]["errors"] += 1
                    continue

                call = Call.objects.filter(uuid=call_uuid).first()
                if not call:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping pool {uuid}: call {call_uuid} not found"
                        )
                    )
                    self.stats["call_reviewer_pools"]["errors"] += 1
                    continue

                # The round whose pool it is; none for the call's.
                call_round = None
                round_uuid = pool_data.get("round_uuid")
                if round_uuid:
                    call_round = Round.objects.filter(
                        uuid=round_uuid, call=call
                    ).first()
                    if not call_round:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping pool {uuid}: round {round_uuid} of "
                                f"call {call_uuid} not found"
                            )
                        )
                        self.stats["call_reviewer_pools"]["errors"] += 1
                        continue

                # Reviewer is optional for email-only invitations
                reviewer = None
                if reviewer_uuid:
                    reviewer = ReviewerProfile.objects.filter(
                        uuid=reviewer_uuid
                    ).first()
                    if not reviewer:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping pool {uuid}: reviewer {reviewer_uuid} not found"
                            )
                        )
                        self.stats["call_reviewer_pools"]["errors"] += 1
                        continue

                invited_by = None
                invited_by_uuid = pool_data.get("invited_by_uuid")
                if invited_by_uuid:
                    invited_by = User.all_objects.filter(uuid=invited_by_uuid).first()

                # Look up invited_user if specified
                invited_user = None
                invited_user_uuid = pool_data.get("invited_user_uuid")
                if invited_user_uuid:
                    invited_user = User.all_objects.filter(
                        uuid=invited_user_uuid
                    ).first()

                defaults = {
                    "call": call,
                    "round": call_round,
                    "reviewer": reviewer,
                    "invited_email": invited_email,
                    "invited_user": invited_user,
                    "invited_by": invited_by,
                    "invitation_status": pool_data.get(
                        "invitation_status", ReviewerPoolInvitationStatuses.PENDING
                    ),
                    "decline_reason": pool_data.get("decline_reason", ""),
                    "max_assignments": pool_data.get("max_assignments", 5),
                    "current_assignments": pool_data.get("current_assignments", 0),
                    "expertise_match_score": pool_data.get("expertise_match_score"),
                    "response_date": self._parse_datetime(
                        pool_data.get("response_date")
                    ),
                    "override_reason": pool_data.get("override_reason", ""),
                    "overridden_by": User.all_objects.filter(
                        uuid=pool_data["overridden_by_uuid"]
                    ).first()
                    if pool_data.get("overridden_by_uuid")
                    else None,
                    "overridden_at": self._parse_datetime(
                        pool_data.get("overridden_at")
                    ),
                }
                invitation_expires_at = self._parse_datetime(
                    pool_data.get("invitation_expires_at")
                )
                if invitation_expires_at:
                    defaults["invitation_expires_at"] = invitation_expires_at

                # Handle invitation_token separately
                invitation_token = pool_data.get("invitation_token")

                if not self.dry_run:
                    existing = CallReviewerPool.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                CallReviewerPool.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self._keep_recorded_times(
                                CallReviewerPool, pool_data, uuid, ("invited_at",)
                            )
                            self.stats["call_reviewer_pools"]["updated"] += 1
                        else:
                            self.stats["call_reviewer_pools"]["skipped"] += 1
                    else:
                        pool = CallReviewerPool(uuid=uuid, **defaults)
                        if invitation_token:
                            pool.invitation_token = invitation_token
                        with transaction.atomic():
                            # Without its save signals: they would give an
                            # accepted reviewer the call's reviewer role now,
                            # and the file's own role row, with its uuid and
                            # time, would then be skipped. The roles are
                            # brought into step after user_roles
                            # (sync_call_reviewers).
                            CallReviewerPool.objects.bulk_create([pool])
                        self._keep_recorded_times(
                            CallReviewerPool, pool_data, uuid, ("invited_at",)
                        )
                        self.stats["call_reviewer_pools"]["created"] += 1
                else:
                    existing = CallReviewerPool.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["call_reviewer_pools"]["updated"] += 1
                        else:
                            self.stats["call_reviewer_pools"]["skipped"] += 1
                    else:
                        self.stats["call_reviewer_pools"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import call reviewer pool {pool_data.get('uuid')}: {e}"
                    )
                )
                self.stats["call_reviewer_pools"]["errors"] += 1

    def import_conflicts_of_interest(self, conflicts_data):
        """Import conflict of interest data."""
        self.stdout.write("Importing conflicts of interest...")
        for coi_data in conflicts_data:
            try:
                uuid = coi_data.get("uuid")
                reviewer_uuid = coi_data.get("reviewer_uuid")
                user_uuid = coi_data.get("user_uuid")
                call_uuid = coi_data.get("call_uuid")

                # A conflict is the person's: with a reviewer profile, or
                # without one (an evaluator role's holder who reported it).
                if not uuid or not (reviewer_uuid or user_uuid) or not call_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping COI without UUID, reviewer_uuid or "
                            "user_uuid, or call_uuid"
                        )
                    )
                    self.stats["conflicts_of_interest"]["errors"] += 1
                    continue

                reviewer = (
                    ReviewerProfile.objects.filter(uuid=reviewer_uuid).first()
                    if reviewer_uuid
                    else None
                )
                coi_user = (
                    User.all_objects.filter(uuid=user_uuid).first()
                    if user_uuid
                    else reviewer.user
                    if reviewer
                    else None
                )
                if (reviewer_uuid and not reviewer) or not coi_user:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping COI {uuid}: reviewer "
                            f"{reviewer_uuid or user_uuid} not found"
                        )
                    )
                    self.stats["conflicts_of_interest"]["errors"] += 1
                    continue
                if reviewer and reviewer.user_id != coi_user.id:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping COI {uuid}: reviewer {reviewer_uuid} is "
                            f"not user {user_uuid}"
                        )
                    )
                    self.stats["conflicts_of_interest"]["errors"] += 1
                    continue

                call = Call.objects.filter(uuid=call_uuid).first()
                if not call:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping COI {uuid}: call {call_uuid} not found"
                        )
                    )
                    self.stats["conflicts_of_interest"]["errors"] += 1
                    continue

                coi_type = coi_data.get("coi_type")
                if coi_type not in COITypes.values:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping COI {uuid}: unknown coi_type {coi_type!r}"
                        )
                    )
                    self.stats["conflicts_of_interest"]["errors"] += 1
                    continue

                proposal = None
                proposal_uuid = coi_data.get("proposal_uuid")
                if proposal_uuid:
                    proposal = Proposal.objects.filter(uuid=proposal_uuid).first()

                conflicting_user = None
                conflicting_user_uuid = coi_data.get("conflicting_user_uuid")
                if conflicting_user_uuid:
                    conflicting_user = User.all_objects.filter(
                        uuid=conflicting_user_uuid
                    ).first()

                conflicting_org = None
                conflicting_org_uuid = coi_data.get("conflicting_organization_uuid")
                if conflicting_org_uuid:
                    conflicting_org = Customer.objects.filter(
                        uuid=conflicting_org_uuid
                    ).first()

                defaults = {
                    "user": coi_user,
                    "reviewer": reviewer,
                    "proposal": proposal,
                    "call": call,
                    "conflicting_user": conflicting_user,
                    "conflicting_organization": conflicting_org,
                    "coi_type": coi_type,
                    "severity": coi_data.get("severity")
                    or coi_detection.default_severity(
                        coi_type,
                        CallCOIConfiguration.objects.filter(call=call).first(),
                    ),
                    "detection_method": coi_data.get(
                        "detection_method", COIDetectionMethods.MANAGER_IDENTIFIED
                    ),
                    "evidence_description": coi_data.get("evidence_description", ""),
                    "evidence_data": coi_data.get("evidence_data", {}),
                    "status": coi_data.get("status", COIStatuses.PENDING),
                    "reviewed_by": User.all_objects.filter(
                        uuid=coi_data["reviewed_by_uuid"]
                    ).first()
                    if coi_data.get("reviewed_by_uuid")
                    else None,
                    "reviewed_at": self._parse_datetime(coi_data.get("reviewed_at")),
                    "review_notes": coi_data.get("review_notes", ""),
                    "management_plan": coi_data.get("management_plan", ""),
                }

                if not self.dry_run:
                    existing = ConflictOfInterest.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                ConflictOfInterest.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self._keep_recorded_times(
                                ConflictOfInterest, coi_data, uuid, ("detected_at",)
                            )
                            self.stats["conflicts_of_interest"]["updated"] += 1
                        else:
                            self.stats["conflicts_of_interest"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            ConflictOfInterest.objects.create(uuid=uuid, **defaults)
                        self._keep_recorded_times(
                            ConflictOfInterest, coi_data, uuid, ("detected_at",)
                        )
                        self.stats["conflicts_of_interest"]["created"] += 1
                else:
                    existing = ConflictOfInterest.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["conflicts_of_interest"]["updated"] += 1
                        else:
                            self.stats["conflicts_of_interest"]["skipped"] += 1
                    else:
                        self.stats["conflicts_of_interest"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import COI {coi_data.get('uuid')}: {e}"
                    )
                )
                self.stats["conflicts_of_interest"]["errors"] += 1

    def import_coi_disclosure_forms(self, forms_data):
        """Import COI disclosure form data."""
        self.stdout.write("Importing COI disclosure forms...")
        for form_data in forms_data:
            try:
                uuid = form_data.get("uuid")
                reviewer_uuid = form_data.get("reviewer_uuid")

                if not uuid or not reviewer_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping COI disclosure form without UUID or reviewer_uuid"
                        )
                    )
                    self.stats["coi_disclosure_forms"]["errors"] += 1
                    continue

                reviewer = ReviewerProfile.objects.filter(uuid=reviewer_uuid).first()
                if not reviewer:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping disclosure form {uuid}: reviewer {reviewer_uuid} not found"
                        )
                    )
                    self.stats["coi_disclosure_forms"]["errors"] += 1
                    continue

                call = None
                call_uuid = form_data.get("call_uuid")
                if call_uuid:
                    call = Call.objects.filter(uuid=call_uuid).first()

                defaults = {
                    "reviewer": reviewer,
                    "call": call,
                    "certified": form_data.get("certified", False),
                    "certification_date": form_data.get("certification_date"),
                    "certification_statement": form_data.get(
                        "certification_statement", ""
                    ),
                    "has_financial_interests": form_data.get(
                        "has_financial_interests", False
                    ),
                    "has_personal_relationships": form_data.get(
                        "has_personal_relationships", False
                    ),
                    "personal_relationships": form_data.get(
                        "personal_relationships", []
                    ),
                    "has_other_conflicts": form_data.get("has_other_conflicts", False),
                    "other_conflicts_description": form_data.get(
                        "other_conflicts_description", ""
                    ),
                    "valid_until": form_data.get("valid_until"),
                    "is_current": form_data.get("is_current", True),
                    "withdrawn_at": form_data.get("withdrawn_at"),
                }

                if not self.dry_run:
                    existing = COIDisclosureForm.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                COIDisclosureForm.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                            self._keep_recorded_times(
                                COIDisclosureForm, form_data, uuid
                            )
                            self.stats["coi_disclosure_forms"]["updated"] += 1
                        else:
                            self.stats["coi_disclosure_forms"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            COIDisclosureForm.objects.create(uuid=uuid, **defaults)
                        self._keep_recorded_times(COIDisclosureForm, form_data, uuid)
                        self.stats["coi_disclosure_forms"]["created"] += 1
                else:
                    existing = COIDisclosureForm.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["coi_disclosure_forms"]["updated"] += 1
                        else:
                            self.stats["coi_disclosure_forms"]["skipped"] += 1
                    else:
                        self.stats["coi_disclosure_forms"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import COI disclosure form {form_data.get('uuid')}: {e}"
                    )
                )
                self.stats["coi_disclosure_forms"]["errors"] += 1

    def import_reviewer_proposal_affinities(self, affinities_data):
        """Import reviewer proposal affinity data."""
        self.stdout.write("Importing reviewer proposal affinities...")
        for aff_data in affinities_data:
            try:
                uuid = aff_data.get("uuid")
                call_uuid = aff_data.get("call_uuid")
                reviewer_uuid = aff_data.get("reviewer_uuid")
                proposal_uuid = aff_data.get("proposal_uuid")

                if not uuid or not call_uuid or not reviewer_uuid or not proposal_uuid:
                    self.stdout.write(
                        self.style.WARNING("Skipping affinity without required UUIDs")
                    )
                    self.stats["reviewer_proposal_affinities"]["errors"] += 1
                    continue

                call = Call.objects.filter(uuid=call_uuid).first()
                if not call:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping affinity {uuid}: call {call_uuid} not found"
                        )
                    )
                    self.stats["reviewer_proposal_affinities"]["errors"] += 1
                    continue

                reviewer = ReviewerProfile.objects.filter(uuid=reviewer_uuid).first()
                if not reviewer:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping affinity {uuid}: reviewer {reviewer_uuid} not found"
                        )
                    )
                    self.stats["reviewer_proposal_affinities"]["errors"] += 1
                    continue

                proposal = Proposal.objects.filter(uuid=proposal_uuid).first()
                if not proposal:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping affinity {uuid}: proposal {proposal_uuid} not found"
                        )
                    )
                    self.stats["reviewer_proposal_affinities"]["errors"] += 1
                    continue

                defaults = {
                    "call": call,
                    "reviewer": reviewer,
                    "proposal": proposal,
                    "affinity_score": aff_data.get("affinity_score", 0.0),
                    "keyword_score": aff_data.get("keyword_score"),
                    "text_score": aff_data.get("text_score"),
                }

                if not self.dry_run:
                    existing = ReviewerProposalAffinity.objects.filter(
                        uuid=uuid
                    ).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                ReviewerProposalAffinity.objects.filter(
                                    uuid=uuid
                                ).update(**defaults)
                            self._keep_recorded_times(
                                ReviewerProposalAffinity, aff_data, uuid
                            )
                            self.stats["reviewer_proposal_affinities"]["updated"] += 1
                        else:
                            self.stats["reviewer_proposal_affinities"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            ReviewerProposalAffinity.objects.create(
                                uuid=uuid, **defaults
                            )
                        self._keep_recorded_times(
                            ReviewerProposalAffinity, aff_data, uuid
                        )
                        self.stats["reviewer_proposal_affinities"]["created"] += 1
                else:
                    existing = ReviewerProposalAffinity.objects.filter(
                        uuid=uuid
                    ).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["reviewer_proposal_affinities"]["updated"] += 1
                        else:
                            self.stats["reviewer_proposal_affinities"]["skipped"] += 1
                    else:
                        self.stats["reviewer_proposal_affinities"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import affinity {aff_data.get('uuid')}: {e}"
                    )
                )
                self.stats["reviewer_proposal_affinities"]["errors"] += 1

    def import_reviewer_bids(self, bids_data):
        """Import reviewer bid data."""
        self.stdout.write("Importing reviewer bids...")
        for bid_data in bids_data:
            try:
                uuid = bid_data.get("uuid")
                call_uuid = bid_data.get("call_uuid")
                reviewer_uuid = bid_data.get("reviewer_uuid")
                proposal_uuid = bid_data.get("proposal_uuid")

                if not uuid or not call_uuid or not reviewer_uuid or not proposal_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping reviewer bid without required UUIDs"
                        )
                    )
                    self.stats["reviewer_bids"]["errors"] += 1
                    continue

                call = Call.objects.filter(uuid=call_uuid).first()
                if not call:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping bid {uuid}: call {call_uuid} not found"
                        )
                    )
                    self.stats["reviewer_bids"]["errors"] += 1
                    continue

                reviewer = ReviewerProfile.objects.filter(uuid=reviewer_uuid).first()
                if not reviewer:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping bid {uuid}: reviewer {reviewer_uuid} not found"
                        )
                    )
                    self.stats["reviewer_bids"]["errors"] += 1
                    continue

                proposal = Proposal.objects.filter(uuid=proposal_uuid).first()
                if not proposal:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping bid {uuid}: proposal {proposal_uuid} not found"
                        )
                    )
                    self.stats["reviewer_bids"]["errors"] += 1
                    continue

                defaults = {
                    "call": call,
                    "reviewer": reviewer,
                    "proposal": proposal,
                    "bid": bid_data.get("bid", ReviewerBidChoices.WILLING),
                    "comment": bid_data.get("comment", ""),
                }

                if not self.dry_run:
                    existing = ReviewerBid.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                ReviewerBid.objects.filter(uuid=uuid).update(**defaults)
                            self._keep_recorded_times(
                                ReviewerBid,
                                bid_data,
                                uuid,
                                ("submitted_at", "modified_at"),
                            )
                            self.stats["reviewer_bids"]["updated"] += 1
                        else:
                            self.stats["reviewer_bids"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            ReviewerBid.objects.create(uuid=uuid, **defaults)
                        self._keep_recorded_times(
                            ReviewerBid, bid_data, uuid, ("submitted_at", "modified_at")
                        )
                        self.stats["reviewer_bids"]["created"] += 1
                else:
                    existing = ReviewerBid.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["reviewer_bids"]["updated"] += 1
                        else:
                            self.stats["reviewer_bids"]["skipped"] += 1
                    else:
                        self.stats["reviewer_bids"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import reviewer bid {bid_data.get('uuid')}: {e}"
                    )
                )
                self.stats["reviewer_bids"]["errors"] += 1

    def import_reviewer_suggestions(self, suggestions_data):
        """Import reviewer suggestions (algorithm-generated matches)."""
        self.stdout.write("Importing reviewer suggestions...")
        for item in suggestions_data:
            try:
                uuid = item.get("uuid")
                call_uuid = item.get("call_uuid")
                reviewer_uuid = item.get("reviewer_uuid")

                if not uuid or not call_uuid or not reviewer_uuid:
                    self.stats["reviewer_suggestions"]["errors"] += 1
                    continue

                call = Call.objects.filter(uuid=call_uuid).first()
                if not call:
                    self.stats["reviewer_suggestions"]["errors"] += 1
                    continue

                reviewer = ReviewerProfile.objects.filter(uuid=reviewer_uuid).first()
                if not reviewer:
                    self.stats["reviewer_suggestions"]["errors"] += 1
                    continue

                reviewed_by = None
                reviewed_by_uuid = item.get("reviewed_by_uuid")
                if reviewed_by_uuid:
                    from django.contrib.auth import get_user_model

                    User = get_user_model()
                    reviewed_by = User.objects.filter(uuid=reviewed_by_uuid).first()

                defaults = {
                    "call": call,
                    "reviewer": reviewer,
                    "affinity_score": item.get("affinity_score", 0),
                    "keyword_score": item.get("keyword_score"),
                    "text_score": item.get("text_score"),
                    "status": item.get("status", ReviewerSuggestionStatuses.PENDING),
                    "reviewed_by": reviewed_by,
                    "rejection_reason": item.get("rejection_reason", ""),
                    "matched_keywords": item.get("matched_keywords", []),
                    "top_matching_proposals": item.get("top_matching_proposals", []),
                }
                if item.get("reviewed_at"):
                    # A date or an offset from now (relative:-13days).
                    defaults["reviewed_at"] = self._parse_datetime(item["reviewed_at"])

                if not self.dry_run:
                    existing = ReviewerSuggestion.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                ReviewerSuggestion.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                                self._keep_created(ReviewerSuggestion, item, uuid=uuid)
                            self.stats["reviewer_suggestions"]["updated"] += 1
                        else:
                            self.stats["reviewer_suggestions"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            ReviewerSuggestion.objects.create(uuid=uuid, **defaults)
                            self._keep_created(ReviewerSuggestion, item, uuid=uuid)
                        self.stats["reviewer_suggestions"]["created"] += 1
                else:
                    self.stats["reviewer_suggestions"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import reviewer suggestion {item.get('uuid')}: {e}"
                    )
                )
                self.stats["reviewer_suggestions"]["errors"] += 1

    def import_role_mappings(self, mappings_data):
        """Import proposal-to-project role mappings."""
        self.stdout.write("Importing role mappings...")
        for item in mappings_data:
            try:
                uuid = item.get("uuid")
                call_uuid = item.get("call_uuid")
                proposal_role_name = item.get("proposal_role")
                project_role_name = item.get("project_role")

                if (
                    not uuid
                    or not call_uuid
                    or not proposal_role_name
                    or not project_role_name
                ):
                    self.stats["role_mappings"]["errors"] += 1
                    continue

                call = Call.objects.filter(uuid=call_uuid).first()
                if not call:
                    self.stats["role_mappings"]["errors"] += 1
                    continue

                proposal_role = Role.objects.filter(
                    name=proposal_role_name, is_active=True
                ).first()
                project_role = Role.objects.filter(
                    name=project_role_name, is_active=True
                ).first()
                # A system role this release defines exists once something
                # asks for it, as for user roles above.
                if not project_role and project_role_name in ROLE_DESCRIPTIONS:
                    project_role = Role.objects.get_system_role(
                        project_role_name,
                        ContentType.objects.get_by_natural_key("structure", "project"),
                    )

                if not proposal_role or not project_role:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping role mapping {uuid}: role not found "
                            f"(proposal={proposal_role_name}={proposal_role}, "
                            f"project={project_role_name}={project_role})"
                        )
                    )
                    self.stats["role_mappings"]["errors"] += 1
                    continue

                defaults = {
                    "call": call,
                    "proposal_role": proposal_role,
                    "project_role": project_role,
                }

                if not self.dry_run:
                    existing = ProposalProjectRoleMapping.objects.filter(
                        uuid=uuid
                    ).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                ProposalProjectRoleMapping.objects.filter(
                                    uuid=uuid
                                ).update(**defaults)
                            self.stats["role_mappings"]["updated"] += 1
                        else:
                            self.stats["role_mappings"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            # A new call is seeded with default mappings; the
                            # imported one replaces the default for its role.
                            ProposalProjectRoleMapping.objects.filter(
                                call=call, proposal_role=proposal_role
                            ).delete()
                            ProposalProjectRoleMapping.objects.create(
                                uuid=uuid, **defaults
                            )
                        self.stats["role_mappings"]["created"] += 1
                else:
                    self.stats["role_mappings"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import role mapping {item.get('uuid')}: {e}"
                    )
                )
                self.stats["role_mappings"]["errors"] += 1

    def import_assignment_batches(self, batches_data):
        """Import assignment batch data (Stage 2 of two-stage reviewer workflow)."""
        self.stdout.write("Importing assignment batches...")
        for batch_data in batches_data:
            try:
                uuid = batch_data.get("uuid")
                call_uuid = batch_data.get("call_uuid")
                reviewer_pool_entry_uuid = batch_data.get("reviewer_pool_entry_uuid")

                if not uuid or not call_uuid or not reviewer_pool_entry_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping assignment batch without required UUIDs"
                        )
                    )
                    self.stats["assignment_batches"]["errors"] += 1
                    continue

                call = Call.objects.filter(uuid=call_uuid).first()
                if not call:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping batch {uuid}: call {call_uuid} not found"
                        )
                    )
                    self.stats["assignment_batches"]["errors"] += 1
                    continue

                reviewer_pool_entry = CallReviewerPool.objects.filter(
                    uuid=reviewer_pool_entry_uuid
                ).first()
                if not reviewer_pool_entry:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping batch {uuid}: reviewer_pool_entry {reviewer_pool_entry_uuid} not found"
                        )
                    )
                    self.stats["assignment_batches"]["errors"] += 1
                    continue

                created_by = None
                if batch_data.get("created_by_uuid"):
                    created_by = User.objects.filter(
                        uuid=batch_data["created_by_uuid"]
                    ).first()

                defaults = {
                    "call": call,
                    "reviewer_pool_entry": reviewer_pool_entry,
                    "status": batch_data.get("status", AssignmentBatchStatuses.DRAFT),
                    "source": batch_data.get("source", AssignmentSources.ALGORITHM),
                    "created_by": created_by,
                    "invitation_token": batch_data.get("invitation_token", ""),
                    "manager_notes": batch_data.get("manager_notes", ""),
                }

                # Parse datetime fields
                if batch_data.get("sent_at"):
                    from django.utils.dateparse import parse_datetime

                    defaults["sent_at"] = parse_datetime(batch_data["sent_at"])
                if batch_data.get("expires_at"):
                    from django.utils.dateparse import parse_datetime

                    defaults["expires_at"] = parse_datetime(batch_data["expires_at"])
                if batch_data.get("responded_at"):
                    from django.utils.dateparse import parse_datetime

                    defaults["responded_at"] = parse_datetime(
                        batch_data["responded_at"]
                    )

                if not self.dry_run:
                    existing = AssignmentBatch.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                AssignmentBatch.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                                self._keep_created(
                                    AssignmentBatch, batch_data, uuid=uuid
                                )
                            self.stats["assignment_batches"]["updated"] += 1
                        else:
                            self.stats["assignment_batches"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            AssignmentBatch.objects.create(uuid=uuid, **defaults)
                            self._keep_created(AssignmentBatch, batch_data, uuid=uuid)
                        self.stats["assignment_batches"]["created"] += 1
                else:
                    existing = AssignmentBatch.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["assignment_batches"]["updated"] += 1
                        else:
                            self.stats["assignment_batches"]["skipped"] += 1
                    else:
                        self.stats["assignment_batches"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import assignment batch {batch_data.get('uuid')}: {e}"
                    )
                )
                self.stats["assignment_batches"]["errors"] += 1

    def _step_contribution_instance(self, row):
        """The proposal's step instance an exported contribution belongs to."""
        if row.get("proposal_step_uuid"):
            instance = ProposalWorkflowStepInstance.objects.filter(
                uuid=row["proposal_step_uuid"]
            ).first()
            if instance is not None:
                return instance
        if row.get("proposal_uuid") and row.get("step"):
            return ProposalWorkflowStepInstance.objects.filter(
                proposal__uuid=row["proposal_uuid"], call_step__key=row["step"]
            ).first()
        return None

    @staticmethod
    def _step_contribution_slot(instance, values):
        """What tells the slot of a contribution row from the step's others,
        or None for a row nothing but its uuid names. As
        ``_existing_step_contribution`` finds the slot."""
        offering, contributor = values["requested_offering"], values["contributor"]
        if values["review"] is not None:
            return ("review", values["review"].pk)
        if offering is not None:
            if values["is_additional"]:
                return (
                    "additional",
                    instance.pk,
                    offering.pk,
                    contributor.pk if contributor is not None else None,
                )
            return ("offering", instance.pk, offering.pk)
        if contributor is not None:
            return ("contributor", instance.pk, contributor.pk)
        return None

    def _stored_slot(self, contribution):
        """The slot a stored contribution holds, whatever its row says."""
        return self._step_contribution_slot(
            contribution.proposal_step,
            {
                "requested_offering": contribution.requested_offering,
                "contributor": contribution.contributor,
                "review": contribution.review,
                "is_additional": contribution.is_additional,
            },
        )

    @staticmethod
    def _existing_step_contribution(instance, values):
        """The slot the importing deployment already made for this contribution.

        Starting a step makes a slot per requested offering, and a review
        brings its own.
        """
        if values["review"] is not None:
            return StepContribution.objects.filter(review=values["review"]).first()
        if values["requested_offering"] is not None:
            slots = StepContribution.objects.filter(
                proposal_step=instance,
                requested_offering=values["requested_offering"],
                is_additional=values["is_additional"],
            )
            if values["is_additional"]:
                slots = slots.filter(contributor=values["contributor"])
            return slots.first()
        if values["contributor"] is not None:
            return StepContribution.objects.filter(
                proposal_step=instance,
                contributor=values["contributor"],
                requested_offering__isnull=True,
                review__isnull=True,
            ).first()
        return None

    def import_step_contributions(self, rows):
        """Import the contributions to proposals' workflow steps."""
        from django.utils.dateparse import parse_datetime

        self.stdout.write("Importing step contributions...")
        stats = self.stats["step_contributions"]
        # The row of this file each slot belongs to, one left as it was
        # included: another of the file's rows never replaces it.
        claimed = {}

        def key(value):
            return str(value).replace("-", "").lower()

        # Those of the file already where it puts them.
        placed = set()
        in_file = {key(row["uuid"]) for row in rows if row.get("uuid")}
        # Additional assessments first: one marked so since it was stored
        # leaves the offering's own slot before another row takes it.
        rows = sorted(rows, key=lambda row: not row.get("is_additional"))

        def refuse(uuid, reason):
            self.stdout.write(
                self.style.WARNING(f"Skipping step contribution {uuid}: {reason}")
            )
            stats["errors"] += 1

        for row in rows:
            uuid = row.get("uuid")
            try:
                instance = self._step_contribution_instance(row) if uuid else None
                if instance is None:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping step contribution {uuid}: its step not found"
                        )
                    )
                    stats["errors"] += 1
                    continue

                def by_uuid(model, key, manager=None):
                    value = row.get(key)
                    if not value:
                        return None
                    return (manager or model.objects).filter(uuid=value).first()

                values = {
                    "proposal_step": instance,
                    "requested_offering": by_uuid(
                        RequestedOffering, "requested_offering_uuid"
                    ),
                    "contributor": by_uuid(
                        User, "contributor_uuid", manager=User.all_objects
                    ),
                    "review": by_uuid(Review, "review_uuid"),
                    "assignment_item": by_uuid(AssignmentItem, "assignment_item_uuid"),
                    "is_additional": bool(row.get("is_additional")),
                    "is_lead": row.get("is_lead", False),
                    "status": row.get("status") or "pending",
                    "outcome": row.get("outcome") or "",
                    "conditions": row.get("conditions") or "",
                    "comment": row.get("comment") or "",
                    "due_at": parse_datetime(row["due_at"])
                    if row.get("due_at")
                    else None,
                    "submitted_at": parse_datetime(row["submitted_at"])
                    if row.get("submitted_at")
                    else None,
                }
                if "is_picked" in row:
                    # A file written before there was a pick leaves it alone.
                    picked = bool(
                        row["is_picked"] and values["requested_offering"] is not None
                    )
                    values.update(
                        is_picked=picked,
                        picked_by=by_uuid(
                            User, "picked_by_uuid", manager=User.all_objects
                        )
                        if picked
                        else None,
                        picked_at=parse_datetime(row["picked_at"])
                        if picked and row.get("picked_at")
                        else None,
                    )
                if row.get("requested_offering_uuid") and (
                    values["requested_offering"] is None
                ):
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping step contribution {uuid}: requested "
                            f"offering {row['requested_offering_uuid']} not found"
                        )
                    )
                    stats["errors"] += 1
                    continue
                if (
                    self.dry_run
                    and values["is_additional"]
                    and values["requested_offering"] is not None
                    and values["contributor"] is None
                    and row.get("contributor_uuid")
                ):
                    # Its author may be a user this very file brings, whom a
                    # dry run does not create.
                    self.stdout.write(
                        f"Step contribution {uuid}: its contributor "
                        f"{row['contributor_uuid']} is not in the database yet"
                    )
                    stats["created"] += 1
                    continue
                if values["is_additional"] and (
                    values["requested_offering"] is None
                    or values["contributor"] is None
                ):
                    refuse(
                        uuid,
                        "an additional assessment needs its requested offering "
                        "and its contributor",
                    )
                    continue
                slot = self._step_contribution_slot(instance, values)
                if slot is not None and claimed.get(slot, uuid) != uuid:
                    refuse(
                        uuid,
                        f"contribution {claimed[slot]} of this file already "
                        "fills its slot; mark a further assessment of an "
                        "offering is_additional",
                    )
                    continue
                existing = (
                    StepContribution.objects.select_related(
                        "proposal_step", "requested_offering", "contributor", "review"
                    )
                    .filter(uuid=uuid)
                    .first()
                )
                if existing is None:
                    existing = self._existing_step_contribution(instance, values)
                    holder = key(existing.uuid) if existing is not None else None
                    # In a dry run, a row that would have moved on still
                    # stands in its old slot.
                    moves = self.dry_run and self.update_existing and holder in placed
                    if holder in in_file and not moves:
                        refuse(
                            uuid,
                            f"contribution {holder} of this file is stored in "
                            "its slot; mark a further assessment of an offering "
                            "is_additional, and import with --update to change "
                            "which one is",
                        )
                        continue
                    if (
                        existing is not None
                        and holder not in in_file
                        and not self.update_existing
                        and existing.requested_offering_id is not None
                        and existing.status == StepContributionStatuses.SUBMITTED
                    ):
                        # Only a slot nobody has submitted is there to fill.
                        refuse(
                            uuid,
                            f"contribution {holder}, already submitted, holds its "
                            "slot; mark a further assessment of an offering "
                            "is_additional, or import with --update to replace it",
                        )
                        continue
                elif not self.update_existing:
                    claimed[self._stored_slot(existing)] = uuid
                    stats["skipped"] += 1
                    continue
                if self.dry_run:
                    claimed[slot] = uuid
                    placed.add(key(uuid))
                    stats["created"] += 1
                    continue
                with transaction.atomic():
                    if values.get("is_picked"):
                        # One pick per offering.
                        others = StepContribution.objects.filter(
                            proposal_step=instance,
                            requested_offering=values["requested_offering"],
                            is_picked=True,
                        ).exclude(uuid=uuid)
                        if self.update_existing:
                            others.update(
                                is_picked=False, picked_by=None, picked_at=None
                            )
                        elif others.exists():
                            self.stdout.write(
                                self.style.WARNING(
                                    f"Step contribution {uuid} is imported "
                                    "without its pick: another assessment of "
                                    "the offering is picked; import with "
                                    "--update to change which one is"
                                )
                            )
                            values.update(
                                is_picked=False, picked_by=None, picked_at=None
                            )
                    if existing is None:
                        StepContribution.objects.create(uuid=uuid, **values)
                        stats["created"] += 1
                    else:
                        StepContribution.objects.filter(pk=existing.pk).update(
                            uuid=uuid, **values
                        )
                        stats["updated"] += 1
                    self._keep_created(StepContribution, row, uuid=uuid)
                claimed[slot] = uuid
                placed.add(key(uuid))
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import step contribution {uuid}: {e}"
                    )
                )
                stats["errors"] += 1

    def import_assignment_items(self, items_data):
        """Import assignment item data."""
        self.stdout.write("Importing assignment items...")
        for item_data in items_data:
            try:
                uuid = item_data.get("uuid")
                batch_uuid = item_data.get("batch_uuid")
                proposal_uuid = item_data.get("proposal_uuid")

                if not uuid or not batch_uuid or not proposal_uuid:
                    self.stdout.write(
                        self.style.WARNING(
                            "Skipping assignment item without required UUIDs"
                        )
                    )
                    self.stats["assignment_items"]["errors"] += 1
                    continue

                batch = AssignmentBatch.objects.filter(uuid=batch_uuid).first()
                if not batch:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping item {uuid}: batch {batch_uuid} not found"
                        )
                    )
                    self.stats["assignment_items"]["errors"] += 1
                    continue

                proposal = Proposal.objects.filter(uuid=proposal_uuid).first()
                if not proposal:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping item {uuid}: proposal {proposal_uuid} not found"
                        )
                    )
                    self.stats["assignment_items"]["errors"] += 1
                    continue

                # Optional: link to review if it exists
                review = None
                if item_data.get("review_uuid"):
                    review = Review.objects.filter(
                        uuid=item_data["review_uuid"]
                    ).first()

                # Optional: link to reassigned_from if it exists
                reassigned_from = None
                if item_data.get("reassigned_from_uuid"):
                    reassigned_from = AssignmentItem.objects.filter(
                        uuid=item_data["reassigned_from_uuid"]
                    ).first()

                defaults = {
                    "batch": batch,
                    "proposal": proposal,
                    "status": item_data.get("status", AssignmentItemStatuses.PENDING),
                    "affinity_score": item_data.get("affinity_score"),
                    "has_coi": item_data.get("has_coi", False),
                    "decline_reason": item_data.get("decline_reason", ""),
                    "review": review,
                    "reassigned_from": reassigned_from,
                    "reassign_count": item_data.get("reassign_count", 0),
                }

                # Parse datetime fields
                if item_data.get("responded_at"):
                    from django.utils.dateparse import parse_datetime

                    defaults["responded_at"] = parse_datetime(item_data["responded_at"])

                if not self.dry_run:
                    existing = AssignmentItem.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                AssignmentItem.objects.filter(uuid=uuid).update(
                                    **defaults
                                )
                                self._keep_created(AssignmentItem, item_data, uuid=uuid)
                            self.stats["assignment_items"]["updated"] += 1
                        else:
                            self.stats["assignment_items"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            AssignmentItem.objects.create(uuid=uuid, **defaults)
                            self._keep_created(AssignmentItem, item_data, uuid=uuid)
                        self.stats["assignment_items"]["created"] += 1
                else:
                    existing = AssignmentItem.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["assignment_items"]["updated"] += 1
                        else:
                            self.stats["assignment_items"]["skipped"] += 1
                    else:
                        self.stats["assignment_items"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import assignment item {item_data.get('uuid')}: {e}"
                    )
                )
                self.stats["assignment_items"]["errors"] += 1

    def _sync_user_activation_status(self):
        """
        Sync user activation status after import to ensure all users match current policy.

        This ensures that imported users have the correct activation status based on
        the DEACTIVATE_USER_IF_NO_ROLES setting, regardless of their imported state.
        """
        self.stdout.write(self.style.SUCCESS("\nSyncing user activation status..."))

        try:
            # Call the task function directly (not as a Celery task)
            sync_user_deactivation_status()
            self.stdout.write(
                self.style.SUCCESS("✓ User activation status synced successfully")
            )
        except Exception as e:
            self.stdout.write(
                self.style.WARNING(f"⚠ Failed to sync user activation status: {e}")
            )

    def import_openstack_service_settings(self, settings_data):
        """Import OpenStack service settings."""
        self.stdout.write("Importing OpenStack service settings...")

        for item in settings_data:
            try:
                uuid = item.get("uuid")
                if not uuid:
                    self.stats["openstack_service_settings"]["errors"] += 1
                    continue

                customer_uuid = item.get("customer_uuid")
                customer = None
                if customer_uuid:
                    customer = Customer.objects.filter(uuid=customer_uuid).first()
                    if not customer:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Skipping service settings {uuid}: customer {customer_uuid} not found"
                            )
                        )
                        self.stats["openstack_service_settings"]["errors"] += 1
                        continue

                defaults = {
                    "name": item.get("name", ""),
                    "type": item.get("type", "OpenStack"),
                    "backend_url": item.get("backend_url", ""),
                    "username": item.get("username", ""),
                    "password": item.get("password", ""),
                    "domain": item.get("domain", ""),
                    "token": item.get("token", ""),
                    "shared": item.get("shared", False),
                    "options": item.get("options", {}),
                    "is_active": item.get("is_active", True),
                    "state": item.get("state", 2),
                    "customer": customer,
                }

                if not self.dry_run:
                    existing = ServiceSettings.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                # .update() never calls pre_save, so password, token
                                # and the credential values inside options would be
                                # stored as the imported plaintext; encrypt them here
                                # rather than saving through the instance, which would
                                # fire signal handlers this bulk import never ran.
                                ServiceSettings.objects.filter(uuid=uuid).update(
                                    **encryption.encrypt_defaults_for_update(
                                        ServiceSettings, defaults
                                    )
                                )
                            self.stats["openstack_service_settings"]["updated"] += 1
                        else:
                            self.stats["openstack_service_settings"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            ServiceSettings.objects.create(uuid=uuid, **defaults)
                        self.stats["openstack_service_settings"]["created"] += 1
                else:
                    existing = ServiceSettings.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["openstack_service_settings"]["updated"] += 1
                        else:
                            self.stats["openstack_service_settings"]["skipped"] += 1
                    else:
                        self.stats["openstack_service_settings"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import service settings {item.get('uuid')}: {e}"
                    )
                )
                self.stats["openstack_service_settings"]["errors"] += 1

    def import_openstack_flavors(self, flavors_data):
        """Import OpenStack flavors."""
        self.stdout.write("Importing OpenStack flavors...")

        for item in flavors_data:
            try:
                settings_uuid = item.get("settings_uuid")
                settings = ServiceSettings.objects.filter(uuid=settings_uuid).first()
                if not settings:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping flavor: settings {settings_uuid} not found"
                        )
                    )
                    self.stats["openstack_flavors"]["errors"] += 1
                    continue

                backend_id = item.get("backend_id", "")
                defaults = {
                    "name": item.get("name", ""),
                    "cores": item.get("cores", 0),
                    "ram": item.get("ram", 0),
                    "disk": item.get("disk", 0),
                }

                if not self.dry_run:
                    existing = Flavor.objects.filter(
                        settings=settings, backend_id=backend_id
                    ).first()
                    flavor = None
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                Flavor.objects.filter(
                                    settings=settings, backend_id=backend_id
                                ).update(**defaults)
                            flavor = existing
                            self.stats["openstack_flavors"]["updated"] += 1
                        else:
                            self.stats["openstack_flavors"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            flavor = Flavor.objects.create(
                                settings=settings, backend_id=backend_id, **defaults
                            )
                        self.stats["openstack_flavors"]["created"] += 1

                    if flavor is not None:
                        self._link_openstack_tenants(flavor, item)
                else:
                    existing = Flavor.objects.filter(
                        settings=settings, backend_id=backend_id
                    ).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["openstack_flavors"]["updated"] += 1
                        else:
                            self.stats["openstack_flavors"]["skipped"] += 1
                    else:
                        self.stats["openstack_flavors"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import flavor {item.get('name')}: {e}"
                    )
                )
                self.stats["openstack_flavors"]["errors"] += 1

    def import_openstack_images(self, images_data):
        """Import OpenStack images."""
        self.stdout.write("Importing OpenStack images...")

        for item in images_data:
            try:
                settings_uuid = item.get("settings_uuid")
                settings = ServiceSettings.objects.filter(uuid=settings_uuid).first()
                if not settings:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping image: settings {settings_uuid} not found"
                        )
                    )
                    self.stats["openstack_images"]["errors"] += 1
                    continue

                backend_id = item.get("backend_id", "")
                defaults = {
                    "name": item.get("name", ""),
                    "min_disk": item.get("min_disk", 0),
                    "min_ram": item.get("min_ram", 0),
                }

                if not self.dry_run:
                    # Use all_objects to bypass custom manager filtering
                    existing = Image.all_objects.filter(
                        settings=settings, backend_id=backend_id
                    ).first()
                    image = None
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                Image.all_objects.filter(
                                    settings=settings, backend_id=backend_id
                                ).update(**defaults)
                            image = existing
                            self.stats["openstack_images"]["updated"] += 1
                        else:
                            self.stats["openstack_images"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            image = Image(
                                settings=settings, backend_id=backend_id, **defaults
                            )
                            image.save()
                        self.stats["openstack_images"]["created"] += 1

                    if image is not None:
                        self._link_openstack_tenants(image, item)
                else:
                    existing = Image.all_objects.filter(
                        settings=settings, backend_id=backend_id
                    ).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["openstack_images"]["updated"] += 1
                        else:
                            self.stats["openstack_images"]["skipped"] += 1
                    else:
                        self.stats["openstack_images"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import image {item.get('name')}: {e}"
                    )
                )
                self.stats["openstack_images"]["errors"] += 1

    def import_openstack_tenants(self, tenants_data):
        """Import OpenStack tenants."""
        self.stdout.write("Importing OpenStack tenants...")

        for item in tenants_data:
            try:
                uuid = item.get("uuid")
                if not uuid:
                    self.stats["openstack_tenants"]["errors"] += 1
                    continue

                settings_uuid = item.get("service_settings_uuid")
                settings = ServiceSettings.objects.filter(uuid=settings_uuid).first()
                if not settings:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping tenant {uuid}: settings {settings_uuid} not found"
                        )
                    )
                    self.stats["openstack_tenants"]["errors"] += 1
                    continue

                project_uuid = item.get("project_uuid")
                project = Project.objects.filter(uuid=project_uuid).first()
                if not project:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping tenant {uuid}: project {project_uuid} not found"
                        )
                    )
                    self.stats["openstack_tenants"]["errors"] += 1
                    continue

                defaults = {
                    "name": item.get("name", ""),
                    "description": item.get("description", ""),
                    "backend_id": item.get("backend_id", ""),
                    "state": item.get("state", 2),
                    "runtime_state": item.get("runtime_state", ""),
                    "service_settings": settings,
                    "project": project,
                    "internal_network_id": item.get("internal_network_id", ""),
                    "external_network_id": item.get("external_network_id", ""),
                    "availability_zone": item.get("availability_zone", ""),
                    "user_username": item.get("user_username", ""),
                    "user_password": item.get("user_password", ""),
                }

                if not self.dry_run:
                    existing = Tenant.objects.filter(uuid=uuid).first()
                    tenant = None
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                Tenant.objects.filter(uuid=uuid).update(**defaults)
                            tenant = Tenant.objects.get(uuid=uuid)
                            self.stats["openstack_tenants"]["updated"] += 1
                        else:
                            self.stats["openstack_tenants"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            tenant = Tenant.objects.create(uuid=uuid, **defaults)
                        self.stats["openstack_tenants"]["created"] += 1

                    if tenant is not None:
                        self.import_tenant_quotas(tenant, item.get("quotas", []))
                else:
                    existing = Tenant.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["openstack_tenants"]["updated"] += 1
                        else:
                            self.stats["openstack_tenants"]["skipped"] += 1
                    else:
                        self.stats["openstack_tenants"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import tenant {item.get('uuid')}: {e}"
                    )
                )
                self.stats["openstack_tenants"]["errors"] += 1

    def import_tenant_quotas(self, tenant, quotas_data):
        """Apply preset quota limits and usages to an imported tenant.

        Without this the quota table is only populated by asynchronous backend
        sync, so UI tests that read quota values immediately after import race
        the sync. Both setters are idempotent (update_or_create for limits,
        delta-to-target for usages), so re-importing is safe.
        """
        for quota in quotas_data:
            name = quota.get("name")
            if not name:
                continue
            if "limit" in quota:
                tenant.set_quota_limit(name, quota["limit"])
            if "usage" in quota:
                tenant.set_quota_usage(name, quota["usage"])

    def import_openstack_instances(self, instances_data):
        """Import OpenStack instances."""
        self.stdout.write("Importing OpenStack instances...")

        for item in instances_data:
            try:
                uuid = item.get("uuid")
                if not uuid:
                    self.stats["openstack_instances"]["errors"] += 1
                    continue

                tenant_uuid = item.get("tenant_uuid")
                tenant = Tenant.objects.filter(uuid=tenant_uuid).first()
                if not tenant:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping instance {uuid}: tenant {tenant_uuid} not found"
                        )
                    )
                    self.stats["openstack_instances"]["errors"] += 1
                    continue

                defaults = {
                    "name": item.get("name", ""),
                    "description": item.get("description", ""),
                    "backend_id": item.get("backend_id", ""),
                    "state": item.get("state", 2),
                    "runtime_state": item.get("runtime_state", ""),
                    "tenant": tenant,
                    "service_settings": tenant.service_settings,
                    "project": tenant.project,
                    "cores": item.get("cores", 0),
                    "ram": item.get("ram", 0),
                    "disk": item.get("disk", 0),
                    "image_name": item.get("image_name", ""),
                    "flavor_name": item.get("flavor_name", ""),
                    "flavor_disk": item.get("flavor_disk", 0),
                    "hypervisor_hostname": item.get("hypervisor_hostname", ""),
                    "key_name": item.get("key_name", ""),
                    "key_fingerprint": item.get("key_fingerprint", ""),
                    "directly_connected_ips": item.get("directly_connected_ips", ""),
                }

                if not self.dry_run:
                    existing = Instance.objects.filter(uuid=uuid).first()
                    instance = None
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                Instance.objects.filter(uuid=uuid).update(**defaults)
                            instance = existing
                            self.stats["openstack_instances"]["updated"] += 1
                        else:
                            self.stats["openstack_instances"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            instance = Instance.objects.create(uuid=uuid, **defaults)
                        self.stats["openstack_instances"]["created"] += 1

                    if instance is not None and "security_group_uuids" in item:
                        instance.security_groups.set(
                            SecurityGroup.objects.filter(
                                uuid__in=item["security_group_uuids"]
                            )
                        )
                else:
                    existing = Instance.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["openstack_instances"]["updated"] += 1
                        else:
                            self.stats["openstack_instances"]["skipped"] += 1
                    else:
                        self.stats["openstack_instances"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import instance {item.get('uuid')}: {e}"
                    )
                )
                self.stats["openstack_instances"]["errors"] += 1

    def import_openstack_volumes(self, volumes_data):
        """Import OpenStack volumes."""
        self.stdout.write("Importing OpenStack volumes...")

        for item in volumes_data:
            try:
                uuid = item.get("uuid")
                if not uuid:
                    self.stats["openstack_volumes"]["errors"] += 1
                    continue

                tenant_uuid = item.get("tenant_uuid")
                tenant = Tenant.objects.filter(uuid=tenant_uuid).first()
                if not tenant:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping volume {uuid}: tenant {tenant_uuid} not found"
                        )
                    )
                    self.stats["openstack_volumes"]["errors"] += 1
                    continue

                # Resolve optional instance FK
                instance = None
                instance_uuid = item.get("instance_uuid")
                if instance_uuid:
                    instance = Instance.objects.filter(uuid=instance_uuid).first()

                defaults = {
                    "name": item.get("name", ""),
                    "description": item.get("description", ""),
                    "backend_id": item.get("backend_id", ""),
                    "state": item.get("state", 2),
                    "runtime_state": item.get("runtime_state", ""),
                    "tenant": tenant,
                    "service_settings": tenant.service_settings,
                    "project": tenant.project,
                    "instance": instance,
                    "size": item.get("size", 0),
                    "bootable": item.get("bootable", False),
                    "device": item.get("device", ""),
                    "image_name": item.get("image_name", ""),
                }

                if not self.dry_run:
                    existing = Volume.objects.filter(uuid=uuid).first()
                    if existing:
                        if self.update_existing:
                            with transaction.atomic():
                                Volume.objects.filter(uuid=uuid).update(**defaults)
                            self.stats["openstack_volumes"]["updated"] += 1
                        else:
                            self.stats["openstack_volumes"]["skipped"] += 1
                    else:
                        with transaction.atomic():
                            Volume.objects.create(uuid=uuid, **defaults)
                        self.stats["openstack_volumes"]["created"] += 1
                else:
                    existing = Volume.objects.filter(uuid=uuid).exists()
                    if existing:
                        if self.update_existing:
                            self.stats["openstack_volumes"]["updated"] += 1
                        else:
                            self.stats["openstack_volumes"]["skipped"] += 1
                    else:
                        self.stats["openstack_volumes"]["created"] += 1

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import volume {item.get('uuid')}: {e}"
                    )
                )
                self.stats["openstack_volumes"]["errors"] += 1

    def _link_openstack_tenants(self, obj, item):
        """Make a flavor, image or volume type available to the listed tenants.

        Without the link the tenant's order forms offer none of them. An item
        without ``tenant_uuids`` (a dump that predates the key) leaves the
        existing links alone.
        """
        if "tenant_uuids" in item:
            obj.tenants.set(Tenant.objects.filter(uuid__in=item["tenant_uuids"]))

    def _upsert_openstack_object(self, stats_key, model, lookup, defaults):
        """Create or update the row matching ``lookup`` and count it.

        Returns the row when it was created or updated, so the caller can set
        its many-to-many relations; None when it was skipped or on a dry run.
        """
        stats = self.stats[stats_key]
        queryset = model.objects.filter(**lookup)
        existing = queryset.first()
        if existing and not self.update_existing:
            stats["skipped"] += 1
            return None
        stats["updated" if existing else "created"] += 1
        if self.dry_run:
            return None
        with transaction.atomic():
            if existing:
                queryset.update(**defaults)
                existing.refresh_from_db()
                return existing
            return model.objects.create(**lookup, **defaults)

    def _openstack_tenant_resource_defaults(self, tenant, item):
        """Fields every tenant-owned OpenStack resource shares."""
        return {
            "name": item.get("name", ""),
            "description": item.get("description", ""),
            "backend_id": item.get("backend_id", ""),
            "state": item.get("state", 3),
            "tenant": tenant,
            "service_settings": tenant.service_settings,
            "project": tenant.project,
        }

    def _find_openstack_tenant(self, stats_key, label, item):
        """Return the tenant an item belongs to, counting an error if it is missing."""
        tenant = Tenant.objects.filter(uuid=item.get("tenant_uuid")).first()
        if not tenant:
            self.stdout.write(
                self.style.WARNING(
                    f"Skipping {label} {item.get('uuid')}: "
                    f"tenant {item.get('tenant_uuid')} not found"
                )
            )
            self.stats[stats_key]["errors"] += 1
        return tenant

    def import_openstack_volume_types(self, volume_types_data):
        """Import OpenStack volume types."""
        self.stdout.write("Importing OpenStack volume types...")

        for item in volume_types_data:
            try:
                settings_uuid = item.get("settings_uuid")
                settings = ServiceSettings.objects.filter(uuid=settings_uuid).first()
                if not settings:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping volume type: settings {settings_uuid} not found"
                        )
                    )
                    self.stats["openstack_volume_types"]["errors"] += 1
                    continue

                volume_type = self._upsert_openstack_object(
                    "openstack_volume_types",
                    VolumeType,
                    {"settings": settings, "backend_id": item.get("backend_id", "")},
                    {
                        "name": item.get("name", ""),
                        "description": item.get("description", ""),
                        "disabled": item.get("disabled", False),
                    },
                )
                if volume_type is not None:
                    self._link_openstack_tenants(volume_type, item)

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import volume type {item.get('name')}: {e}"
                    )
                )
                self.stats["openstack_volume_types"]["errors"] += 1

    def import_openstack_networks(self, networks_data):
        """Import OpenStack networks."""
        self.stdout.write("Importing OpenStack networks...")

        for item in networks_data:
            try:
                if not item.get("uuid"):
                    self.stats["openstack_networks"]["errors"] += 1
                    continue
                tenant = self._find_openstack_tenant(
                    "openstack_networks", "network", item
                )
                if not tenant:
                    continue

                self._upsert_openstack_object(
                    "openstack_networks",
                    Network,
                    {"uuid": item["uuid"]},
                    {
                        **self._openstack_tenant_resource_defaults(tenant, item),
                        "runtime_state": item.get("runtime_state", ""),
                        "is_external": item.get("is_external", False),
                        "type": item.get("type", ""),
                        "segmentation_id": item.get("segmentation_id"),
                        "mtu": item.get("mtu"),
                    },
                )

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import network {item.get('uuid')}: {e}"
                    )
                )
                self.stats["openstack_networks"]["errors"] += 1

    def import_openstack_subnets(self, subnets_data):
        """Import OpenStack subnets."""
        self.stdout.write("Importing OpenStack subnets...")

        for item in subnets_data:
            try:
                if not item.get("uuid"):
                    self.stats["openstack_subnets"]["errors"] += 1
                    continue
                network_uuid = item.get("network_uuid")
                network = Network.objects.filter(uuid=network_uuid).first()
                if not network:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Skipping subnet {item['uuid']}: "
                            f"network {network_uuid} not found"
                        )
                    )
                    self.stats["openstack_subnets"]["errors"] += 1
                    continue

                self._upsert_openstack_object(
                    "openstack_subnets",
                    SubNet,
                    {"uuid": item["uuid"]},
                    {
                        **self._openstack_tenant_resource_defaults(
                            network.tenant, item
                        ),
                        "network": network,
                        "cidr": item.get("cidr", ""),
                        "gateway_ip": item.get("gateway_ip"),
                        "allocation_pools": item.get("allocation_pools", []),
                        "ip_version": item.get("ip_version", 4),
                        "enable_dhcp": item.get("enable_dhcp", True),
                        "dns_nameservers": item.get("dns_nameservers", []),
                        "host_routes": item.get("host_routes", []),
                        "disable_gateway": item.get("disable_gateway", False),
                        "is_connected": item.get("is_connected", True),
                    },
                )

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import subnet {item.get('uuid')}: {e}"
                    )
                )
                self.stats["openstack_subnets"]["errors"] += 1

    def import_openstack_security_groups(self, security_groups_data):
        """Import OpenStack security groups together with their rules. The
        rules are written once every group is in, as a rule may admit traffic
        from another group of the section (``remote_group_uuid``)."""
        self.stdout.write("Importing OpenStack security groups...")

        with_rules = []
        for item in security_groups_data:
            try:
                if not item.get("uuid"):
                    self.stats["openstack_security_groups"]["errors"] += 1
                    continue
                tenant = self._find_openstack_tenant(
                    "openstack_security_groups", "security group", item
                )
                if not tenant:
                    continue

                security_group = self._upsert_openstack_object(
                    "openstack_security_groups",
                    SecurityGroup,
                    {"uuid": item["uuid"]},
                    self._openstack_tenant_resource_defaults(tenant, item),
                )
                if security_group is not None and "rules" in item:
                    with_rules.append((security_group, item))

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import security group {item.get('uuid')}: {e}"
                    )
                )
                self.stats["openstack_security_groups"]["errors"] += 1

        for security_group, item in with_rules:
            try:
                # The rules are replaced as a whole: a rule has no identity
                # of its own in a dump to match an existing one against.
                with transaction.atomic():
                    security_group.rules.all().delete()
                    SecurityGroupRule.objects.bulk_create(
                        SecurityGroupRule(
                            security_group=security_group,
                            direction=rule.get("direction", "ingress"),
                            ethertype=rule.get("ethertype", "IPv4"),
                            protocol=rule.get("protocol", ""),
                            from_port=rule.get("from_port"),
                            to_port=rule.get("to_port"),
                            cidr=rule.get("cidr", ""),
                            remote_group=self._remote_security_group(
                                security_group, rule.get("remote_group_uuid")
                            ),
                            backend_id=rule.get("backend_id", ""),
                            description=rule.get("description", ""),
                        )
                        for rule in item["rules"]
                    )
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import the rules of security group "
                        f"{item.get('uuid')}: {e}"
                    )
                )
                self.stats["openstack_security_groups"]["errors"] += 1

    def _remote_security_group(self, security_group, remote_uuid):
        """The group a rule admits traffic from: one of the same tenant, as
        in Neutron."""
        if not remote_uuid:
            return None
        remote = SecurityGroup.objects.filter(
            uuid=remote_uuid, tenant=security_group.tenant
        ).first()
        if remote is None:
            raise ValueError(
                f"remote group {remote_uuid} is not a group of the same tenant"
            )
        return remote

    def import_openstack_ports(self, ports_data):
        """Import OpenStack ports, which give instances their internal IPs."""
        self.stdout.write("Importing OpenStack ports...")

        for item in ports_data:
            try:
                if not item.get("uuid"):
                    self.stats["openstack_ports"]["errors"] += 1
                    continue
                tenant = self._find_openstack_tenant("openstack_ports", "port", item)
                if not tenant:
                    continue

                port = self._upsert_openstack_object(
                    "openstack_ports",
                    Port,
                    {"uuid": item["uuid"]},
                    {
                        **self._openstack_tenant_resource_defaults(tenant, item),
                        "network": Network.objects.filter(
                            uuid=item.get("network_uuid")
                        ).first(),
                        "subnet": SubNet.objects.filter(
                            uuid=item.get("subnet_uuid")
                        ).first(),
                        "instance": Instance.objects.filter(
                            uuid=item.get("instance_uuid")
                        ).first(),
                        "mac_address": item.get("mac_address", ""),
                        "fixed_ips": item.get("fixed_ips", []),
                        "device_id": item.get("device_id", ""),
                        "device_owner": item.get("device_owner", ""),
                        "status": item.get("status", ""),
                    },
                )
                if port is not None and "security_group_uuids" in item:
                    port.security_groups.set(
                        SecurityGroup.objects.filter(
                            uuid__in=item["security_group_uuids"]
                        )
                    )

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(f"Failed to import port {item.get('uuid')}: {e}")
                )
                self.stats["openstack_ports"]["errors"] += 1

    def import_openstack_floating_ips(self, floating_ips_data):
        """Import OpenStack floating IPs."""
        self.stdout.write("Importing OpenStack floating IPs...")

        for item in floating_ips_data:
            try:
                if not item.get("uuid"):
                    self.stats["openstack_floating_ips"]["errors"] += 1
                    continue
                tenant = self._find_openstack_tenant(
                    "openstack_floating_ips", "floating IP", item
                )
                if not tenant:
                    continue

                self._upsert_openstack_object(
                    "openstack_floating_ips",
                    FloatingIP,
                    {"uuid": item["uuid"]},
                    {
                        **self._openstack_tenant_resource_defaults(tenant, item),
                        "runtime_state": item.get("runtime_state", ""),
                        "address": item.get("address"),
                        "external_address": item.get("external_address"),
                        "backend_network_id": item.get("backend_network_id", ""),
                        "port": Port.objects.filter(uuid=item.get("port_uuid")).first(),
                    },
                )

            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import floating IP {item.get('uuid')}: {e}"
                    )
                )
                self.stats["openstack_floating_ips"]["errors"] += 1

    def print_summary(self):
        """Print import summary statistics."""
        self.stdout.write("\n" + "=" * 60)
        self.stdout.write(self.style.SUCCESS("Import Summary:"))
        self.stdout.write("=" * 60)

        for model_name, stats in self.stats.items():
            self.stdout.write(f"\n{model_name.replace('_', ' ').title()}:")
            self.stdout.write(f"  Created: {stats['created']}")
            self.stdout.write(f"  Updated: {stats['updated']}")
            self.stdout.write(f"  Skipped: {stats['skipped']}")
            if stats["errors"] > 0:
                self.stdout.write(self.style.WARNING(f"  Errors: {stats['errors']}"))

        total_created = sum(s["created"] for s in self.stats.values())
        total_updated = sum(s["updated"] for s in self.stats.values())
        total_errors = sum(s["errors"] for s in self.stats.values())

        self.stdout.write("\n" + "=" * 60)
        self.stdout.write(f"Total Created: {total_created}")
        self.stdout.write(f"Total Updated: {total_updated}")
        if total_errors > 0:
            self.stdout.write(self.style.WARNING(f"Total Errors: {total_errors}"))
        self.stdout.write("=" * 60)
