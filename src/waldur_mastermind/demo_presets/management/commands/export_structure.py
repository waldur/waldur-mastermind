import json
import logging
import os
import time
from collections import defaultdict
from typing import cast
from uuid import UUID

from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand
from django.db.models import F, Q, Sum
from rest_framework.authtoken.models import Token

from waldur_core.checklist.models import (
    Answer,
    Checklist,
    ChecklistCompletion,
    Question,
    QuestionDependency,
    QuestionOption,
)
from waldur_core.core.models import User
from waldur_core.logging.enums import EVENT_GROUP_MAPPING, EventGroup, EventType
from waldur_core.logging.models import Event, Feed
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.models import Role, RolePermission, UserRole
from waldur_core.structure.models import (
    Customer,
    Project,
    ScienceDomain,
    ServiceSettings,
    UserAgreement,
)
from waldur_core.users.models import GroupInvitation, Invitation, PermissionRequest
from waldur_mastermind.demo_presets import media
from waldur_mastermind.demo_presets.management.commands.import_structure import (
    CALL_WORKFLOW_STEP_FIELDS,
)
from waldur_mastermind.feedback.models import (
    FeedbackAudienceRule,
    FeedbackCollector,
    FeedbackReport,
)
from waldur_mastermind.invoices.models import (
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
from waldur_mastermind.marketplace.catalog.models import (
    Category,
    CategoryComponent,
    CategoryGroup,
    Offering,
    OfferingComponent,
    OfferingFile,
    OfferingGroup,
    Plan,
    PlanComponent,
    Screenshot,
    ServiceProvider,
)
from waldur_mastermind.marketplace.maintenance.models import (
    MaintenanceAnnouncement,
    MaintenanceAnnouncementOffering,
)
from waldur_mastermind.marketplace.orders.models import Order
from waldur_mastermind.marketplace.posix.models import (
    PosixIdPool,
    ServiceProviderProjectGroup,
)
from waldur_mastermind.marketplace.resources.models import Resource, ResourcePlanPeriod
from waldur_mastermind.marketplace.slurm_qos.models import (
    OfferingPartition,
    SlurmOfferingQoS,
    SlurmPartitionQoS,
)
from waldur_mastermind.marketplace.software_catalog.models import (
    OfferingSoftwareCatalog,
    SoftwareCatalog,
)
from waldur_mastermind.marketplace.usage.models import ComponentUsage
from waldur_mastermind.marketplace.utils import narrow_limit_value
from waldur_mastermind.policy.models import (
    CustomerEstimatedCostPolicy,
    ProjectEstimatedCostPolicy,
    SlurmPeriodicUsagePolicy,
)
from waldur_mastermind.proposal import (
    call_team,
    contributions,
    proposal_roles,
    review_scale,
)
from waldur_mastermind.proposal import panels as proposal_panels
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
    CallProposalRole,
    CallResourcePool,
    CallResourceTemplate,
    CallReviewerPool,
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
)
from waldur_openstack.models import (
    Flavor,
    FloatingIP,
    Image,
    Instance,
    Network,
    Port,
    SecurityGroup,
    SubNet,
    Tenant,
    Volume,
    VolumeType,
)


def _iso(value):
    """A date or time as ISO text; None stays None."""
    return value.isoformat() if value is not None else None


def _uuid(obj):
    """The hex uuid of a related object; None when there is none."""
    return obj.uuid.hex if obj is not None else None


def _number(value):
    """A Decimal amount as the JSON number a preset carries; None stays None."""
    if value is None:
        return None
    return int(value) if value == value.to_integral() else float(value)


class Command(BaseCommand):
    help = """
    Export comprehensive Waldur structure data to JSON format.

    This command exports a complete Waldur system structure including:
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

    The exported JSON file can be used for backup, migration, analysis, or import
    using the import_structure command. All UUIDs and relationships are preserved.

    Uploaded files and images the exported rows reference (file fields,
    checklist file answers, /api/media/ links in text) are carried too: the JSON
    lists them, and their content is written beside it, in a folder named after
    the output with .media for its extension (structure.json -> structure.media),
    one file per distinct content named by its SHA-256. Keep the folder with the
    JSON. --no-media leaves the content out; rows still name their files.

    Usage:
        waldur export_structure -o structure.json
        waldur export_structure --output /path/to/structure.json
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.logger = logging.getLogger(__name__)
        self.export_times = {}

    def add_arguments(self, parser):
        parser.add_argument(
            "-o",
            "--output",
            dest="output",
            type=str,
            help="Path to the output JSON file.",
            required=True,
        )
        parser.add_argument(
            "--verbose",
            action="store_true",
            help="Enable verbose logging output",
        )
        parser.add_argument(
            "--media-dir",
            dest="media_dir",
            help=(
                "Where to write the content of the files the export references, "
                "one file per distinct content named by its SHA-256. Defaults "
                "to the output path with .media for its extension."
            ),
        )
        parser.add_argument(
            "--no-media",
            action="store_true",
            help="Leave uploaded files and images out of the export.",
        )
        parser.add_argument(
            "--include-events",
            action="store_true",
            help=(
                "Include audit log events of invoicing, credits and policies, "
                "and of calls, proposals and reviews, with their team changes."
            ),
        )

    def log_export_step(self, step_name, export_function):
        """Helper method to log and time export steps."""
        self.logger.info(f"Starting export of {step_name}...")
        start_time = time.time()

        try:
            result = export_function()
            count = len(result) if result else 0
            elapsed = time.time() - start_time
            self.export_times[step_name] = elapsed

            self.logger.info(
                f"Completed export of {step_name}: {count} records in {elapsed:.2f}s"
            )
            self.stdout.write(f"  ✓ {step_name}: {count} records ({elapsed:.2f}s)")

            return result
        except Exception as e:
            elapsed = time.time() - start_time
            self.logger.error(f"Failed to export {step_name} after {elapsed:.2f}s: {e}")
            self.stdout.write(self.style.ERROR(f"  ✗ {step_name}: Failed ({e})"))
            raise

    def handle(self, **options):
        output_path = options["output"]
        verbose = options.get("verbose", False)
        include_events = options.get("include_events", False)

        # Setup logging level
        if verbose:
            logging.basicConfig(level=logging.INFO)

        self.logger.info(f"Starting structure export to {output_path}")

        # Validate output directory exists
        output_dir = os.path.dirname(output_path)
        if output_dir and not os.path.exists(output_dir):
            error_msg = f"Output directory does not exist: {output_dir}"
            self.logger.error(error_msg)
            self.stdout.write(self.style.ERROR(error_msg))
            return

        self.stdout.write("Starting structure export...")
        self.logger.info("Beginning data export phase")

        export_start_time = time.time()

        # Export data with logging
        data = {
            "users": self.log_export_step("users", self.export_users),
            "auth_tokens": self.log_export_step("auth_tokens", self.export_auth_tokens),
            "customers": self.log_export_step("customers", self.export_customers),
            "service_providers": self.log_export_step(
                "service_providers", self.export_service_providers
            ),
            "projects": self.log_export_step("projects", self.export_projects),
            "category_groups": self.log_export_step(
                "category_groups", self.export_category_groups
            ),
            "categories": self.log_export_step("categories", self.export_categories),
            "category_components": self.log_export_step(
                "category_components", self.export_category_components
            ),
            "offering_groups": self.log_export_step(
                "offering_groups", self.export_offering_groups
            ),
            "offerings": self.log_export_step("offerings", self.export_offerings),
            "screenshots": self.log_export_step("screenshots", self.export_screenshots),
            "offering_files": self.log_export_step(
                "offering_files", self.export_offering_files
            ),
            "roles": self.log_export_step("roles", self.export_roles),
            "user_roles": self.log_export_step("user_roles", self.export_user_roles),
            "role_permissions": self.log_export_step(
                "role_permissions", self.export_role_permissions
            ),
            "project_service_accounts": self.log_export_step(
                "project_service_accounts", self.export_project_service_accounts
            ),
            "customer_service_accounts": self.log_export_step(
                "customer_service_accounts", self.export_customer_service_accounts
            ),
            "course_accounts": self.log_export_step(
                "course_accounts", self.export_course_accounts
            ),
            "resources": self.log_export_step("resources", self.export_resources),
            "offering_components": self.log_export_step(
                "offering_components", self.export_offering_components
            ),
            "component_usages": self.log_export_step(
                "component_usages", self.export_component_usages
            ),
            "plans": self.log_export_step("plans", self.export_plans),
            "plan_components": self.log_export_step(
                "plan_components", self.export_plan_components
            ),
            "resource_plan_periods": self.log_export_step(
                "resource_plan_periods", self.export_resource_plan_periods
            ),
            "orders": self.log_export_step("orders", self.export_orders),
            "invoices": self.log_export_step("invoices", self.export_invoices),
            "invoice_items": self.log_export_step(
                "invoice_items", self.export_invoice_items
            ),
            "payment_profiles": self.log_export_step(
                "payment_profiles", self.export_payment_profiles
            ),
            "payments": self.log_export_step("payments", self.export_payments),
            "offering_users": self.log_export_step(
                "offering_users", self.export_offering_users
            ),
            "robot_accounts": self.log_export_step(
                "robot_accounts", self.export_robot_accounts
            ),
            "offering_user_groups": self.log_export_step(
                "offering_user_groups", self.export_offering_user_groups
            ),
            "posix_id_pools": self.log_export_step(
                "posix_id_pools", self.export_posix_id_pools
            ),
            "service_provider_project_groups": self.log_export_step(
                "service_provider_project_groups",
                self.export_service_provider_project_groups,
            ),
            # Checklist exports
            "checklists": self.log_export_step("checklists", self.export_checklists),
            "questions": self.log_export_step("questions", self.export_questions),
            "question_options": self.log_export_step(
                "question_options", self.export_question_options
            ),
            "question_dependencies": self.log_export_step(
                "question_dependencies", self.export_question_dependencies
            ),
            "checklist_completions": self.log_export_step(
                "checklist_completions", self.export_checklist_completions
            ),
            "answers": self.log_export_step("answers", self.export_answers),
            # User management exports
            "invitations": self.log_export_step("invitations", self.export_invitations),
            "group_invitations": self.log_export_step(
                "group_invitations", self.export_group_invitations
            ),
            "permission_requests": self.log_export_step(
                "permission_requests", self.export_permission_requests
            ),
            # Credit exports
            "customer_credits": self.log_export_step(
                "customer_credits", self.export_customer_credits
            ),
            "project_credits": self.log_export_step(
                "project_credits", self.export_project_credits
            ),
            # User agreements
            "feedback_collectors": self.log_export_step(
                "feedback_collectors", self.export_feedback_collectors
            ),
            "feedback_audience_rules": self.log_export_step(
                "feedback_audience_rules", self.export_feedback_audience_rules
            ),
            "feedback_reports": self.log_export_step(
                "feedback_reports", self.export_feedback_reports
            ),
            "user_agreements": self.log_export_step(
                "user_agreements", self.export_user_agreements
            ),
            # Reviewer registry: the taxonomies and the people who review
            "science_domains": self.log_export_step(
                "science_domains", self.export_science_domains
            ),
            "expertise_categories": self.log_export_step(
                "expertise_categories", self.export_expertise_categories
            ),
            "reviewer_profiles": self.log_export_step(
                "reviewer_profiles", self.export_reviewer_profiles
            ),
            "reviewer_affiliations": self.log_export_step(
                "reviewer_affiliations", self.export_reviewer_affiliations
            ),
            "reviewer_expertise": self.log_export_step(
                "reviewer_expertise", self.export_reviewer_expertise
            ),
            "reviewer_publications": self.log_export_step(
                "reviewer_publications", self.export_reviewer_publications
            ),
            # Proposal/Call management exports
            "call_managing_organisations": self.log_export_step(
                "call_managing_organisations", self.export_call_managing_organisations
            ),
            "calls": self.log_export_step("calls", self.export_calls),
            "call_documents": self.log_export_step(
                "call_documents", self.export_call_documents
            ),
            "call_proposal_roles": self.log_export_step(
                "call_proposal_roles", self.export_call_proposal_roles
            ),
            "call_workflow_steps": self.log_export_step(
                "call_workflow_steps", self.export_call_workflow_steps
            ),
            "call_owned_forms": self.log_export_step(
                "call_owned_forms", self.export_call_owned_forms
            ),
            "call_coi_configurations": self.log_export_step(
                "call_coi_configurations", self.export_call_coi_configurations
            ),
            "call_assignment_configurations": self.log_export_step(
                "call_assignment_configurations",
                self.export_call_assignment_configurations,
            ),
            "matching_configurations": self.log_export_step(
                "matching_configurations", self.export_matching_configurations
            ),
            "call_reviewer_pools": self.log_export_step(
                "call_reviewer_pools", self.export_call_reviewer_pools
            ),
            "requested_offerings": self.log_export_step(
                "requested_offerings", self.export_requested_offerings
            ),
            "call_resource_templates": self.log_export_step(
                "call_resource_templates", self.export_call_resource_templates
            ),
            "call_offering_components": self.log_export_step(
                "call_offering_components", self.export_call_offering_components
            ),
            "rounds": self.log_export_step("rounds", self.export_rounds),
            "call_resource_pools": self.log_export_step(
                "call_resource_pools", self.export_call_resource_pools
            ),
            "round_steps": self.log_export_step("round_steps", self.export_round_steps),
            "call_panels": self.log_export_step("call_panels", self.export_call_panels),
            "expert_contracts": self.log_export_step(
                "expert_contracts", self.export_expert_contracts
            ),
            "call_panel_chairs": self.log_export_step(
                "call_panel_chairs", self.export_call_panel_chairs
            ),
            "proposals": self.log_export_step("proposals", self.export_proposals),
            "proposal_documentation": self.log_export_step(
                "proposal_documentation", self.export_proposal_documentation
            ),
            "proposal_runs": self.log_export_step(
                "proposal_runs", self.export_proposal_runs
            ),
            "proposal_workflow_step_instances": self.log_export_step(
                "proposal_workflow_step_instances",
                self.export_proposal_workflow_step_instances,
            ),
            "proposal_role_assignments": self.log_export_step(
                "proposal_role_assignments", self.export_proposal_role_assignments
            ),
            "requested_resources": self.log_export_step(
                "requested_resources", self.export_requested_resources
            ),
            "awarded_resources": self.log_export_step(
                "awarded_resources", self.export_awarded_resources
            ),
            "reviews": self.log_export_step("reviews", self.export_reviews),
            "assignment_batches": self.log_export_step(
                "assignment_batches", self.export_assignment_batches
            ),
            "assignment_items": self.log_export_step(
                "assignment_items", self.export_assignment_items
            ),
            "step_contributions": self.log_export_step(
                "step_contributions", self.export_step_contributions
            ),
            "proposal_change_requests": self.log_export_step(
                "proposal_change_requests", self.export_proposal_change_requests
            ),
            "conflicts_of_interest": self.log_export_step(
                "conflicts_of_interest", self.export_conflicts_of_interest
            ),
            "coi_disclosure_forms": self.log_export_step(
                "coi_disclosure_forms", self.export_coi_disclosure_forms
            ),
            "reviewer_proposal_affinities": self.log_export_step(
                "reviewer_proposal_affinities",
                self.export_reviewer_proposal_affinities,
            ),
            "reviewer_bids": self.log_export_step(
                "reviewer_bids", self.export_reviewer_bids
            ),
            "reviewer_suggestions": self.log_export_step(
                "reviewer_suggestions", self.export_reviewer_suggestions
            ),
            "role_mappings": self.log_export_step(
                "role_mappings", self.export_role_mappings
            ),
            # Maintenance announcement exports
            "maintenance_announcements": self.log_export_step(
                "maintenance_announcements", self.export_maintenance_announcements
            ),
            "maintenance_announcement_offerings": self.log_export_step(
                "maintenance_announcement_offerings",
                self.export_maintenance_announcement_offerings,
            ),
            # Software catalog exports
            "software_catalogs": self.log_export_step(
                "software_catalogs", self.export_software_catalogs
            ),
            "offering_partitions": self.log_export_step(
                "offering_partitions", self.export_offering_partitions
            ),
            "slurm_offering_qos": self.log_export_step(
                "slurm_offering_qos", self.export_slurm_offering_qos
            ),
            "slurm_partition_qos": self.log_export_step(
                "slurm_partition_qos", self.export_slurm_partition_qos
            ),
            "offering_software_catalogs": self.log_export_step(
                "offering_software_catalogs", self.export_offering_software_catalogs
            ),
            # Policy exports
            "project_estimated_cost_policies": self.log_export_step(
                "project_estimated_cost_policies",
                self.export_project_estimated_cost_policies,
            ),
            "customer_estimated_cost_policies": self.log_export_step(
                "customer_estimated_cost_policies",
                self.export_customer_estimated_cost_policies,
            ),
            "slurm_periodic_policies": self.log_export_step(
                "slurm_periodic_policies",
                self.export_slurm_periodic_policies,
            ),
            # OpenStack backend model exports
            "openstack_service_settings": self.log_export_step(
                "openstack_service_settings", self.export_openstack_service_settings
            ),
            "openstack_flavors": self.log_export_step(
                "openstack_flavors", self.export_openstack_flavors
            ),
            "openstack_images": self.log_export_step(
                "openstack_images", self.export_openstack_images
            ),
            "openstack_tenants": self.log_export_step(
                "openstack_tenants", self.export_openstack_tenants
            ),
            "openstack_instances": self.log_export_step(
                "openstack_instances", self.export_openstack_instances
            ),
            "openstack_volumes": self.log_export_step(
                "openstack_volumes", self.export_openstack_volumes
            ),
            "openstack_volume_types": self.log_export_step(
                "openstack_volume_types", self.export_openstack_volume_types
            ),
            "openstack_networks": self.log_export_step(
                "openstack_networks", self.export_openstack_networks
            ),
            "openstack_subnets": self.log_export_step(
                "openstack_subnets", self.export_openstack_subnets
            ),
            "openstack_security_groups": self.log_export_step(
                "openstack_security_groups", self.export_openstack_security_groups
            ),
            "openstack_ports": self.log_export_step(
                "openstack_ports", self.export_openstack_ports
            ),
            "openstack_floating_ips": self.log_export_step(
                "openstack_floating_ips", self.export_openstack_floating_ips
            ),
        }

        if include_events:
            data["events"] = self.log_export_step("events", self.export_events)

        # File fields are written as their storage names even without the
        # content, so an import reports a missing file instead of making one up.
        media.add_file_names(data)
        if not options.get("no_media"):
            media_dir = options.get("media_dir") or media.media_dir_for(output_path)
            data["media_files"] = self.log_export_step(
                "media_files", lambda: self.export_media_files(data, media_dir)
            )

        export_elapsed = time.time() - export_start_time
        self.logger.info(f"Data export completed in {export_elapsed:.2f}s")

        # Write to JSON file
        self.logger.info(f"Writing data to JSON file: {output_path}")
        write_start_time = time.time()

        try:
            with open(output_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2, default=str)

            write_elapsed = time.time() - write_start_time
            file_size = os.path.getsize(output_path) / (1024 * 1024)  # Size in MB

            self.logger.info(
                f"Successfully wrote {file_size:.1f}MB JSON file in {write_elapsed:.2f}s"
            )
            self.stdout.write(
                self.style.SUCCESS(
                    f"Successfully exported structure data to {output_path} ({file_size:.1f}MB)"
                )
            )

            # Print summary
            total_elapsed = time.time() - export_start_time + write_elapsed
            total_records = sum(
                len(v) if isinstance(v, list) else 0 for v in data.values()
            )

            self.stdout.write("\nExport summary:")
            self.stdout.write(f"  Total records: {total_records}")
            self.stdout.write(f"  Total time: {total_elapsed:.2f}s")
            self.stdout.write(f"  File size: {file_size:.1f}MB")
            self.stdout.write("")

            # Detailed breakdown
            self.stdout.write("Record counts by type:")
            for key, value in data.items():
                count = len(value) if isinstance(value, list) else 0
                timing = self.export_times.get(key, 0)
                self.stdout.write(
                    f"  {key.replace('_', ' ').title()}: {count} ({timing:.2f}s)"
                )

            # Performance summary
            if self.export_times:
                slowest_exports = sorted(
                    self.export_times.items(), key=lambda x: x[1], reverse=True
                )[:5]
                self.stdout.write("\nSlowest exports:")
                for export_name, export_time in slowest_exports:
                    count = len(data.get(export_name, []))
                    rate = count / export_time if export_time > 0 else 0
                    self.stdout.write(
                        f"  {export_name}: {export_time:.2f}s ({count} records, {rate:.1f} rec/s)"
                    )

            self.logger.info(
                f"Export completed successfully: {total_records} records, {file_size:.1f}MB, {total_elapsed:.2f}s"
            )

        except OSError as e:
            write_elapsed = time.time() - write_start_time
            self.logger.error(f"Failed to write file after {write_elapsed:.2f}s: {e}")
            self.stdout.write(self.style.ERROR(f"Failed to write to file: {e}"))
            return
        except Exception as e:
            write_elapsed = time.time() - write_start_time
            self.logger.error(f"Unexpected error after {write_elapsed:.2f}s: {e}")
            self.stdout.write(self.style.ERROR(f"Unexpected error: {e}"))
            return

    def export_users(self):
        """Export user data including system_robot."""
        users = []
        # Export even inactive users because they might be referenced in orders
        queryset = User.all_objects.all().order_by("username")
        self.logger.debug(f"Querying {queryset.count()} users...")

        for user in queryset:
            users.append(
                {
                    "uuid": user.uuid.hex,
                    "username": user.username,
                    "email": user.email,
                    "full_name": user.full_name,
                    "first_name": user.first_name,
                    "last_name": user.last_name,
                    "is_staff": user.is_staff,
                    "is_support": user.is_support,
                    "is_active": user.is_active,
                    "deactivation_reason": user.deactivation_reason,
                    "native_name": user.native_name,
                    "phone_number": user.phone_number,
                    "organization": user.organization,
                    "job_title": user.job_title,
                    "civil_number": user.civil_number,
                    "description": user.description,
                    "date_joined": user.date_joined.isoformat()
                    if user.date_joined
                    else None,
                    # Additional fields identified in analysis
                    "token_lifetime": user.token_lifetime
                    if user.token_lifetime is not None
                    else -1,
                    "details": user.details,
                    "notifications_enabled": user.notifications_enabled,
                    "is_identity_manager": user.is_identity_manager,
                    "registration_method": user.registration_method,
                    "identity_source": user.identity_source,
                    "agreement_date": user.agreement_date.isoformat()
                    if user.agreement_date
                    else None,
                    "preferred_language": user.preferred_language,
                    "backend_id": user.backend_id,
                    "birth_date": user.birth_date.isoformat()
                    if user.birth_date
                    else None,
                    "affiliations": user.affiliations,
                    # AAI (Authentication and Authorization Infrastructure) attributes
                    "gender": user.gender,
                    "personal_title": user.personal_title,
                    "place_of_birth": user.place_of_birth,
                    "country_of_residence": user.country_of_residence,
                    "nationality": user.nationality,
                    "nationalities": user.nationalities,
                    "organization_country": user.organization_country,
                    "organization_type": user.organization_type,
                    "organization_registry_code": user.organization_registry_code,
                    "organization_vat_code": user.organization_vat_code,
                    "organization_address": user.organization_address,
                    "eduperson_assurance": user.eduperson_assurance,
                    "modified": user.modified.isoformat() if user.modified else None,
                    "slug": user.slug,
                    "query_field": user.query_field,
                    "is_superuser": user.is_superuser,
                    "last_login": user.last_login.isoformat()
                    if user.last_login
                    else None,
                }
            )
        return users

    def export_auth_tokens(self):
        """Export user authentication tokens."""
        auth_tokens = []
        for token in Token.objects.select_related("user").all():
            auth_tokens.append(
                {
                    "key": token.key,
                    "user_uuid": token.user.uuid.hex,
                    "user_username": token.user.username,
                    "created": token.created.isoformat() if token.created else None,
                }
            )
        return auth_tokens

    def export_customers(self):
        """Export customer/organization data."""
        customers = []
        for customer in Customer.objects.all().order_by("name"):
            customers.append(
                {
                    "uuid": customer.uuid.hex,
                    "name": customer.name,
                    "native_name": customer.native_name,
                    "abbreviation": customer.abbreviation,
                    "email": customer.email,
                    "phone_number": customer.phone_number,
                    "country": customer.country,
                    "vat_code": customer.vat_code,
                    "vat_name": customer.vat_name,
                    "vat_address": customer.vat_address,
                    "contact_details": customer.contact_details,
                    "agreement_number": customer.agreement_number,
                    "registration_code": customer.registration_code,
                    "homepage": customer.homepage,
                    "domain": customer.domain,
                    "address": customer.address,
                    "postal": customer.postal,
                    "blocked": customer.blocked,
                    "archived": customer.archived,
                    "slug": customer.slug,
                    "created": customer.created.isoformat()
                    if customer.created
                    else None,
                    "accounting_start_date": customer.accounting_start_date.isoformat()
                    if customer.accounting_start_date
                    else None,
                    "default_tax_percent": str(customer.default_tax_percent)
                    if customer.default_tax_percent
                    else None,
                    "is_private_person": customer.is_private_person,
                    "sponsor_number": customer.sponsor_number,
                    "access_subnets": customer.access_subnets,
                    "notification_emails": customer.notification_emails,
                    "invoice_emails": customer.invoice_emails,
                    "project_billing_visibility": customer.project_billing_visibility,
                    "grace_period_days": customer.grace_period_days,
                    "allow_project_invitations_before_start": customer.allow_project_invitations_before_start,
                    "bank_name": customer.bank_name,
                    "bank_account": customer.bank_account,
                    "latitude": str(customer.latitude) if customer.latitude else None,
                    "longitude": str(customer.longitude)
                    if customer.longitude
                    else None,
                    "modified": customer.modified.isoformat()
                    if customer.modified
                    else None,
                }
            )
        return customers

    def export_service_providers(self):
        """Export service provider data."""
        service_providers = []
        for sp in ServiceProvider.objects.select_related("customer").order_by(
            "customer__name"
        ):
            service_providers.append(
                {
                    "uuid": sp.uuid.hex,
                    "customer_uuid": sp.customer.uuid.hex,
                    "customer_name": sp.customer.name,
                    "description": sp.description,
                    "enable_notifications": sp.enable_notifications,
                    "api_secret_code": sp.api_secret_code,
                    "lead_email": sp.lead_email,
                    "lead_subject": sp.lead_subject,
                    "lead_body": sp.lead_body,
                    "created": sp.created.isoformat() if sp.created else None,
                }
            )
        return service_providers

    def export_projects(self):
        """Export project data."""
        projects = []
        for project in Project.objects.select_related("customer").order_by("name"):
            project_data = {
                "uuid": project.uuid.hex,
                "name": project.name,
                "description": project.description,
                "customer_uuid": project.customer.uuid.hex,
                "customer_name": project.customer.name,
                "kind": project.kind,
                "created": project.created.isoformat() if project.created else None,
                "slug": project.slug,
                "start_date": project.start_date.isoformat()
                if project.start_date
                else None,
                "end_date": project.end_date.isoformat() if project.end_date else None,
                "oecd_fos_2007_code": project.oecd_fos_2007_code,
                "backend_id": project.backend_id,
                "modified": project.modified.isoformat() if project.modified else None,
            }

            # Add project metadata checklist reference if it exists
            if (
                hasattr(project.customer, "project_metadata_checklist")
                and project.customer.project_metadata_checklist
            ):
                project_data["project_metadata_checklist_uuid"] = (
                    project.customer.project_metadata_checklist.uuid.hex
                )

            projects.append(project_data)
        return projects

    def export_category_groups(self):
        """Export marketplace category group data."""
        category_groups = []
        for group in CategoryGroup.objects.all().order_by("title"):
            category_groups.append(
                {
                    "uuid": group.uuid.hex,
                    "title": group.title,
                    "description": group.description,
                    "created": group.created.isoformat() if group.created else None,
                }
            )
        return category_groups

    def export_categories(self):
        """Export marketplace category data."""
        categories = []
        for category in Category.objects.select_related("group").order_by("title"):
            categories.append(
                {
                    "uuid": category.uuid.hex,
                    "title": category.title,
                    "description": category.description,
                    "backend_id": category.backend_id,
                    "default_vm_category": category.default_vm_category,
                    "default_volume_category": category.default_volume_category,
                    "group_uuid": category.group.uuid.hex if category.group else None,
                    "created": category.created.isoformat()
                    if category.created
                    else None,
                }
            )
        return categories

    def export_category_components(self):
        """Export the components categories define."""
        return [
            {
                "uuid": component.uuid.hex,
                "category_uuid": component.category.uuid.hex,
                "type": component.type,
                "name": component.name,
                "description": component.description,
                "measured_unit": component.measured_unit,
            }
            for component in CategoryComponent.objects.select_related(
                "category"
            ).order_by("category__title", "type")
        ]

    def export_offerings(self):
        """Export marketplace offering data."""
        offerings = []
        for offering in Offering.objects.select_related(
            "customer", "category"
        ).order_by("name"):
            offering_data = {
                "uuid": offering.uuid.hex,
                "name": offering.name,
                "description": offering.description,
                "type": offering.type,
                "state": offering.state,
                "slug": offering.slug,
                "category_uuid": offering.category.uuid.hex
                if offering.category
                else None,
                "category_title": offering.category.title
                if offering.category
                else None,
                "customer_uuid": offering.customer.uuid.hex
                if offering.customer
                else None,
                "customer_name": offering.customer.name if offering.customer else None,
                "shared": offering.shared,
                "billable": offering.billable,
                "attributes": offering.attributes,
                "options": offering.options,
                "resource_options": offering.resource_options,
                "plugin_options": offering.plugin_options,
                "agent_configuration": offering.agent_configuration,
                "created": offering.created.isoformat() if offering.created else None,
                # Additional fields identified in analysis
                "backend_id": offering.backend_id,
                "full_description": offering.full_description,
                "vendor_details": offering.vendor_details,
                "getting_started": offering.getting_started,
                "integration_guide": offering.integration_guide,
                "privacy_policy_link": offering.privacy_policy_link,
                "helpdesk_url": offering.helpdesk_url,
                "documentation_url": offering.documentation_url,
                "access_url": offering.access_url,
                "country": offering.country,
                "paused_reason": offering.paused_reason,
                "secret_options": offering.secret_options,
                "support_per_user_consumption_limitation": offering.support_per_user_consumption_limitation,
                "modified": offering.modified.isoformat()
                if offering.modified
                else None,
            }

            # Add parent offering reference if it exists
            if offering.parent:
                offering_data["parent_uuid"] = offering.parent.uuid.hex

            offering_data["offering_group_uuid"] = _uuid(offering.offering_group)

            # Add project reference if it exists
            if offering.project:
                offering_data["project_uuid"] = offering.project.uuid.hex

            # Add compliance checklist reference if it exists
            if offering.compliance_checklist:
                offering_data["compliance_checklist_uuid"] = (
                    offering.compliance_checklist.uuid.hex
                )

            # Add scope reference if it exists
            if offering.content_type and offering.object_id:
                offering_data["scope_type"] = (
                    f"{offering.content_type.app_label}.{offering.content_type.model}"
                )
                if hasattr(offering.scope, "uuid"):
                    offering_data["scope_uuid"] = offering.scope.uuid.hex

            offerings.append(offering_data)
        return offerings

    def export_roles(self):
        """Export role definitions."""
        roles = []
        for role in Role.objects.select_related("content_type").order_by("name"):
            # Get content type representation
            content_type_str = (
                f"{role.content_type.app_label}.{role.content_type.model}"
                if role.content_type
                else None
            )

            roles.append(
                {
                    "uuid": role.uuid.hex,
                    "name": role.name,
                    "description": role.description,
                    "is_system_role": role.is_system_role,
                    "is_active": role.is_active,
                    "content_type": content_type_str,
                }
            )
        return roles

    def export_user_roles(self):
        """Export user role assignments."""
        user_roles = []
        scope_type_to_model = {
            "marketplace.serviceprovider": ServiceProvider,
            "structure.customer": Customer,
            "marketplace.offering": Offering,
            "structure.project": Project,
        }

        queryset = (
            UserRole.objects.select_related(
                "user", "role", "content_type", "created_by"
            )
            .prefetch_related("role__permissions")
            .order_by("created")
        )
        self.logger.debug(
            f"Querying {queryset.count()} user roles with related data..."
        )

        for user_role in queryset:
            # Get scope information
            scope_type = None
            scope_uuid = None
            scope_name = None

            if user_role.content_type:
                scope_type = (
                    f"{user_role.content_type.app_label}.{user_role.content_type.model}"
                )
                if user_role.object_id:
                    # Any scope with a uuid: calls, proposals and call
                    # organisers as well as the structure scopes.
                    model = (
                        scope_type_to_model.get(scope_type)
                        or user_role.content_type.model_class()
                    )
                    if model is not None and hasattr(model, "uuid"):
                        try:
                            scope_obj = model.objects.get(id=user_role.object_id)
                            scope_uuid = scope_obj.uuid.hex
                            # Try to get the scope object name
                            if hasattr(scope_obj, "name"):
                                scope_name = scope_obj.name
                            elif hasattr(scope_obj, "username"):
                                scope_name = scope_obj.username
                        except model.DoesNotExist:
                            # Skip user roles that reference deleted objects
                            warning_msg = (
                                f"Skipping user role {user_role.uuid.hex}: "
                                f"Referenced {scope_type} with ID {user_role.object_id} does not exist"
                            )
                            self.logger.warning(warning_msg)
                            self.stdout.write(self.style.WARNING(warning_msg))
                            continue
                        except Exception as e:
                            # Handle any other unexpected errors
                            error_msg = (
                                f"Error processing user role {user_role.uuid.hex}: "
                                f"Could not access {scope_type} with ID {user_role.object_id}: {e}"
                            )
                            self.logger.error(error_msg)
                            self.stdout.write(self.style.WARNING(error_msg))
                            continue

            if user_role.object_id and scope_uuid is None:
                # Without its scope the role would come back as a
                # deployment-wide one.
                warning_msg = (
                    f"Skipping user role {user_role.uuid.hex}: "
                    f"its {scope_type} scope has no uuid"
                )
                self.logger.warning(warning_msg)
                self.stdout.write(self.style.WARNING(warning_msg))
                continue

            user_roles.append(
                {
                    "uuid": user_role.uuid.hex,
                    "user_uuid": user_role.user.uuid.hex,
                    "user_username": user_role.user.username,
                    "role_uuid": user_role.role.uuid.hex,
                    "role_name": user_role.role.name,
                    "scope_type": scope_type,
                    "scope_uuid": scope_uuid,
                    "scope_name": scope_name,
                    "expiration_time": user_role.expiration_time.isoformat()
                    if user_role.expiration_time
                    else None,
                    "is_active": user_role.is_active,
                    "grant_reason": user_role.grant_reason,
                    "source": user_role.source,
                    "created": user_role.created.isoformat()
                    if user_role.created
                    else None,
                    "created_by_uuid": user_role.created_by.uuid.hex
                    if user_role.created_by
                    else None,
                    "created_by_username": user_role.created_by.username
                    if user_role.created_by
                    else None,
                }
            )
        return user_roles

    def export_role_permissions(self):
        """Export role permission mappings."""
        role_permissions = []
        for role_perm in RolePermission.objects.select_related("role").order_by(
            "role__name", "permission"
        ):
            role_permissions.append(
                {
                    "role_uuid": role_perm.role.uuid.hex,
                    "role_name": role_perm.role.name,
                    "permission": role_perm.permission,
                }
            )
        return role_permissions

    def export_project_service_accounts(self):
        """Export project service account data."""
        project_service_accounts = []
        for account in ProjectServiceAccount.objects.select_related(
            "project", "project__customer"
        ).order_by("created"):
            project_service_accounts.append(
                {
                    "uuid": account.uuid.hex,
                    "username": account.username,
                    "email": account.email,
                    "preferred_identifier": account.preferred_identifier,
                    "description": account.description,
                    "state": account.state,
                    "project_uuid": account.project.uuid.hex
                    if account.project
                    else None,
                    "project_name": account.project.name if account.project else None,
                    "customer_uuid": account.project.customer.uuid.hex
                    if account.project and account.project.customer
                    else None,
                    "customer_name": account.project.customer.name
                    if account.project and account.project.customer
                    else None,
                    "created": account.created.isoformat() if account.created else None,
                }
            )
        return project_service_accounts

    def export_customer_service_accounts(self):
        """Export customer service account data."""
        customer_service_accounts = []
        for account in CustomerServiceAccount.objects.select_related(
            "customer"
        ).order_by("created"):
            customer_service_accounts.append(
                {
                    "uuid": account.uuid.hex,
                    "username": account.username,
                    "email": account.email,
                    "preferred_identifier": account.preferred_identifier,
                    "description": account.description,
                    "state": account.state,
                    "customer_uuid": account.customer.uuid.hex
                    if account.customer
                    else None,
                    "customer_name": account.customer.name
                    if account.customer
                    else None,
                    "created": account.created.isoformat() if account.created else None,
                }
            )
        return customer_service_accounts

    def export_course_accounts(self):
        """Export course account data."""
        course_accounts = []
        for account in CourseAccount.objects.select_related(
            "project", "project__customer", "user"
        ).order_by("created"):
            course_accounts.append(
                {
                    "uuid": account.uuid.hex,
                    "email": account.email,
                    "description": account.description,
                    "state": account.state,
                    "user_uuid": account.user.uuid.hex if account.user else None,
                    "user_username": account.user.username if account.user else None,
                    "project_uuid": account.project.uuid.hex,
                    "project_name": account.project.name,
                    "customer_uuid": account.project.customer.uuid.hex
                    if account.project.customer
                    else None,
                    "customer_name": account.project.customer.name
                    if account.project.customer
                    else None,
                    "error_message": account.error_message,
                    "created": account.created.isoformat() if account.created else None,
                }
            )
        return course_accounts

    def export_resources(self):
        """Export marketplace resource data."""
        resources = []
        for resource in Resource.objects.select_related(
            "offering", "plan", "project", "project__customer", "content_type"
        ).order_by("created"):
            resources.append(
                {
                    "uuid": resource.uuid.hex,
                    "name": resource.name,
                    "state": resource.state,
                    "offering_uuid": resource.offering.uuid.hex
                    if resource.offering
                    else None,
                    "offering_name": resource.offering.name
                    if resource.offering
                    else None,
                    "plan_uuid": resource.plan.uuid.hex if resource.plan else None,
                    "plan_name": resource.plan.name if resource.plan else None,
                    "project_uuid": resource.project.uuid.hex,
                    "project_name": resource.project.name,
                    "customer_uuid": resource.project.customer.uuid.hex,
                    "customer_name": resource.project.customer.name,
                    "attributes": resource.attributes,
                    "limits": resource.limits,
                    "options": resource.options,
                    "backend_id": resource.backend_id,
                    "effective_id": resource.effective_id,
                    "slug": resource.slug,
                    "created": resource.created.isoformat()
                    if resource.created
                    else None,
                    "description": resource.description,
                    "modified": resource.modified.isoformat()
                    if resource.modified
                    else None,
                    "end_date": resource.end_date.isoformat()
                    if resource.end_date
                    else None,
                    "terminated_at": resource.terminated_at.isoformat()
                    if resource.terminated_at
                    else None,
                    "report": resource.report,
                    "cost": str(resource.cost) if resource.cost else None,
                    "current_usages": resource.current_usages,
                    "error_message": resource.error_message,
                    "error_traceback": resource.error_traceback,
                    "scope_type": f"{resource.content_type.app_label}.{resource.content_type.model}"
                    if resource.content_type
                    else None,
                    "scope_uuid": resource.scope.uuid.hex
                    if resource.content_type and resource.scope
                    else None,
                }
            )
        return resources

    def export_offering_components(self):
        """Export offering component data."""
        components = []
        for component in OfferingComponent.objects.select_related(
            "offering", "parent"
        ).order_by("offering", "name"):
            components.append(
                {
                    "uuid": component.uuid.hex,
                    "offering_uuid": component.offering.uuid.hex,
                    "parent_uuid": component.parent.uuid.hex
                    if component.parent
                    else None,
                    "offering_name": component.offering.name,
                    "type": component.type,
                    "name": component.name,
                    "description": component.description,
                    "billing_type": component.billing_type,
                    "billed_per_plan": component.billed_per_plan,
                    "measured_unit": component.measured_unit,
                    "limit_period": component.limit_period,
                    # A Decimal column, but exported as a JSON number to
                    # match the API rather than as the decimal string this
                    # file uses for prices.
                    "limit_amount": narrow_limit_value(component.limit_amount)
                    if component.limit_amount is not None
                    else None,
                    "limit_decimal_places": component.limit_decimal_places,
                    "limit_increase_only": component.limit_increase_only,
                    "article_code": component.article_code,
                    "backend_id": component.backend_id,
                }
            )
        return components

    def export_component_usages(self):
        """Export component usage data."""
        usages = []
        queryset = ComponentUsage.objects.select_related(
            "resource", "component", "component__offering"
        ).order_by("date")
        self.logger.debug(f"Querying {queryset.count()} component usages...")

        for usage in queryset:
            usages.append(
                {
                    "uuid": usage.uuid.hex,
                    "resource_uuid": usage.resource.uuid.hex,
                    "resource_name": usage.resource.name,
                    "component_uuid": usage.component.uuid.hex,
                    "component_type": usage.component.type,
                    "component_name": usage.component.name,
                    "usage": str(usage.usage),
                    "date": usage.date.isoformat() if usage.date else None,
                    "billing_period": usage.billing_period.isoformat()
                    if usage.billing_period
                    else None,
                    "missing_usage_policy": usage.missing_usage_policy,
                    "description": usage.description,
                    "backend_id": usage.backend_id,
                    "modified": usage.modified.isoformat() if usage.modified else None,
                    "plan_period": usage.plan_period.uuid.hex
                    if usage.plan_period
                    else None,
                }
            )
        return usages

    def export_plans(self):
        """Export plan data."""
        plans = []
        for plan in Plan.objects.select_related("offering").order_by(
            "offering", "name"
        ):
            plans.append(
                {
                    "uuid": plan.uuid.hex,
                    "offering_uuid": plan.offering.uuid.hex,
                    "offering_name": plan.offering.name,
                    "name": plan.name,
                    "description": plan.description,
                    "unit_price": str(plan.unit_price),
                    "unit": plan.unit,
                    "archived": plan.archived,
                    "max_amount": plan.max_amount,
                    "article_code": plan.article_code,
                    "backend_id": plan.backend_id,
                    "billing_mode": plan.billing_mode,
                    "created": plan.created.isoformat() if plan.created else None,
                    "modified": plan.modified.isoformat() if plan.modified else None,
                }
            )
        return plans

    def export_plan_components(self):
        """Export plan component data."""
        plan_components = []
        for pc in PlanComponent.objects.select_related(
            "plan", "component", "component__offering"
        ).order_by("plan", "component"):
            plan_components.append(
                {
                    "plan_uuid": pc.plan.uuid.hex,
                    "plan_name": pc.plan.name,
                    "component_uuid": pc.component.uuid.hex if pc.component else None,
                    "component_type": pc.component.type if pc.component else None,
                    "component_name": pc.component.name if pc.component else None,
                    "amount": pc.amount,
                    "price": str(pc.price),
                    "future_price": str(pc.future_price) if pc.future_price else None,
                }
            )
        return plan_components

    def export_resource_plan_periods(self):
        """Export resource plan period data."""

        periods = []
        for period in ResourcePlanPeriod.objects.select_related(
            "resource", "plan"
        ).order_by("resource", "start"):
            periods.append(
                {
                    "uuid": period.uuid.hex,
                    "resource_uuid": period.resource.uuid.hex,
                    "resource_name": period.resource.name,
                    "plan_uuid": period.plan.uuid.hex,
                    "plan_name": period.plan.name,
                    "start": period.start.isoformat() if period.start else None,
                    "end": period.end.isoformat() if period.end else None,
                    "created": period.created.isoformat() if period.created else None,
                    "modified": period.modified.isoformat()
                    if period.modified
                    else None,
                }
            )
        return periods

    def export_invoices(self):
        """Export invoice data."""
        invoices = []
        for invoice in Invoice.objects.select_related("customer").order_by(
            "year", "month", "customer"
        ):
            invoices.append(
                {
                    "uuid": invoice.uuid.hex,
                    "customer_uuid": invoice.customer.uuid.hex,
                    "customer_name": invoice.customer.name,
                    "month": invoice.month,
                    "year": invoice.year,
                    "state": invoice.state,
                    "total_cost": str(invoice.total_cost),
                    "total_price": str(invoice.total_price),
                    "tax_percent": str(invoice.tax_percent),
                    "invoice_date": invoice.invoice_date.isoformat()
                    if invoice.invoice_date
                    else None,
                    "created": invoice.created.isoformat() if invoice.created else None,
                    "backend_id": invoice.backend_id,
                }
            )
        return invoices

    def export_invoice_items(self):
        """Export invoice item data."""
        invoice_items = []
        for item in InvoiceItem.objects.select_related(
            "invoice", "invoice__customer", "resource", "project"
        ).order_by("invoice", "name"):
            invoice_items.append(
                {
                    "uuid": item.uuid.hex,
                    "invoice_uuid": item.invoice.uuid.hex,
                    "customer_uuid": item.invoice.customer.uuid.hex,
                    "customer_name": item.invoice.customer.name,
                    "resource_uuid": item.resource.uuid.hex if item.resource else None,
                    "resource_name": item.resource.name if item.resource else None,
                    "project_uuid": item.project.uuid.hex if item.project else None,
                    "project_name": item.project.name if item.project else None,
                    "name": item.name,
                    "quantity": str(item.quantity),
                    "measured_unit": item.measured_unit,
                    "unit_price": str(item.unit_price),
                    "article_code": item.article_code,
                    "start": item.start.isoformat() if item.start else None,
                    "end": item.end.isoformat() if item.end else None,
                    "backend_uuid": item.backend_uuid.hex
                    if item.backend_uuid
                    else None,
                    "details": item.details,
                    "plan_component": item.plan_component.id
                    if item.plan_component
                    else None,
                }
            )
        return invoice_items

    def export_orders(self):
        """Export order data."""
        orders = []
        for order in Order.objects.select_related(
            "project",
            "project__customer",
            "resource",
            "offering",
            "plan",
            "old_plan",
            "created_by",
            "consumer_reviewed_by",
            "provider_reviewed_by",
        ).order_by("created"):
            orders.append(
                {
                    "uuid": order.uuid.hex,
                    "type": order.type,
                    "state": order.state,
                    "project_uuid": order.project.uuid.hex,
                    "project_name": order.project.name,
                    "customer_uuid": order.project.customer.uuid.hex,
                    "customer_name": order.project.customer.name,
                    "resource_uuid": order.resource.uuid.hex,
                    "resource_name": order.resource.name,
                    "offering_uuid": order.offering.uuid.hex,
                    "offering_name": order.offering.name,
                    "plan_uuid": order.plan.uuid.hex if order.plan else None,
                    "plan_name": order.plan.name if order.plan else None,
                    "old_plan_uuid": order.old_plan.uuid.hex
                    if order.old_plan
                    else None,
                    "old_plan_name": order.old_plan.name if order.old_plan else None,
                    "created_by_uuid": order.created_by.uuid.hex
                    if order.created_by
                    else None,
                    "created_by_username": order.created_by.username
                    if order.created_by
                    else None,
                    "consumer_reviewed_by_uuid": order.consumer_reviewed_by.uuid.hex
                    if order.consumer_reviewed_by
                    else None,
                    "consumer_reviewed_by_username": order.consumer_reviewed_by.username
                    if order.consumer_reviewed_by
                    else None,
                    "provider_reviewed_by_uuid": order.provider_reviewed_by.uuid.hex
                    if order.provider_reviewed_by
                    else None,
                    "provider_reviewed_by_username": order.provider_reviewed_by.username
                    if order.provider_reviewed_by
                    else None,
                    "output": order.output,
                    "callback_url": order.callback_url or "",
                    "termination_comment": order.termination_comment or "",
                    "request_comment": order.request_comment or "",
                    "consumer_rejection_comment": order.consumer_rejection_comment,
                    "provider_rejection_comment": order.provider_rejection_comment,
                    "attributes": order.attributes,
                    "limits": order.limits,
                    "cost": str(order.cost) if order.cost else None,
                    "consumer_reviewed_at": order.consumer_reviewed_at.isoformat()
                    if order.consumer_reviewed_at
                    else None,
                    "provider_reviewed_at": order.provider_reviewed_at.isoformat()
                    if order.provider_reviewed_at
                    else None,
                    "completed_at": order.completed_at.isoformat()
                    if order.completed_at
                    else None,
                    "created": order.created.isoformat() if order.created else None,
                    "backend_id": order.backend_id,
                    "modified": order.modified.isoformat() if order.modified else None,
                    "slug": order.slug,
                    "error_message": order.error_message,
                    "error_traceback": order.error_traceback,
                }
            )
        return orders

    def export_offering_users(self):
        """Export offering user data."""
        offering_users = []
        for offering_user in OfferingUser.objects.select_related(
            "offering", "offering__customer", "user"
        ).order_by("created"):
            offering_users.append(
                {
                    "uuid": offering_user.uuid.hex,
                    "offering_uuid": offering_user.offering.uuid.hex,
                    "offering_name": offering_user.offering.name,
                    "user_uuid": offering_user.user.uuid.hex,
                    "user_username": offering_user.user.username,
                    "username": offering_user.username,
                    "is_restricted": offering_user.is_restricted,
                    "state": offering_user.state,
                    "backend_metadata": offering_user.backend_metadata,
                    "service_provider_comment": offering_user.service_provider_comment,
                    "service_provider_comment_url": offering_user.service_provider_comment_url,
                    "created": offering_user.created.isoformat()
                    if offering_user.created
                    else None,
                    "modified": offering_user.modified.isoformat()
                    if offering_user.modified
                    else None,
                }
            )
        return offering_users

    def export_robot_accounts(self):
        """Export robot account data."""
        robot_accounts = []
        for robot_account in (
            RobotAccount.objects.select_related("resource", "responsible_user")
            .prefetch_related("users")
            .order_by("created")
        ):
            robot_accounts.append(
                {
                    "uuid": robot_account.uuid.hex,
                    "resource_uuid": robot_account.resource.uuid.hex,
                    "resource_name": robot_account.resource.name,
                    "username": robot_account.username,
                    "description": robot_account.description,
                    "type": robot_account.type,
                    "keys": robot_account.keys,
                    "state": robot_account.state,
                    "backend_metadata": robot_account.backend_metadata,
                    "backend_id": robot_account.backend_id,
                    "responsible_user_uuid": robot_account.responsible_user.uuid.hex
                    if robot_account.responsible_user
                    else None,
                    "user_uuids": [user.uuid.hex for user in robot_account.users.all()],
                    "created": robot_account.created.isoformat()
                    if robot_account.created
                    else None,
                    "modified": robot_account.modified.isoformat()
                    if robot_account.modified
                    else None,
                }
            )
        return robot_accounts

    def export_offering_user_groups(self):
        """Export offering user group data.

        OfferingUserGroup has no UUID field; the import side matches groups
        by the natural key (offering, backend_metadata.gid).
        """
        offering_user_groups = []
        for group in (
            OfferingUserGroup.objects.select_related("offering")
            .prefetch_related("projects")
            .order_by("created")
        ):
            offering_user_groups.append(
                {
                    "offering_uuid": group.offering.uuid.hex,
                    "offering_name": group.offering.name,
                    "backend_metadata": group.backend_metadata,
                    "project_uuids": [
                        project.uuid.hex for project in group.projects.all()
                    ],
                    "created": group.created.isoformat() if group.created else None,
                    "modified": group.modified.isoformat() if group.modified else None,
                }
            )
        return offering_user_groups

    def export_posix_id_pools(self):
        """Export POSIX ID pools with their UID, GID and project group ranges."""
        pools = []
        for pool in PosixIdPool.objects.select_related(
            "offering", "service_provider"
        ).order_by("created"):
            item = {
                "uuid": pool.uuid.hex,
                "offering_uuid": pool.offering.uuid.hex if pool.offering_id else None,
                "service_provider_uuid": (
                    pool.service_provider.uuid.hex if pool.service_provider_id else None
                ),
                "description": pool.description,
            }
            for range_name in ("uid", "gid", "group_gid"):
                for bound in ("min", "max", "next"):
                    key = f"{bound}_{range_name}"
                    item[key] = getattr(pool, key)
            pools.append(item)
        return pools

    def export_service_provider_project_groups(self):
        """Export provider project groups; the import pins their GIDs again."""
        return [
            {
                "uuid": group.uuid.hex,
                "service_provider_uuid": group.service_provider.uuid.hex,
                "project_uuid": group.project.uuid.hex if group.project else None,
                "name": group.name,
                "gid": group.gid,
            }
            for group in ServiceProviderProjectGroup.objects.select_related(
                "service_provider", "project"
            ).order_by("created")
        ]

    def export_checklists(self):
        """Export checklist data."""
        checklists = []
        for checklist in Checklist.objects.select_related("organization").order_by(
            "name"
        ):
            checklist_data = {
                "uuid": checklist.uuid.hex,
                "name": checklist.name,
                "description": checklist.description,
                "checklist_type": checklist.checklist_type,
                "organization_uuid": _uuid(checklist.organization),
                "created": checklist.created.isoformat() if checklist.created else None,
                "modified": checklist.modified.isoformat()
                if checklist.modified
                else None,
            }

            checklists.append(checklist_data)
        return checklists

    def export_questions(self):
        """Export question data."""
        questions = []
        # A repeating group comes before its questions, which name it. The id
        # keeps questions of the same order in their places.
        for question in (
            Question.objects.select_related(
                "checklist",
                "parent",
                "section",
                "required_when_question",
                "prefill_from",
            )
            .prefetch_related("sum_of")
            .order_by(
                "checklist",
                F("parent").asc(nulls_first=True),
                "order",
                "id",
            )
        ):
            questions.append(
                {
                    "uuid": question.uuid.hex,
                    "checklist_uuid": question.checklist.uuid.hex,
                    "description": question.description,
                    "order": question.order,
                    "required": question.required,
                    "required_when_question_uuid": _uuid(
                        question.required_when_question
                    ),
                    "required_when_operator": question.required_when_operator,
                    "required_when_value": question.required_when_value,
                    "prefill_from_uuid": _uuid(question.prefill_from),
                    "sum_of_uuids": sorted(
                        item.uuid.hex for item in question.sum_of.all()
                    ),
                    "question_type": question.question_type,
                    "user_guidance": question.user_guidance,
                    "review_answer_value": question.review_answer_value,
                    "operator": question.operator,
                    "always_show_guidance": question.always_show_guidance,
                    "guidance_answer_value": question.guidance_answer_value,
                    "guidance_operator": question.guidance_operator,
                    "rich_text_char_limit": question.rich_text_char_limit,
                    "rich_text_toolbar_level": question.rich_text_toolbar_level,
                    "export_alias": question.export_alias,
                    "autofill_source": question.autofill_source,
                    "hidden_from_applicant": question.hidden_from_applicant,
                    "likert_scale_length": question.likert_scale_length,
                    "likert_low_label": question.likert_low_label,
                    "likert_high_label": question.likert_high_label,
                    "likert_allow_na": question.likert_allow_na,
                    "min_value": question.min_value,
                    "max_value": question.max_value,
                    "step_value": question.step_value,
                    "integer_only": question.integer_only,
                    "min_length": question.min_length,
                    "max_length": question.max_length,
                    "dependency_logic_operator": question.dependency_logic_operator,
                    "requires_review": question.always_requires_review,
                    "max_files": question.max_files_count,
                    "max_pdf_pages": question.max_pdf_pages,
                    # A page limit holds only on a question that takes PDF
                    # files alone, so the restrictions travel with it.
                    "allowed_file_types": question.allowed_file_types,
                    "allowed_mime_types": question.allowed_mime_types,
                    "max_file_size_mb": question.max_file_size_mb,
                    "min_files": question.min_files_count,
                    "min_selections": question.min_selections,
                    "max_selections": question.max_selections,
                    "parent_uuid": question.parent.uuid.hex
                    if question.parent
                    else None,
                    "min_items": question.min_items,
                    "max_items": question.max_items,
                    "column_totals": question.column_totals,
                    "unique_columns": question.unique_columns,
                    "section_uuid": question.section.uuid.hex
                    if question.section
                    else None,
                }
            )
        return questions

    def export_question_options(self):
        """Export question option data for select-type questions."""
        options = []
        for option in QuestionOption.objects.select_related("question").order_by(
            "question", "order"
        ):
            options.append(
                {
                    "uuid": option.uuid.hex,
                    "question_uuid": option.question.uuid.hex,
                    "label": option.label,
                    "order": option.order,
                }
            )
        return options

    def export_question_dependencies(self):
        """Export question dependency data for conditional visibility."""
        dependencies = []
        for dep in QuestionDependency.objects.select_related(
            "question", "depends_on_question"
        ).order_by("created"):
            dependencies.append(
                {
                    "uuid": dep.uuid.hex,
                    "question_uuid": dep.question.uuid.hex,
                    "depends_on_question_uuid": dep.depends_on_question.uuid.hex,
                    "required_answer_value": dep.required_answer_value,
                    "operator": dep.operator,
                }
            )
        return dependencies

    def export_checklist_completions(self):
        """Export checklist completion data for projects."""
        completions = []
        for completion in (
            ChecklistCompletion.objects.select_related("checklist")
            .prefetch_related("left_blank")
            .order_by("created")
        ):
            completion_data = {
                "uuid": completion.uuid.hex,
                "checklist_uuid": completion.checklist.uuid.hex,
                "scope_content_type": f"{completion.scope_content_type.app_label}.{completion.scope_content_type.model}",
                "scope_object_id": completion.scope_object_id,
                "left_blank": [
                    question.uuid.hex for question in completion.left_blank.all()
                ],
                "created": completion.created.isoformat()
                if completion.created
                else None,
                "modified": completion.modified.isoformat()
                if completion.modified
                else None,
            }

            # Name the scope by its uuid: ids differ between deployments, and
            # an id taken over as is would attach the answers to whatever
            # object holds that id there.
            scope_model = {
                "project": Project,
                "proposal": Proposal,
                "stepcontribution": StepContribution,
            }.get(completion.scope_content_type.model)
            if scope_model is not None:
                scope_uuid = (
                    scope_model.objects.filter(id=completion.scope_object_id)
                    .values_list("uuid", flat=True)
                    .first()
                )
                if scope_uuid is not None:
                    completion_data["scope_object_uuid"] = scope_uuid.hex

            completions.append(completion_data)
        return completions

    def export_answers(self):
        """Export answer data."""
        answers = []
        for answer in Answer.objects.select_related(
            "user", "question", "completion"
        ).order_by("created"):
            answers.append(
                {
                    "uuid": answer.uuid.hex,
                    "user_uuid": answer.user.uuid.hex,
                    "question_uuid": answer.question.uuid.hex,
                    "completion_uuid": answer.completion.uuid.hex
                    if answer.completion
                    else None,
                    "answer_data": answer.answer_data,
                    "requires_review": answer.requires_review,
                    "reviewed_by_uuid": answer.reviewed_by.uuid.hex
                    if answer.reviewed_by
                    else None,
                    "reviewed_at": answer.reviewed_at.isoformat()
                    if answer.reviewed_at
                    else None,
                    "review_notes": answer.review_notes,
                    "created": answer.created.isoformat() if answer.created else None,
                    "modified": answer.modified.isoformat()
                    if answer.modified
                    else None,
                }
            )
        return answers

    def export_invitations(self):
        """Export invitation data."""
        invitations = []
        for invitation in Invitation.objects.select_related(
            "customer", "role", "created_by", "approved_by"
        ).order_by("created"):
            invitation_data = {
                "uuid": invitation.uuid.hex,
                "customer_uuid": invitation.customer.uuid.hex,
                "customer_name": invitation.customer.name,
                "role_uuid": invitation.role.uuid.hex,
                "role_name": invitation.role.name,
                "email": invitation.email,
                "civil_number": invitation.civil_number,
                "full_name": invitation.full_name,
                "state": invitation.state,
                "execution_state": invitation.execution_state,
                "extra_invitation_text": invitation.extra_invitation_text,
                "error_message": invitation.error_message,
                "error_traceback": invitation.error_traceback,
                "created": invitation.created.isoformat()
                if invitation.created
                else None,
                "modified": invitation.modified.isoformat()
                if invitation.modified
                else None,
            }

            # Add created_by reference if it exists
            if invitation.created_by:
                invitation_data["created_by_uuid"] = invitation.created_by.uuid.hex
                invitation_data["created_by_username"] = invitation.created_by.username

            # Add approved_by reference if it exists
            if invitation.approved_by:
                invitation_data["approved_by_uuid"] = invitation.approved_by.uuid.hex
                invitation_data["approved_by_username"] = (
                    invitation.approved_by.username
                )

            # Add scope information
            invitation_data["scope_content_type"] = (
                f"{invitation.content_type.app_label}.{invitation.content_type.model}"
                if invitation.content_type
                else None
            )
            invitation_data["scope_object_id"] = invitation.object_id

            invitations.append(invitation_data)
        return invitations

    def export_group_invitations(self):
        """Export group invitation data."""
        group_invitations = []
        for group_invitation in GroupInvitation.objects.select_related(
            "customer", "role", "project_role", "created_by"
        ).order_by("created"):
            group_invitation_data = {
                "uuid": group_invitation.uuid.hex,
                "customer_uuid": group_invitation.customer.uuid.hex,
                "customer_name": group_invitation.customer.name,
                "role_uuid": group_invitation.role.uuid.hex,
                "role_name": group_invitation.role.name,
                "is_active": group_invitation.is_active,
                "is_public": group_invitation.is_public,
                "auto_create_project": group_invitation.auto_create_project,
                "created": group_invitation.created.isoformat()
                if group_invitation.created
                else None,
                "modified": group_invitation.modified.isoformat()
                if group_invitation.modified
                else None,
            }

            # Add project_role reference if it exists
            if group_invitation.project_role:
                group_invitation_data["project_role_uuid"] = (
                    group_invitation.project_role.uuid.hex
                )
                group_invitation_data["project_role_name"] = (
                    group_invitation.project_role.name
                )

            # Add created_by reference if it exists
            if group_invitation.created_by:
                group_invitation_data["created_by_uuid"] = (
                    group_invitation.created_by.uuid.hex
                )
                group_invitation_data["created_by_username"] = (
                    group_invitation.created_by.username
                )

            # Add scope information
            group_invitation_data["scope_content_type"] = (
                f"{group_invitation.content_type.app_label}.{group_invitation.content_type.model}"
                if group_invitation.content_type
                else None
            )
            group_invitation_data["scope_object_id"] = group_invitation.object_id

            group_invitations.append(group_invitation_data)
        return group_invitations

    def export_permission_requests(self):
        """Export permission request data."""
        permission_requests = []
        for permission_request in PermissionRequest.objects.select_related(
            "invitation", "created_by", "reviewed_by"
        ).order_by("created"):
            permission_request_data = {
                "uuid": permission_request.uuid.hex,
                "invitation_uuid": permission_request.invitation.uuid.hex,
                "created_by_uuid": permission_request.created_by.uuid.hex,
                "created_by_username": permission_request.created_by.username,
                "state": permission_request.state,
                "created": permission_request.created.isoformat()
                if permission_request.created
                else None,
                "modified": permission_request.modified.isoformat()
                if permission_request.modified
                else None,
                "review_comment": permission_request.review_comment,
            }

            # Add reviewed_by reference if it exists
            if permission_request.reviewed_by:
                permission_request_data["reviewed_by_uuid"] = (
                    permission_request.reviewed_by.uuid.hex
                )
                permission_request_data["reviewed_by_username"] = (
                    permission_request.reviewed_by.username
                )

            # Add reviewed_at if it exists
            if permission_request.reviewed_at:
                permission_request_data["reviewed_at"] = (
                    permission_request.reviewed_at.isoformat()
                )

            permission_requests.append(permission_request_data)
        return permission_requests

    def export_customer_credits(self):
        """Export customer credit data."""
        customer_credits = []
        for credit in CustomerCredit.objects.select_related("customer").order_by(
            "customer__name"
        ):
            customer_credit_data = {
                "uuid": credit.uuid.hex,
                "customer_uuid": credit.customer.uuid.hex,
                "customer_name": credit.customer.name,
                "value": str(credit.value),
                "expected_consumption": str(credit.expected_consumption),
                "minimal_consumption_logic": credit.minimal_consumption_logic,
                "grace_coefficient": str(credit.grace_coefficient),
                "apply_as_minimal_consumption": credit.apply_as_minimal_consumption,
                "end_date": credit.end_date.isoformat() if credit.end_date else None,
                "created": credit.created.isoformat() if credit.created else None,
                "modified": credit.modified.isoformat() if credit.modified else None,
            }

            # Add offerings if any
            if credit.offerings.exists():
                customer_credit_data["offering_uuids"] = [
                    offering.uuid.hex for offering in credit.offerings.all()
                ]

            # Usage can draw the credit below what its projects were allocated,
            # which the import cannot create directly: it grants the
            # allocations first and draws the credit down after.
            allocated = ProjectCredit.objects.filter(
                project__customer=credit.customer
            ).aggregate(sum=Sum("value"))["sum"]
            if allocated is not None and allocated > credit.value:
                customer_credit_data["value"] = str(allocated)
                customer_credit_data["value_after_allocations"] = str(credit.value)

            customer_credits.append(customer_credit_data)
        return customer_credits

    def export_project_credits(self):
        """Export project credit data."""
        project_credits = []
        for credit in ProjectCredit.objects.select_related(
            "project", "project__customer"
        ).order_by("project__name"):
            project_credits.append(
                {
                    "uuid": credit.uuid.hex,
                    "project_uuid": credit.project.uuid.hex,
                    "project_name": credit.project.name,
                    "customer_uuid": credit.project.customer.uuid.hex,
                    "customer_name": credit.project.customer.name,
                    "value": str(credit.value),
                    "expected_consumption": str(credit.expected_consumption),
                    "minimal_consumption_logic": credit.minimal_consumption_logic,
                    "grace_coefficient": str(credit.grace_coefficient),
                    "apply_as_minimal_consumption": credit.apply_as_minimal_consumption,
                    "end_date": credit.end_date.isoformat()
                    if credit.end_date
                    else None,
                    "mark_unused_credit_as_spent_on_project_termination": credit.mark_unused_credit_as_spent_on_project_termination,
                    "pay_earlier_invoices": credit.pay_earlier_invoices,
                    "earlier_invoices_compensate_in": credit.earlier_invoices_compensate_in,
                    "earlier_invoices_from": credit.earlier_invoices_from.isoformat()
                    if credit.earlier_invoices_from
                    else None,
                    "earlier_invoices_until": credit.earlier_invoices_until.isoformat()
                    if credit.earlier_invoices_until
                    else None,
                    "created": credit.created.isoformat() if credit.created else None,
                    "modified": credit.modified.isoformat()
                    if credit.modified
                    else None,
                }
            )
        return project_credits

    def export_user_agreements(self):
        """Export user agreement data (Terms of Service, Privacy Policy)."""
        user_agreements = []
        for agreement in UserAgreement.objects.all().order_by("agreement_type"):
            user_agreements.append(
                {
                    "uuid": agreement.uuid.hex,
                    "agreement_type": agreement.agreement_type,
                    "content": agreement.content,
                    "created": agreement.created.isoformat()
                    if agreement.created
                    else None,
                    "modified": agreement.modified.isoformat()
                    if agreement.modified
                    else None,
                }
            )
        return user_agreements

    def export_call_managing_organisations(self):
        """Export call managing organisation data."""
        organisations = []
        for org in CallManagingOrganisation.objects.select_related("customer").order_by(
            "customer__name"
        ):
            organisations.append(
                {
                    "uuid": org.uuid.hex,
                    "customer_uuid": org.customer.uuid.hex,
                    "customer_name": org.customer.name,
                    "name": org.name,
                    "description": org.description,
                    "created": org.created.isoformat() if org.created else None,
                    "modified": org.modified.isoformat() if org.modified else None,
                }
            )
        return organisations

    def export_calls(self):
        """Export call data."""
        calls = []
        for call in Call.objects.select_related(
            "manager", "manager__customer", "created_by"
        ).order_by("name"):
            calls.append(
                {
                    "uuid": call.uuid.hex,
                    # call_workflow_steps carries the call's whole workflow.
                    "workflow_complete": True,
                    "manager_uuid": call.manager.uuid.hex,
                    "manager_customer_name": call.manager.customer.name,
                    "name": call.name,
                    "description": call.description,
                    "state": call.state,
                    "created_by_uuid": call.created_by.uuid.hex
                    if call.created_by
                    else None,
                    "external_url": call.external_url,
                    "reviewer_identity_visible_to_submitters": call.reviewer_identity_visible_to_submitters,
                    "reviews_visible_to_submitters": call.reviews_visible_to_submitters,
                    "single_proposal_manager": call.single_proposal_manager,
                    "team_scope": call.team_scope,
                    "requires_expert_contract": call.requires_expert_contract,
                    "panel_reads": call.panel_reads,
                    "fixed_duration_in_days": call.fixed_duration_in_days,
                    "allowed_duration_months": call.allowed_duration_months,
                    "review_score_min": str(call.review_score_min),
                    "review_score_max": str(call.review_score_max),
                    "review_score_step": str(call.review_score_step),
                    "review_score_aggregation": call.review_score_aggregation,
                    "created": call.created.isoformat() if call.created else None,
                    "modified": call.modified.isoformat() if call.modified else None,
                }
            )
        return calls

    def export_call_coi_configurations(self):
        """Export per-call conflict-of-interest configuration data."""
        return [
            {
                "uuid": config.uuid.hex,
                "call_uuid": config.call.uuid.hex,
                "call_name": config.call.name,
                "coauthorship_lookback_years": config.coauthorship_lookback_years,
                "coauthorship_threshold_papers": config.coauthorship_threshold_papers,
                "institutional_lookback_years": config.institutional_lookback_years,
                "include_same_department": config.include_same_department,
                "include_same_institution": config.include_same_institution,
                "recusal_required_types": config.recusal_required_types,
                "management_allowed_types": config.management_allowed_types,
                "disclosure_only_types": config.disclosure_only_types,
                "auto_detect_coauthorship": config.auto_detect_coauthorship,
                "auto_detect_institutional": config.auto_detect_institutional,
                "auto_detect_named_personnel": config.auto_detect_named_personnel,
                "invitation_proposal_disclosure": config.invitation_proposal_disclosure,
                "created": _iso(config.created),
            }
            for config in CallCOIConfiguration.objects.select_related("call").order_by(
                "call__name", "uuid"
            )
        ]

    def export_call_assignment_configurations(self):
        """Export per-call reviewer assignment configuration data."""
        return [
            {
                "uuid": config.uuid.hex,
                "call_uuid": config.call.uuid.hex,
                "call_name": config.call.name,
                "auto_reassign_on_decline": config.auto_reassign_on_decline,
                "max_auto_reassign_attempts": config.max_auto_reassign_attempts,
                "assignment_expiration_days": config.assignment_expiration_days,
                "send_reminder_before_expiry_days": config.send_reminder_before_expiry_days,
                "created": _iso(config.created),
            }
            for config in CallAssignmentConfiguration.objects.select_related(
                "call"
            ).order_by("call__name", "uuid")
        ]

    def export_requested_offerings(self):
        """Export requested offering data."""
        requested_offerings = []
        for ro in RequestedOffering.objects.select_related(
            "call", "offering", "plan", "created_by", "approved_by"
        ).order_by("call__name", "offering__name"):
            requested_offerings.append(
                {
                    "uuid": ro.uuid.hex,
                    "call_uuid": ro.call.uuid.hex,
                    "call_name": ro.call.name,
                    "offering_uuid": ro.offering.uuid.hex,
                    "offering_name": ro.offering.name,
                    "plan_uuid": ro.plan.uuid.hex if ro.plan else None,
                    "plan_name": ro.plan.name if ro.plan else None,
                    "state": ro.state,
                    "description": ro.description,
                    "single_request_per_proposal": ro.single_request_per_proposal,
                    "created_by_uuid": ro.created_by.uuid.hex
                    if ro.created_by
                    else None,
                    "approved_by_uuid": ro.approved_by.uuid.hex
                    if ro.approved_by
                    else None,
                    "created": ro.created.isoformat() if ro.created else None,
                    "modified": ro.modified.isoformat() if ro.modified else None,
                }
            )
        return requested_offerings

    def export_call_resource_templates(self):
        """Export call resource template data."""
        templates = []
        for template in CallResourceTemplate.objects.select_related(
            "call", "requested_offering", "requested_offering__offering", "created_by"
        ).order_by("call__name", "name"):
            templates.append(
                {
                    "uuid": template.uuid.hex,
                    "call_uuid": template.call.uuid.hex,
                    "call_name": template.call.name,
                    "requested_offering_uuid": template.requested_offering.uuid.hex,
                    "offering_name": template.requested_offering.offering.name,
                    "name": template.name,
                    "description": template.description,
                    "attributes": template.attributes,
                    "limits": template.limits,
                    "is_required": template.is_required,
                    "created_by_uuid": template.created_by.uuid.hex
                    if template.created_by
                    else None,
                    "created": template.created.isoformat()
                    if template.created
                    else None,
                    "modified": template.modified.isoformat()
                    if template.modified
                    else None,
                }
            )
        return templates

    def export_call_offering_components(self):
        """What a proposal may request of each component of a call offering."""
        return [
            {
                "uuid": rule.uuid.hex,
                "requested_offering_uuid": rule.requested_offering.uuid.hex,
                "component_type": rule.component_type,
                "min_per_proposal": _number(rule.min_per_proposal),
                "max_per_proposal": _number(rule.max_per_proposal),
                "default_amount": _number(rule.default_amount),
                "is_fixed": rule.is_fixed,
                "created": _iso(rule.created),
            }
            for rule in CallOfferingComponent.objects.select_related(
                "requested_offering"
            ).order_by("requested_offering_id", "created", "id")
        ]

    def export_call_resource_pools(self):
        """How much of each call offering component a call awards."""
        return [
            {
                "uuid": pool.uuid.hex,
                "offering_component_uuid": pool.offering_component.uuid.hex,
                "round_uuid": pool.round.uuid.hex if pool.round else None,
                "offered_total": _number(pool.offered_total),
                "created": _iso(pool.created),
            }
            for pool in CallResourcePool.objects.select_related(
                "offering_component", "round"
            ).order_by("created", "id")
        ]

    def export_call_proposal_roles(self):
        """Export the evaluator roles of each call."""
        return [
            {
                "uuid": role.uuid.hex,
                "call_uuid": role.call.uuid.hex,
                "key": role.key,
                "name": role.name,
                "description": role.description,
                "eligible_from": role.eligible_from,
                "min_holders": role.min_holders,
                "max_holders": role.max_holders,
                "allows_lead": role.allows_lead,
                "created": _iso(role.created),
            }
            for role in CallProposalRole.objects.select_related("call").order_by(
                "call__name", "key"
            )
        ]

    def export_call_owned_forms(self):
        """The forms calls own: whoever may update the call edits them."""
        return [
            {
                "call_uuid": owned.call.uuid.hex,
                "checklist_uuid": owned.checklist.uuid.hex,
            }
            for owned in CallOwnedForm.objects.select_related(
                "call", "checklist"
            ).order_by("call__uuid", "checklist__uuid")
        ]

    def export_call_workflow_steps(self):
        """Export each call's workflow steps, in the fields the import reads.

        Steps refer to each other and to the call's evaluator roles by key,
        and a proposal_role contributor source names its role by uuid, so
        the references hold in a deployment where the ids differ.
        """
        rows = []
        for step in (
            CallWorkflowStep.objects.select_related(
                "call", "checklist", "completer_proposal_role", "approved_by_step"
            )
            .prefetch_related("assigns_roles", "input_steps", "criteria")
            .order_by("call__name", "order", "id")
        ):
            row = {
                "call_uuid": step.call.uuid.hex,
                "key": step.key,
                "created": _iso(step.created),
            }
            for field in CALL_WORKFLOW_STEP_FIELDS:
                row[field] = getattr(step, field)
            for field in (
                "min_score_threshold",
                "passing_score_total",
                "passing_score_per_criterion",
            ):
                if row[field] is not None:
                    row[field] = str(row[field])
            role = proposal_roles.resolve_role(step.call, step.contributor_source)
            if role is not None:
                row["contributor_source"] = (
                    f"{proposal_roles.ROLE_REF_PREFIX}{role.uuid.hex}"
                )
            row["checklist_uuid"] = step.checklist.uuid.hex if step.checklist else None
            row["completer_proposal_role"] = (
                step.completer_proposal_role.key
                if step.completer_proposal_role
                else None
            )
            row["assigns_roles"] = sorted(r.key for r in step.assigns_roles.all())
            row["input_steps"] = sorted(s.key for s in step.input_steps.all())
            row["approved_by_step"] = (
                step.approved_by_step.key if step.approved_by_step else None
            )
            row["criteria"] = [
                {"name": c.name, "order": c.order, "weight": c.weight}
                for c in step.criteria.all()
            ]
            rows.append(row)
        return rows

    def export_proposal_workflow_step_instances(self):
        """Export where each proposal stands in its call's workflow."""
        rows = []
        for instance in (
            ProposalWorkflowStepInstance.objects.select_related(
                "proposal", "call_step", "completed_by", "run"
            )
            .prefetch_related("input_steps")
            .order_by("proposal_id", "order", "id")
        ):
            rows.append(
                {
                    "uuid": instance.uuid.hex,
                    "proposal_uuid": instance.proposal.uuid.hex,
                    "step": instance.call_step.key
                    if instance.call_step_id
                    else instance.step,
                    "status": instance.status,
                    "outcome": instance.outcome,
                    "outcome_reason": instance.outcome_reason,
                    "started_at": instance.started_at.isoformat()
                    if instance.started_at
                    else None,
                    "deadline": instance.deadline.isoformat()
                    if instance.deadline
                    else None,
                    "completed_at": instance.completed_at.isoformat()
                    if instance.completed_at
                    else None,
                    "completed_by_uuid": instance.completed_by.uuid.hex
                    if instance.completed_by
                    else None,
                    "internal_notes": instance.internal_notes,
                    "run_uuid": instance.run.uuid.hex if instance.run else None,
                    # The steps it reads, as fixed with the proposal's path:
                    # they may differ from the call step's inputs today.
                    "input_steps": sorted(s.key for s in instance.input_steps.all()),
                    "created": _iso(instance.created),
                }
            )
        return rows

    def export_call_panels(self):
        """Export each call's panels: what they are, the domains they cover
        and who sits on them -- the members the portal counts, those still
        holding the call's panel member role."""
        rows = []
        for panel in CallPanel.objects.select_related("call").order_by(
            "call_id", "order", "id"
        ):
            chair = proposal_panels.chair_of_panel(panel)
            rows.append(
                {
                    "call_uuid": panel.call.uuid.hex,
                    "key": panel.key,
                    "name": panel.name,
                    "description": panel.description,
                    "order": panel.order,
                    "science_domain_codes": sorted(
                        panel.science_domains.values_list("code", flat=True)
                    ),
                    "science_sub_domain_codes": sorted(
                        panel.science_sub_domains.values_list("code", flat=True)
                    ),
                    "member_uuids": sorted(
                        user.uuid.hex for user in proposal_panels.members_of(panel)
                    ),
                    "chair_uuid": _uuid(chair),
                    # On a call whose team is per round: the chair of each
                    # round, while they hold the round's panel member role.
                    "round_chairs": [
                        {
                            "round_uuid": seat.round.uuid.hex,
                            "chair_uuid": seat.chair.uuid.hex,
                        }
                        for seat in panel.round_chairs.select_related(
                            "round", "chair"
                        ).order_by("round__start_time", "round_id")
                        if proposal_panels.chair_of_panel(panel, seat.round)
                        == seat.chair
                    ],
                    "created": _iso(panel.created),
                }
            )
        return rows

    def export_expert_contracts(self):
        """Export experts' contracts: for a round of a call, or the whole
        call, when each party signed it and when it was fully signed."""
        return [
            {
                "uuid": contract.uuid.hex,
                "call_uuid": contract.call.uuid.hex,
                "round_uuid": _uuid(contract.round),
                "user_uuid": contract.user.uuid.hex,
                "signed_on": contract.signed_on.isoformat()
                if contract.signed_on
                else None,
                "expert_signed_on": contract.expert_signed_on.isoformat()
                if contract.expert_signed_on
                else None,
                "ju_signed_on": contract.ju_signed_on.isoformat()
                if contract.ju_signed_on
                else None,
                "reference": contract.reference,
                "notes": contract.notes,
                "created_by_uuid": _uuid(contract.created_by),
                "created": _iso(contract.created),
            }
            for contract in ExpertContract.objects.select_related(
                "call", "round", "user", "created_by"
            ).order_by("call_id", "round_id", "id")
        ]

    def export_call_panel_chairs(self):
        """Export each call's panel chair and vice-chair, while they still
        hold the call's panel member role."""
        rows = []
        for call in Call.objects.filter(
            Q(panel_chair__isnull=False) | Q(panel_vice_chair__isnull=False)
        ).order_by("id"):
            members = proposal_panels.call_panel_members(call)
            seats = {
                key: members.filter(pk=user_id).first()
                for key, user_id in (
                    ("chair_uuid", call.panel_chair_id),
                    ("vice_chair_uuid", call.panel_vice_chair_id),
                )
                if user_id
            }
            if any(seats.values()):
                rows.append(
                    {
                        "call_uuid": call.uuid.hex,
                        **{key: _uuid(user) for key, user in seats.items() if user},
                    }
                )
        # A round's own seats, on a call whose team is per round, while they
        # still hold the panel member role for the round.
        for call_round in (
            Round.objects.filter(
                Q(panel_chair__isnull=False) | Q(panel_vice_chair__isnull=False)
            )
            .select_related("call")
            .order_by("id")
        ):
            members = call_team.holders(call_round, RoleEnum.CALL_PANEL_MEMBER)
            seats = {
                key: members.filter(pk=user_id).first()
                for key, user_id in (
                    ("chair_uuid", call_round.panel_chair_id),
                    ("vice_chair_uuid", call_round.panel_vice_chair_id),
                )
                if user_id
            }
            if any(seats.values()):
                rows.append(
                    {
                        "call_uuid": call_round.call.uuid.hex,
                        "round_uuid": call_round.uuid.hex,
                        **{key: _uuid(user) for key, user in seats.items() if user},
                    }
                )
        return rows

    def export_round_steps(self):
        """Export each call step's due date and opening in each round."""
        return [
            {
                "uuid": row.uuid.hex,
                "round_uuid": row.round.uuid.hex,
                "step": row.call_step.key,
                "due_at": _iso(row.due_at),
                "opened_at": _iso(row.opened_at),
                "opened_by_uuid": _uuid(row.opened_by),
                "opened_reason": row.opened_reason,
                "sent_notifications": row.sent_notifications,
                "created": _iso(row.created),
            }
            for row in RoundStep.objects.select_related(
                "round", "call_step", "opened_by"
            ).order_by("round_id", "call_step__order", "id")
        ]

    def export_proposal_runs(self):
        """Export the post-award runs of accepted proposals."""
        return [
            {
                "uuid": run.uuid.hex,
                "proposal_uuid": run.proposal.uuid.hex,
                "phase": run.phase,
                "state": run.state,
                "opened_by_uuid": _uuid(run.opened_by),
                "closed_at": _iso(run.closed_at),
                "requested_end_date": _iso(run.requested_end_date),
                "requested_limits": run.requested_limits,
                "granted_end_date": _iso(run.granted_end_date),
                "granted_by_uuid": _uuid(run.granted_by),
                "granted_limits": run.granted_limits,
                "applied_changes": run.applied_changes,
                "created": _iso(run.created),
            }
            for run in ProposalRun.objects.select_related(
                "proposal", "opened_by", "granted_by"
            ).order_by("proposal_id", "created", "id")
        ]

    def export_proposal_role_assignments(self):
        """Export who held the call's evaluator roles on each proposal,
        revoked holders included."""
        return [
            {
                "uuid": row.uuid.hex,
                "proposal_uuid": row.proposal.uuid.hex,
                "role": row.role.key,
                "user_uuid": row.user.uuid.hex,
                "is_lead": row.is_lead,
                "assigned_by_uuid": _uuid(row.assigned_by),
                "assigned_in_uuid": _uuid(row.assigned_in),
                "revoked_at": _iso(row.revoked_at),
                "revoked_by_uuid": _uuid(row.revoked_by),
                "revoked_reason": row.revoked_reason,
                "coi_confirmation_required": row.coi_confirmation_required,
                "coi_confirmed_at": _iso(row.coi_confirmed_at),
                "coi_declaration_text": row.coi_declaration_text,
                "coi_declaration_only": row.coi_declaration_only,
                "created": _iso(row.created),
            }
            for row in ProposalRoleAssignment.objects.select_related(
                "proposal",
                "role",
                "user",
                "assigned_by",
                "assigned_in",
                "revoked_by",
            ).order_by("proposal_id", "created", "id")
        ]

    def export_proposal_change_requests(self):
        """Export the requests for changes on proposals and contributions."""
        return [
            {
                "uuid": row.uuid.hex,
                "proposal_uuid": row.proposal.uuid.hex,
                "step_instance_uuid": row.step_instance.uuid.hex,
                "contribution_uuid": _uuid(row.contribution),
                "requested_by_uuid": _uuid(row.requested_by),
                "message": row.message,
                "unlocked_parts": row.unlocked_parts,
                "due_at": _iso(row.due_at),
                "closed_at": _iso(row.closed_at),
                "closed_by_uuid": _uuid(row.closed_by),
                "resolution": row.resolution,
                "created": _iso(row.created),
            }
            for row in ProposalChangeRequest.objects.select_related(
                "proposal",
                "step_instance",
                "contribution",
                "requested_by",
                "closed_by",
            ).order_by("proposal_id", "created", "id")
        ]

    def export_rounds(self):
        """Export round data."""
        rounds = []
        for round_obj in Round.objects.select_related("call").order_by(
            "call__name", "start_time"
        ):
            rounds.append(
                {
                    "uuid": round_obj.uuid.hex,
                    "call_uuid": round_obj.call.uuid.hex,
                    "call_name": round_obj.call.name,
                    "start_time": round_obj.start_time.isoformat()
                    if round_obj.start_time
                    else None,
                    "cutoff_time": round_obj.cutoff_time.isoformat()
                    if round_obj.cutoff_time
                    else None,
                    "review_duration_in_days": round_obj.review_duration_in_days,
                    "allocation_date": round_obj.allocation_date.isoformat()
                    if round_obj.allocation_date
                    else None,
                    "lifecycle_state": round_obj.lifecycle_state,
                    **{
                        field: getattr(round_obj, field).isoformat()
                        if getattr(round_obj, field)
                        else None
                        for field in (
                            "evaluation_started_at",
                            "deciding_started_at",
                            "results_published_at",
                            "closed_at",
                        )
                    },
                    "slug": round_obj.slug,
                    "created": round_obj.created.isoformat()
                    if round_obj.created
                    else None,
                    "modified": round_obj.modified.isoformat()
                    if round_obj.modified
                    else None,
                }
            )
        return rounds

    def export_offering_groups(self):
        """Export offering groups. Their icons are carried with the rest of
        the export's media."""
        return [
            {
                "uuid": group.uuid.hex,
                "customer_uuid": group.customer.uuid.hex,
                "title": group.title,
                "description": group.description,
                "created": _iso(group.created),
            }
            for group in OfferingGroup.objects.select_related("customer").order_by(
                "created", "id"
            )
        ]

    def export_screenshots(self):
        """Export offerings' screenshots, with their images and thumbnails."""
        return [
            {
                "uuid": screenshot.uuid.hex,
                "offering_uuid": screenshot.offering.uuid.hex,
                "name": screenshot.name,
                "description": screenshot.description,
                "backend_id": screenshot.backend_id,
                "created": _iso(screenshot.created),
            }
            for screenshot in Screenshot.objects.select_related("offering").order_by(
                "created", "id"
            )
        ]

    def export_offering_files(self):
        """Export the files attached to offerings."""
        return [
            {
                "uuid": offering_file.uuid.hex,
                "offering_uuid": offering_file.offering.uuid.hex,
                "name": offering_file.name,
                "created": _iso(offering_file.created),
            }
            for offering_file in OfferingFile.objects.select_related(
                "offering"
            ).order_by("created", "id")
        ]

    def export_payment_profiles(self):
        """Export organizations' payment profiles."""
        return [
            {
                "uuid": profile.uuid.hex,
                "organization_uuid": profile.organization.uuid.hex,
                "name": profile.name,
                "payment_type": profile.payment_type,
                "attributes": profile.attributes,
                "is_active": profile.is_active,
            }
            for profile in PaymentProfile.objects.select_related(
                "organization"
            ).order_by("id")
        ]

    def export_payments(self):
        """Export payments, with their proof of payment."""
        return [
            {
                "uuid": payment.uuid.hex,
                "profile_uuid": payment.profile.uuid.hex,
                "invoice_uuid": _uuid(payment.invoice),
                "sum": str(payment.sum),
                "date_of_payment": _iso(payment.date_of_payment),
                "created": _iso(payment.created),
            }
            for payment in Payment.objects.select_related(
                "profile", "invoice"
            ).order_by("created", "id")
        ]

    def export_feedback_collectors(self):
        """Export the feedback collectors."""
        return [
            {
                "uuid": collector.uuid.hex,
                "name": collector.name,
                "description": collector.description,
                "intro": collector.intro,
                "is_active": collector.is_active,
                "starts_at": _iso(collector.starts_at),
                "ends_at": _iso(collector.ends_at),
                "allow_screenshots": collector.allow_screenshots,
                "show_launcher": collector.show_launcher,
                "priority": collector.priority,
                "created": _iso(collector.created),
            }
            for collector in FeedbackCollector.objects.order_by("created", "id")
        ]

    def export_feedback_audience_rules(self):
        """Export the rules that pick who a feedback collector asks.

        A rule of a survey is left out with the surveys: without its rules
        an exported collector would ask everyone."""
        return [
            {
                "uuid": rule.uuid.hex,
                # Set, as the queryset below requires.
                "collector_uuid": cast(FeedbackCollector, rule.collector).uuid.hex,
                "user_affiliations": rule.user_affiliations,
                "user_email_patterns": rule.user_email_patterns,
                "user_identity_sources": rule.user_identity_sources,
                "user_nationalities": rule.user_nationalities,
                "user_organization_types": rule.user_organization_types,
                "user_assurance_levels": rule.user_assurance_levels,
                "user_kinds": rule.user_kinds,
                "user_claims": rule.user_claims,
                "role_uuids": sorted(role.uuid.hex for role in rule.roles.all()),
                "customer_uuids": sorted(
                    customer.uuid.hex for customer in rule.customers.all()
                ),
                "offering_uuids": sorted(
                    offering.uuid.hex for offering in rule.offerings.all()
                ),
                "user_uuids": sorted(user.uuid.hex for user in rule.users.all()),
            }
            for rule in FeedbackAudienceRule.objects.filter(collector__isnull=False)
            .select_related("collector")
            .prefetch_related("roles", "customers", "offerings", "users")
            .order_by("id")
        ]

    def export_feedback_reports(self):
        """Export feedback reports, with their screenshots.

        The support issue a report was escalated to is left out: support
        issues are not exported."""
        return [
            {
                "uuid": report.uuid.hex,
                "user_uuid": report.user.uuid.hex,
                "collector_uuid": _uuid(report.collector),
                "organization_names": report.organization_names,
                "organization_uuids": report.organization_uuids,
                "sentiment": report.sentiment,
                "comment": report.comment,
                "context": report.context,
                "backend_version": report.backend_version,
                "state": report.state,
                "assignee_uuid": _uuid(report.assignee),
                "tags": report.tags,
                "internal_note": report.internal_note,
                "duplicate_of_uuid": _uuid(report.duplicate_of),
                "resolution_message": report.resolution_message,
                "closed_at": _iso(report.closed_at),
                "created": _iso(report.created),
            }
            for report in FeedbackReport.objects.select_related(
                "user", "collector", "assignee", "duplicate_of"
            ).order_by("created", "id")
        ]

    def export_call_documents(self):
        """Export the documents attached to calls. Their files are carried
        with the rest of the export's media (see ``export_media_files``)."""
        return [
            {
                "uuid": document.uuid.hex,
                "call_uuid": document.call.uuid.hex,
                "description": document.description,
                "created": _iso(document.created),
            }
            for document in CallDocument.objects.select_related("call").order_by(
                "created", "id"
            )
        ]

    def export_proposal_documentation(self):
        """Export the supporting documents attached to proposals."""
        return [
            {
                "uuid": document.uuid.hex,
                "proposal_uuid": document.proposal.uuid.hex,
                "uploaded_by_uuid": _uuid(document.uploaded_by),
                "created": _iso(document.created),
            }
            for document in ProposalDocumentation.objects.select_related(
                "proposal", "uploaded_by"
            ).order_by("created", "id")
        ]

    def export_media_files(self, data, media_dir):
        """Carry the files the exported rows reference.

        The files the rows reference (by file field, checklist answer or
        markdown link) are listed, and their content is written into
        ``media_dir``. A reference whose file this portal no longer has is
        reported: on import it would read as empty."""
        refs = media.references_in(data)
        entries = media.export_media(refs, media_dir)
        for missing in refs.missing():
            self.stdout.write(
                self.style.WARNING(f"  ! referenced file not stored: {missing}")
            )
        self.stdout.write(f"  File content written to {media_dir}")
        return entries

    def export_proposals(self):
        """Export proposal data."""
        proposals = []
        for proposal in (
            Proposal.objects.select_related(
                "round",
                "round__call",
                "project",
                "created_by",
                "approved_by",
                "completed_by",
                "panel",
            )
            .prefetch_related("science_fields__sub_domain")
            .order_by("round__call__name", "name")
        ):
            proposals.append(
                {
                    "uuid": proposal.uuid.hex,
                    "round_uuid": proposal.round.uuid.hex,
                    "call_name": proposal.round.call.name,
                    "name": proposal.name,
                    "description": proposal.description,
                    "state": proposal.state,
                    "project_uuid": proposal.project.uuid.hex
                    if proposal.project
                    else None,
                    "project_name": proposal.project.name if proposal.project else None,
                    "created_by_uuid": proposal.created_by.uuid.hex
                    if proposal.created_by
                    else None,
                    "approved_by_uuid": proposal.approved_by.uuid.hex
                    if proposal.approved_by
                    else None,
                    "project_summary": proposal.project_summary,
                    "allocation_comment": proposal.allocation_comment,
                    "awarded_resources_prefilled_at": (
                        proposal.awarded_resources_prefilled_at.isoformat()
                        if proposal.awarded_resources_prefilled_at
                        else None
                    ),
                    "requested_duration_months": proposal.requested_duration_months,
                    "awarded_duration_months": proposal.awarded_duration_months,
                    "completed_at": proposal.completed_at.isoformat()
                    if proposal.completed_at
                    else None,
                    "completed_by_uuid": proposal.completed_by.uuid.hex
                    if proposal.completed_by
                    else None,
                    "submitted_at": proposal.submitted_at.isoformat()
                    if proposal.submitted_at
                    else None,
                    "decision_held": proposal.decision_held,
                    # Sub-domains are matched by code, as import_science_domains does.
                    "science_fields": [
                        {"code": field.sub_domain.code, "share": field.share}
                        for field in proposal.science_fields.all()
                    ],
                    # The panel evaluating it, by its key in the call.
                    "panel_key": proposal.panel.key if proposal.panel else None,
                    "slug": proposal.slug,
                    "created": proposal.created.isoformat()
                    if proposal.created
                    else None,
                    "modified": proposal.modified.isoformat()
                    if proposal.modified
                    else None,
                }
            )
        return proposals

    def export_requested_resources(self):
        """Export requested resource data."""
        requested_resources = []
        for rr in RequestedResource.objects.select_related(
            "proposal",
            "requested_offering",
            "requested_offering__offering",
            "call_resource_template",
            "created_by",
            "resource",
        ).order_by("proposal__name"):
            requested_resources.append(
                {
                    "uuid": rr.uuid.hex,
                    "proposal_uuid": rr.proposal.uuid.hex,
                    "proposal_name": rr.proposal.name,
                    "requested_offering_uuid": rr.requested_offering.uuid.hex,
                    "offering_name": rr.requested_offering.offering.name,
                    "call_resource_template_uuid": rr.call_resource_template.uuid.hex
                    if rr.call_resource_template
                    else None,
                    "description": rr.description,
                    "attributes": rr.attributes,
                    "limits": rr.limits,
                    "created_by_uuid": rr.created_by.uuid.hex
                    if rr.created_by
                    else None,
                    "resource_uuid": rr.resource.uuid.hex if rr.resource else None,
                    "created": rr.created.isoformat() if rr.created else None,
                    "modified": rr.modified.isoformat() if rr.modified else None,
                }
            )
        return requested_resources

    def export_awarded_resources(self):
        """Export what allocation decisions award, next to what was requested."""
        awarded_resources = []
        for awarded in AwardedResource.objects.select_related(
            "proposal",
            "requested_resource",
            "requested_offering",
            "requested_offering__offering",
            "plan",
            "created_by",
            "resource",
        ).order_by("proposal__name", "created", "id"):
            awarded_resources.append(
                {
                    "uuid": awarded.uuid.hex,
                    "proposal_uuid": awarded.proposal.uuid.hex,
                    "proposal_name": awarded.proposal.name,
                    "requested_resource_uuid": awarded.requested_resource.uuid.hex
                    if awarded.requested_resource
                    else None,
                    "requested_offering_uuid": awarded.requested_offering.uuid.hex,
                    "offering_name": awarded.requested_offering.offering.name,
                    "plan_uuid": awarded.plan.uuid.hex if awarded.plan else None,
                    "description": awarded.description,
                    "attributes": awarded.attributes,
                    "limits": awarded.limits,
                    "created_by_uuid": awarded.created_by.uuid.hex
                    if awarded.created_by
                    else None,
                    "resource_uuid": awarded.resource.uuid.hex
                    if awarded.resource
                    else None,
                    "created": awarded.created.isoformat() if awarded.created else None,
                    "modified": awarded.modified.isoformat()
                    if awarded.modified
                    else None,
                }
            )
        return awarded_resources

    def export_reviews(self):
        """Export review data."""
        reviews = []
        for review in Review.objects.select_related(
            "proposal", "proposal__round__call", "reviewer"
        ).order_by("proposal__name", "reviewer__username"):
            reviews.append(
                {
                    "uuid": review.uuid.hex,
                    "proposal_uuid": review.proposal.uuid.hex,
                    "proposal_name": review.proposal.name,
                    "reviewer_uuid": review.reviewer.uuid.hex,
                    "reviewer_username": review.reviewer.username,
                    "state": review.state,
                    "summary_score": review_scale.number(review.summary_score),
                    "criteria_scores": self._review_criteria_scores(review),
                    "summary_public_comment": review.summary_public_comment,
                    "summary_private_comment": review.summary_private_comment,
                    "comment_project_title": review.comment_project_title,
                    "comment_project_summary": review.comment_project_summary,
                    "comment_project_description": review.comment_project_description,
                    "comment_project_supporting_documentation": review.comment_project_supporting_documentation,
                    "comment_resource_requests": review.comment_resource_requests,
                    "comment_team": review.comment_team,
                    "created": review.created.isoformat() if review.created else None,
                    "modified": review.modified.isoformat()
                    if review.modified
                    else None,
                }
            )
        return reviews

    def _review_criteria_scores(self, review):
        """The review's criterion scores keyed by criterion name: the UUIDs
        are minted anew when the call's workflow is imported."""
        if not review.criteria_scores:
            return {}
        names = {
            UUID(str(criterion.uuid)).hex: criterion.name
            for criterion in contributions.review_criteria(review)
        }
        return {
            names[key]: score
            for key, score in review.criteria_scores.items()
            if key in names
        }

    def export_assignment_batches(self):
        """Export assignment batch data."""
        batches = []
        for batch in AssignmentBatch.objects.select_related(
            "call", "reviewer_pool_entry", "reviewer_pool_entry__reviewer", "created_by"
        ).order_by("call__name", "created"):
            batches.append(
                {
                    "uuid": batch.uuid.hex,
                    "call_uuid": batch.call.uuid.hex,
                    "call_name": batch.call.name,
                    "reviewer_pool_entry_uuid": batch.reviewer_pool_entry.uuid.hex,
                    "reviewer_uuid": batch.reviewer_pool_entry.reviewer.uuid.hex
                    if batch.reviewer_pool_entry.reviewer
                    else None,
                    "status": batch.status,
                    "sent_at": batch.sent_at.isoformat() if batch.sent_at else None,
                    "expires_at": batch.expires_at.isoformat()
                    if batch.expires_at
                    else None,
                    "responded_at": batch.responded_at.isoformat()
                    if batch.responded_at
                    else None,
                    "source": batch.source,
                    "created_by_uuid": batch.created_by.uuid.hex
                    if batch.created_by
                    else None,
                    "invitation_token": batch.invitation_token,
                    "manager_notes": batch.manager_notes,
                    "created": batch.created.isoformat() if batch.created else None,
                    "modified": batch.modified.isoformat() if batch.modified else None,
                }
            )
        return batches

    def export_assignment_items(self):
        """Export assignment item data."""
        items = []
        for item in AssignmentItem.objects.select_related(
            "batch", "batch__call", "proposal", "review", "reassigned_from"
        ).order_by("batch__call__name", "batch__created", "proposal__name"):
            items.append(
                {
                    "uuid": item.uuid.hex,
                    "batch_uuid": item.batch.uuid.hex,
                    "proposal_uuid": item.proposal.uuid.hex,
                    "proposal_name": item.proposal.name,
                    "status": item.status,
                    "affinity_score": item.affinity_score,
                    "has_coi": item.has_coi,
                    "responded_at": item.responded_at.isoformat()
                    if item.responded_at
                    else None,
                    "decline_reason": item.decline_reason,
                    "review_uuid": item.review.uuid.hex if item.review else None,
                    "reassigned_from_uuid": item.reassigned_from.uuid.hex
                    if item.reassigned_from
                    else None,
                    "reassign_count": item.reassign_count,
                    "created": item.created.isoformat() if item.created else None,
                    "modified": item.modified.isoformat() if item.modified else None,
                }
            )
        return items

    def export_step_contributions(self):
        """Export the contributions to proposals' workflow steps.

        A contribution names its step by the proposal and the call step's
        key, so that the answers to its form, exported as a completion
        scoped to the contribution's uuid, land on the same contribution.
        """
        rows = []
        for contribution in StepContribution.objects.select_related(
            "proposal_step__proposal",
            "proposal_step__call_step",
            "requested_offering",
            "contributor",
            "picked_by",
            "review",
            "assignment_item",
        ).order_by("created", "id"):
            step = contribution.proposal_step
            rows.append(
                {
                    "uuid": contribution.uuid.hex,
                    "proposal_step_uuid": step.uuid.hex,
                    "proposal_uuid": step.proposal.uuid.hex,
                    "step": step.call_step.key,
                    "requested_offering_uuid": contribution.requested_offering.uuid.hex
                    if contribution.requested_offering
                    else None,
                    "contributor_uuid": contribution.contributor.uuid.hex
                    if contribution.contributor
                    else None,
                    "is_additional": contribution.is_additional,
                    "is_picked": contribution.is_picked,
                    "picked_by_uuid": contribution.picked_by.uuid.hex
                    if contribution.picked_by
                    else None,
                    "picked_at": _iso(contribution.picked_at),
                    "is_lead": contribution.is_lead,
                    "status": contribution.status,
                    "outcome": contribution.outcome,
                    "conditions": contribution.conditions,
                    "comment": contribution.comment,
                    "review_uuid": contribution.review.uuid.hex
                    if contribution.review
                    else None,
                    "assignment_item_uuid": contribution.assignment_item.uuid.hex
                    if contribution.assignment_item
                    else None,
                    "due_at": contribution.due_at.isoformat()
                    if contribution.due_at
                    else None,
                    "submitted_at": contribution.submitted_at.isoformat()
                    if contribution.submitted_at
                    else None,
                    "created": _iso(contribution.created),
                }
            )
        return rows

    def export_science_domains(self):
        """Export the science domain taxonomy, matched by code on import.

        A call's panels name their domains by code, so the portal the file
        is imported into needs the same codes."""
        return [
            {
                "code": domain.code,
                "name": domain.name,
                "description": domain.description,
                "sub_domains": [
                    {"code": sub.code, "name": sub.name}
                    for sub in sorted(domain.subdomains.all(), key=lambda sub: sub.code)
                ],
            }
            for domain in ScienceDomain.objects.prefetch_related("subdomains").order_by(
                "code"
            )
        ]

    def export_expertise_categories(self):
        """Export expertise categories, parents before their children."""
        return [
            {
                "uuid": category.uuid.hex,
                "code": category.code,
                "name": category.name,
                "description": category.description,
                "parent_uuid": _uuid(category.parent),
                "level": category.level,
                "created": _iso(category.created),
            }
            for category in ExpertiseCategory.objects.select_related("parent").order_by(
                "level", "code", "id"
            )
        ]

    def export_reviewer_profiles(self):
        """Export reviewer profiles with the operator's standing on each.

        The ORCID access and refresh tokens are credentials for the
        reviewer's ORCID account and stay behind: the reviewer links ORCID
        again on the portal the file is imported into."""
        return [
            {
                "uuid": profile.uuid.hex,
                "user_uuid": profile.user.uuid.hex,
                "orcid_id": profile.orcid_id,
                "biography": profile.biography,
                "alternative_names": profile.alternative_names,
                "description": profile.description,
                "is_published": profile.is_published,
                "published_at": _iso(profile.published_at),
                "available_for_reviews": profile.available_for_reviews,
                "standing": profile.standing,
                "standing_reason": profile.standing_reason,
                "standing_changed_by_uuid": _uuid(profile.standing_changed_by),
                "standing_changed_at": _iso(profile.standing_changed_at),
                "created": _iso(profile.created),
            }
            for profile in ReviewerProfile.objects.select_related(
                "user", "standing_changed_by"
            ).order_by("created", "id")
        ]

    def export_reviewer_affiliations(self):
        """Export reviewers' affiliations."""
        return [
            {
                "uuid": affiliation.uuid.hex,
                "reviewer_profile_uuid": affiliation.reviewer_profile.uuid.hex,
                "organization_uuid": _uuid(affiliation.organization),
                "organization_name": affiliation.organization_name,
                "organization_identifier": affiliation.organization_identifier,
                "department": affiliation.department,
                "position_title": affiliation.position_title,
                "start_date": _iso(affiliation.start_date),
                "end_date": _iso(affiliation.end_date),
                "is_primary": affiliation.is_primary,
                "affiliation_type": affiliation.affiliation_type,
                "created": _iso(affiliation.created),
            }
            for affiliation in ReviewerAffiliation.objects.select_related(
                "reviewer_profile", "organization"
            ).order_by("created", "id")
        ]

    def export_reviewer_expertise(self):
        """Export reviewers' declared expertise."""
        return [
            {
                "uuid": expertise.uuid.hex,
                "reviewer_profile_uuid": expertise.reviewer_profile.uuid.hex,
                "expertise_keyword": expertise.expertise_keyword,
                "expertise_category_uuid": _uuid(expertise.expertise_category),
                "proficiency_level": expertise.proficiency_level,
                "years_experience": expertise.years_experience,
                "last_active_date": _iso(expertise.last_active_date),
                "created": _iso(expertise.created),
            }
            for expertise in ReviewerExpertise.objects.select_related(
                "reviewer_profile", "expertise_category"
            ).order_by("created", "id")
        ]

    def export_reviewer_publications(self):
        """Export reviewers' publications."""
        return [
            {
                "uuid": publication.uuid.hex,
                "reviewer_profile_uuid": publication.reviewer_profile.uuid.hex,
                "title": publication.title,
                "doi": publication.doi,
                "publication_year": publication.publication_year,
                "venue": publication.venue,
                "venue_type": publication.venue_type,
                "abstract": publication.abstract,
                "coauthors": publication.coauthors,
                "external_ids": publication.external_ids,
                "is_excluded_from_matching": publication.is_excluded_from_matching,
                "created": _iso(publication.created),
            }
            for publication in ReviewerPublication.objects.select_related(
                "reviewer_profile"
            ).order_by("created", "id")
        ]

    def export_matching_configurations(self):
        """Export each call's reviewer matching settings."""
        return [
            {
                "uuid": config.uuid.hex,
                "call_uuid": config.call.uuid.hex,
                "affinity_method": config.affinity_method,
                "keyword_weight": config.keyword_weight,
                "text_weight": config.text_weight,
                "min_reviewers_per_proposal": config.min_reviewers_per_proposal,
                "max_reviewers_per_proposal": config.max_reviewers_per_proposal,
                "min_proposals_per_reviewer": config.min_proposals_per_reviewer,
                "max_proposals_per_reviewer": config.max_proposals_per_reviewer,
                "algorithm": config.algorithm,
                "min_affinity_threshold": config.min_affinity_threshold,
                "use_reviewer_bids": config.use_reviewer_bids,
                "bid_weight": config.bid_weight,
                "created": _iso(config.created),
            }
            for config in MatchingConfiguration.objects.select_related("call").order_by(
                "created", "id"
            )
        ]

    def export_call_reviewer_pools(self):
        """Export each call's reviewer pool: who was invited, by whom, and
        how they answered. A pending invitation keeps its token, so the link
        already sent still opens it."""
        return [
            {
                "uuid": entry.uuid.hex,
                "call_uuid": entry.call.uuid.hex,
                # The round whose pool it is, on a call whose team is per
                # round; none for the call's.
                "round_uuid": _uuid(entry.round),
                "reviewer_uuid": _uuid(entry.reviewer),
                "invited_email": entry.invited_email,
                "invited_user_uuid": _uuid(entry.invited_user),
                "invited_by_uuid": _uuid(entry.invited_by),
                "invited_at": _iso(entry.invited_at),
                "invitation_status": entry.invitation_status,
                "response_date": _iso(entry.response_date),
                "decline_reason": entry.decline_reason,
                "max_assignments": entry.max_assignments,
                "current_assignments": entry.current_assignments,
                "expertise_match_score": entry.expertise_match_score,
                "invitation_token": entry.invitation_token,
                "invitation_expires_at": _iso(entry.invitation_expires_at),
                "override_reason": entry.override_reason,
                "overridden_by_uuid": _uuid(entry.overridden_by),
                "overridden_at": _iso(entry.overridden_at),
                "created": _iso(entry.created),
            }
            for entry in CallReviewerPool.objects.select_related(
                "call",
                "round",
                "reviewer",
                "invited_user",
                "invited_by",
                "overridden_by",
            ).order_by("created", "id")
        ]

    def export_conflicts_of_interest(self):
        """Export conflicts of interest, with how each was settled."""
        return [
            {
                "uuid": coi.uuid.hex,
                "user_uuid": coi.user.uuid.hex,
                "reviewer_uuid": _uuid(coi.reviewer),
                "call_uuid": coi.call.uuid.hex,
                "proposal_uuid": _uuid(coi.proposal),
                "conflicting_user_uuid": _uuid(coi.conflicting_user),
                "conflicting_organization_uuid": _uuid(coi.conflicting_organization),
                "coi_type": coi.coi_type,
                "severity": coi.severity,
                "detection_method": coi.detection_method,
                "detected_at": _iso(coi.detected_at),
                "evidence_description": coi.evidence_description,
                "evidence_data": coi.evidence_data,
                "status": coi.status,
                "reviewed_by_uuid": _uuid(coi.reviewed_by),
                "reviewed_at": _iso(coi.reviewed_at),
                "review_notes": coi.review_notes,
                "management_plan": coi.management_plan,
                "created": _iso(coi.created),
            }
            for coi in ConflictOfInterest.objects.select_related(
                "user",
                "reviewer",
                "call",
                "proposal",
                "conflicting_user",
                "conflicting_organization",
                "reviewed_by",
            ).order_by("created", "id")
        ]

    def export_coi_disclosure_forms(self):
        """Export reviewers' conflict-of-interest disclosures."""
        return [
            {
                "uuid": form.uuid.hex,
                "reviewer_uuid": form.reviewer.uuid.hex,
                "call_uuid": _uuid(form.call),
                "certified": form.certified,
                "certification_date": _iso(form.certification_date),
                "certification_statement": form.certification_statement,
                "has_financial_interests": form.has_financial_interests,
                "has_personal_relationships": form.has_personal_relationships,
                "personal_relationships": form.personal_relationships,
                "has_other_conflicts": form.has_other_conflicts,
                "other_conflicts_description": form.other_conflicts_description,
                "valid_until": _iso(form.valid_until),
                "is_current": form.is_current,
                "withdrawn_at": _iso(form.withdrawn_at),
                "created": _iso(form.created),
            }
            for form in COIDisclosureForm.objects.select_related(
                "reviewer", "call"
            ).order_by("created", "id")
        ]

    def export_reviewer_proposal_affinities(self):
        """Export the computed reviewer–proposal affinity scores."""
        return [
            {
                "uuid": affinity.uuid.hex,
                "call_uuid": affinity.call.uuid.hex,
                "reviewer_uuid": affinity.reviewer.uuid.hex,
                "proposal_uuid": affinity.proposal.uuid.hex,
                "affinity_score": affinity.affinity_score,
                "keyword_score": affinity.keyword_score,
                "text_score": affinity.text_score,
                "created": _iso(affinity.created),
            }
            for affinity in ReviewerProposalAffinity.objects.select_related(
                "call", "reviewer", "proposal"
            ).order_by("created", "id")
        ]

    def export_reviewer_bids(self):
        """Export reviewers' bids on proposals."""
        return [
            {
                "uuid": bid.uuid.hex,
                "call_uuid": bid.call.uuid.hex,
                "reviewer_uuid": bid.reviewer.uuid.hex,
                "proposal_uuid": bid.proposal.uuid.hex,
                "bid": bid.bid,
                "comment": bid.comment,
                "submitted_at": _iso(bid.submitted_at),
                "modified_at": _iso(bid.modified_at),
                "created": _iso(bid.created),
            }
            for bid in ReviewerBid.objects.select_related(
                "call", "reviewer", "proposal"
            ).order_by("created", "id")
        ]

    def export_reviewer_suggestions(self):
        """Export reviewer suggestion data (algorithm-generated matches)."""
        suggestions = []
        for s in ReviewerSuggestion.objects.select_related(
            "call", "reviewer", "reviewer__user", "reviewed_by"
        ).order_by("call__name", "-affinity_score"):
            suggestions.append(
                {
                    "uuid": s.uuid.hex,
                    "call_uuid": s.call.uuid.hex,
                    "call_name": s.call.name,
                    "reviewer_uuid": s.reviewer.uuid.hex,
                    "reviewer_name": s.reviewer.user.full_name,
                    "affinity_score": s.affinity_score,
                    "keyword_score": s.keyword_score,
                    "text_score": s.text_score,
                    "status": s.status,
                    "reviewed_by_uuid": s.reviewed_by.uuid.hex
                    if s.reviewed_by
                    else None,
                    "reviewed_at": s.reviewed_at.isoformat() if s.reviewed_at else None,
                    "rejection_reason": s.rejection_reason,
                    "matched_keywords": s.matched_keywords,
                    "top_matching_proposals": s.top_matching_proposals,
                    "created": _iso(s.created),
                }
            )
        return suggestions

    def export_role_mappings(self):
        """Export proposal-to-project role mapping data."""
        mappings = []
        for m in ProposalProjectRoleMapping.objects.select_related(
            "call", "proposal_role", "project_role"
        ).order_by("call__name", "proposal_role__name"):
            mappings.append(
                {
                    "uuid": m.uuid.hex,
                    "call_uuid": m.call.uuid.hex,
                    "call_name": m.call.name,
                    "proposal_role": m.proposal_role.name,
                    "project_role": m.project_role.name if m.project_role else None,
                }
            )
        return mappings

    def export_maintenance_announcements(self):
        """Export maintenance announcement data."""
        announcements = []
        for announcement in MaintenanceAnnouncement.objects.select_related(
            "service_provider", "service_provider__customer", "created_by"
        ).order_by("-scheduled_start"):
            announcements.append(
                {
                    "uuid": announcement.uuid.hex,
                    "name": announcement.name,
                    "message": announcement.message,
                    "internal_notes": announcement.internal_notes,
                    "maintenance_type": announcement.maintenance_type,
                    "state": announcement.state,
                    "scheduled_start": announcement.scheduled_start.isoformat()
                    if announcement.scheduled_start
                    else None,
                    "scheduled_end": announcement.scheduled_end.isoformat()
                    if announcement.scheduled_end
                    else None,
                    "actual_start": announcement.actual_start.isoformat()
                    if announcement.actual_start
                    else None,
                    "actual_end": announcement.actual_end.isoformat()
                    if announcement.actual_end
                    else None,
                    "service_provider_uuid": announcement.service_provider.uuid.hex,
                    "created_by_uuid": announcement.created_by.uuid.hex
                    if announcement.created_by
                    else None,
                    "external_reference_url": announcement.external_reference_url,
                    "created": announcement.created.isoformat()
                    if announcement.created
                    else None,
                    "modified": announcement.modified.isoformat()
                    if announcement.modified
                    else None,
                }
            )
        return announcements

    def export_maintenance_announcement_offerings(self):
        """Export maintenance announcement offering data."""
        offerings = []
        for offering in MaintenanceAnnouncementOffering.objects.select_related(
            "maintenance", "offering"
        ).order_by("maintenance__scheduled_start", "offering__name"):
            offerings.append(
                {
                    "uuid": offering.uuid.hex,
                    "maintenance_uuid": offering.maintenance.uuid.hex,
                    "offering_uuid": offering.offering.uuid.hex,
                    "impact_level": offering.impact_level,
                    "impact_description": offering.impact_description,
                    "created": offering.created.isoformat()
                    if offering.created
                    else None,
                    "modified": offering.modified.isoformat()
                    if offering.modified
                    else None,
                }
            )
        return offerings

    def export_software_catalogs(self):
        """Export software catalog definitions (not package content)."""
        catalogs = []
        for catalog in SoftwareCatalog.objects.select_related("owner").order_by(
            "name", "catalog_type"
        ):
            catalogs.append(
                {
                    "uuid": catalog.uuid.hex,
                    "name": catalog.name,
                    "version": catalog.version,
                    "catalog_type": catalog.catalog_type,
                    "source_url": catalog.source_url,
                    "description": catalog.description,
                    "metadata": catalog.metadata,
                    "auto_update_enabled": catalog.auto_update_enabled,
                    "pushed": catalog.pushed,
                    "owner_customer_uuid": catalog.owner.uuid.hex
                    if catalog.owner
                    else None,
                    "last_update_attempt": catalog.last_update_attempt.isoformat()
                    if catalog.last_update_attempt
                    else None,
                    "last_successful_update": catalog.last_successful_update.isoformat()
                    if catalog.last_successful_update
                    else None,
                    "update_errors": catalog.update_errors,
                    "created": catalog.created.isoformat() if catalog.created else None,
                    "modified": catalog.modified.isoformat()
                    if catalog.modified
                    else None,
                }
            )
        return catalogs

    def export_offering_partitions(self):
        """Export offering partition data (SLURM partitions)."""
        partitions = []
        for partition in OfferingPartition.objects.select_related("offering").order_by(
            "offering__name", "partition_name"
        ):
            partitions.append(
                {
                    "uuid": partition.uuid.hex,
                    "offering_uuid": partition.offering.uuid.hex,
                    "offering_name": partition.offering.name,
                    "partition_name": partition.partition_name,
                    "cpu_arch": partition.cpu_arch,
                    "gpu_arch": partition.gpu_arch,
                    "cpu_bind": partition.cpu_bind,
                    "def_cpu_per_gpu": partition.def_cpu_per_gpu,
                    "max_cpus_per_node": partition.max_cpus_per_node,
                    "created": partition.created.isoformat()
                    if partition.created
                    else None,
                    "modified": partition.modified.isoformat()
                    if partition.modified
                    else None,
                }
            )
        return partitions

    def export_slurm_offering_qos(self):
        """Export SLURM QoS profiles (offering-scoped QoS catalog)."""
        profiles = []
        for qos in SlurmOfferingQoS.objects.select_related("offering").order_by(
            "offering__name", "name"
        ):
            profiles.append(
                {
                    "uuid": qos.uuid.hex,
                    "offering_uuid": qos.offering.uuid.hex,
                    "offering_name": qos.offering.name,
                    "name": qos.name,
                    "description": qos.description,
                    "max_nodes": qos.max_nodes,
                    "min_nodes": qos.min_nodes,
                    "default_time": qos.default_time,
                    "max_time": qos.max_time,
                    "grace_time": qos.grace_time,
                    "priority": qos.priority,
                    "grp_tres": qos.grp_tres,
                    "max_tres_per_job": qos.max_tres_per_job,
                    "max_tres_per_node": qos.max_tres_per_node,
                    "max_tres_per_user": qos.max_tres_per_user,
                    "min_tres_per_job": qos.min_tres_per_job,
                    "max_tres_mins_per_job": qos.max_tres_mins_per_job,
                    "flags": qos.flags,
                    "created": qos.created.isoformat() if qos.created else None,
                    "modified": qos.modified.isoformat() if qos.modified else None,
                }
            )
        return profiles

    def export_slurm_partition_qos(self):
        """Export partition QoS allow-list links (SLURM AllowQos gate)."""
        links = []
        for link in SlurmPartitionQoS.objects.select_related(
            "partition", "qos"
        ).order_by("partition__partition_name", "qos__name"):
            links.append(
                {
                    "uuid": link.uuid.hex,
                    "partition_uuid": link.partition.uuid.hex,
                    "qos_uuid": link.qos.uuid.hex,
                    "is_default": link.is_default,
                    "created": link.created.isoformat() if link.created else None,
                    "modified": link.modified.isoformat() if link.modified else None,
                }
            )
        return links

    def export_offering_software_catalogs(self):
        """Export offering-to-software-catalog links."""
        links = []
        for link in OfferingSoftwareCatalog.objects.select_related(
            "offering", "catalog", "partition"
        ).order_by("offering__name", "catalog__name"):
            link_data = {
                "uuid": link.uuid.hex,
                "offering_uuid": link.offering.uuid.hex,
                "offering_name": link.offering.name,
                "catalog_uuid": link.catalog.uuid.hex,
                "catalog_name": link.catalog.name,
                "enabled_cpu_family": link.enabled_cpu_family,
                "enabled_cpu_microarchitectures": link.enabled_cpu_microarchitectures,
                # Not the installed versions: package content is not exported.
                "tracks_installation": link.tracks_installation,
                "created": link.created.isoformat() if link.created else None,
                "modified": link.modified.isoformat() if link.modified else None,
            }
            if link.partition:
                link_data["partition_uuid"] = link.partition.uuid.hex
            links.append(link_data)
        return links

    def export_openstack_service_settings(self):
        """Export OpenStack service settings."""
        settings_list = []
        for ss in ServiceSettings.objects.filter(type="OpenStack").select_related(
            "customer"
        ):
            settings_list.append(
                {
                    "uuid": ss.uuid.hex,
                    "name": ss.name,
                    "type": ss.type,
                    "backend_url": ss.backend_url or "",
                    "username": ss.username or "",
                    "password": ss.password or "",
                    "domain": ss.domain or "",
                    "token": ss.token or "",
                    "shared": ss.shared,
                    "options": ss.options,
                    "is_active": ss.is_active,
                    "state": ss.state,
                    "customer_uuid": ss.customer.uuid.hex if ss.customer else None,
                    "customer_name": ss.customer.name if ss.customer else None,
                }
            )
        return settings_list

    def export_openstack_flavors(self):
        """Export OpenStack flavors."""
        flavors = []
        for flavor in Flavor.objects.select_related("settings").prefetch_related(
            "tenants"
        ):
            flavors.append(
                {
                    "uuid": flavor.uuid.hex,
                    "name": flavor.name,
                    "backend_id": flavor.backend_id,
                    "cores": flavor.cores,
                    "ram": flavor.ram,
                    "disk": flavor.disk,
                    "settings_uuid": flavor.settings.uuid.hex,
                    "settings_name": flavor.settings.name,
                    "tenant_uuids": [
                        tenant.uuid.hex for tenant in flavor.tenants.all()
                    ],
                }
            )
        return flavors

    def export_openstack_images(self):
        """Export OpenStack images."""
        images = []
        for image in Image.all_objects.select_related("settings").prefetch_related(
            "tenants"
        ):
            images.append(
                {
                    "uuid": image.uuid.hex,
                    "name": image.name,
                    "backend_id": image.backend_id,
                    "min_disk": image.min_disk,
                    "min_ram": image.min_ram,
                    "settings_uuid": image.settings.uuid.hex,
                    "settings_name": image.settings.name,
                    "tenant_uuids": [tenant.uuid.hex for tenant in image.tenants.all()],
                }
            )
        return images

    def export_openstack_tenants(self):
        """Export OpenStack tenants."""
        tenants = []
        for tenant in Tenant.objects.select_related("service_settings", "project"):
            tenants.append(
                {
                    "uuid": tenant.uuid.hex,
                    "name": tenant.name,
                    "description": tenant.description,
                    "backend_id": tenant.backend_id,
                    "state": tenant.state,
                    "runtime_state": tenant.runtime_state,
                    "service_settings_uuid": tenant.service_settings.uuid.hex,
                    "project_uuid": tenant.project.uuid.hex,
                    "project_name": tenant.project.name,
                    "internal_network_id": tenant.internal_network_id,
                    "external_network_id": tenant.external_network_id,
                    "availability_zone": tenant.availability_zone,
                    "user_username": tenant.user_username,
                    "user_password": tenant.user_password,
                }
            )
        return tenants

    def export_openstack_instances(self):
        """Export OpenStack instances."""
        instances = []
        for instance in Instance.objects.select_related(
            "tenant", "service_settings", "project"
        ).prefetch_related("security_groups"):
            instances.append(
                {
                    "uuid": instance.uuid.hex,
                    "name": instance.name,
                    "description": instance.description,
                    "backend_id": instance.backend_id,
                    "state": instance.state,
                    "runtime_state": instance.runtime_state,
                    "tenant_uuid": instance.tenant.uuid.hex,
                    "cores": instance.cores,
                    "ram": instance.ram,
                    "disk": instance.disk,
                    "image_name": instance.image_name,
                    "flavor_name": instance.flavor_name,
                    "flavor_disk": instance.flavor_disk,
                    "hypervisor_hostname": instance.hypervisor_hostname,
                    "key_name": instance.key_name,
                    "key_fingerprint": instance.key_fingerprint,
                    "directly_connected_ips": instance.directly_connected_ips,
                    "security_group_uuids": [
                        group.uuid.hex for group in instance.security_groups.all()
                    ],
                }
            )
        return instances

    def export_openstack_volumes(self):
        """Export OpenStack volumes."""
        volumes = []
        for volume in Volume.objects.select_related(
            "tenant", "instance", "service_settings", "project"
        ):
            volumes.append(
                {
                    "uuid": volume.uuid.hex,
                    "name": volume.name,
                    "description": volume.description,
                    "backend_id": volume.backend_id,
                    "state": volume.state,
                    "runtime_state": volume.runtime_state,
                    "tenant_uuid": volume.tenant.uuid.hex,
                    "instance_uuid": volume.instance.uuid.hex
                    if volume.instance
                    else None,
                    "size": volume.size,
                    "bootable": volume.bootable,
                    "device": volume.device,
                    "image_name": volume.image_name,
                }
            )
        return volumes

    def _export_openstack_tenant_resource(self, resource):
        """Fields every tenant-owned OpenStack resource shares."""
        return {
            "uuid": resource.uuid.hex,
            "name": resource.name,
            "description": resource.description,
            "backend_id": resource.backend_id,
            "state": resource.state,
            "tenant_uuid": resource.tenant.uuid.hex,
        }

    def export_openstack_volume_types(self):
        """Export OpenStack volume types."""
        return [
            {
                "uuid": volume_type.uuid.hex,
                "name": volume_type.name,
                "description": volume_type.description,
                "backend_id": volume_type.backend_id,
                "disabled": volume_type.disabled,
                "settings_uuid": volume_type.settings.uuid.hex,
                "tenant_uuids": [
                    tenant.uuid.hex for tenant in volume_type.tenants.all()
                ],
            }
            for volume_type in VolumeType.objects.select_related(
                "settings"
            ).prefetch_related("tenants")
        ]

    def export_openstack_networks(self):
        """Export OpenStack networks."""
        return [
            {
                **self._export_openstack_tenant_resource(network),
                "runtime_state": network.runtime_state,
                "is_external": network.is_external,
                "type": network.type,
                "segmentation_id": network.segmentation_id,
                "mtu": network.mtu,
            }
            for network in Network.objects.select_related("tenant")
        ]

    def export_openstack_subnets(self):
        """Export OpenStack subnets."""
        return [
            {
                **self._export_openstack_tenant_resource(subnet),
                "network_uuid": subnet.network.uuid.hex,
                "cidr": subnet.cidr,
                "gateway_ip": subnet.gateway_ip,
                "allocation_pools": subnet.allocation_pools,
                "ip_version": subnet.ip_version,
                "enable_dhcp": subnet.enable_dhcp,
                "dns_nameservers": subnet.dns_nameservers,
                "host_routes": subnet.host_routes,
                "disable_gateway": subnet.disable_gateway,
                "is_connected": subnet.is_connected,
            }
            for subnet in SubNet.objects.select_related("tenant", "network")
        ]

    def export_openstack_security_groups(self):
        """Export OpenStack security groups together with their rules."""
        return [
            {
                **self._export_openstack_tenant_resource(security_group),
                "rules": [
                    {
                        "direction": rule.direction,
                        "ethertype": rule.ethertype,
                        "protocol": rule.protocol,
                        "from_port": rule.from_port,
                        "to_port": rule.to_port,
                        "cidr": rule.cidr,
                        "remote_group_uuid": rule.remote_group.uuid.hex
                        if rule.remote_group
                        else None,
                        "backend_id": rule.backend_id,
                        "description": rule.description,
                    }
                    for rule in security_group.rules.all()
                ],
            }
            for security_group in SecurityGroup.objects.select_related(
                "tenant"
            ).prefetch_related("rules__remote_group")
        ]

    def export_openstack_ports(self):
        """Export OpenStack ports."""
        return [
            {
                **self._export_openstack_tenant_resource(port),
                "network_uuid": port.network.uuid.hex if port.network else None,
                "subnet_uuid": port.subnet.uuid.hex if port.subnet else None,
                "instance_uuid": port.instance.uuid.hex if port.instance else None,
                "mac_address": port.mac_address,
                "fixed_ips": port.fixed_ips,
                "device_id": port.device_id,
                "device_owner": port.device_owner,
                "status": port.status,
                "security_group_uuids": [
                    group.uuid.hex for group in port.security_groups.all()
                ],
            }
            for port in Port.objects.select_related(
                "tenant", "network", "subnet", "instance"
            ).prefetch_related("security_groups")
        ]

    def export_openstack_floating_ips(self):
        """Export OpenStack floating IPs."""
        return [
            {
                **self._export_openstack_tenant_resource(floating_ip),
                "runtime_state": floating_ip.runtime_state,
                "address": floating_ip.address,
                "external_address": floating_ip.external_address,
                "backend_network_id": floating_ip.backend_network_id,
                "port_uuid": floating_ip.port.uuid.hex if floating_ip.port else None,
            }
            for floating_ip in FloatingIP.objects.select_related("tenant", "port")
        ]

    def export_project_estimated_cost_policies(self):
        """Export project estimated cost policies."""
        policies = []
        for policy in ProjectEstimatedCostPolicy.objects.select_related(
            "scope", "created_by"
        ).order_by("scope__name"):
            policies.append(
                {
                    "uuid": policy.uuid.hex,
                    "project_uuid": policy.scope.uuid.hex,
                    "project_name": policy.scope.name,
                    "limit_cost": policy.limit_cost,
                    "period": policy.period,
                    "actions": policy.actions,
                    "options": policy.options,
                    "has_fired": policy.has_fired,
                    "fired_datetime": policy.fired_datetime.isoformat()
                    if policy.fired_datetime
                    else None,
                    "created_by_uuid": policy.created_by.uuid.hex
                    if policy.created_by
                    else None,
                    "created": policy.created.isoformat() if policy.created else None,
                    "modified": policy.modified.isoformat()
                    if policy.modified
                    else None,
                }
            )
        return policies

    def export_customer_estimated_cost_policies(self):
        """Export customer estimated cost policies."""
        policies = []
        for policy in CustomerEstimatedCostPolicy.objects.select_related(
            "scope", "created_by"
        ).order_by("scope__name"):
            policies.append(
                {
                    "uuid": policy.uuid.hex,
                    "customer_uuid": policy.scope.uuid.hex,
                    "customer_name": policy.scope.name,
                    "limit_cost": policy.limit_cost,
                    "period": policy.period,
                    "actions": policy.actions,
                    "options": policy.options,
                    "has_fired": policy.has_fired,
                    "fired_datetime": policy.fired_datetime.isoformat()
                    if policy.fired_datetime
                    else None,
                    "created_by_uuid": policy.created_by.uuid.hex
                    if policy.created_by
                    else None,
                    "created": policy.created.isoformat() if policy.created else None,
                    "modified": policy.modified.isoformat()
                    if policy.modified
                    else None,
                }
            )
        return policies

    def export_slurm_periodic_policies(self):
        """Export SLURM periodic usage policies with component limits."""
        policies = []
        for policy in (
            SlurmPeriodicUsagePolicy.objects.select_related("scope", "created_by")
            .prefetch_related(
                "component_limits_set__component",
                "organization_groups",
            )
            .order_by("scope__name")
        ):
            component_limits = []
            for cl in policy.component_limits_set.all():
                component_limits.append(
                    {
                        "type": cl.component.type,
                        "limit": cl.limit,
                    }
                )
            policies.append(
                {
                    "uuid": policy.uuid.hex,
                    "offering_uuid": policy.scope.uuid.hex,
                    "offering_name": policy.scope.name,
                    "apply_to_all": policy.apply_to_all,
                    "actions": policy.actions,
                    "options": policy.options,
                    "limit_type": policy.limit_type,
                    "tres_billing_enabled": policy.tres_billing_enabled,
                    "tres_billing_weights": policy.tres_billing_weights,
                    "carryover_factor": policy.carryover_factor,
                    "grace_ratio": policy.grace_ratio,
                    "carryover_enabled": policy.carryover_enabled,
                    "raw_usage_reset": policy.raw_usage_reset,
                    "qos_strategy": policy.qos_strategy,
                    "has_fired": policy.has_fired,
                    "fired_datetime": policy.fired_datetime.isoformat()
                    if policy.fired_datetime
                    else None,
                    "created_by_uuid": policy.created_by.uuid.hex
                    if policy.created_by
                    else None,
                    "organization_group_uuids": [
                        og.uuid.hex for og in policy.organization_groups.all()
                    ],
                    "component_limits": component_limits,
                    "created": policy.created.isoformat() if policy.created else None,
                    "modified": policy.modified.isoformat()
                    if policy.modified
                    else None,
                }
            )
        return policies

    def export_events(self):
        """Export audit log events of invoicing, credits and policies, of
        calls, proposals and reviews, and the team changes of calls and
        proposals, each with the objects it is filed on."""
        event_types = set()
        for group in [
            EventGroup.INVOICES,
            EventGroup.CREDITS,
            EventGroup.POLICIES,
            EventGroup.CALL,
            EventGroup.PROPOSAL,
            EventGroup.REVIEW,
        ]:
            event_types.update(
                item.value for item in EVENT_GROUP_MAPPING.get(group, [])
            )
        event_types.update(
            [
                EventType.POLICY_NOTIFICATION.value,
                EventType.SLURM_POLICY_EVALUATION.value,
                EventType.REQUEST_SLURM_RESOURCE_DOWNSCALING.value,
                EventType.REQUEST_SLURM_RESOURCE_PAUSING.value,
            ]
        )
        # Who joined or left a call's or a proposal's team: role events, of
        # the permissions group, filed on the call or the proposal.
        team_changes = Q(
            event_type__in=[
                EventType.ROLE_GRANTED.value,
                EventType.ROLE_REVOKED.value,
                EventType.ROLE_UPDATED.value,
            ],
            feed__content_type__in=[
                ContentType.objects.get_for_model(Call),
                ContentType.objects.get_for_model(Proposal),
            ],
        )
        selected = Event.objects.filter(
            pk__in=Event.objects.filter(
                Q(event_type__in=sorted(event_types)) | team_changes
            ).values("pk")
        )
        scopes = self._event_scopes(selected)
        events = []
        for event in selected.order_by("created"):
            events.append(
                {
                    "uuid": event.uuid.hex,
                    "event_type": event.event_type,
                    "message": event.message,
                    "context": event.context,
                    "created": event.created.isoformat(),
                    "scopes": scopes.get(event.pk, []),
                }
            )
        return events

    @staticmethod
    def _event_scopes(events):
        """The objects each event is filed on, as ``{"type", "uuid"}`` per
        event id; objects without a uuid are left out."""
        by_type = defaultdict(list)
        for feed in Feed.objects.filter(event__in=events).values(
            "event_id", "content_type_id", "object_id"
        ):
            by_type[feed["content_type_id"]].append(feed)
        scopes = defaultdict(list)
        for content_type_id, feeds in by_type.items():
            content_type = ContentType.objects.get_for_id(content_type_id)
            model = content_type.model_class()
            if model is None or not any(
                field.name == "uuid" for field in model._meta.get_fields()
            ):
                continue
            uuids = dict(
                model._base_manager.filter(
                    pk__in={feed["object_id"] for feed in feeds}
                ).values_list("pk", "uuid")
            )
            for feed in feeds:
                if feed["object_id"] in uuids:
                    scopes[feed["event_id"]].append(
                        {
                            "type": f"{content_type.app_label}.{content_type.model}",
                            "uuid": uuids[feed["object_id"]].hex,
                        }
                    )
        return scopes
