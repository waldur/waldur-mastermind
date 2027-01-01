import datetime
import json
import os
import shutil
import tempfile
import uuid
from io import StringIO

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.models import Sum
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from waldur_core.checklist.models import (
    Answer,
    Checklist,
    ChecklistCompletion,
    Question,
    QuestionDependency,
)
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.core.models import User
from waldur_core.core.tests.helpers import present
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event, Feed
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.fixtures import (
    CallRole,
    CustomerRole,
    ProposalRole,
    RoundRole,
)
from waldur_core.permissions.models import Role, RolePermission, UserRole
from waldur_core.structure.enums import ProjectKind
from waldur_core.structure.models import (
    Customer,
    Project,
    ScienceDomain,
    ScienceSubDomain,
)
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.demo_presets.manifest import DemoPresetManager
from waldur_mastermind.invoices import ledger
from waldur_mastermind.invoices.models import (
    CreditLot,
    CreditTransaction,
    CustomerCredit,
    Invoice,
    InvoiceItem,
    ProjectCredit,
)
from waldur_mastermind.invoices.tests import factories as invoices_factories
from waldur_mastermind.marketplace.enums import SITE_AGENT_OFFERING, RobotAccountStates
from waldur_mastermind.marketplace.models import (
    Category,
    CategoryComponent,
    ComponentUsage,
    Offering,
    OfferingComponent,
    OfferingPartition,
    OfferingSoftwareCatalog,
    OfferingUser,
    OfferingUserGroup,
    Order,
    Plan,
    PlanComponent,
    Resource,
    ResourceProject,
    RobotAccount,
    SoftwareCatalog,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.policy.models import (
    CustomerEstimatedCostPolicy,
    ProjectEstimatedCostPolicy,
    SlurmPeriodicUsagePolicy,
)
from waldur_mastermind.policy.tests import factories as policy_factories
from waldur_mastermind.proposal import call_templates, contributions, workflow_service
from waldur_mastermind.proposal.enums import (
    COIDetectionMethods,
    COISeverityLevels,
    COIStatuses,
    COITypes,
    ContributorSources,
    PanelReads,
    ProposalDisclosureLevels,
    ReviewerBidChoices,
    ReviewerPoolInvitationStatuses,
    ReviewerStandings,
    StepContributionStatuses,
    StepKinds,
    TeamScopes,
    WorkflowStepInstanceStatuses,
)
from waldur_mastermind.proposal.models import (
    AssignmentBatch,
    AssignmentItem,
    AwardedResource,
    Call,
    CallAssignmentConfiguration,
    CallCOIConfiguration,
    CallManagingOrganisation,
    CallOfferingComponent,
    CallOwnedForm,
    CallPanel,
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
    WorkflowVersion,
)
from waldur_mastermind.proposal.tests import factories as proposal_factories
from waldur_mastermind.proposal.tests import fixtures as proposal_fixtures
from waldur_openstack import models as openstack_models
from waldur_openstack.tests import factories as openstack_factories


class ImportStructureCommandTest(TestCase):
    """Test suite for import_structure management command."""

    def setUp(self):
        """Set up test fixtures and create test data."""
        self.temp_dir = tempfile.mkdtemp()
        self.test_file_path = os.path.join(self.temp_dir, "test_structure.json")

    def tearDown(self):
        """Clean up temporary files."""
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    def _create_test_json(self, data):
        """Helper to write test data to JSON file."""
        with open(self.test_file_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def _call_import_command(self, *args, **kwargs):
        """Helper to call import_structure command and return output."""
        output = StringIO()
        kwargs.setdefault("stdout", output)
        call_command("import_structure", *args, **kwargs)
        return output.getvalue()

    def test_import_does_not_overwrite_a_provider_backed_username(self):
        """QuerySet.update() bypasses the model guard, so the import filters itself.

        Model.save() refuses a delegated write on a backed account, but the two
        update paths in this command go through QuerySet.update(), which does
        not call save() at all. They are the only way a backed row's cached
        username could end up diverged from its provider account in the
        database, and a dump is exactly where a stale one would come from.
        """
        from waldur_core.structure.tests import factories as structure_factories
        from waldur_mastermind.marketplace import models
        from waldur_mastermind.marketplace.tests import factories

        offering = factories.OfferingFactory()
        provider = factories.ServiceProviderFactory(customer=offering.customer)
        user = structure_factories.UserFactory()
        account = models.ServiceProviderAccount.objects.create(
            service_provider=provider, user=user, username="owned_by_provider"
        )
        offering_user = models.OfferingUser.objects.create(
            offering=offering, user=user, service_provider_account=account
        )

        self._create_test_json(
            {
                "offering_users": [
                    {
                        "uuid": offering_user.uuid.hex,
                        "offering_uuid": offering.uuid.hex,
                        "user_uuid": user.uuid.hex,
                        "username": "from_the_dump",
                    }
                ]
            }
        )
        self._call_import_command("-i", self.test_file_path, "--update")

        offering_user.refresh_from_db()
        self.assertEqual(offering_user.username, "owned_by_provider")

    def test_import_still_sets_the_username_on_an_unbacked_account(self):
        from waldur_core.structure.tests import factories as structure_factories
        from waldur_mastermind.marketplace import models
        from waldur_mastermind.marketplace.tests import factories

        offering = factories.OfferingFactory()
        user = structure_factories.UserFactory()
        offering_user = models.OfferingUser.objects.create(
            offering=offering, user=user, username="before"
        )

        self._create_test_json(
            {
                "offering_users": [
                    {
                        "uuid": offering_user.uuid.hex,
                        "offering_uuid": offering.uuid.hex,
                        "user_uuid": user.uuid.hex,
                        "username": "after",
                    }
                ]
            }
        )
        self._call_import_command("-i", self.test_file_path, "--update")

        offering_user.refresh_from_db()
        self.assertEqual(offering_user.username, "after")

    # UUID validation tests

    def test_import_aborts_on_malformed_uuid(self):
        """A uuid UUIDField cannot parse must stop the import, not become NULL.

        UUIDField coerces an unparseable value to None rather than raising, so
        without this check the row reaches the database as NULL and fails with
        "null value in column uuid violates not-null constraint" -- naming
        neither the bad value nor the collection it came from.
        """
        self._create_test_json(
            {
                "users": [
                    {
                        "uuid": "1111111111111111111111111111111111",
                        "username": "toolonguuid",
                        "email": "toolong@example.com",
                    }
                ]
            }
        )

        with self.assertRaises(CommandError):
            self._call_import_command("-i", self.test_file_path)

        self.assertFalse(User.objects.filter(username="toolonguuid").exists())

    def test_import_reports_every_malformed_uuid_collection(self):
        """The abort message must name each offending collection and field."""
        self._create_test_json(
            {
                "users": [
                    {
                        "uuid": "o1111111111111111111111111111111",
                        "username": "nonhex",
                        "email": "nonhex@example.com",
                    }
                ],
                "customers": [
                    {"uuid": "222222222222222222222222222222222", "name": "Too long"}
                ],
            }
        )

        output = StringIO()
        with self.assertRaises(CommandError):
            call_command("import_structure", "-i", self.test_file_path, stdout=output)

        rendered = output.getvalue()
        self.assertIn("malformed UUID", rendered)
        self.assertIn("$.users.uuid", rendered)
        self.assertIn("$.customers.uuid", rendered)

    def test_import_accepts_hyphenated_and_bare_uuids(self):
        """Both renderings are valid input and must survive validation."""
        self._create_test_json(
            {
                "users": [
                    {
                        "uuid": "33333333-3333-3333-3333-333333333333",
                        "username": "hyphenated",
                        "email": "hyphenated@example.com",
                    },
                    {
                        "uuid": "44444444444444444444444444444444",
                        "username": "bare",
                        "email": "bare@example.com",
                    },
                ]
            }
        )

        self._call_import_command("-i", self.test_file_path)

        self.assertTrue(User.objects.filter(username="hyphenated").exists())
        self.assertTrue(User.objects.filter(username="bare").exists())

    # Basic Import Tests

    def test_import_users_creates_new_users(self):
        """Test that importing users creates new user objects."""
        users_data = [
            {
                "uuid": "11111111-1111-1111-1111-111111111111",
                "username": "testuser1",
                "email": "test1@example.com",
                "first_name": "Test User",
                "last_name": "One",
                "is_staff": False,
                "is_support": False,
                "is_active": True,
            },
            {
                "uuid": "22222222-2222-2222-2222-222222222222",
                "username": "testuser2",
                "email": "test2@example.com",
                "first_name": "Test User",
                "last_name": "Two",
                "native_name": "Test Native",
                "phone_number": "+123456789",
                "organization": "Test Org",
                "job_title": "Developer",
                "is_staff": True,
                "is_support": False,
                "is_active": True,
            },
        ]

        data = {"users": users_data}
        self._create_test_json(data)

        output = self._call_import_command("-i", self.test_file_path)

        # Verify users created
        self.assertEqual(User.objects.count(), 2)

        user1 = User.objects.get(uuid="11111111-1111-1111-1111-111111111111")
        self.assertEqual(user1.username, "testuser1")
        self.assertEqual(user1.email, "test1@example.com")
        self.assertEqual(user1.full_name, "Test User One")
        self.assertFalse(user1.has_usable_password())

        user2 = User.objects.get(uuid="22222222-2222-2222-2222-222222222222")
        self.assertEqual(user2.username, "testuser2")
        self.assertEqual(user2.native_name, "Test Native")
        self.assertEqual(user2.phone_number, "+123456789")
        self.assertEqual(user2.organization, "Test Org")
        self.assertEqual(user2.job_title, "Developer")
        self.assertTrue(user2.is_staff)

        # Verify summary output
        self.assertIn("Created: 2", output)

    def test_import_customers_creates_new_customers(self):
        """Test that importing customers creates new customer objects."""
        customers_data = [
            {
                "uuid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                "name": "Customer One",
                "native_name": "Native Customer One",
                "abbreviation": "C1",
                "email": "customer1@example.com",
                "phone_number": "+111111111",
                "country": "EE",
                "vat_code": "VAT123",
                "registration_code": "REG123",
                "blocked": False,
                "archived": False,
            }
        ]

        data = {"customers": customers_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        # Verify customer created
        self.assertEqual(Customer.objects.count(), 1)

        customer = Customer.objects.get(uuid="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
        self.assertEqual(customer.name, "Customer One")
        self.assertEqual(customer.native_name, "Native Customer One")
        self.assertEqual(customer.abbreviation, "C1")
        self.assertEqual(customer.email, "customer1@example.com")
        self.assertEqual(customer.country, "EE")
        self.assertEqual(customer.vat_code, "VAT123")
        self.assertFalse(customer.blocked)

    def test_import_projects_with_customer_relationship(self):
        """Test that importing projects creates projects with correct customer FK."""
        # Create customer first
        customer = structure_factories.CustomerFactory(
            uuid="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        )

        projects_data = [
            {
                "uuid": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                "name": "Test Project",
                "description": "Test project description",
                "customer_uuid": str(customer.uuid),
                "oecd_fos_2007_code": "1.1",
            }
        ]

        data = {"projects": projects_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        # Verify project created with correct customer
        self.assertEqual(Project.available_objects.count(), 1)

        project = Project.available_objects.get(
            uuid="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        )
        self.assertEqual(project.name, "Test Project")
        self.assertEqual(project.description, "Test project description")
        self.assertEqual(project.customer, customer)
        self.assertEqual(project.oecd_fos_2007_code, "1.1")

    def test_import_project_without_kind_gets_default_kind(self):
        customer = structure_factories.CustomerFactory()
        self._create_test_json(
            {
                "projects": [
                    {
                        "uuid": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                        "name": "Project without kind",
                        "customer_uuid": str(customer.uuid),
                    }
                ]
            }
        )

        self._call_import_command("-i", self.test_file_path)

        project = Project.available_objects.get(
            uuid="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        )
        self.assertEqual(project.kind, ProjectKind.DEFAULT)

    def test_import_project_with_unknown_kind_gets_default_kind(self):
        customer = structure_factories.CustomerFactory()
        self._create_test_json(
            {
                "projects": [
                    {
                        "uuid": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                        "name": "Project with unknown kind",
                        "customer_uuid": str(customer.uuid),
                        "kind": "workshop",
                    },
                    {
                        "uuid": "cccccccc-cccc-cccc-cccc-cccccccccccc",
                        "name": "Course project",
                        "customer_uuid": str(customer.uuid),
                        "kind": "course",
                    },
                ]
            }
        )

        self._call_import_command("-i", self.test_file_path)

        kinds = dict(
            Project.available_objects.filter(customer=customer).values_list(
                "name", "kind"
            )
        )
        self.assertEqual(kinds["Project with unknown kind"], ProjectKind.DEFAULT)
        self.assertEqual(kinds["Course project"], ProjectKind.COURSE)

    def test_import_categories(self):
        """Test that importing categories creates category objects."""
        categories_data = [
            {
                "uuid": "cccccccc-cccc-cccc-cccc-cccccccccccc",
                "title": "Virtual Machines",
                "description": "VM category",
                "backend_id": "vm",
                "default_vm_category": True,
                "default_volume_category": False,
            }
        ]

        data = {"categories": categories_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        # Verify category created
        self.assertEqual(Category.objects.count(), 1)

        category = Category.objects.get(uuid="cccccccc-cccc-cccc-cccc-cccccccccccc")
        self.assertEqual(category.title, "Virtual Machines")
        self.assertEqual(category.description, "VM category")
        self.assertEqual(category.backend_id, "vm")
        self.assertTrue(category.default_vm_category)

    def test_import_offerings_with_references(self):
        """Test that importing offerings creates offerings with FK relationships."""
        # Create dependencies
        customer = structure_factories.CustomerFactory(
            uuid="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        )
        category = marketplace_factories.CategoryFactory(
            uuid="cccccccc-cccc-cccc-cccc-cccccccccccc"
        )

        offerings_data = [
            {
                "uuid": "dddddddd-dddd-dddd-dddd-dddddddddddd",
                "name": "Test Offering",
                "description": "Test offering description",
                "type": "Test.Type",
                "state": 1,
                "customer_uuid": str(customer.uuid),
                "category_uuid": str(category.uuid),
                "shared": True,
                "billable": False,
                "attributes": {"key": "value"},
                "options": {"option": "value"},
                "resource_options": {},
                "plugin_options": {},
            }
        ]

        data = {"offerings": offerings_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        # Verify offering created with correct relationships
        self.assertEqual(Offering.objects.count(), 1)

        offering = Offering.objects.get(uuid="dddddddd-dddd-dddd-dddd-dddddddddddd")
        self.assertEqual(offering.name, "Test Offering")
        self.assertEqual(offering.customer, customer)
        self.assertEqual(offering.category, category)
        self.assertEqual(offering.type, "Test.Type")
        self.assertTrue(offering.shared)
        self.assertFalse(offering.billable)
        self.assertEqual(offering.attributes, {"key": "value"})

    def _import_offering(self, **offering_data):
        customer = structure_factories.CustomerFactory()
        category = marketplace_factories.CategoryFactory()
        offering = {
            "uuid": "dddddddd-dddd-dddd-dddd-dddddddddddd",
            "name": "Test Offering",
            "state": 1,
            "customer_uuid": str(customer.uuid),
            "category_uuid": str(category.uuid),
            "attributes": {},
            "options": {},
            "resource_options": {},
            **offering_data,
        }
        self._create_test_json({"offerings": [offering]})
        self._call_import_command("-i", self.test_file_path)
        return Offering.objects.get(uuid=offering["uuid"])

    def test_import_site_agent_offering_keeps_agent_configuration(self):
        agent_configuration = {
            "membership_sync_backend": "slurm",
            "backend_settings": {
                "default_account": "root",
                "customer_prefix": "c_",
                "project_prefix": "p_",
                "allocation_prefix": "a_",
            },
        }
        offering = self._import_offering(
            type=SITE_AGENT_OFFERING,
            plugin_options={"service_provider_can_create_offering_user": True},
            agent_configuration=agent_configuration,
        )
        self.assertEqual(offering.agent_configuration, agent_configuration)
        self.assertEqual(
            offering.plugin_options, {"service_provider_can_create_offering_user": True}
        )

    def test_import_site_agent_offering_moves_legacy_plugin_options(self):
        """A file written before the move, presets included, still works."""
        offering = self._import_offering(
            type=SITE_AGENT_OFFERING,
            plugin_options={
                "service_provider_can_create_offering_user": True,
                "default_account": "legacy",
                "hostname": "slurm.example.com",
            },
            agent_configuration={"backend_settings": {"default_account": "root"}},
        )
        self.assertEqual(
            offering.plugin_options, {"service_provider_can_create_offering_user": True}
        )
        # A value already in the agent configuration wins over the legacy one.
        self.assertEqual(
            offering.agent_configuration,
            {
                "backend_settings": {
                    "default_account": "root",
                    "hostname": "slurm.example.com",
                }
            },
        )

    def test_import_other_offering_type_leaves_plugin_options_alone(self):
        offering = self._import_offering(
            type="Test.Type", plugin_options={"hostname": "example.com"}
        )
        self.assertEqual(offering.plugin_options, {"hostname": "example.com"})
        self.assertEqual(offering.agent_configuration, {})

    def test_import_leaves_out_agent_configuration_it_must_not_store(self):
        cases = {
            # The column is not nullable.
            "null": ("Test.Type", None),
            "other type": ("Test.Type", {"backend_settings": {"x": 1}}),
            "secret": (
                SITE_AGENT_OFFERING,
                {"backend_settings": {"password": "s3cret"}},
            ),
            "nested secret": (
                SITE_AGENT_OFFERING,
                {"backend_settings": {"ldap": {"bind_password": "s3cret"}}},
            ),
            # Checked against the plugin catalogue, as the API checks it.
            "unknown backend": (
                SITE_AGENT_OFFERING,
                {"order_processing_backend": "my-cluster"},
            ),
            "unknown key": (SITE_AGENT_OFFERING, {"membership_backend": "slurm"}),
            "missing required setting": (
                SITE_AGENT_OFFERING,
                {"order_processing_backend": "slurm", "backend_settings": {}},
            ),
        }
        for index, (label, (offering_type, agent_configuration)) in enumerate(
            cases.items()
        ):
            with self.subTest(label):
                offering = self._import_offering(
                    uuid=f"eeeeeeee-eeee-eeee-eeee-eeeeeeeeeee{index}",
                    type=offering_type,
                    agent_configuration=agent_configuration,
                )
                self.assertEqual(offering.agent_configuration, {})

    def test_import_keeps_agent_settings(self):
        agent_configuration = {
            "agent_settings": {
                "resource_import_enabled": True,
                "omit_anomalous_usage_components": False,
            }
        }
        offering = self._import_offering(
            type=SITE_AGENT_OFFERING, agent_configuration=agent_configuration
        )
        self.assertEqual(offering.agent_configuration, agent_configuration)

    def test_import_leaves_out_invalid_agent_settings(self):
        for index, agent_settings in enumerate(
            ({"verify_ssl": False}, {"resource_import_enabled": "yes"})
        ):
            with self.subTest(agent_settings=agent_settings):
                offering = self._import_offering(
                    uuid=f"ffffffff-ffff-ffff-ffff-fffffffffff{index}",
                    type=SITE_AGENT_OFFERING,
                    agent_configuration={"agent_settings": agent_settings},
                )
                self.assertEqual(offering.agent_configuration, {})

    def test_import_keeps_a_component_named_like_a_credential(self):
        agent_configuration = {
            "backend_components": {"license_key": {"unit_factor_reporting": 1}}
        }
        offering = self._import_offering(
            type=SITE_AGENT_OFFERING, agent_configuration=agent_configuration
        )
        self.assertEqual(offering.agent_configuration, agent_configuration)

    def test_update_existing_offering_encrypts_secret_options(self):
        """--update must save through the instance so secret_options is encrypted,
        not stored verbatim from the (plaintext) export dump via .update()."""
        customer = structure_factories.CustomerFactory(
            uuid="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        )
        category = marketplace_factories.CategoryFactory(
            uuid="cccccccc-cccc-cccc-cccc-cccccccccccc"
        )
        offering = marketplace_factories.OfferingFactory(
            uuid="dddddddd-dddd-dddd-dddd-dddddddddddd",
            customer=customer,
            category=category,
            type="Test.Type",
            secret_options={},
        )
        data = {
            "offerings": [
                {
                    "uuid": "dddddddd-dddd-dddd-dddd-dddddddddddd",
                    "name": "Updated",
                    "type": "Test.Type",
                    "state": 1,
                    "customer_uuid": str(customer.uuid),
                    "category_uuid": str(category.uuid),
                    "attributes": {},
                    "options": {},
                    "resource_options": {},
                    "plugin_options": {},
                    "secret_options": {"token": "imported-secret"},
                }
            ]
        }
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path, "--update")

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT secret_options FROM marketplace_offering WHERE id = %s",
                [offering.id],
            )
            raw = cursor.fetchone()[0]
        raw = json.loads(raw) if isinstance(raw, str) else raw
        self.assertTrue(raw["token"].startswith("gAAAA"))
        self.assertEqual(
            Offering.objects.get(pk=offering.pk).secret_options["token"],
            "imported-secret",
        )

    # Update Mode Tests

    def test_update_existing_users_when_update_flag_set(self):
        """Test that --update flag updates existing users instead of skipping."""
        # Create existing user
        existing_user = structure_factories.UserFactory(
            uuid="11111111-1111-1111-1111-111111111111",
            username="oldusername",
            email="old@example.com",
            first_name="Old",
            last_name="Name",
        )

        users_data = [
            {
                "uuid": str(existing_user.uuid),
                "username": "newusername",
                "email": "new@example.com",
                "first_name": "New",
                "last_name": "Name",
                "organization": "New Org",
                "is_staff": False,
                "is_support": False,
                "is_active": True,
            }
        ]

        data = {"users": users_data}
        self._create_test_json(data)

        output = self._call_import_command("-i", self.test_file_path, "--update")

        # Verify user updated
        existing_user.refresh_from_db()
        self.assertEqual(existing_user.username, "newusername")
        self.assertEqual(existing_user.email, "new@example.com")
        self.assertEqual(existing_user.full_name, "New Name")
        self.assertEqual(existing_user.organization, "New Org")

        # Verify stats show update
        self.assertIn("Updated: 1", output)

    def test_skip_existing_objects_without_update_flag(self):
        """Test that existing objects are skipped without --update flag."""
        # Create existing customer
        existing_customer = structure_factories.CustomerFactory(
            uuid="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", name="Original Name"
        )

        customers_data = [
            {
                "uuid": str(existing_customer.uuid),
                "name": "New Name",
                "email": "new@example.com",
            }
        ]

        data = {"customers": customers_data}
        self._create_test_json(data)

        output = self._call_import_command("-i", self.test_file_path)

        # Verify customer NOT updated
        existing_customer.refresh_from_db()
        self.assertEqual(existing_customer.name, "Original Name")

        # Verify stats show skipped
        self.assertIn("Skipped: 1", output)

    # Skip Options Tests

    def test_skip_users_option(self):
        """Test that --skip-users flag skips user import."""
        users_data = [
            {
                "uuid": "11111111-1111-1111-1111-111111111111",
                "username": "testuser",
                "email": "test@example.com",
                "is_staff": False,
                "is_support": False,
                "is_active": True,
            }
        ]

        data = {"users": users_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path, "--skip-users")

        # Verify no users created
        self.assertEqual(User.objects.count(), 0)

    def test_skip_roles_option(self):
        """Test that --skip-roles flag skips roles and role permissions import."""
        content_type = ContentType.objects.get_for_model(Customer)

        roles_data = [
            {
                "name": "TestRole",
                "description": "Test role",
                "content_type": f"{content_type.app_label}.{content_type.model}",
                "is_system_role": False,
                "is_active": True,
            }
        ]

        data = {"roles": roles_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path, "--skip-roles")

        # Verify no roles created
        self.assertFalse(Role.objects.filter(name="TestRole").exists())

    # Dry Run Tests

    def test_dry_run_mode_makes_no_changes(self):
        """Test that --dry-run flag prevents any database changes."""
        users_data = [
            {
                "uuid": "11111111-1111-1111-1111-111111111111",
                "username": "testuser",
                "email": "test@example.com",
                "is_staff": False,
                "is_support": False,
                "is_active": True,
            }
        ]

        customers_data = [
            {"uuid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "name": "Test Customer"}
        ]

        data = {"users": users_data, "customers": customers_data}
        self._create_test_json(data)

        output = self._call_import_command("-i", self.test_file_path, "--dry-run")

        # Verify no objects created
        self.assertEqual(User.objects.count(), 0)
        self.assertEqual(Customer.objects.count(), 0)

        # Verify dry run message in output
        self.assertIn("DRY RUN MODE", output)
        self.assertIn("Dry run completed - no changes made", output)

    def test_dry_run_shows_correct_statistics(self):
        """Test that dry run mode shows accurate statistics of what would be imported."""
        users_data = [
            {
                "uuid": "11111111-1111-1111-1111-111111111111",
                "username": "testuser",
                "email": "test@example.com",
                "is_staff": False,
                "is_support": False,
                "is_active": True,
            }
        ]

        data = {"users": users_data}
        self._create_test_json(data)

        output = self._call_import_command("-i", self.test_file_path, "--dry-run")

        # Verify stats show what would be created
        self.assertIn("Users:", output)
        self.assertIn("Created: 1", output)

    # Role & Permission Tests

    def test_import_roles_with_content_types(self):
        """Test importing roles with content type references."""
        content_type = ContentType.objects.get_for_model(Customer)

        roles_data = [
            {
                "name": "CustomerManager",
                "uuid": "33333333-3333-3333-3333-333333333333",
                "description": "Manages customers",
                "content_type": f"{content_type.app_label}.{content_type.model}",
                "is_system_role": True,
                "is_active": True,
            }
        ]

        data = {"roles": roles_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        # Verify role created with correct content type
        role = Role.objects.get(name="CustomerManager")
        self.assertEqual(role.description, "Manages customers")
        self.assertEqual(role.content_type, content_type)
        self.assertTrue(role.is_system_role)
        self.assertTrue(role.is_active)

    def test_creating_roles_tells_to_restart(self):
        content_type = ContentType.objects.get_for_model(Customer)
        self._create_test_json(
            {
                "roles": [
                    {
                        "uuid": uuid.uuid4().hex,
                        "name": "RecreatedRole",
                        "content_type": f"{content_type.app_label}.{content_type.model}",
                    }
                ]
            }
        )
        output = self._call_import_command("-i", self.test_file_path)
        self.assertIn("restart the API and Celery workers", output)

    def test_creating_no_roles_says_nothing(self):
        self._create_test_json({"roles": []})
        output = self._call_import_command("-i", self.test_file_path)
        self.assertNotIn("restart the API and Celery workers", output)

    def test_import_role_permissions(self):
        """Test importing role permissions."""
        content_type = ContentType.objects.get_for_model(Customer)

        # Create role first
        role = Role.objects.create(
            name="TestRole",
            description="Test",
            content_type=content_type,
            is_active=True,
        )

        role_permissions_data = [
            {
                "role_name": "TestRole",
                "permission": "view_customer",
            },
            {
                "role_name": "TestRole",
                "permission": "edit_customer",
            },
        ]

        data = {"role_permissions": role_permissions_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        # Verify permissions created
        permissions = RolePermission.objects.filter(role=role)
        self.assertEqual(permissions.count(), 2)
        permission_names = list(permissions.values_list("permission", flat=True))
        self.assertIn("view_customer", permission_names)
        self.assertIn("edit_customer", permission_names)

    def test_import_user_roles_with_scopes(self):
        """Test importing user roles with generic FK scopes."""
        # Create dependencies
        user = structure_factories.UserFactory(
            uuid="11111111-1111-1111-1111-111111111111"
        )
        customer = structure_factories.CustomerFactory(
            uuid="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        )
        content_type = ContentType.objects.get_for_model(Customer)
        role = Role.objects.create(
            uuid="99999999-9999-9999-9999-999999999999",
            name="TestRole",
            description="Test",
            content_type=content_type,
            is_active=True,
        )

        user_roles_data = [
            {
                "uuid": "88888888-8888-8888-8888-888888888888",
                "user_uuid": str(user.uuid),
                "role_uuid": str(role.uuid),
                "scope_type": f"{content_type.app_label}.{content_type.model}",
                "scope_uuid": str(customer.uuid),
                "is_active": True,
                "grant_reason": "Contract EHPC-2026-123 signed on 2026-12-01",
            }
        ]

        data = {"user_roles": user_roles_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        # Verify user role created with correct scope
        user_role = UserRole.objects.get(uuid="88888888-8888-8888-8888-888888888888")
        self.assertEqual(user_role.user, user)
        self.assertEqual(user_role.role, role)
        self.assertEqual(user_role.content_type, content_type)
        self.assertEqual(user_role.object_id, customer.id)
        self.assertTrue(user_role.is_active)
        self.assertEqual(
            user_role.grant_reason, "Contract EHPC-2026-123 signed on 2026-12-01"
        )

    def _export_and_import_role(self, before_import=None, **options):
        """A role that a rule and a person granted, after an export and import."""
        granter = structure_factories.UserFactory()
        customer = structure_factories.CustomerFactory()
        user_role = customer.add_user(
            structure_factories.UserFactory(),
            CustomerRole.OWNER,
            created_by=granter,
            source="rule:1",
        )
        call_command("export_structure", output=self.test_file_path, stdout=StringIO())
        with open(self.test_file_path, encoding="utf-8") as f:
            [row] = [
                row
                for row in json.load(f)["user_roles"]
                if row["uuid"] == user_role.uuid.hex
            ]
        if before_import:
            before_import(user_role, row)
        self._create_test_json({"user_roles": [row]})
        self._call_import_command("-i", self.test_file_path, **options)
        return UserRole.objects.get(uuid=user_role.uuid), granter

    def test_role_keeps_who_and_what_granted_it(self):
        user_role, granter = self._export_and_import_role(
            lambda user_role, row: user_role.delete()
        )
        self.assertEqual(user_role.created_by, granter)
        self.assertEqual(user_role.source, "rule:1")

    def test_update_restores_who_and_what_granted_a_role(self):
        def forget(user_role, row):
            UserRole.objects.filter(pk=user_role.pk).update(created_by=None, source="")

        user_role, granter = self._export_and_import_role(forget, update=True)
        self.assertEqual(user_role.created_by, granter)
        self.assertEqual(user_role.source, "rule:1")

    def test_update_from_a_file_that_does_not_tell_who_granted_a_role(self):
        def leave_out(user_role, row):
            del row["created_by_uuid"], row["source"]

        user_role, granter = self._export_and_import_role(leave_out, update=True)
        self.assertEqual(user_role.created_by, granter)
        self.assertEqual(user_role.source, "rule:1")

    def test_role_of_an_unknown_granter_is_told_from_one_nobody_granted(self):
        for source, expected in (
            ("rule:1", "rule:1"),
            ("", "import:unknown-granter"),
            (None, "import:unknown-granter"),
        ):

            def replace_granter(user_role, row):
                user_role.delete()
                row["created_by_uuid"] = uuid.uuid4().hex
                row["source"] = source

            with self.subTest(source=source):
                user_role, _ = self._export_and_import_role(replace_granter)
                self.assertIsNone(user_role.created_by)
                self.assertEqual(user_role.source, expected)

    def test_update_with_an_unknown_granter_keeps_what_the_role_has(self):
        def replace_granter(user_role, row):
            UserRole.objects.filter(pk=user_role.pk).update(**has)
            row["created_by_uuid"] = uuid.uuid4().hex
            if source is None:
                del row["source"]
            else:
                row["source"] = source

        for source in (None, ""):
            for has, expected in (
                ({}, "rule:1"),
                ({"created_by": None}, "rule:1"),
                ({"source": ""}, ""),
                ({"created_by": None, "source": ""}, "import:unknown-granter"),
            ):
                with self.subTest(source=source, has=has):
                    user_role, granter = self._export_and_import_role(
                        replace_granter, update=True
                    )
                    self.assertEqual(user_role.source, expected)
                    self.assertEqual(
                        user_role.created_by, None if "created_by" in has else granter
                    )

    def test_role_nobody_granted_stays_so(self):
        def nobody(user_role, row):
            user_role.delete()
            row.update(created_by_uuid=None, source="")

        user_role, _ = self._export_and_import_role(nobody)
        self.assertIsNone(user_role.created_by)
        self.assertEqual(user_role.source, "")

    def test_import_user_role_without_grant_reason_leaves_it_empty(self):
        user = structure_factories.UserFactory()
        customer = structure_factories.CustomerFactory()
        content_type = ContentType.objects.get_for_model(Customer)
        role = Role.objects.create(
            name="TestRole", content_type=content_type, is_active=True
        )
        grant_uuid = uuid.uuid4().hex
        self._create_test_json(
            {
                "user_roles": [
                    {
                        "uuid": grant_uuid,
                        "user_uuid": user.uuid.hex,
                        "role_uuid": role.uuid.hex,
                        "scope_type": f"{content_type.app_label}.{content_type.model}",
                        "scope_uuid": customer.uuid.hex,
                        "is_active": True,
                    }
                ]
            }
        )

        self._call_import_command("-i", self.test_file_path)

        self.assertEqual(UserRole.objects.get(uuid=grant_uuid).grant_reason, "")

    def test_user_role_grant_reason_survives_export_and_import(self):
        user = structure_factories.UserFactory()
        customer = structure_factories.CustomerFactory()
        content_type = ContentType.objects.get_for_model(Customer)
        role = Role.objects.create(
            name="TestRole", content_type=content_type, is_active=True
        )
        reason = "Contract EHPC-2026-123 signed on 2026-12-01"
        grant = UserRole.objects.create(
            user=user,
            role=role,
            content_type=content_type,
            object_id=customer.id,
            grant_reason=reason,
        )
        grant_uuid = grant.uuid.hex

        export_path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", export_path, stdout=StringIO())
        grant.delete()

        self._call_import_command("-i", export_path)

        self.assertEqual(UserRole.objects.get(uuid=grant_uuid).grant_reason, reason)

    # Error Handling Tests

    def test_missing_input_file_shows_error(self):
        """Test that non-existent input file produces error message."""
        output = self._call_import_command("-i", "/nonexistent/file.json")

        self.assertIn("Input file does not exist", output)

    def test_invalid_json_shows_error(self):
        """Test that malformed JSON produces error message."""
        # Write invalid JSON
        with open(self.test_file_path, "w") as f:
            f.write("{invalid json")

        output = self._call_import_command("-i", self.test_file_path)

        self.assertIn("Invalid JSON file", output)

    def test_missing_uuid_skips_object(self):
        """Test that objects without UUIDs are skipped with error count."""
        users_data = [
            {
                # Missing uuid field
                "username": "testuser",
                "email": "test@example.com",
                "is_staff": False,
                "is_support": False,
                "is_active": True,
            }
        ]

        data = {"users": users_data}
        self._create_test_json(data)

        output = self._call_import_command("-i", self.test_file_path)

        # Verify no users created and error counted
        self.assertEqual(User.objects.count(), 0)
        self.assertIn("Errors: 1", output)

    def test_missing_foreign_key_skips_object(self):
        """Test that objects with missing FK references are skipped."""
        projects_data = [
            {
                "uuid": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                "name": "Test Project",
                "customer_uuid": "nonexistent-uuid",  # Customer doesn't exist
            }
        ]

        data = {"projects": projects_data}
        self._create_test_json(data)

        output = self._call_import_command("-i", self.test_file_path)

        # Verify project not created
        self.assertEqual(Project.available_objects.count(), 0)
        self.assertIn("customer", output.lower())

    def test_a_call_role_on_a_round_is_refused(self):
        """A per-cut-off team is named with the round roles: a call role
        given on a round would be a grant nothing reads."""
        user = structure_factories.UserFactory()
        call_round = proposal_factories.RoundFactory()
        self._create_test_json(
            {
                "user_roles": [
                    {
                        "uuid": uuid.uuid4().hex,
                        "user_uuid": user.uuid.hex,
                        "role_name": CallRole.PANEL_MEMBER.name,
                        "scope_type": "proposal.round",
                        "scope_uuid": call_round.uuid.hex,
                    }
                ]
            }
        )
        output = self._call_import_command("-i", self.test_file_path)
        self.assertIn("is granted on a call, not on a round", output)
        self.assertFalse(UserRole.objects.filter(user=user).exists())

    def test_invalid_content_type_skips_role(self):
        """Test that roles with invalid content types are skipped."""
        roles_data = [
            {
                "name": "TestRole",
                "description": "Test",
                "content_type": "invalid.contenttype",  # Invalid content type
                "is_system_role": False,
                "is_active": True,
            }
        ]

        data = {"roles": roles_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        # Verify role not created
        self.assertFalse(Role.objects.filter(name="TestRole").exists())

    def test_offering_role_is_made_available_on_its_offerings(self):
        offering = marketplace_factories.OfferingFactory()
        role_uuid = uuid.uuid4().hex
        self._create_test_json(
            {
                "roles": [
                    {
                        "uuid": role_uuid,
                        "name": "Data Manager",
                        "content_type": "marketplace.resource",
                        "offering_uuids": [offering.uuid.hex, uuid.uuid4().hex],
                    }
                ]
            }
        )

        self._call_import_command("-i", self.test_file_path)

        role = Role.objects.get(uuid=role_uuid)
        self.assertEqual(
            list(role.availability.values_list("object_id", flat=True)),
            [offering.id],
        )
        self.assertEqual(
            role.availability.get().content_type,
            ContentType.objects.get_for_model(Offering),
        )

    # Resource Project Tests

    def test_resource_project_keeps_limits_and_defaults_to_ok(self):
        resource = marketplace_factories.ResourceFactory(limits={"storage": 50})
        rp_uuid = uuid.uuid4().hex
        self._create_test_json(
            {
                "resource_projects": [
                    {
                        "uuid": rp_uuid,
                        "resource_uuid": resource.uuid.hex,
                        "name": "Imaging Cohort A",
                        "description": "MRI scans",
                        "backend_id": "P090U0A3j99q",
                        "limits": {"storage": 18},
                        "current_usages": {"storage": 12},
                    }
                ]
            }
        )

        self._call_import_command("-i", self.test_file_path)

        project = ResourceProject.objects.get(uuid=rp_uuid)
        self.assertEqual(project.resource, resource)
        self.assertEqual(project.description, "MRI scans")
        self.assertEqual(project.backend_id, "P090U0A3j99q")
        self.assertEqual(project.state, ResourceProject.States.OK)
        self.assertEqual(project.limits, {"storage": 18})
        self.assertEqual(project.current_usages, {"storage": 12})

    def test_resource_project_state_can_be_set(self):
        resource = marketplace_factories.ResourceFactory()
        rp_uuid = uuid.uuid4().hex
        self._create_test_json(
            {
                "resource_projects": [
                    {
                        "uuid": rp_uuid,
                        "resource_uuid": resource.uuid.hex,
                        "name": "pending",
                        "state": ResourceProject.States.CREATING,
                    }
                ]
            }
        )

        self._call_import_command("-i", self.test_file_path)

        self.assertEqual(
            ResourceProject.objects.get(uuid=rp_uuid).state,
            ResourceProject.States.CREATING,
        )

    # Statistics Summary Tests

    def test_statistics_summary_printed(self):
        """Test that import summary statistics are printed correctly."""
        users_data = [
            {
                "uuid": "11111111-1111-1111-1111-111111111111",
                "username": "user1",
                "email": "user1@example.com",
                "is_staff": False,
                "is_support": False,
                "is_active": True,
            },
            {
                "uuid": "22222222-2222-2222-2222-222222222222",
                "username": "user2",
                "email": "user2@example.com",
                "is_staff": False,
                "is_support": False,
                "is_active": True,
            },
        ]

        data = {"users": users_data}
        self._create_test_json(data)

        output = self._call_import_command("-i", self.test_file_path)

        # Verify summary structure
        self.assertIn("Import Summary:", output)
        self.assertIn("Users:", output)
        self.assertIn("Created: 2", output)
        self.assertIn("Updated: 0", output)
        self.assertIn("Skipped: 0", output)
        self.assertIn("Total Created: 2", output)
        # Errors line only appears when count > 0
        self.assertNotIn("Errors:", output)

    def test_error_count_tracked_correctly(self):
        """Test that errors are tracked and displayed in statistics."""
        users_data = [
            {
                "uuid": "11111111-1111-1111-1111-111111111111",
                "username": "validuser",
                "email": "valid@example.com",
                "is_staff": False,
                "is_support": False,
                "is_active": True,
            },
            {
                # Missing required email field
                "uuid": "22222222-2222-2222-2222-222222222222",
                "username": "invaliduser",
                "is_staff": False,
                "is_support": False,
                "is_active": True,
            },
        ]

        data = {"users": users_data}
        self._create_test_json(data)

        output = self._call_import_command("-i", self.test_file_path)

        # Verify error count in output
        self.assertIn("Errors: 1", output)

    # Round-trip Test

    def test_export_then_import_preserves_data(self):
        """Test that exporting then importing preserves all data correctly."""
        # Create test data
        user = structure_factories.UserFactory(
            username="exportuser", email="export@example.com", full_name="Export User"
        )
        customer = structure_factories.CustomerFactory(
            name="Export Customer", abbreviation="EC"
        )
        project = structure_factories.ProjectFactory(
            name="Export Project", customer=customer
        )
        category = marketplace_factories.CategoryFactory(title="Export Category")

        # Export data
        export_file = os.path.join(self.temp_dir, "export.json")
        export_output = StringIO()
        call_command("export_structure", "-o", export_file, stdout=export_output)

        # Delete all objects
        User.objects.all().delete()
        Customer.objects.all().delete()
        Category.objects.all().delete()

        # Import data back
        self._call_import_command("-i", export_file)

        # Verify data restored
        restored_user = User.objects.get(uuid=user.uuid)
        self.assertEqual(restored_user.username, "exportuser")
        self.assertEqual(restored_user.email, "export@example.com")

        restored_customer = Customer.objects.get(uuid=customer.uuid)
        self.assertEqual(restored_customer.name, "Export Customer")

        restored_project = Project.available_objects.get(uuid=project.uuid)
        self.assertEqual(restored_project.name, "Export Project")
        self.assertEqual(restored_project.customer.uuid, customer.uuid)

        restored_category = Category.objects.get(uuid=category.uuid)
        self.assertEqual(restored_category.title, "Export Category")

    def test_import_project_service_accounts_creates_new_accounts(self):
        """Test that importing project service accounts creates new account objects."""
        # Create dependencies
        customer = structure_factories.CustomerFactory()
        project = structure_factories.ProjectFactory(customer=customer)

        accounts_data = [
            {
                "uuid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                "username": "project_account1",
                "email": "project1@example.com",
                "preferred_identifier": "pref_id_1",
                "description": "Test project service account 1",
                "state": 1,
                "project_uuid": project.uuid.hex,
            },
            {
                "uuid": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                "username": "project_account2",
                "email": "project2@example.com",
                "preferred_identifier": "pref_id_2",
                "description": "Test project service account 2",
                "state": 1,
                "project_uuid": project.uuid.hex,
            },
        ]

        data = {"project_service_accounts": accounts_data}
        self._create_test_json(data)

        from waldur_mastermind.marketplace.models import ProjectServiceAccount

        self._call_import_command("-i", self.test_file_path)

        # Verify accounts created
        self.assertEqual(ProjectServiceAccount.objects.count(), 2)

        account1 = ProjectServiceAccount.objects.get(
            uuid="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        )
        self.assertEqual(account1.username, "project_account1")
        self.assertEqual(account1.email, "project1@example.com")
        self.assertEqual(account1.preferred_identifier, "pref_id_1")
        self.assertEqual(account1.description, "Test project service account 1")
        self.assertEqual(present(account1.project).uuid, project.uuid)

        account2 = ProjectServiceAccount.objects.get(
            uuid="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        )
        self.assertEqual(account2.username, "project_account2")
        self.assertEqual(present(account2.project).uuid, project.uuid)

    def test_import_customer_service_accounts_creates_new_accounts(self):
        """Test that importing customer service accounts creates new account objects."""
        # Create dependencies
        customer = structure_factories.CustomerFactory()

        accounts_data = [
            {
                "uuid": "cccccccc-cccc-cccc-cccc-cccccccccccc",
                "username": "customer_account1",
                "email": "customer1@example.com",
                "preferred_identifier": "cust_pref_id_1",
                "description": "Test customer service account 1",
                "state": 1,
                "customer_uuid": customer.uuid.hex,
            },
            {
                "uuid": "dddddddd-dddd-dddd-dddd-dddddddddddd",
                "username": "customer_account2",
                "email": "customer2@example.com",
                "preferred_identifier": "cust_pref_id_2",
                "description": "Test customer service account 2",
                "state": 1,
                "customer_uuid": customer.uuid.hex,
            },
        ]

        data = {"customer_service_accounts": accounts_data}
        self._create_test_json(data)

        from waldur_mastermind.marketplace.models import CustomerServiceAccount

        self._call_import_command("-i", self.test_file_path)

        # Verify accounts created
        self.assertEqual(CustomerServiceAccount.objects.count(), 2)

        account1 = CustomerServiceAccount.objects.get(
            uuid="cccccccc-cccc-cccc-cccc-cccccccccccc"
        )
        self.assertEqual(account1.username, "customer_account1")
        self.assertEqual(account1.email, "customer1@example.com")
        self.assertEqual(account1.preferred_identifier, "cust_pref_id_1")
        self.assertEqual(account1.description, "Test customer service account 1")
        self.assertEqual(present(account1.customer).uuid, customer.uuid)

        account2 = CustomerServiceAccount.objects.get(
            uuid="dddddddd-dddd-dddd-dddd-dddddddddddd"
        )
        self.assertEqual(account2.username, "customer_account2")
        self.assertEqual(present(account2.customer).uuid, customer.uuid)

    def test_import_course_accounts_creates_new_accounts(self):
        """Test that importing course accounts creates new account objects."""
        # Create dependencies
        user = structure_factories.UserFactory()
        customer = structure_factories.CustomerFactory()
        project = structure_factories.ProjectFactory(customer=customer)

        accounts_data = [
            {
                "uuid": "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee",
                "email": "course1@example.com",
                "description": "Test course account 1",
                "state": 1,
                "project_uuid": project.uuid.hex,
                "user_uuid": user.uuid.hex,
                "error_message": "",
            },
            {
                "uuid": "ffffffff-ffff-ffff-ffff-ffffffffffff",
                "email": "course2@example.com",
                "description": "Test course account 2",
                "state": 1,
                "project_uuid": project.uuid.hex,
                "user_uuid": user.uuid.hex,
                "error_message": "",
            },
        ]

        data = {"course_accounts": accounts_data}
        self._create_test_json(data)

        from waldur_mastermind.marketplace.models import CourseAccount

        self._call_import_command("-i", self.test_file_path)

        # Verify accounts created
        self.assertEqual(CourseAccount.objects.count(), 2)

        account1 = CourseAccount.objects.get(
            uuid="eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
        )
        self.assertEqual(account1.email, "course1@example.com")
        self.assertEqual(account1.description, "Test course account 1")
        self.assertEqual(account1.project.uuid, project.uuid)
        self.assertEqual(present(account1.user).uuid, user.uuid)

        account2 = CourseAccount.objects.get(
            uuid="ffffffff-ffff-ffff-ffff-ffffffffffff"
        )
        self.assertEqual(account2.email, "course2@example.com")
        self.assertEqual(account2.project.uuid, project.uuid)
        self.assertEqual(present(account2.user).uuid, user.uuid)

    def test_import_plans_creates_new_plans(self):
        """Test that importing plans creates new plan objects."""
        # Create dependencies
        offering = marketplace_factories.OfferingFactory()

        plans_data = [
            {
                "uuid": "aaaaaaaa-bbbb-cccc-dddd-111111111111",
                "offering_uuid": offering.uuid.hex,
                "name": "Basic Plan",
                "description": "Basic plan description",
                "unit_price": "100.50",
                "unit": "month",
                "archived": False,
                "max_amount": 10,
                "article_code": "PLAN-BASIC",
            },
            {
                "uuid": "aaaaaaaa-bbbb-cccc-dddd-222222222222",
                "offering_uuid": offering.uuid.hex,
                "name": "Premium Plan",
                "description": "Premium plan description",
                "unit_price": "250.00",
                "unit": "month",
                "archived": True,
                "max_amount": 5,
                "article_code": "PLAN-PREMIUM",
            },
        ]

        data = {"plans": plans_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        # Verify plans created
        self.assertEqual(Plan.objects.count(), 2)

        plan1 = Plan.objects.get(uuid="aaaaaaaa-bbbb-cccc-dddd-111111111111")
        self.assertEqual(plan1.name, "Basic Plan")
        self.assertEqual(plan1.description, "Basic plan description")
        self.assertEqual(float(plan1.unit_price), 100.5)
        self.assertEqual(plan1.unit, "month")
        self.assertFalse(plan1.archived)
        self.assertEqual(plan1.max_amount, 10)
        self.assertEqual(plan1.article_code, "PLAN-BASIC")
        self.assertEqual(plan1.offering.uuid, offering.uuid)

        plan2 = Plan.objects.get(uuid="aaaaaaaa-bbbb-cccc-dddd-222222222222")
        self.assertEqual(plan2.name, "Premium Plan")
        self.assertTrue(plan2.archived)

    def test_import_offering_components_creates_new_components(self):
        """Test that importing offering components creates new component objects."""
        # Create dependencies
        offering = marketplace_factories.OfferingFactory()

        components_data = [
            {
                "uuid": "bbbbbbbb-cccc-dddd-eeee-111111111111",
                "offering_uuid": offering.uuid.hex,
                "type": "cpu",
                "name": "CPU",
                "description": "CPU cores",
                "billing_type": "fixed",
                "measured_unit": "cores",
                "limit_period": "month",
                "limit_amount": 16,
                "article_code": "CPU-001",
                "limit_increase_only": True,
            },
            {
                "uuid": "bbbbbbbb-cccc-dddd-eeee-222222222222",
                "offering_uuid": offering.uuid.hex,
                "type": "storage",
                "name": "Storage",
                "description": "Disk storage",
                "billing_type": "usage",
                "measured_unit": "GB",
                "limit_period": None,
                "limit_amount": None,
                "article_code": "STORAGE-001",
            },
        ]

        data = {"offering_components": components_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        # Verify components created
        self.assertEqual(OfferingComponent.objects.count(), 2)

        component1 = OfferingComponent.objects.get(
            uuid="bbbbbbbb-cccc-dddd-eeee-111111111111"
        )
        self.assertEqual(component1.type, "cpu")
        self.assertEqual(component1.name, "CPU")
        self.assertEqual(component1.description, "CPU cores")
        self.assertEqual(component1.billing_type, "fixed")
        self.assertEqual(component1.measured_unit, "cores")
        self.assertEqual(component1.limit_period, "month")
        self.assertEqual(component1.limit_amount, 16)
        self.assertEqual(component1.article_code, "CPU-001")
        self.assertTrue(component1.limit_increase_only)
        self.assertEqual(component1.offering.uuid, offering.uuid)

        component2 = OfferingComponent.objects.get(
            uuid="bbbbbbbb-cccc-dddd-eeee-222222222222"
        )
        self.assertEqual(component2.type, "storage")
        self.assertEqual(component2.billing_type, "usage")
        # A dump taken before the flag existed has no value for it.
        self.assertFalse(component2.limit_increase_only)

    def test_import_plan_components_creates_new_plan_components(self):
        """Test that importing plan components creates new plan component objects."""
        # Create dependencies
        offering = marketplace_factories.OfferingFactory()
        plan = marketplace_factories.PlanFactory(offering=offering)
        component1 = marketplace_factories.OfferingComponentFactory(
            offering=offering, type="cpu", name="CPU"
        )
        component2 = marketplace_factories.OfferingComponentFactory(
            offering=offering, type="ram", name="RAM"
        )

        plan_components_data = [
            {
                "plan_uuid": plan.uuid.hex,
                "component_uuid": component1.uuid.hex,
                "amount": 4,
                "price": "50.25",
                "future_price": "55.00",
            },
            {
                "plan_uuid": plan.uuid.hex,
                "component_uuid": component2.uuid.hex,
                "amount": 8,
                "price": "100.00",
                "future_price": None,
            },
        ]

        data = {"plan_components": plan_components_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        # Verify plan components created
        self.assertEqual(PlanComponent.objects.count(), 2)

        pc1 = PlanComponent.objects.get(plan=plan, component=component1)
        self.assertEqual(pc1.amount, 4)
        self.assertEqual(float(pc1.price), 50.25)
        self.assertEqual(float(present(pc1.future_price)), 55.0)

        pc2 = PlanComponent.objects.get(plan=plan, component=component2)
        self.assertEqual(pc2.amount, 8)
        self.assertEqual(float(pc2.price), 100.0)
        self.assertIsNone(pc2.future_price)

    def test_import_resources_creates_new_resources(self):
        """Test that importing resources creates new resource objects."""
        # Create dependencies
        customer = structure_factories.CustomerFactory()
        project = structure_factories.ProjectFactory(customer=customer)
        offering = marketplace_factories.OfferingFactory()
        plan = marketplace_factories.PlanFactory(offering=offering)

        resources_data = [
            {
                "uuid": "cccccccc-dddd-eeee-ffff-111111111111",
                "name": "Test Resource 1",
                "state": 2,
                "offering_uuid": offering.uuid.hex,
                "plan_uuid": plan.uuid.hex,
                "project_uuid": project.uuid.hex,
                "attributes": {"key1": "value1"},
                "limits": {"cpu": 2, "ram": 4},
                "options": {"option1": "opt_value1"},
                "backend_id": "backend-123",
                "effective_id": "effective-456",
                "description": "Test resource 1 description",
            },
            {
                "uuid": "cccccccc-dddd-eeee-ffff-222222222222",
                "name": "Test Resource 2",
                "state": 1,
                "offering_uuid": offering.uuid.hex,
                "plan_uuid": None,
                "project_uuid": project.uuid.hex,
                "attributes": {},
                "limits": {},
                "options": {},
                "backend_id": "",
                "effective_id": "",
                "description": "",
            },
        ]

        data = {"resources": resources_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        # Verify resources created
        self.assertEqual(Resource.objects.count(), 2)

        resource1 = Resource.objects.get(uuid="cccccccc-dddd-eeee-ffff-111111111111")
        self.assertEqual(resource1.name, "Test Resource 1")
        self.assertEqual(resource1.state, 2)
        self.assertEqual(resource1.offering.uuid, offering.uuid)
        self.assertEqual(resource1.plan.uuid, plan.uuid)
        self.assertEqual(resource1.project.uuid, project.uuid)
        self.assertEqual(resource1.attributes, {"key1": "value1"})
        self.assertEqual(resource1.limits, {"cpu": 2, "ram": 4})
        self.assertEqual(resource1.backend_id, "backend-123")

        resource2 = Resource.objects.get(uuid="cccccccc-dddd-eeee-ffff-222222222222")
        self.assertEqual(resource2.name, "Test Resource 2")
        self.assertIsNone(resource2.plan)

    def test_import_preserves_paused_flag_against_post_save(self):
        """A resource imported as paused stays paused even when a post_save
        handler clears it mid-import. The loader re-applies authored
        paused/downscaled/restrict_member_access flags via a signal-free
        update as its final step, so policy re-evaluation triggered by usage
        or invoice import cannot leave the resource in the wrong state.
        """
        from django.db.models.signals import post_save

        customer = structure_factories.CustomerFactory()
        project = structure_factories.ProjectFactory(customer=customer)
        offering = marketplace_factories.OfferingFactory()
        plan = marketplace_factories.PlanFactory(offering=offering)

        # Stand in for the policy app: aggressively clear paused on every
        # resource save during import. The end-of-import re-apply must win.
        def _clear_paused(sender, instance, **kwargs):
            if instance.paused:
                Resource.objects.filter(pk=instance.pk).update(paused=False)

        post_save.connect(
            _clear_paused,
            sender=Resource,
            dispatch_uid="test_clear_paused",
        )
        try:
            resources_data = [
                {
                    "uuid": "cccccccc-dddd-eeee-ffff-333333333333",
                    "name": "Paused Resource",
                    "state": 2,
                    "offering_uuid": offering.uuid.hex,
                    "plan_uuid": plan.uuid.hex,
                    "project_uuid": project.uuid.hex,
                    "paused": True,
                }
            ]
            self._create_test_json({"resources": resources_data})
            self._call_import_command("-i", self.test_file_path)
        finally:
            post_save.disconnect(sender=Resource, dispatch_uid="test_clear_paused")

        resource = Resource.objects.get(uuid="cccccccc-dddd-eeee-ffff-333333333333")
        self.assertTrue(resource.paused)

    def test_import_resources_with_terminated_at(self):
        """A terminated resource keeps its date, and an import never invents one."""
        project = structure_factories.ProjectFactory()
        offering = marketplace_factories.OfferingFactory()
        plan = marketplace_factories.PlanFactory(offering=offering)
        common = {
            "state": Resource.States.TERMINATED,
            "offering_uuid": offering.uuid.hex,
            "plan_uuid": plan.uuid.hex,
            "project_uuid": project.uuid.hex,
            "attributes": {},
            "limits": {},
        }
        self._create_test_json(
            {
                "resources": [
                    {
                        **common,
                        "uuid": "aaaaaaaa-bbbb-cccc-dddd-333333333333",
                        "name": "With date",
                        "terminated_at": "2025-08-01T10:30:00+00:00",
                    },
                    {
                        **common,
                        "uuid": "aaaaaaaa-bbbb-cccc-dddd-444444444444",
                        "name": "Without date",
                    },
                ]
            }
        )

        self._call_import_command("-i", self.test_file_path)

        self.assertEqual(
            Resource.objects.get(name="With date").terminated_at.isoformat(),
            "2025-08-01T10:30:00+00:00",
        )
        self.assertIsNone(Resource.objects.get(name="Without date").terminated_at)

    def _import_over_terminated_resource(self, **resource_data):
        resource = marketplace_factories.ResourceFactory(
            state=Resource.States.TERMINATED
        )
        Resource.objects.filter(pk=resource.pk).update(
            terminated_at="2025-08-01T10:30:00+00:00"
        )
        self._create_test_json(
            {
                "resources": [
                    {
                        "uuid": resource.uuid.hex,
                        "name": resource.name,
                        "offering_uuid": resource.offering.uuid.hex,
                        "project_uuid": resource.project.uuid.hex,
                        "attributes": {},
                        "limits": {},
                        **resource_data,
                    }
                ]
            }
        )
        self._call_import_command("-i", self.test_file_path, "--update")
        resource.refresh_from_db()
        return resource

    def test_update_making_a_resource_live_clears_terminated_at(self):
        resource = self._import_over_terminated_resource(state=Resource.States.OK)

        self.assertEqual(resource.state, Resource.States.OK)
        self.assertIsNone(resource.terminated_at)

    def test_update_applies_an_exported_empty_terminated_at(self):
        resource = self._import_over_terminated_resource(
            state=Resource.States.TERMINATED, terminated_at=None
        )

        self.assertIsNone(resource.terminated_at)

    def test_update_without_the_key_keeps_terminated_at(self):
        # A file written before the field existed says nothing about it.
        resource = self._import_over_terminated_resource(
            state=Resource.States.TERMINATED
        )

        self.assertEqual(
            resource.terminated_at.isoformat(), "2025-08-01T10:30:00+00:00"
        )

    def test_update_to_an_unfinished_state_keeps_terminated_at(self):
        # A restore in progress keeps the date, and an older file cannot know it.
        resource = self._import_over_terminated_resource(state=Resource.States.CREATING)

        self.assertEqual(
            resource.terminated_at.isoformat(), "2025-08-01T10:30:00+00:00"
        )

    def test_import_resources_with_created_date(self):
        """Test that importing resources with created field preserves the date."""
        # Create dependencies
        customer = structure_factories.CustomerFactory()
        project = structure_factories.ProjectFactory(customer=customer)
        offering = marketplace_factories.OfferingFactory()
        plan = marketplace_factories.PlanFactory(offering=offering)

        resources_data = [
            {
                "uuid": "aaaaaaaa-bbbb-cccc-dddd-111111111111",
                "name": "Resource with created date",
                "state": 2,
                "offering_uuid": offering.uuid.hex,
                "plan_uuid": plan.uuid.hex,
                "project_uuid": project.uuid.hex,
                "attributes": {},
                "limits": {},
                "created": "2025-08-01T10:30:00Z",
            },
            {
                "uuid": "aaaaaaaa-bbbb-cccc-dddd-222222222222",
                "name": "Resource without created date",
                "state": 2,
                "offering_uuid": offering.uuid.hex,
                "plan_uuid": plan.uuid.hex,
                "project_uuid": project.uuid.hex,
                "attributes": {},
                "limits": {},
            },
        ]

        data = {"resources": resources_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        # Verify resources created with correct created dates
        self.assertEqual(Resource.objects.count(), 2)

        resource1 = Resource.objects.get(uuid="aaaaaaaa-bbbb-cccc-dddd-111111111111")
        self.assertEqual(resource1.name, "Resource with created date")
        # Check the created date was preserved
        self.assertEqual(resource1.created.year, 2025)
        self.assertEqual(resource1.created.month, 8)
        self.assertEqual(resource1.created.day, 1)

        resource2 = Resource.objects.get(uuid="aaaaaaaa-bbbb-cccc-dddd-222222222222")
        self.assertEqual(resource2.name, "Resource without created date")
        # Resource without created date should have a recent created date
        from django.utils import timezone

        self.assertGreater(
            resource2.created, timezone.now() - datetime.timedelta(hours=1)
        )

    def test_import_component_usages_creates_new_usages(self):
        """Test that importing component usages creates new usage objects."""
        # Create dependencies
        resource = marketplace_factories.ResourceFactory()
        component1 = marketplace_factories.OfferingComponentFactory(
            offering=resource.offering, type="cpu", name="CPU"
        )
        component2 = marketplace_factories.OfferingComponentFactory(
            offering=resource.offering, type="storage", name="Storage"
        )

        usages_data = [
            {
                "uuid": "dddddddd-eeee-ffff-aaaa-111111111111",
                "resource_uuid": resource.uuid.hex,
                "component_uuid": component1.uuid.hex,
                "usage": "100.50",
                "date": "2024-03-15T10:30:00Z",
                "billing_period": "2024-03-01",
                "missing_usage_policy": "zero",
                "description": "CPU usage for March",
            },
            {
                "uuid": "dddddddd-eeee-ffff-aaaa-222222222222",
                "resource_uuid": resource.uuid.hex,
                "component_uuid": component2.uuid.hex,
                "usage": "500.00",
                "date": "2024-03-15T10:30:00Z",
                "billing_period": "2024-03-01",
                # legacy dumps only carry the deprecated boolean
                "recurring": True,
                "description": "Storage usage for March",
            },
        ]

        data = {"component_usages": usages_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        # Verify usages created
        self.assertEqual(ComponentUsage.objects.count(), 2)

        usage1 = ComponentUsage.objects.get(uuid="dddddddd-eeee-ffff-aaaa-111111111111")
        self.assertEqual(usage1.resource.uuid, resource.uuid)
        self.assertEqual(usage1.component.uuid, component1.uuid)
        self.assertEqual(float(usage1.usage), 100.5)
        self.assertEqual(usage1.missing_usage_policy, "zero")
        self.assertEqual(usage1.description, "CPU usage for March")

        usage2 = ComponentUsage.objects.get(uuid="dddddddd-eeee-ffff-aaaa-222222222222")
        self.assertEqual(float(usage2.usage), 500.0)
        self.assertEqual(usage2.missing_usage_policy, "reuse")

    def test_import_invoices_creates_new_invoices(self):
        """Test that importing invoices creates new invoice objects."""
        # Create dependencies
        customer = structure_factories.CustomerFactory()

        invoices_data = [
            {
                "uuid": "eeeeeeee-ffff-aaaa-bbbb-111111111111",
                "customer_uuid": customer.uuid.hex,
                "month": 3,
                "year": 2024,
                "state": "created",
                "total_cost": "1000.50",
                "total_price": "1200.60",
                "tax_percent": "20.00",
                "invoice_date": "2024-03-31",
                "created": "2024-03-01",
            },
            {
                "uuid": "eeeeeeee-ffff-aaaa-bbbb-222222222222",
                "customer_uuid": customer.uuid.hex,
                "month": 4,
                "year": 2024,
                "state": "pending",
                "total_cost": "2000.00",
                "total_price": "2400.00",
                "tax_percent": "20.00",
                "invoice_date": None,
                "created": "2024-04-01",
            },
        ]

        data = {"invoices": invoices_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        # Verify invoices created
        self.assertEqual(Invoice.objects.count(), 2)

        invoice1 = Invoice.objects.get(uuid="eeeeeeee-ffff-aaaa-bbbb-111111111111")
        self.assertEqual(invoice1.customer.uuid, customer.uuid)
        self.assertEqual(invoice1.month, 3)
        self.assertEqual(invoice1.year, 2024)
        self.assertEqual(invoice1.state, "created")
        self.assertEqual(float(invoice1.total_cost), 1000.5)
        self.assertEqual(float(invoice1.total_price), 1200.6)
        self.assertEqual(float(invoice1.tax_percent), 20.0)
        self.assertIsNotNone(invoice1.invoice_date)

        invoice2 = Invoice.objects.get(uuid="eeeeeeee-ffff-aaaa-bbbb-222222222222")
        self.assertEqual(invoice2.month, 4)
        self.assertEqual(invoice2.state, "pending")

    def test_import_invoice_items_creates_new_items(self):
        """Test that importing invoice items creates new invoice item objects."""
        # Create dependencies
        customer = structure_factories.CustomerFactory()
        project = structure_factories.ProjectFactory(customer=customer)
        invoice = invoices_factories.InvoiceFactory(customer=customer)
        resource = marketplace_factories.ResourceFactory(project=project)

        invoice_items_data = [
            {
                "uuid": "ffffffff-aaaa-bbbb-cccc-111111111111",
                "invoice_uuid": invoice.uuid.hex,
                "resource_uuid": resource.uuid.hex,
                "project_uuid": project.uuid.hex,
                "name": "Test Invoice Item 1",
                "quantity": "10.50",
                "measured_unit": "hours",
                "unit": "hour",
                "unit_price": "25.00",
                "article_code": "ITEM-001",
                "start": "2024-03-01T00:00:00Z",
                "end": "2024-03-31T23:59:59Z",
            },
            {
                "uuid": "ffffffff-aaaa-bbbb-cccc-222222222222",
                "invoice_uuid": invoice.uuid.hex,
                "resource_uuid": None,
                "project_uuid": None,
                "name": "Test Invoice Item 2",
                "quantity": "5.00",
                "measured_unit": "GB",
                "unit_price": "10.00",
                "article_code": "ITEM-002",
                "start": "2024-03-01T00:00:00Z",
                "end": "2024-03-31T23:59:59Z",
            },
        ]

        data = {"invoice_items": invoice_items_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        # Verify invoice items created
        self.assertEqual(InvoiceItem.objects.count(), 2)

        item1 = InvoiceItem.objects.get(uuid="ffffffff-aaaa-bbbb-cccc-111111111111")
        self.assertEqual(item1.invoice.uuid, invoice.uuid)
        self.assertEqual(present(item1.resource).uuid, resource.uuid)
        self.assertEqual(present(item1.project).uuid, project.uuid)
        self.assertEqual(item1.name, "Test Invoice Item 1")
        self.assertEqual(float(item1.quantity), 10.5)
        self.assertEqual(item1.measured_unit, "hours")
        self.assertEqual(item1.unit, "hour")
        self.assertEqual(float(item1.unit_price), 25.0)
        self.assertEqual(item1.article_code, "ITEM-001")
        self.assertIsNotNone(item1.start)
        self.assertIsNotNone(item1.end)

        item2 = InvoiceItem.objects.get(uuid="ffffffff-aaaa-bbbb-cccc-222222222222")
        self.assertEqual(item2.name, "Test Invoice Item 2")
        self.assertIsNone(item2.resource)
        self.assertIsNone(item2.project)

    def test_import_invoice_items_links_the_plan_component_billing_would(self):
        # A preset cannot name a plan component by id; each line carries its
        # resource and component type, which is how billing picks it.
        customer = structure_factories.CustomerFactory()
        project = structure_factories.ProjectFactory(customer=customer)
        invoice = invoices_factories.InvoiceFactory(customer=customer)
        offering = marketplace_factories.OfferingFactory()
        component = marketplace_factories.OfferingComponentFactory(
            offering=offering, type="gpu"
        )
        plan = marketplace_factories.PlanFactory(offering=offering)
        old_plan = marketplace_factories.PlanFactory(offering=offering)
        plan_component = marketplace_factories.PlanComponentFactory(
            plan=plan, component=component
        )
        old_plan_component = marketplace_factories.PlanComponentFactory(
            plan=old_plan, component=component
        )
        resource = marketplace_factories.ResourceFactory(
            project=project, offering=offering, plan=plan
        )

        def item(uuid_suffix, **extra):
            details = {"offering_component_type": "gpu", **extra.pop("details", {})}
            return {
                "uuid": f"ffffffff-aaaa-bbbb-cccc-{uuid_suffix}",
                "invoice_uuid": invoice.uuid.hex,
                "resource_uuid": resource.uuid.hex,
                "project_uuid": project.uuid.hex,
                "name": "GPU",
                "quantity": "1",
                "unit_price": "10.00",
                "details": details,
                **extra,
            }

        credit = invoices_factories.CustomerCreditFactory(customer=customer)
        self._create_test_json(
            {
                "invoice_items": [
                    item("000000000001"),
                    item("000000000002", details={"plan_uuid": old_plan.uuid.hex}),
                    item("000000000003", credit_uuid=credit.uuid.hex),
                    item("000000000004", details={"offering_component_type": "ram"}),
                ]
            }
        )

        self._call_import_command("-i", self.test_file_path)

        def linked(suffix):
            return InvoiceItem.objects.get(
                uuid=f"ffffffff-aaaa-bbbb-cccc-{suffix}"
            ).plan_component

        self.assertEqual(linked("000000000001"), plan_component)
        # A line billed under an earlier plan names it.
        self.assertEqual(linked("000000000002"), old_plan_component)
        # Credit compensation never carries one.
        self.assertIsNone(linked("000000000003"))
        # Nothing to link when the plan has no such component.
        self.assertIsNone(linked("000000000004"))

    def test_import_orders_creates_new_orders(self):
        """Test that importing orders creates new order objects."""
        customer = structure_factories.CustomerFactory()
        project = structure_factories.ProjectFactory(customer=customer)
        offering = marketplace_factories.OfferingFactory()
        plan = marketplace_factories.PlanFactory(offering=offering)
        old_plan = marketplace_factories.PlanFactory(offering=offering)
        resource = marketplace_factories.ResourceFactory(
            offering=offering, project=project, plan=plan
        )
        created_by = structure_factories.UserFactory()
        consumer_reviewer = structure_factories.UserFactory()
        provider_reviewer = structure_factories.UserFactory()

        orders_data = [
            {
                "uuid": "11111111-2222-3333-4444-555555555555",
                "type": 1,  # CREATE
                "state": 3,  # DONE
                "project_uuid": project.uuid.hex,
                "resource_uuid": resource.uuid.hex,
                "offering_uuid": offering.uuid.hex,
                "plan_uuid": plan.uuid.hex,
                "created_by_uuid": created_by.uuid.hex,
                "old_plan_uuid": old_plan.uuid.hex,
                "consumer_reviewed_by_uuid": consumer_reviewer.uuid.hex,
                "provider_reviewed_by_uuid": provider_reviewer.uuid.hex,
                "consumer_reviewed_at": "2024-01-15T10:30:00",
                "provider_reviewed_at": "2024-01-15T11:00:00",
                "output": "Order completed successfully",
                "callback_url": "https://example.com/callback",
                "termination_comment": "User requested",
                "request_comment": "Please create resource",
                "attributes": {"key": "value"},
                "limits": {"cpu": 4, "ram": 8192},
                "cost": "100.50",
            },
            {
                "uuid": "22222222-3333-4444-5555-666666666666",
                "type": 2,  # UPDATE
                "state": 1,  # PENDING_CONSUMER
                "project_uuid": project.uuid.hex,
                "resource_uuid": resource.uuid.hex,
                "offering_uuid": offering.uuid.hex,
                "plan_uuid": None,
                "created_by_uuid": created_by.uuid.hex,
                "old_plan_uuid": None,
                "consumer_reviewed_by_uuid": None,
                "provider_reviewed_by_uuid": None,
                "consumer_reviewed_at": None,
                "provider_reviewed_at": None,
                "output": "",
                "callback_url": "",
                "termination_comment": "",
                "request_comment": "",
                "attributes": {},
                "limits": {},
                "cost": None,
            },
        ]

        data = {"orders": orders_data}
        self._create_test_json(data)
        self._call_import_command("-i", self.test_file_path)

        # Verify orders created
        self.assertEqual(Order.objects.count(), 2)

        # Verify order1 with all fields
        order1 = Order.objects.get(uuid="11111111-2222-3333-4444-555555555555")
        self.assertEqual(order1.type, 1)
        self.assertEqual(order1.state, 3)
        self.assertEqual(order1.project.uuid, project.uuid)
        self.assertEqual(order1.resource.uuid, resource.uuid)
        self.assertEqual(order1.offering.uuid, offering.uuid)
        self.assertEqual(present(order1.plan).uuid, plan.uuid)
        self.assertEqual(present(order1.created_by).uuid, created_by.uuid)
        self.assertEqual(present(order1.old_plan).uuid, old_plan.uuid)
        self.assertEqual(
            present(order1.consumer_reviewed_by).uuid, consumer_reviewer.uuid
        )
        self.assertEqual(
            present(order1.provider_reviewed_by).uuid, provider_reviewer.uuid
        )
        self.assertIsNotNone(order1.consumer_reviewed_at)
        self.assertIsNotNone(order1.provider_reviewed_at)
        self.assertEqual(order1.output, "Order completed successfully")
        self.assertEqual(order1.callback_url, "https://example.com/callback")
        self.assertEqual(order1.termination_comment, "User requested")
        self.assertEqual(order1.request_comment, "Please create resource")
        self.assertEqual(order1.attributes, {"key": "value"})
        self.assertEqual(order1.limits, {"cpu": 4, "ram": 8192})
        self.assertEqual(float(present(order1.cost)), 100.5)

        # Verify order2 with null optional fields
        order2 = Order.objects.get(uuid="22222222-3333-4444-5555-666666666666")
        self.assertEqual(order2.type, 2)
        self.assertEqual(order2.state, 1)
        self.assertEqual(order2.offering.uuid, offering.uuid)
        self.assertIsNone(order2.plan)
        self.assertIsNone(order2.old_plan)
        self.assertIsNone(order2.consumer_reviewed_by)
        self.assertIsNone(order2.provider_reviewed_by)
        self.assertIsNone(order2.consumer_reviewed_at)
        self.assertIsNone(order2.provider_reviewed_at)
        self.assertEqual(order2.attributes, {})
        self.assertEqual(order2.limits, {})
        self.assertIsNone(order2.cost)

    def test_skip_side_effects_flag(self):
        """Test that --skip-rabbitmq-messages flag shows warning message."""
        users_data = [
            {
                "uuid": "11111111-1111-1111-1111-111111111111",
                "username": "testuser1",
                "email": "test1@example.com",
                "first_name": "Test",
                "last_name": "User",
                "is_active": True,
            }
        ]

        data = {"users": users_data}
        self._create_test_json(data)

        output = self._call_import_command(
            "-i", self.test_file_path, "--skip-rabbitmq-messages"
        )

        # Verify warning message is shown
        self.assertIn(
            "IMPORT MODE - Billing and RabbitMQ messages will be disabled during import",
            output,
        )

        # Verify user was still created
        self.assertEqual(User.objects.count(), 1)
        user = User.objects.get(uuid="11111111-1111-1111-1111-111111111111")
        self.assertEqual(user.username, "testuser1")

    def test_skip_rabbitmq_context_manager_functionality(self):
        """Test that the skip_side_effects context manager works correctly."""
        from waldur_core.core.middleware import (
            get_skip_side_effects,
            skip_side_effects,
        )

        # Test that the middleware function works correctly
        self.assertFalse(get_skip_side_effects())

        with skip_side_effects():
            self.assertTrue(get_skip_side_effects())

        self.assertFalse(get_skip_side_effects())

        # Test nested context managers
        self.assertFalse(get_skip_side_effects())
        with skip_side_effects():
            self.assertTrue(get_skip_side_effects())
            with skip_side_effects():
                self.assertTrue(get_skip_side_effects())
            self.assertTrue(get_skip_side_effects())
        self.assertFalse(get_skip_side_effects())

    def test_user_activation_sync_after_import(self):
        """Test that user activation status is synced after import."""
        from waldur_core.configuration.testing import override_config

        # Create test data with minimal structure
        users_data = [
            {
                "uuid": "11111111-1111-1111-1111-111111111111",
                "username": "inactive_user",
                "email": "inactive@example.com",
                "is_active": True,
                "first_name": "Inactive",
                "last_name": "User",
                "date_joined": "2023-01-01T00:00:00Z",
                "civil_number": "12345678901",
            }
        ]

        test_data = {"users": users_data}
        self._create_test_json(test_data)

        with override_config(DEACTIVATE_USER_IF_NO_ROLES=True):
            output = self._call_import_command(input=self.test_file_path)

            # Check that user sync was performed
            self.assertIn("Syncing user activation status", output)

    def test_skip_user_sync_flag(self):
        """Test that --skip-user-sync flag prevents user sync after import."""
        users_data = [
            {
                "uuid": "22222222-2222-2222-2222-222222222222",
                "username": "test_user",
                "email": "test@example.com",
                "is_active": True,
                "first_name": "Test",
                "last_name": "User",
                "date_joined": "2023-01-01T00:00:00Z",
            }
        ]

        test_data = {"users": users_data}
        self._create_test_json(test_data)

        output = self._call_import_command(
            input=self.test_file_path, skip_user_sync=True
        )

        # Check that user sync was skipped
        self.assertIn("Skipping user activation status sync", output)
        self.assertNotIn("Syncing user activation status", output)

    def test_import_preserves_deactivation_reason(self):
        """Test that deactivation_reason is imported for both new and updated users."""
        users_data = [
            {
                "uuid": "33333333-3333-3333-3333-333333333333",
                "username": "deactivated_user",
                "email": "deactivated@example.com",
                "is_active": False,
                "deactivation_reason": "All roles were revoked",
                "first_name": "Deactivated",
                "last_name": "User",
                "date_joined": "2023-01-01T00:00:00Z",
            }
        ]

        test_data = {"users": users_data}
        self._create_test_json(test_data)

        self._call_import_command(input=self.test_file_path, skip_user_sync=True)

        user = User.all_objects.get(uuid="33333333-3333-3333-3333-333333333333")
        self.assertFalse(user.is_active)
        self.assertEqual(user.deactivation_reason, "All roles were revoked")

    def test_import_update_preserves_deactivation_reason(self):
        """Test that deactivation_reason is updated on existing users."""
        from waldur_core.structure.tests import factories as structure_factories

        existing = structure_factories.UserFactory(
            is_active=True,
            deactivation_reason="",
        )
        users_data = [
            {
                "uuid": str(existing.uuid),
                "username": existing.username,
                "email": existing.email,
                "is_active": False,
                "deactivation_reason": "Manually deactivated by admin",
                "date_joined": "2023-01-01T00:00:00Z",
            }
        ]

        test_data = {"users": users_data}
        self._create_test_json(test_data)

        self._call_import_command(
            input=self.test_file_path, update=True, skip_user_sync=True
        )

        existing.refresh_from_db()
        self.assertFalse(existing.is_active)
        self.assertEqual(existing.deactivation_reason, "Manually deactivated by admin")

    def test_cleanup_structure_skip_side_effects_flag(self):
        """Test that cleanup_structure accepts --skip-rabbitmq-messages flag."""

        output = StringIO()
        try:
            # Use dry-run to avoid actually deleting data
            call_command(
                "cleanup_structure",
                "--dry-run",
                "--skip-rabbitmq-messages",
                stdout=output,
            )
            output_text = output.getvalue()

            # Verify warning messages are shown
            self.assertIn("DRY RUN MODE - No changes will be made", output_text)
            self.assertIn(
                "SKIP RABBITMQ MODE - No RabbitMQ messages will be sent", output_text
            )
            self.assertIn(
                "WARNING: This will delete ALL data from the database!", output_text
            )

        except Exception as e:
            # The command might fail due to missing data, but it should not fail due to invalid arguments
            self.assertNotIn("invalid", str(e).lower())
            self.assertNotIn("argument", str(e).lower())

    # Credit Cleanup Tests

    def test_cleanup_structure_deletes_credits(self):
        """Test that cleanup_structure deletes customer and project credits."""

        # Create test data
        customer = structure_factories.CustomerFactory()
        project = structure_factories.ProjectFactory(customer=customer)
        invoices_factories.CustomerCreditFactory(customer=customer, value=1000)
        invoices_factories.ProjectCreditFactory(project=project, value=100)

        # Verify credits exist
        self.assertEqual(CustomerCredit.objects.count(), 1)
        self.assertEqual(ProjectCredit.objects.count(), 1)

        # Run cleanup in dry-run mode first
        output = StringIO()
        call_command("cleanup_structure", "--dry-run", stdout=output)
        output_text = output.getvalue()

        # Verify credits are targeted for deletion in dry-run
        self.assertIn("customer credits", output_text.lower())
        self.assertIn("project credits", output_text.lower())

        # Credits should still exist after dry-run
        self.assertEqual(CustomerCredit.objects.count(), 1)
        self.assertEqual(ProjectCredit.objects.count(), 1)

        # Now run actual cleanup
        output = StringIO()
        call_command("cleanup_structure", stdout=output)
        final_output = output.getvalue()

        # Verify credits were deleted
        self.assertEqual(CustomerCredit.objects.count(), 0)
        self.assertEqual(ProjectCredit.objects.count(), 0)

        # Verify output shows successful deletion
        self.assertIn("Deleting customer credits", final_output)
        self.assertIn("Deleting project credits", final_output)

    def test_cleanup_structure_credits_deletion_order(self):
        """Test that credits are deleted in the correct order (before customers/projects)."""

        # Create test data
        customer = structure_factories.CustomerFactory()
        project = structure_factories.ProjectFactory(customer=customer)
        invoices_factories.CustomerCreditFactory(customer=customer, value=1000)
        invoices_factories.ProjectCreditFactory(project=project, value=100)

        # Run cleanup and capture output
        output = StringIO()
        call_command("cleanup_structure", stdout=output)
        output_text = output.getvalue()

        # Verify deletion order: credits should be deleted before customers/projects
        customer_credits_pos = output_text.find("Deleting customer credits")
        project_credits_pos = output_text.find("Deleting project credits")
        customers_pos = output_text.find("Deleting customers")
        projects_pos = output_text.find("Deleting projects")

        # Credits should be deleted before their parent objects
        self.assertNotEqual(
            customer_credits_pos, -1, "Customer credits deletion not found"
        )
        self.assertNotEqual(
            project_credits_pos, -1, "Project credits deletion not found"
        )
        self.assertNotEqual(customers_pos, -1, "Customers deletion not found")
        self.assertNotEqual(projects_pos, -1, "Projects deletion not found")

        # Verify order
        self.assertLess(
            project_credits_pos,
            projects_pos,
            "Project credits should be deleted before projects",
        )
        self.assertLess(
            customer_credits_pos,
            customers_pos,
            "Customer credits should be deleted before customers",
        )

    def test_cleanup_structure_credits_with_empty_database(self):
        """Test that cleanup handles empty credit collections gracefully."""

        # Ensure no credits exist
        CustomerCredit.objects.all().delete()
        ProjectCredit.objects.all().delete()

        # Run cleanup
        output = StringIO()
        call_command("cleanup_structure", stdout=output)
        output_text = output.getvalue()

        # Should handle empty collections without error
        self.assertIn("Deleting customer credits", output_text)
        self.assertIn("Deleting project credits", output_text)
        # Should not show any errors
        self.assertNotIn("Error", output_text)
        self.assertNotIn("Failed", output_text)

    def test_cleanup_structure_credits_statistics(self):
        """Test that cleanup shows correct statistics for credit deletion."""

        # Create test data - multiple credits
        customer1 = structure_factories.CustomerFactory()
        customer2 = structure_factories.CustomerFactory()
        project1 = structure_factories.ProjectFactory(customer=customer1)
        project2 = structure_factories.ProjectFactory(customer=customer2)

        invoices_factories.CustomerCreditFactory(customer=customer1)
        invoices_factories.CustomerCreditFactory(customer=customer2)
        invoices_factories.ProjectCreditFactory(project=project1)
        invoices_factories.ProjectCreditFactory(project=project2)

        # Verify initial counts
        self.assertEqual(CustomerCredit.objects.count(), 2)
        self.assertEqual(ProjectCredit.objects.count(), 2)

        # Run cleanup
        output = StringIO()
        call_command("cleanup_structure", stdout=output)
        output_text = output.getvalue()

        # Verify statistics show correct counts
        # The output should show deletion statistics for credits
        self.assertIn("Customer Credits", output_text)
        self.assertIn("Project Credits", output_text)

        # Verify all credits were deleted
        self.assertEqual(CustomerCredit.objects.count(), 0)
        self.assertEqual(ProjectCredit.objects.count(), 0)

    def test_offering_compliance_checklist_imported_in_same_file(self):
        """An offering's checklist is linked although checklists import after offerings."""
        customer = structure_factories.CustomerFactory()
        category = marketplace_factories.CategoryFactory()
        user = structure_factories.UserFactory()
        data = {
            "offerings": [
                {
                    "uuid": "dddddddd-dddd-dddd-dddd-dddddddddddd",
                    "name": "GPU offering",
                    "type": "Marketplace.Basic",
                    "customer_uuid": str(customer.uuid),
                    "category_uuid": str(category.uuid),
                    "compliance_checklist_uuid": "22222222-2222-2222-2222-222222222222",
                }
            ],
            "checklists": [
                {
                    "uuid": "22222222-2222-2222-2222-222222222222",
                    "name": "Eligibility",
                    "checklist_type": "offering_compliance",
                }
            ],
            "offering_users": [
                {
                    "uuid": "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee",
                    "offering_uuid": "dddddddd-dddd-dddd-dddd-dddddddddddd",
                    "user_uuid": str(user.uuid),
                    "state": 4,
                }
            ],
        }
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        offering = Offering.objects.get(uuid="dddddddd-dddd-dddd-dddd-dddddddddddd")
        self.assertEqual(
            str(offering.compliance_checklist.uuid.hex),
            "22222222222222222222222222222222",
        )
        offering_user = OfferingUser.objects.get(offering=offering, user=user)
        self.assertTrue(
            ChecklistCompletion.objects.filter(
                scope_content_type=ContentType.objects.get_for_model(OfferingUser),
                scope_object_id=offering_user.id,
                checklist=offering.compliance_checklist,
            ).exists()
        )

    def test_constance_import_drops_cached_public_settings(self):
        cache.set("API_CONFIGURATION", {"SITE_NAME": "Old"}, None)
        self._create_test_json({"constance_settings": {"SITE_NAME": "New"}})

        self._call_import_command("-i", self.test_file_path)

        self.assertIsNone(cache.get("API_CONFIGURATION"))

    def test_checklist_basic_import_functionality(self):
        """Test that checklist categories and checklists can be imported."""
        from waldur_core.checklist.models import (
            Checklist,
        )

        # Test data for import (minimal test)
        test_data = {
            "checklist_categories": [
                {
                    "uuid": "11111111-1111-1111-1111-111111111111",
                    "name": "Test Category",
                    "description": "Test category description",
                }
            ],
            "checklists": [
                {
                    "uuid": "22222222-2222-2222-2222-222222222222",
                    "name": "Test Checklist",
                    "description": "Test checklist description",
                    "category_uuid": "11111111-1111-1111-1111-111111111111",
                    "checklist_type": "project_compliance",
                    "created": "2024-01-01T00:00:00Z",
                    "modified": "2024-01-01T00:00:00Z",
                }
            ],
            "questions": [
                {
                    "uuid": "33333333-3333-3333-3333-333333333333",
                    "checklist_uuid": "22222222-2222-2222-2222-222222222222",
                    "description": "Test question?",
                    "order": 1,
                    "required": True,
                    "question_type": "boolean",
                    "min_value": None,
                    "max_value": None,
                    "min_length": None,
                    "max_length": None,
                    "possible_values": [],
                    "dependency_logic_operator": "and",
                    "requires_review": False,
                    "review_trigger_values": [],
                    "max_files": None,
                }
            ],
        }

        self._create_test_json(test_data)

        # Import the data
        self._call_import_command("-i", self.test_file_path)

        # Verify checklist objects were created
        self.assertEqual(Checklist.objects.count(), 1)

        # Verify the imported data
        imported_checklist = Checklist.objects.get(
            uuid="22222222-2222-2222-2222-222222222222"
        )
        self.assertEqual(imported_checklist.name, "Test Checklist")
        self.assertEqual(imported_checklist.checklist_type, "project_compliance")

    def _call_with_own_form(self):
        call = proposal_factories.CallFactory()
        form = checklist_factories.ChecklistFactory(organization=call.manager.customer)
        CallOwnedForm.objects.create(call=call, checklist=form)
        return call, form

    def test_call_owned_form_survives_export_and_import(self):
        call, form = self._call_with_own_form()
        export_path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", export_path, stdout=StringIO())
        CallOwnedForm.objects.all().delete()
        Checklist.objects.filter(pk=form.pk).update(organization=None)

        self._call_import_command("-i", export_path, "--update")

        form.refresh_from_db()
        self.assertEqual(form.organization, call.manager.customer)
        self.assertEqual(form.call_ownership.call, call)

    def test_call_does_not_own_a_form_of_another_organization(self):
        call = proposal_factories.CallFactory()
        form = checklist_factories.ChecklistFactory(
            organization=structure_factories.CustomerFactory()
        )
        self._create_test_json(
            {
                "call_owned_forms": [
                    {"call_uuid": call.uuid.hex, "checklist_uuid": form.uuid.hex}
                ]
            }
        )

        output = self._call_import_command("-i", self.test_file_path)

        self.assertIn("is not of the organization of call", output)
        self.assertFalse(CallOwnedForm.objects.exists())

    def test_checklist_without_organization_key_keeps_its_organization(self):
        customer = structure_factories.CustomerFactory()
        form = checklist_factories.ChecklistFactory(organization=customer)
        self._create_test_json(
            {"checklists": [{"uuid": form.uuid.hex, "name": "Renamed"}]}
        )

        self._call_import_command("-i", self.test_file_path, "--update")

        form.refresh_from_db()
        self.assertEqual(form.name, "Renamed")
        self.assertEqual(form.organization, customer)

    def test_enhanced_user_fields_import_export(self):
        """Test that additional user fields including token_lifetime, details, and notifications_enabled are properly exported and imported."""

        # Test data with enhanced user fields
        test_data = {
            "users": [
                {
                    "uuid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                    "username": "enhanced_user",
                    "email": "enhanced@example.com",
                    "first_name": "Enhanced",
                    "last_name": "User",
                    "is_active": True,
                    "is_staff": False,
                    "is_support": True,
                    "token_lifetime": 3600,
                    "details": {"department": "engineering", "level": "senior"},
                    "notifications_enabled": False,
                    "is_identity_manager": True,
                    "registration_method": "saml2",
                    "identity_source": "company-idp",
                    "preferred_language": "en",
                    "backend_id": "backend-123",
                    "affiliations": ["staff", "developer"],
                    "agreement_date": "2024-01-15T10:00:00Z",
                    "birth_date": "1990-05-15",
                    "native_name": "Enhanced Native",
                    "phone_number": "+1234567890",
                    "organization": "Test Corp",
                    "job_title": "Senior Developer",
                    "description": "Test user description",
                }
            ]
        }

        self._create_test_json(test_data)

        # Import the data
        self._call_import_command("-i", self.test_file_path)

        # Verify user was created with all fields
        self.assertEqual(User.objects.filter(username="enhanced_user").count(), 1)

        imported_user = User.objects.get(uuid="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")

        # Verify basic fields
        self.assertEqual(imported_user.username, "enhanced_user")
        self.assertEqual(imported_user.email, "enhanced@example.com")
        self.assertEqual(imported_user.first_name, "Enhanced")
        self.assertEqual(imported_user.last_name, "User")
        self.assertTrue(imported_user.is_active)
        self.assertFalse(imported_user.is_staff)
        self.assertTrue(imported_user.is_support)

        # Verify enhanced fields
        self.assertEqual(imported_user.token_lifetime, 3600)
        self.assertEqual(
            imported_user.details, {"department": "engineering", "level": "senior"}
        )
        self.assertFalse(imported_user.notifications_enabled)
        self.assertTrue(imported_user.is_identity_manager)
        self.assertEqual(imported_user.registration_method, "saml2")
        self.assertEqual(imported_user.identity_source, "company-idp")
        self.assertEqual(imported_user.preferred_language, "en")
        self.assertEqual(imported_user.backend_id, "backend-123")
        self.assertEqual(imported_user.affiliations, ["staff", "developer"])
        self.assertEqual(imported_user.native_name, "Enhanced Native")
        self.assertEqual(imported_user.phone_number, "+1234567890")
        self.assertEqual(imported_user.organization, "Test Corp")
        self.assertEqual(imported_user.job_title, "Senior Developer")
        self.assertEqual(imported_user.description, "Test user description")

        # Verify date fields
        self.assertIsNotNone(imported_user.agreement_date)
        self.assertEqual(imported_user.birth_date.year, 1990)
        self.assertEqual(imported_user.birth_date.month, 5)
        self.assertEqual(imported_user.birth_date.day, 15)

    def test_enhanced_offering_fields_import_export(self):
        """Test that additional offering fields including backend_id, vendor details, and compliance features are properly exported and imported."""
        from waldur_mastermind.marketplace.tests import (
            factories as marketplace_factories,
        )

        # Create prerequisites
        customer = structure_factories.CustomerFactory()
        category = marketplace_factories.CategoryFactory()
        project = structure_factories.ProjectFactory(customer=customer)

        # Test data with enhanced offering fields
        test_data = {
            "customers": [
                {
                    "uuid": str(customer.uuid),
                    "name": customer.name,
                }
            ],
            "categories": [
                {
                    "uuid": str(category.uuid),
                    "title": category.title,
                    "description": category.description,
                    "backend_id": "test-backend",
                }
            ],
            "projects": [
                {
                    "uuid": str(project.uuid),
                    "name": project.name,
                    "description": project.description,
                    "customer_uuid": str(customer.uuid),
                }
            ],
            "offerings": [
                {
                    "uuid": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                    "name": "Enhanced Offering",
                    "description": "Basic description",
                    "type": "Packages.Template",
                    "state": 2,
                    "customer_uuid": str(customer.uuid),
                    "category_uuid": str(category.uuid),
                    "project_uuid": str(project.uuid),
                    "shared": True,
                    "billable": True,
                    "attributes": {"attr1": "value1"},
                    "options": {"opt1": "val1"},
                    "resource_options": {"res_opt1": "res_val1"},
                    "plugin_options": {"plugin_opt1": "plugin_val1"},
                    "slug": "enhanced-offering",
                    # Enhanced fields
                    "backend_id": "backend-offering-123",
                    "full_description": "This is a comprehensive full description of the offering with detailed information about its capabilities and usage.",
                    "vendor_details": "Vendor: Test Corp, Support: 24/7, Contact: support@testcorp.com",
                    "getting_started": "Step 1: Register\nStep 2: Configure\nStep 3: Deploy",
                    "integration_guide": "Integration requires API key configuration and webhook setup.",
                    "privacy_policy_link": "https://testcorp.com/privacy",
                    "access_url": "https://testcorp.com/offering-access",
                    "country": "EE",
                    "paused_reason": "Maintenance scheduled",
                    "secret_options": {
                        "api_key": "secret-key-123",
                        "webhook_secret": "webhook-secret-456",
                    },
                    "support_per_user_consumption_limitation": True,
                }
            ],
        }

        self._create_test_json(test_data)

        # Import the data
        self._call_import_command("-i", self.test_file_path)

        # Verify offering was created with all fields
        from waldur_mastermind.marketplace.models import Offering

        self.assertEqual(Offering.objects.filter(name="Enhanced Offering").count(), 1)

        imported_offering = Offering.objects.get(
            uuid="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        )

        # Verify basic fields
        self.assertEqual(imported_offering.name, "Enhanced Offering")
        self.assertEqual(imported_offering.description, "Basic description")
        self.assertEqual(imported_offering.type, "Packages.Template")
        self.assertEqual(imported_offering.state, 2)
        self.assertTrue(imported_offering.shared)
        self.assertTrue(imported_offering.billable)
        self.assertEqual(imported_offering.customer, customer)
        self.assertEqual(imported_offering.category, category)
        self.assertEqual(imported_offering.project, project)

        # Verify enhanced fields
        self.assertEqual(imported_offering.backend_id, "backend-offering-123")
        self.assertIn(
            "comprehensive full description", imported_offering.full_description
        )
        self.assertIn("Vendor: Test Corp", imported_offering.vendor_details)
        self.assertIn("Step 1: Register", imported_offering.getting_started)
        self.assertIn("API key configuration", imported_offering.integration_guide)
        self.assertEqual(
            imported_offering.privacy_policy_link, "https://testcorp.com/privacy"
        )
        self.assertEqual(
            imported_offering.access_url, "https://testcorp.com/offering-access"
        )
        self.assertEqual(imported_offering.country, "EE")
        self.assertEqual(imported_offering.paused_reason, "Maintenance scheduled")
        self.assertEqual(
            imported_offering.secret_options,
            {"api_key": "secret-key-123", "webhook_secret": "webhook-secret-456"},
        )
        self.assertTrue(imported_offering.support_per_user_consumption_limitation)

        # Verify JSON fields
        self.assertEqual(imported_offering.attributes, {"attr1": "value1"})
        self.assertEqual(imported_offering.options, {"opt1": "val1"})
        self.assertEqual(imported_offering.resource_options, {"res_opt1": "res_val1"})
        self.assertEqual(
            imported_offering.plugin_options, {"plugin_opt1": "plugin_val1"}
        )

    def test_transaction_isolation_prevents_cascading_failures(self):
        """Test that failed imports don't prevent subsequent imports from working."""
        # Create some valid customers
        customer1 = structure_factories.CustomerFactory()
        customer2 = structure_factories.CustomerFactory()

        # Create data with an invoice and an offering user whose references do not
        # resolve, so both rows fail while the customers around them still import.
        # Their own uuids are well formed on purpose: a malformed identity uuid is
        # rejected up front by _validate_uuids and would abort the whole run.
        failing_invoice_uuid = "aaaaaaaaaaaa4aaaaaaaaaaaaaaaaaa1"
        failing_offering_user_uuid = "aaaaaaaaaaaa4aaaaaaaaaaaaaaaaaa2"
        data = {
            "invoices": [
                {
                    "uuid": failing_invoice_uuid,
                    "customer_uuid": "nonexistent-customer-uuid",  # This will fail
                    "month": 1,
                    "year": 2024,
                    "total_cost": 100.0,
                }
            ],
            "offering_users": [
                {
                    "uuid": failing_offering_user_uuid,
                    "offering_uuid": "nonexistent-offering-uuid",  # This will also fail
                    "user_uuid": "nonexistent-user-uuid",
                    "username": "testuser",
                }
            ],
            "customers": [
                {
                    "uuid": customer1.uuid.hex,
                    "name": "Updated Customer 1",
                    "abbreviation": "UC1",
                    "contact_details": "test@updated.com",
                },
                {
                    "uuid": customer2.uuid.hex,
                    "name": "Updated Customer 2",
                    "abbreviation": "UC2",
                    "contact_details": "test2@updated.com",
                },
            ],
        }

        self._create_test_json(data)
        output = self._call_import_command("-i", self.test_file_path, "--update")

        # Verify that despite invoice and offering user import failures,
        # customers were still processed successfully
        customer1.refresh_from_db()
        customer2.refresh_from_db()
        self.assertEqual(customer1.name, "Updated Customer 1")
        self.assertEqual(customer2.name, "Updated Customer 2")

        # Verify error messages are shown for failed individual objects
        self.assertIn(
            f"Skipping invoice {failing_invoice_uuid}: "
            "customer nonexistent-customer-uuid not found",
            output,
        )
        self.assertIn(
            f"Skipping offering user {failing_offering_user_uuid}: "
            "offering nonexistent-offering-uuid not found",
            output,
        )

        # Verify that error counts are tracked correctly
        self.assertIn(
            "Errors: 1", output
        )  # Both invoice and offering user sections should show 1 error each

    def test_user_token_lifetime_none_handling(self):
        """Test that explicit None values for token_lifetime are properly set to None."""
        # Create a user with an existing token_lifetime setting
        existing_user = structure_factories.UserFactory(
            email="existing@example.com",
            username="existing_user",
        )
        # Set token_lifetime explicitly after creation to ensure it's set
        existing_user.token_lifetime = 7200  # 2 hours
        existing_user.save()

        # Verify it was set correctly
        existing_user.refresh_from_db()
        self.assertEqual(existing_user.token_lifetime, 7200)

        # Test data with token_lifetime as None (explicit null value should be set)
        test_data = {
            "users": [
                {
                    "uuid": str(existing_user.uuid),
                    "email": "existing@example.com",
                    "username": "existing_user",
                    "first_name": "Test",
                    "last_name": "User",
                    "token_lifetime": None,  # This should set token_lifetime to None
                }
            ]
        }

        self._create_test_json(test_data)
        self._call_import_command("-i", self.test_file_path, "--update")

        # Verify the token_lifetime was set to None
        existing_user.refresh_from_db()
        self.assertEqual(existing_user.token_lifetime, None)

        # Test data without token_lifetime key (simulating export without this field)
        test_data_no_key = {
            "users": [
                {
                    "uuid": str(existing_user.uuid),
                    "email": "existing@example.com",
                    "username": "existing_user",
                    "first_name": "Test",
                    "last_name": "User",
                    # token_lifetime key is missing entirely
                }
            ]
        }

        self._create_test_json(test_data_no_key)
        self._call_import_command("-i", self.test_file_path, "--update")

        # Verify the existing token_lifetime was preserved (None from previous import)
        existing_user.refresh_from_db()
        self.assertEqual(existing_user.token_lifetime, None)

    def test_user_token_lifetime_valid_value_handling(self):
        """Test that valid token_lifetime values are properly imported."""
        existing_user = structure_factories.UserFactory(
            email="existing@example.com",
            username="existing_user",
            token_lifetime=3600,  # 1 hour
        )

        # Test data with a new valid token_lifetime value
        test_data = {
            "users": [
                {
                    "uuid": str(existing_user.uuid),
                    "email": "existing@example.com",
                    "username": "existing_user",
                    "first_name": "Test",
                    "last_name": "User",
                    "token_lifetime": 10800,  # 3 hours
                }
            ]
        }

        self._create_test_json(test_data)
        self._call_import_command("-i", self.test_file_path, "--update")

        # Verify the token_lifetime was updated to the new value
        existing_user.refresh_from_db()
        self.assertEqual(existing_user.token_lifetime, 10800)

    def test_import_new_user_preserves_token_lifetime(self):
        """Test that creating a new user via import preserves the imported token_lifetime value."""
        new_user_uuid = "550e8400-e29b-41d4-a716-446655440111"

        # Test data with explicit token_lifetime value
        test_data = {
            "users": [
                {
                    "uuid": new_user_uuid,
                    "email": "newuser@example.com",
                    "username": "new_user_with_token",
                    "first_name": "New",
                    "last_name": "User",
                    "token_lifetime": 7200,  # 2 hours - should be preserved, not overwritten by default
                }
            ]
        }

        self._create_test_json(test_data)
        self._call_import_command("-i", self.test_file_path)

        # Verify the new user was created with the correct token_lifetime
        from waldur_core.core.models import User

        new_user = User.all_objects.filter(uuid=new_user_uuid).first()
        assert new_user is not None
        self.assertEqual(new_user.token_lifetime, 7200)

    def test_import_new_user_preserves_none_token_lifetime(self):
        """Test that creating a new user via import preserves token_lifetime=None (unlimited)."""
        new_user_uuid = "550e8400-e29b-41d4-a716-446655440222"

        # Test data with token_lifetime explicitly set to None (unlimited)
        test_data = {
            "users": [
                {
                    "uuid": new_user_uuid,
                    "email": "unlimiteduser@example.com",
                    "username": "new_user_unlimited_token",
                    "first_name": "Unlimited",
                    "last_name": "User",
                    "token_lifetime": None,  # Explicitly unlimited - should be preserved
                }
            ]
        }

        self._create_test_json(test_data)
        self._call_import_command("-i", self.test_file_path)

        # Verify the new user was created with token_lifetime=None (unlimited)
        from waldur_core.core.models import User

        new_user = User.all_objects.filter(uuid=new_user_uuid).first()
        assert new_user is not None
        self.assertIsNone(
            new_user.token_lifetime,
            "token_lifetime should be None (unlimited) but was overwritten with default",
        )

    def test_import_new_user_with_minus_one_token_lifetime(self):
        """Test that token_lifetime=-1 (new export format for unlimited) is converted to None."""
        new_user_uuid = "550e8400-e29b-41d4-a716-446655440333"

        test_data = {
            "users": [
                {
                    "uuid": new_user_uuid,
                    "email": "minus1user@example.com",
                    "username": "new_user_minus1_token",
                    "first_name": "MinusOne",
                    "last_name": "User",
                    "token_lifetime": -1,  # New export format for unlimited
                }
            ]
        }

        self._create_test_json(test_data)
        self._call_import_command("-i", self.test_file_path)

        from waldur_core.core.models import User

        new_user = User.all_objects.filter(uuid=new_user_uuid).first()
        assert new_user is not None
        self.assertIsNone(
            new_user.token_lifetime,
            "token_lifetime=-1 should be imported as None (unlimited)",
        )

    def test_update_existing_user_with_minus_one_token_lifetime(self):
        """Test that updating a user with token_lifetime=-1 sets it to None."""
        existing_user = structure_factories.UserFactory(
            email="existing@example.com",
            username="existing_user",
            token_lifetime=7200,
        )

        test_data = {
            "users": [
                {
                    "uuid": str(existing_user.uuid),
                    "email": "existing@example.com",
                    "username": "existing_user",
                    "first_name": "Test",
                    "last_name": "User",
                    "token_lifetime": -1,
                }
            ]
        }

        self._create_test_json(test_data)
        self._call_import_command("-i", self.test_file_path, "--update")

        existing_user.refresh_from_db()
        self.assertIsNone(existing_user.token_lifetime)

    # Credit Import Tests

    def test_import_customer_credits_with_all_fields(self):
        """Test importing customer credits with all fields."""
        # Create prerequisite data
        customer = structure_factories.CustomerFactory()
        offering = marketplace_factories.OfferingFactory()

        credit_uuid = "550e8400-e29b-41d4-a716-446655440000"
        test_data = {
            "customers": [
                {
                    "uuid": customer.uuid.hex,
                    "name": customer.name,
                    "email": customer.email,
                }
            ],
            "offerings": [
                {
                    "uuid": offering.uuid.hex,
                    "name": offering.name,
                    "type": offering.type,
                    "state": offering.state,
                }
            ],
            "customer_credits": [
                {
                    "uuid": credit_uuid,
                    "customer_uuid": customer.uuid.hex,
                    "customer_name": customer.name,
                    "value": "1000.50",
                    "expected_consumption": "800.25",
                    "minimal_consumption_logic": "linear",
                    "grace_coefficient": "15",
                    "apply_as_minimal_consumption": True,
                    "end_date": "2025-01-01",
                    "offering_uuids": [offering.uuid.hex],
                    "created": "2024-01-01T00:00:00Z",
                    "modified": "2024-01-02T00:00:00Z",
                }
            ],
        }

        self._create_test_json(test_data)
        output = self._call_import_command("-i", self.test_file_path)

        # Verify import was successful
        self.assertIn("Customer Credits", output)
        self.assertEqual(CustomerCredit.objects.count(), 1)

        imported_credit = CustomerCredit.objects.get(uuid=credit_uuid)
        self.assertEqual(imported_credit.customer, customer)
        self.assertEqual(str(imported_credit.value), "1000.50000")
        self.assertEqual(str(imported_credit.expected_consumption), "800.25000")
        self.assertEqual(imported_credit.minimal_consumption_logic, "linear")
        self.assertEqual(str(imported_credit.grace_coefficient), "15")
        self.assertEqual(imported_credit.apply_as_minimal_consumption, True)
        self.assertIsNotNone(imported_credit.end_date)
        self.assertEqual(list(imported_credit.offerings.all()), [offering])

    def test_import_leaves_the_lots_of_a_skipped_credit_alone(self):
        # Rebuilding lots loses their draw history, so only credits the run
        # wrote are rebuilt.
        credit = invoices_factories.CustomerCreditFactory(value=100)
        with ledger.credit_transaction_type(CreditTransaction.Types.TOP_UP):
            credit.value += 50
            credit.save()
        before = sorted(CreditLot.objects.values_list("pk", "kind", "remaining"))

        self._create_test_json(
            {
                "customer_credits": [
                    {
                        "uuid": credit.uuid.hex,
                        "customer_uuid": credit.customer.uuid.hex,
                        "value": "999",
                    }
                ]
            }
        )
        self._call_import_command("-i", self.test_file_path)

        credit.refresh_from_db()
        self.assertEqual(credit.value, 150)
        self.assertEqual(
            sorted(CreditLot.objects.values_list("pk", "kind", "remaining")), before
        )

    def test_import_project_credits_with_all_fields(self):
        """Test importing project credits with all fields."""
        # Create prerequisite data
        customer = structure_factories.CustomerFactory()
        project = structure_factories.ProjectFactory(customer=customer)

        customer_credit_uuid = "550e8400-e29b-41d4-a716-446655440002"
        credit_uuid = "550e8400-e29b-41d4-a716-446655440001"
        test_data = {
            "customers": [
                {
                    "uuid": customer.uuid.hex,
                    "name": customer.name,
                    "email": customer.email,
                }
            ],
            "projects": [
                {
                    "uuid": project.uuid.hex,
                    "name": project.name,
                    "customer_uuid": customer.uuid.hex,
                }
            ],
            "customer_credits": [
                {
                    "uuid": customer_credit_uuid,
                    "customer_uuid": customer.uuid.hex,
                    "customer_name": customer.name,
                    "value": "1000.00",
                    "expected_consumption": "800.00",
                    "minimal_consumption_logic": "fixed",
                    "grace_coefficient": "0",
                    "apply_as_minimal_consumption": True,
                }
            ],
            "project_credits": [
                {
                    "uuid": credit_uuid,
                    "project_uuid": project.uuid.hex,
                    "project_name": project.name,
                    "customer_uuid": customer.uuid.hex,
                    "customer_name": customer.name,
                    "value": "500.75",
                    "expected_consumption": "400.50",
                    "minimal_consumption_logic": "fixed",
                    "grace_coefficient": "10",
                    "apply_as_minimal_consumption": False,
                    "end_date": "2025-02-01",
                    "mark_unused_credit_as_spent_on_project_termination": True,
                    "pay_earlier_invoices": True,
                    "earlier_invoices_from": "2024-01-01",
                    "earlier_invoices_until": "2024-06-01",
                    "created": "2024-01-01T00:00:00Z",
                    "modified": "2024-01-02T00:00:00Z",
                }
            ],
        }

        self._create_test_json(test_data)
        output = self._call_import_command("-i", self.test_file_path)

        # Verify import was successful
        self.assertIn("Project Credits", output)
        self.assertEqual(ProjectCredit.objects.count(), 1)

        imported_credit = ProjectCredit.objects.get(uuid=credit_uuid)
        self.assertEqual(imported_credit.project, project)
        self.assertEqual(str(imported_credit.value), "500.75000")
        self.assertEqual(str(imported_credit.expected_consumption), "400.50000")
        self.assertEqual(imported_credit.minimal_consumption_logic, "fixed")
        self.assertEqual(str(imported_credit.grace_coefficient), "10")
        self.assertEqual(imported_credit.apply_as_minimal_consumption, False)
        self.assertIsNotNone(imported_credit.end_date)
        self.assertEqual(
            imported_credit.mark_unused_credit_as_spent_on_project_termination, True
        )
        self.assertTrue(imported_credit.pay_earlier_invoices)
        self.assertEqual(
            imported_credit.earlier_invoices_from, datetime.date(2024, 1, 1)
        )
        self.assertEqual(
            imported_credit.earlier_invoices_until, datetime.date(2024, 6, 1)
        )

    def test_import_credits_dry_run(self):
        """Test importing credits in dry run mode."""
        customer = structure_factories.CustomerFactory()
        project = structure_factories.ProjectFactory(customer=customer)

        test_data = {
            "customers": [
                {
                    "uuid": customer.uuid.hex,
                    "name": customer.name,
                    "email": customer.email,
                }
            ],
            "projects": [
                {
                    "uuid": project.uuid.hex,
                    "name": project.name,
                    "customer_uuid": customer.uuid.hex,
                }
            ],
            "customer_credits": [
                {
                    "uuid": "550e8400-e29b-41d4-a716-446655440000",
                    "customer_uuid": customer.uuid.hex,
                    "customer_name": customer.name,
                    "value": "1000.00",
                    "expected_consumption": "800.00",
                    "minimal_consumption_logic": "fixed",
                    "grace_coefficient": "0",
                    "apply_as_minimal_consumption": True,
                }
            ],
            "project_credits": [
                {
                    "uuid": "550e8400-e29b-41d4-a716-446655440001",
                    "project_uuid": project.uuid.hex,
                    "project_name": project.name,
                    "customer_uuid": customer.uuid.hex,
                    "customer_name": customer.name,
                    "value": "500.00",
                    "expected_consumption": "400.00",
                    "minimal_consumption_logic": "fixed",
                    "grace_coefficient": "0",
                    "apply_as_minimal_consumption": True,
                    "mark_unused_credit_as_spent_on_project_termination": False,
                }
            ],
        }

        # Verify initial counts
        initial_customer_credit_count = CustomerCredit.objects.count()
        initial_project_credit_count = ProjectCredit.objects.count()

        self._create_test_json(test_data)
        output = self._call_import_command("-i", self.test_file_path, "--dry-run")

        # Verify dry run completed
        self.assertIn("Dry run completed", output)

        # Verify no new credits were created
        self.assertEqual(CustomerCredit.objects.count(), initial_customer_credit_count)
        self.assertEqual(ProjectCredit.objects.count(), initial_project_credit_count)

    def test_import_credits_missing_customer_project(self):
        """Test importing credits with missing customer/project references."""
        test_data = {
            "customer_credits": [
                {
                    "uuid": "550e8400-e29b-41d4-a716-446655440000",
                    "customer_uuid": "missing-customer-uuid",
                    "customer_name": "Missing Customer",
                    "value": "1000.00",
                    "expected_consumption": "800.00",
                }
            ],
            "project_credits": [
                {
                    "uuid": "550e8400-e29b-41d4-a716-446655440001",
                    "project_uuid": "missing-project-uuid",
                    "project_name": "Missing Project",
                    "customer_uuid": "missing-customer-uuid",
                    "customer_name": "Missing Customer",
                    "value": "500.00",
                    "expected_consumption": "400.00",
                }
            ],
        }

        self._create_test_json(test_data)
        output = self._call_import_command("-i", self.test_file_path)

        # Verify import warnings for missing references
        self.assertIn("customer missing-customer-uuid not found", output)
        self.assertIn("project missing-project-uuid not found", output)

        # Verify no credits were created
        self.assertEqual(CustomerCredit.objects.count(), 0)
        self.assertEqual(ProjectCredit.objects.count(), 0)

    def test_import_credits_update_existing(self):
        """Test updating existing credits during import."""
        # Create existing credits
        customer = structure_factories.CustomerFactory()
        project = structure_factories.ProjectFactory(customer=customer)
        existing_customer_credit = invoices_factories.CustomerCreditFactory(
            customer=customer, value=500
        )
        existing_project_credit = invoices_factories.ProjectCreditFactory(
            project=project, value=300
        )

        test_data = {
            "customers": [
                {
                    "uuid": customer.uuid.hex,
                    "name": customer.name,
                    "email": customer.email,
                }
            ],
            "projects": [
                {
                    "uuid": project.uuid.hex,
                    "name": project.name,
                    "customer_uuid": customer.uuid.hex,
                }
            ],
            "customer_credits": [
                {
                    "uuid": existing_customer_credit.uuid.hex,
                    "customer_uuid": customer.uuid.hex,
                    "customer_name": customer.name,
                    "value": "1500.00",  # Updated value
                    "expected_consumption": "1200.00",  # Updated value
                    "minimal_consumption_logic": "linear",  # Updated value
                }
            ],
            "project_credits": [
                {
                    "uuid": existing_project_credit.uuid.hex,
                    "project_uuid": project.uuid.hex,
                    "project_name": project.name,
                    "customer_uuid": customer.uuid.hex,
                    "customer_name": customer.name,
                    "value": "800.00",  # Updated value
                    "expected_consumption": "600.00",  # Updated value
                    "mark_unused_credit_as_spent_on_project_termination": True,  # Updated value
                }
            ],
        }

        self._create_test_json(test_data)
        self._call_import_command("-i", self.test_file_path, "--update")

        # Verify credits were updated
        existing_customer_credit.refresh_from_db()
        self.assertEqual(str(existing_customer_credit.value), "1500.00000")
        self.assertEqual(
            str(existing_customer_credit.expected_consumption), "1200.00000"
        )
        self.assertEqual(existing_customer_credit.minimal_consumption_logic, "linear")

        existing_project_credit.refresh_from_db()
        self.assertEqual(str(existing_project_credit.value), "800.00000")
        self.assertEqual(str(existing_project_credit.expected_consumption), "600.00000")
        self.assertEqual(
            existing_project_credit.mark_unused_credit_as_spent_on_project_termination,
            True,
        )

    def test_import_credits_empty_collections(self):
        """Test importing with empty credit collections."""
        test_data = {
            "customer_credits": [],
            "project_credits": [],
        }

        self._create_test_json(test_data)
        self._call_import_command("-i", self.test_file_path)

        # Verify no credits were imported
        self.assertEqual(CustomerCredit.objects.count(), 0)
        self.assertEqual(ProjectCredit.objects.count(), 0)

    def test_import_customer_credit_with_offerings_relationship(self):
        """Test importing customer credit with multiple offerings."""
        customer = structure_factories.CustomerFactory()
        offering1 = marketplace_factories.OfferingFactory()
        offering2 = marketplace_factories.OfferingFactory()

        test_data = {
            "customers": [
                {
                    "uuid": customer.uuid.hex,
                    "name": customer.name,
                    "email": customer.email,
                }
            ],
            "offerings": [
                {
                    "uuid": offering1.uuid.hex,
                    "name": offering1.name,
                    "type": offering1.type,
                    "state": offering1.state,
                },
                {
                    "uuid": offering2.uuid.hex,
                    "name": offering2.name,
                    "type": offering2.type,
                    "state": offering2.state,
                },
            ],
            "customer_credits": [
                {
                    "uuid": "550e8400-e29b-41d4-a716-446655440000",
                    "customer_uuid": customer.uuid.hex,
                    "customer_name": customer.name,
                    "value": "2000.00",
                    "expected_consumption": "1500.00",
                    "offering_uuids": [offering1.uuid.hex, offering2.uuid.hex],
                }
            ],
        }

        self._create_test_json(test_data)
        self._call_import_command("-i", self.test_file_path)

        # Verify import and relationships
        imported_credit = CustomerCredit.objects.get(
            uuid="550e8400-e29b-41d4-a716-446655440000"
        )
        self.assertEqual(imported_credit.offerings.count(), 2)
        self.assertIn(offering1, imported_credit.offerings.all())
        self.assertIn(offering2, imported_credit.offerings.all())

    def test_import_software_catalogs(self):
        """Test that importing software catalogs creates catalog objects."""
        catalogs_data = [
            {
                "uuid": "11111111-1111-1111-1111-111111111111",
                "name": "EESSI",
                "version": "2023.06",
                "catalog_type": "binary_runtime",
                "source_url": "https://eessi.io",
                "description": "EESSI software catalog",
                "metadata": {"arch_mapping": {"x86_64": "generic"}},
                "auto_update_enabled": True,
                "update_errors": "",
            }
        ]

        data = {"software_catalogs": catalogs_data}
        self._create_test_json(data)

        output = self._call_import_command("-i", self.test_file_path)

        self.assertEqual(SoftwareCatalog.objects.count(), 1)

        catalog = SoftwareCatalog.objects.get(
            uuid="11111111-1111-1111-1111-111111111111"
        )
        self.assertEqual(catalog.name, "EESSI")
        self.assertEqual(catalog.version, "2023.06")
        self.assertEqual(catalog.catalog_type, "binary_runtime")
        self.assertEqual(catalog.source_url, "https://eessi.io")
        self.assertEqual(catalog.description, "EESSI software catalog")
        self.assertEqual(catalog.metadata, {"arch_mapping": {"x86_64": "generic"}})
        self.assertTrue(catalog.auto_update_enabled)
        self.assertFalse(catalog.pushed)

        self.assertIn("Created: 1", output)

    def test_import_keeps_a_pushed_catalog_pushable(self):
        data = {
            "software_catalogs": [
                {
                    "uuid": "44444444-4444-4444-4444-444444444444",
                    "name": "Cluster A software",
                    "version": "2026.10",
                    "catalog_type": "binary_runtime",
                    "auto_update_enabled": False,
                    "pushed": True,
                }
            ]
        }
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        self.assertTrue(
            SoftwareCatalog.objects.get(
                uuid="44444444-4444-4444-4444-444444444444"
            ).pushed
        )

    def test_import_keeps_the_owner_of_a_pushed_catalog(self):
        owner = structure_factories.CustomerFactory()
        catalogs = [
            {
                "uuid": "55555555-5555-5555-5555-555555555555",
                "name": "Cluster A software",
                "version": "2026.10",
                "catalog_type": "binary_runtime",
                "pushed": True,
                "owner_customer_uuid": owner.uuid.hex,
            },
            {
                "uuid": "66666666-6666-6666-6666-666666666666",
                "name": "Cluster B software",
                "version": "2026.10",
                "catalog_type": "binary_runtime",
                "pushed": True,
                "owner_customer_uuid": uuid.uuid4().hex,
            },
        ]
        self._create_test_json({"software_catalogs": catalogs})

        output = self._call_import_command("-i", self.test_file_path)

        self.assertEqual(
            SoftwareCatalog.objects.get(uuid=catalogs[0]["uuid"]).owner, owner
        )
        # Its organization is not in this database, and a catalog goes with
        # its organization.
        self.assertFalse(
            SoftwareCatalog.objects.filter(uuid=catalogs[1]["uuid"]).exists()
        )
        self.assertIn("skipping it", output)

    def test_import_offering_partitions(self):
        """Test that importing offering partitions creates partition objects."""
        offering = marketplace_factories.OfferingFactory()

        partitions_data = [
            {
                "uuid": "22222222-2222-2222-2222-222222222222",
                "offering_uuid": offering.uuid.hex,
                "partition_name": "gpu",
                "cpu_bind": 1,
                "def_cpu_per_gpu": 4,
                "max_cpus_per_node": 64,
            }
        ]

        data = {"offering_partitions": partitions_data}
        self._create_test_json(data)

        output = self._call_import_command("-i", self.test_file_path)

        self.assertEqual(OfferingPartition.objects.count(), 1)

        partition = OfferingPartition.objects.get(
            uuid="22222222-2222-2222-2222-222222222222"
        )
        self.assertEqual(partition.offering, offering)
        self.assertEqual(partition.partition_name, "gpu")
        self.assertEqual(partition.cpu_bind, 1)
        self.assertEqual(partition.def_cpu_per_gpu, 4)
        self.assertEqual(partition.max_cpus_per_node, 64)

        self.assertIn("Created: 1", output)

    def test_import_offering_software_catalogs(self):
        """Test that importing offering-software-catalog links creates link objects."""
        offering = marketplace_factories.OfferingFactory()
        catalog = marketplace_factories.SoftwareCatalogFactory()
        partition = marketplace_factories.OfferingPartitionFactory(offering=offering)

        links_data = [
            {
                "uuid": "33333333-3333-3333-3333-333333333333",
                "offering_uuid": offering.uuid.hex,
                "catalog_uuid": catalog.uuid.hex,
                "partition_uuid": partition.uuid.hex,
                "enabled_cpu_family": ["x86_64", "aarch64"],
                "enabled_cpu_microarchitectures": ["generic", "zen3"],
                "tracks_installation": True,
            }
        ]

        data = {"offering_software_catalogs": links_data}
        self._create_test_json(data)

        output = self._call_import_command("-i", self.test_file_path)

        self.assertEqual(OfferingSoftwareCatalog.objects.count(), 1)

        link = OfferingSoftwareCatalog.objects.get(
            uuid="33333333-3333-3333-3333-333333333333"
        )
        self.assertEqual(link.offering, offering)
        self.assertEqual(link.catalog, catalog)
        self.assertEqual(link.partition, partition)
        self.assertEqual(link.enabled_cpu_family, ["x86_64", "aarch64"])
        self.assertEqual(link.enabled_cpu_microarchitectures, ["generic", "zen3"])
        self.assertTrue(link.tracks_installation)

        self.assertIn("Created: 1", output)

    def test_import_offering_software_catalogs_without_partition(self):
        """Test that importing links without partition works correctly."""
        offering = marketplace_factories.OfferingFactory()
        catalog = marketplace_factories.SoftwareCatalogFactory()

        links_data = [
            {
                "uuid": "44444444-4444-4444-4444-444444444444",
                "offering_uuid": offering.uuid.hex,
                "catalog_uuid": catalog.uuid.hex,
                "enabled_cpu_family": ["x86_64"],
                "enabled_cpu_microarchitectures": [],
            }
        ]

        data = {"offering_software_catalogs": links_data}
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        link = OfferingSoftwareCatalog.objects.get(
            uuid="44444444-4444-4444-4444-444444444444"
        )
        self.assertEqual(link.offering, offering)
        self.assertEqual(link.catalog, catalog)
        self.assertIsNone(link.partition)
        # Exported before links carried it: no tracking.
        self.assertFalse(link.tracks_installation)

    def test_import_switching_tracking_off_forgets_the_installed_versions(self):
        link = marketplace_factories.OfferingSoftwareCatalogFactory(
            tracks_installation=True
        )
        version = marketplace_factories.SoftwareVersionFactory(
            package=marketplace_factories.SoftwarePackageFactory(catalog=link.catalog)
        )
        link.availability.create(version=version, installed=True)
        self._create_test_json(
            {
                "offering_software_catalogs": [
                    {
                        "uuid": link.uuid.hex,
                        "offering_uuid": link.offering.uuid.hex,
                        "catalog_uuid": link.catalog.uuid.hex,
                        "tracks_installation": False,
                    }
                ]
            }
        )

        self._call_import_command("-i", self.test_file_path, "--update")

        link.refresh_from_db()
        self.assertFalse(link.tracks_installation)
        self.assertFalse(link.availability.exists())

    def test_import_moving_a_link_to_another_catalog_forgets_the_installed_versions(
        self,
    ):
        link = marketplace_factories.OfferingSoftwareCatalogFactory(
            tracks_installation=True
        )
        version = marketplace_factories.SoftwareVersionFactory(
            package=marketplace_factories.SoftwarePackageFactory(catalog=link.catalog)
        )
        link.availability.create(version=version, installed=True)
        other_catalog = marketplace_factories.SoftwareCatalogFactory()
        self._create_test_json(
            {
                "offering_software_catalogs": [
                    {
                        "uuid": link.uuid.hex,
                        "offering_uuid": link.offering.uuid.hex,
                        "catalog_uuid": other_catalog.uuid.hex,
                        "tracks_installation": True,
                    }
                ]
            }
        )

        self._call_import_command("-i", self.test_file_path, "--update")

        link.refresh_from_db()
        self.assertEqual(link.catalog, other_catalog)
        self.assertTrue(link.tracks_installation)
        self.assertFalse(link.availability.exists())

    def test_import_software_catalogs_skip_existing(self):
        """Test that import skips existing software catalogs."""
        marketplace_factories.SoftwareCatalogFactory(
            uuid="55555555-5555-5555-5555-555555555555",
            name="Existing",
            version="1.0",
        )

        catalogs_data = [
            {
                "uuid": "55555555-5555-5555-5555-555555555555",
                "name": "Updated Name",
                "version": "2.0",
                "catalog_type": "binary_runtime",
            }
        ]

        data = {"software_catalogs": catalogs_data}
        self._create_test_json(data)

        output = self._call_import_command("-i", self.test_file_path)

        catalog = SoftwareCatalog.objects.get(
            uuid="55555555-5555-5555-5555-555555555555"
        )
        self.assertEqual(catalog.name, "Existing")
        self.assertEqual(catalog.version, "1.0")

        self.assertIn("Skipped: 1", output)

    def test_import_software_catalogs_update_existing(self):
        """Test that import updates existing catalogs with --update flag."""
        marketplace_factories.SoftwareCatalogFactory(
            uuid="66666666-6666-6666-6666-666666666666",
            name="Existing",
            version="1.0",
        )

        catalogs_data = [
            {
                "uuid": "66666666-6666-6666-6666-666666666666",
                "name": "Updated Name",
                "version": "2.0",
                "catalog_type": "source_package",
            }
        ]

        data = {"software_catalogs": catalogs_data}
        self._create_test_json(data)

        output = self._call_import_command("-i", self.test_file_path, "--update")

        catalog = SoftwareCatalog.objects.get(
            uuid="66666666-6666-6666-6666-666666666666"
        )
        self.assertEqual(catalog.name, "Updated Name")
        self.assertEqual(catalog.version, "2.0")
        self.assertEqual(catalog.catalog_type, "source_package")

        self.assertIn("Updated: 1", output)

    def test_import_software_catalogs_roundtrip(self):
        """Test full export-import roundtrip for software catalogs."""
        offering = marketplace_factories.OfferingFactory(name="SLURM Offering")
        catalog = marketplace_factories.SoftwareCatalogFactory(
            name="EESSI",
            version="2023.06",
            catalog_type="binary_runtime",
        )
        partition = marketplace_factories.OfferingPartitionFactory(
            offering=offering,
            partition_name="gpu",
        )
        link = marketplace_factories.OfferingSoftwareCatalogFactory(
            offering=offering,
            catalog=catalog,
            partition=partition,
            enabled_cpu_family=["x86_64"],
            enabled_cpu_microarchitectures=["zen3"],
        )

        catalog_uuid = catalog.uuid
        partition_uuid = partition.uuid
        link_uuid = link.uuid

        export_output = StringIO()
        call_command(
            "export_structure", "-o", self.test_file_path, stdout=export_output
        )

        OfferingSoftwareCatalog.objects.all().delete()
        OfferingPartition.objects.all().delete()
        SoftwareCatalog.objects.all().delete()

        import_output = StringIO()
        call_command(
            "import_structure", "-i", self.test_file_path, stdout=import_output
        )

        restored_catalog = SoftwareCatalog.objects.get(uuid=catalog_uuid)
        self.assertEqual(restored_catalog.name, "EESSI")
        self.assertEqual(restored_catalog.version, "2023.06")

        restored_partition = OfferingPartition.objects.get(uuid=partition_uuid)
        self.assertEqual(restored_partition.partition_name, "gpu")
        self.assertEqual(restored_partition.offering, offering)

        restored_link = OfferingSoftwareCatalog.objects.get(uuid=link_uuid)
        self.assertEqual(restored_link.offering, offering)
        self.assertEqual(restored_link.catalog, restored_catalog)
        self.assertEqual(restored_link.partition, restored_partition)
        self.assertEqual(restored_link.enabled_cpu_family, ["x86_64"])
        self.assertEqual(restored_link.enabled_cpu_microarchitectures, ["zen3"])

    def test_offering_user_import_skips_duplicate_offering_user_pair(self):
        """Test that importing an offering user with a different UUID but the same
        (offering, user) pair as an existing record is skipped gracefully
        instead of raising an IntegrityError.
        """
        offering = marketplace_factories.OfferingFactory()
        user1 = structure_factories.UserFactory()
        user2 = structure_factories.UserFactory()

        # Pre-create an offering user so the second entry has a duplicate pair
        existing = marketplace_factories.OfferingUserFactory(
            offering=offering,
            user=user1,
            username="existing",
        )

        data = {
            "offering_users": [
                {
                    # Different UUID but same (offering, user) pair — should be skipped
                    "uuid": "aaaaaaaa000000000000000000000002",
                    "offering_uuid": offering.uuid.hex,
                    "user_uuid": user1.uuid.hex,
                    "username": "duplicate",
                },
                {
                    # This should succeed
                    "uuid": "aaaaaaaa000000000000000000000003",
                    "offering_uuid": offering.uuid.hex,
                    "user_uuid": user2.uuid.hex,
                    "username": "newuser",
                },
            ],
        }

        self._create_test_json(data)
        output = self._call_import_command("-i", self.test_file_path)

        # The duplicate pair should NOT cause an error
        self.assertNotIn("Failed to import offering user", output)

        # The existing offering user should be unchanged (skipped, not updated)
        existing.refresh_from_db()
        self.assertEqual(existing.username, "existing")

        # The second offering user should have been created successfully
        self.assertTrue(
            OfferingUser.objects.filter(
                uuid="aaaaaaaa000000000000000000000003"
            ).exists(),
        )

    def test_offering_user_import_updates_duplicate_pair_when_update_existing(self):
        """Test that importing an offering user with a duplicate (offering, user)
        pair updates the existing record when --update-existing is set.
        """
        offering = marketplace_factories.OfferingFactory()
        user1 = structure_factories.UserFactory()

        existing = marketplace_factories.OfferingUserFactory(
            offering=offering,
            user=user1,
            username="old_username",
        )

        data = {
            "offering_users": [
                {
                    "uuid": "aaaaaaaa000000000000000000000002",
                    "offering_uuid": offering.uuid.hex,
                    "user_uuid": user1.uuid.hex,
                    "username": "new_username",
                },
            ],
        }

        self._create_test_json(data)
        output = self._call_import_command("-i", self.test_file_path, "--update")

        self.assertNotIn("Failed to import offering user", output)

        existing.refresh_from_db()
        self.assertEqual(existing.username, "new_username")

    def test_import_project_estimated_cost_policies(self):
        """Test that project estimated cost policies are imported correctly."""
        project = structure_factories.ProjectFactory()
        policy_uuid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

        data = {
            "project_estimated_cost_policies": [
                {
                    "uuid": policy_uuid,
                    "project_uuid": project.uuid.hex,
                    "limit_cost": 500,
                    "period": 2,
                    "actions": "notify_project_team",
                    "options": {},
                    "has_fired": False,
                }
            ]
        }

        self._create_test_json(data)
        self._call_import_command("-i", self.test_file_path)

        self.assertEqual(ProjectEstimatedCostPolicy.objects.count(), 1)
        policy = ProjectEstimatedCostPolicy.objects.first()
        assert policy is not None
        self.assertEqual(str(policy.uuid), policy_uuid)
        self.assertEqual(policy.scope, project)
        self.assertEqual(policy.limit_cost, 500)
        self.assertEqual(policy.actions, "notify_project_team")

    def test_import_customer_estimated_cost_policies(self):
        """Test that customer estimated cost policies are imported correctly."""
        customer = structure_factories.CustomerFactory()
        policy_uuid = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

        data = {
            "customer_estimated_cost_policies": [
                {
                    "uuid": policy_uuid,
                    "customer_uuid": customer.uuid.hex,
                    "limit_cost": 1000,
                    "period": 3,
                    "actions": "notify_organization_owners",
                    "options": {},
                    "has_fired": False,
                }
            ]
        }

        self._create_test_json(data)
        self._call_import_command("-i", self.test_file_path)

        self.assertEqual(CustomerEstimatedCostPolicy.objects.count(), 1)
        policy = CustomerEstimatedCostPolicy.objects.first()
        assert policy is not None
        self.assertEqual(str(policy.uuid), policy_uuid)
        self.assertEqual(policy.scope, customer)
        self.assertEqual(policy.limit_cost, 1000)

    def test_import_project_cost_policy_skips_missing_project(self):
        """Test that import skips policies referencing nonexistent projects."""
        data = {
            "project_estimated_cost_policies": [
                {
                    "uuid": "cccccccc-cccc-cccc-cccc-cccccccccccc",
                    "project_uuid": "00000000-0000-0000-0000-000000000000",
                    "limit_cost": 100,
                    "actions": "notify_project_team",
                }
            ]
        }

        self._create_test_json(data)
        self._call_import_command("-i", self.test_file_path)

        self.assertEqual(ProjectEstimatedCostPolicy.objects.count(), 0)

    def test_cleanup_deletes_cost_policies(self):
        """Test that cleanup_structure deletes cost policies."""
        policy_factories.ProjectEstimatedCostPolicyFactory()
        policy_factories.CustomerEstimatedCostPolicyFactory()

        self.assertEqual(ProjectEstimatedCostPolicy.objects.count(), 1)
        self.assertEqual(CustomerEstimatedCostPolicy.objects.count(), 1)

        output = StringIO()
        call_command("cleanup_structure", stdout=output)

        self.assertEqual(ProjectEstimatedCostPolicy.objects.count(), 0)
        self.assertEqual(CustomerEstimatedCostPolicy.objects.count(), 0)

    def test_cleanup_deletes_slurm_periodic_policies(self):
        """Test that cleanup_structure deletes SLURM periodic policies."""
        policy_factories.SlurmPeriodicUsagePolicyFactory()

        self.assertEqual(SlurmPeriodicUsagePolicy.objects.count(), 1)

        output = StringIO()
        call_command("cleanup_structure", stdout=output)

        self.assertEqual(SlurmPeriodicUsagePolicy.objects.count(), 0)

    def test_export_import_roundtrip_cost_policies(self):
        """Test that cost policies survive export → cleanup → import cycle."""
        project_policy = policy_factories.ProjectEstimatedCostPolicyFactory(
            limit_cost=500,
        )
        customer_policy = policy_factories.CustomerEstimatedCostPolicyFactory(
            limit_cost=1000,
        )

        # Export
        export_path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", export_path, stdout=StringIO())

        # Cleanup
        call_command("cleanup_structure", stdout=StringIO())
        self.assertEqual(ProjectEstimatedCostPolicy.objects.count(), 0)
        self.assertEqual(CustomerEstimatedCostPolicy.objects.count(), 0)

        # Import
        call_command("import_structure", "-i", export_path, stdout=StringIO())

        self.assertEqual(ProjectEstimatedCostPolicy.objects.count(), 1)
        self.assertEqual(CustomerEstimatedCostPolicy.objects.count(), 1)

        imported_project_policy = ProjectEstimatedCostPolicy.objects.first()
        assert imported_project_policy is not None
        self.assertEqual(str(imported_project_policy.uuid), str(project_policy.uuid))
        self.assertEqual(imported_project_policy.limit_cost, 500)

        imported_customer_policy = CustomerEstimatedCostPolicy.objects.first()
        assert imported_customer_policy is not None
        self.assertEqual(str(imported_customer_policy.uuid), str(customer_policy.uuid))
        self.assertEqual(imported_customer_policy.limit_cost, 1000)

    def test_import_offering_users_with_backend_metadata(self):
        """Test that importing offering users preserves backend_metadata."""
        offering = marketplace_factories.OfferingFactory()
        user = structure_factories.UserFactory()
        backend_metadata = {
            "uidnumber": 7001,
            "primarygroup": 8001,
            "loginShell": "/bin/bash",
            "homeDir": "/home/e2e/alice",
        }

        data = {
            "offering_users": [
                {
                    "uuid": "abcdabcd-1111-2222-3333-444444444444",
                    "offering_uuid": offering.uuid.hex,
                    "user_uuid": user.uuid.hex,
                    "username": "alice",
                    "state": 5,
                    "backend_metadata": backend_metadata,
                }
            ]
        }
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        offering_user = OfferingUser.objects.get(
            uuid="abcdabcd-1111-2222-3333-444444444444"
        )
        self.assertEqual(offering_user.username, "alice")
        self.assertEqual(offering_user.backend_metadata, backend_metadata)

    def test_import_robot_accounts_creates_new_accounts(self):
        """Test that importing robot accounts creates new robot account objects."""
        resource = marketplace_factories.ResourceFactory()
        user = structure_factories.UserFactory()

        data = {
            "robot_accounts": [
                {
                    "uuid": "abcdabcd-aaaa-bbbb-cccc-111111111111",
                    "resource_uuid": resource.uuid.hex,
                    "username": "robot1",
                    "type": "cicd",
                    "keys": ["ssh-rsa AAAA robot1@example.com"],
                    "state": RobotAccountStates.OK,
                    "backend_metadata": {"uidnumber": 7100, "primarygroup": 8100},
                    "backend_id": "robot-backend-1",
                    "user_uuids": [user.uuid.hex],
                },
                {
                    "uuid": "abcdabcd-aaaa-bbbb-cccc-222222222222",
                    "resource_uuid": resource.uuid.hex,
                    "username": "robot2",
                    "type": "cli",
                    "keys": [],
                    "state": RobotAccountStates.ERROR,
                    "backend_metadata": {},
                    "user_uuids": [],
                },
            ]
        }
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        self.assertEqual(RobotAccount.objects.count(), 2)

        robot1 = RobotAccount.objects.get(uuid="abcdabcd-aaaa-bbbb-cccc-111111111111")
        self.assertEqual(robot1.username, "robot1")
        self.assertEqual(robot1.type, "cicd")
        self.assertEqual(robot1.resource.uuid, resource.uuid)
        self.assertEqual(robot1.keys, ["ssh-rsa AAAA robot1@example.com"])
        self.assertEqual(robot1.state, RobotAccountStates.OK)
        self.assertEqual(
            robot1.backend_metadata, {"uidnumber": 7100, "primarygroup": 8100}
        )
        self.assertEqual(robot1.backend_id, "robot-backend-1")
        self.assertEqual(list(robot1.users.all()), [user])

        robot2 = RobotAccount.objects.get(uuid="abcdabcd-aaaa-bbbb-cccc-222222222222")
        self.assertEqual(robot2.state, RobotAccountStates.ERROR)
        self.assertEqual(robot2.users.count(), 0)

    def test_import_robot_accounts_skips_missing_resource(self):
        """Test that robot accounts referencing unknown resources are skipped."""
        data = {
            "robot_accounts": [
                {
                    "uuid": "abcdabcd-aaaa-bbbb-cccc-333333333333",
                    "resource_uuid": "00000000-0000-0000-0000-000000000000",
                    "username": "orphan",
                    "type": "cli",
                }
            ]
        }
        self._create_test_json(data)

        output = self._call_import_command("-i", self.test_file_path)

        self.assertEqual(RobotAccount.objects.count(), 0)
        self.assertIn("not found", output)

    def test_import_offering_user_groups_creates_new_groups(self):
        """Test that importing offering user groups creates groups with projects."""
        offering = marketplace_factories.OfferingFactory()
        project = structure_factories.ProjectFactory()

        data = {
            "offering_user_groups": [
                {
                    "offering_uuid": offering.uuid.hex,
                    "backend_metadata": {"gid": 8501},
                    "project_uuids": [project.uuid.hex],
                }
            ]
        }
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        group = OfferingUserGroup.objects.get(
            offering=offering, backend_metadata__gid=8501
        )
        self.assertEqual(group.backend_metadata, {"gid": 8501})
        self.assertEqual(list(group.projects.all()), [project])

        # Re-importing must not create a duplicate (matched by offering + gid)
        self._call_import_command("-i", self.test_file_path)
        self.assertEqual(OfferingUserGroup.objects.count(), 1)

    def test_export_import_roundtrip_glauth_entities(self):
        """Test that glauth-related entities survive export -> cleanup -> import."""
        offering = marketplace_factories.OfferingFactory()
        user = structure_factories.UserFactory()
        project = structure_factories.ProjectFactory()
        resource = marketplace_factories.ResourceFactory(offering=offering)

        offering_user = marketplace_factories.OfferingUserFactory(
            offering=offering,
            user=user,
            username="roundtrip-user",
        )
        offering_user.backend_metadata = {"uidnumber": 7001, "primarygroup": 8001}
        offering_user.save(update_fields=["backend_metadata"])

        robot_account = marketplace_factories.RobotAccountFactory(
            resource=resource,
            username="roundtrip-robot",
            type="cicd",
            keys=["ssh-rsa AAAA robot@example.com"],
            backend_metadata={"uidnumber": 7100},
        )
        robot_account.users.add(user)

        group = OfferingUserGroup.objects.create(
            offering=offering, backend_metadata={"gid": 8501}
        )
        group.projects.add(project)

        # Export
        export_path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", export_path, stdout=StringIO())

        # Cleanup
        call_command("cleanup_structure", stdout=StringIO())
        self.assertEqual(OfferingUser.objects.count(), 0)
        self.assertEqual(RobotAccount.objects.count(), 0)
        self.assertEqual(OfferingUserGroup.objects.count(), 0)

        # Import
        call_command("import_structure", "-i", export_path, stdout=StringIO())

        restored_offering_user = OfferingUser.objects.get(uuid=offering_user.uuid)
        self.assertEqual(
            restored_offering_user.backend_metadata,
            {"uidnumber": 7001, "primarygroup": 8001},
        )

        restored_robot = RobotAccount.objects.get(uuid=robot_account.uuid)
        self.assertEqual(restored_robot.username, "roundtrip-robot")
        self.assertEqual(restored_robot.backend_metadata, {"uidnumber": 7100})
        self.assertEqual(
            [u.uuid for u in restored_robot.users.all()],
            [user.uuid],
        )

        restored_group = OfferingUserGroup.objects.get(backend_metadata__gid=8501)
        self.assertEqual(restored_group.offering.uuid, offering.uuid)
        self.assertEqual(
            [p.uuid for p in restored_group.projects.all()],
            [project.uuid],
        )

    def test_import_auth_tokens_replaces_auto_created_token(self):
        """Importing a declared token must replace the user's existing token.

        Importing users auto-creates a token per user, so without replacement
        a preset could never pin a deterministic token value.
        """
        from rest_framework.authtoken.models import Token

        user = structure_factories.UserFactory()
        Token.objects.filter(user=user).delete()
        Token.objects.create(user=user, key="0" * 40)

        declared_key = "e2e0abababababababababababababababababab"
        data = {
            "auth_tokens": [
                {
                    "key": declared_key,
                    "user_uuid": user.uuid.hex,
                    "created": "2026-01-01T00:00:00Z",
                }
            ]
        }
        self._create_test_json(data)

        self._call_import_command("-i", self.test_file_path)

        token = Token.objects.get(user=user)
        self.assertEqual(token.key, declared_key)


class ImportWorkflowEngineStateTest(TestCase):
    """The importer seeds per-call workflow step config and per-proposal
    workflow step instances — engine state otherwise created only by the
    runtime submit/advance actions, so absent from directly-imported presets.
    """

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.test_file_path = os.path.join(self.temp_dir, "test_structure.json")

    def tearDown(self):
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    def _run(self, data, **options):
        with open(self.test_file_path, "w") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        output = StringIO()
        call_command(
            "import_structure", input=self.test_file_path, stdout=output, **options
        )
        return output.getvalue()

    def test_seeds_step_config_and_instances(self):
        proposal = proposal_factories.ProposalFactory()
        call = proposal.round.call
        actor = structure_factories.UserFactory()

        self._run(
            {
                "call_workflow_steps": [
                    {
                        "call_uuid": call.uuid.hex,
                        "step": "expert_review",
                        "is_enabled": True,
                        "blind_review": True,
                        "responsible_role": "reviewer",
                        "transition_mode": "manual",
                    },
                ],
                "proposal_workflow_step_instances": [
                    {
                        "uuid": "cf000000000000000000000000000001",
                        "proposal_uuid": proposal.uuid.hex,
                        "step": "administrative_check",
                        "status": "completed",
                        "outcome": "eligible",
                        "completed_by_uuid": actor.uuid.hex,
                    },
                    {
                        "uuid": "cf000000000000000000000000000002",
                        "proposal_uuid": proposal.uuid.hex,
                        "step": "expert_review",
                        "status": "active",
                    },
                ],
            }
        )

        # Step config overrides the row auto-seeded by the call's post-save
        # signal (matched by call + step, not uuid).
        step = CallWorkflowStep.objects.get(call=call, key="expert_review")
        self.assertTrue(step.is_enabled)
        self.assertTrue(step.blind_review)

        instances = ProposalWorkflowStepInstance.objects.filter(proposal=proposal)
        self.assertEqual(instances.count(), 2)
        completed = instances.get(step="administrative_check")
        self.assertEqual(completed.status, "completed")
        self.assertEqual(completed.outcome, "eligible")
        self.assertEqual(completed.completed_by, actor)
        self.assertEqual(instances.get(step="expert_review").status, "active")

        # The active instance keeps the proposal's workflow_step pointer in sync.
        proposal.refresh_from_db()
        self.assertEqual(proposal.workflow_step, "expert_review")

    def _reading_call(self):
        """A proposal on a call whose expert review reads the administrative
        check, as a call manager would have set it."""
        proposal = proposal_factories.ProposalFactory()
        self._run(
            {
                "call_workflow_steps": [
                    {
                        "call_uuid": proposal.round.call.uuid.hex,
                        "step": "expert_review",
                        "is_enabled": True,
                        "input_steps": ["administrative_check"],
                    },
                ],
            }
        )
        return proposal

    def _instances(self, proposal, review_row=None, **options):
        return self._run(
            {
                "proposal_workflow_step_instances": [
                    {
                        "uuid": "cf000000000000000000000000000011",
                        "proposal_uuid": proposal.uuid.hex,
                        "step": "administrative_check",
                        "status": "completed",
                        "outcome": "eligible",
                    },
                    {
                        "uuid": "cf000000000000000000000000000012",
                        "proposal_uuid": proposal.uuid.hex,
                        "step": "expert_review",
                        "status": "active",
                        **(review_row or {}),
                    },
                ],
            },
            **options,
        )

    def _input_keys(self, instance_uuid):
        instance = ProposalWorkflowStepInstance.objects.get(uuid=instance_uuid)
        return sorted(step.key for step in instance.input_steps.all())

    def test_an_instance_reads_its_call_steps_inputs(self):
        # As submission fixes them: a preset proposal's reviewers read the
        # steps before theirs, as a proposal submitted now would.
        proposal = self._reading_call()
        self._instances(proposal)
        self.assertEqual(
            self._input_keys("cf000000000000000000000000000012"),
            ["administrative_check"],
        )
        self.assertEqual(self._input_keys("cf000000000000000000000000000011"), [])
        # The engine finds the input through them.
        review = ProposalWorkflowStepInstance.objects.get(
            uuid="cf000000000000000000000000000012"
        )
        self.assertEqual(
            [i.step for i in contributions.input_instances(review)],
            ["administrative_check"],
        )

    def test_an_instance_reads_the_inputs_its_row_names(self):
        # A proposal's path was fixed when it was submitted: an export keeps
        # it, though the call step has changed since.
        proposal = self._reading_call()
        self._instances(proposal, {"input_steps": ["technical_assessment"]})
        self.assertEqual(
            self._input_keys("cf000000000000000000000000000012"),
            ["technical_assessment"],
        )

    def test_an_updated_instance_keeps_its_inputs_unless_its_row_names_them(self):
        # Its inputs were fixed when its proposal was submitted; the call
        # step reading something else since does not change them.
        proposal = self._reading_call()
        self._instances(proposal, {"input_steps": ["technical_assessment"]})
        self._instances(proposal, update=True)
        self.assertEqual(
            self._input_keys("cf000000000000000000000000000012"),
            ["technical_assessment"],
        )
        self._instances(proposal, {"input_steps": []}, update=True)
        self.assertEqual(self._input_keys("cf000000000000000000000000000012"), [])

    def test_an_instance_moved_to_another_step_reads_that_steps_inputs(self):
        # Its old inputs belong to the step it was: moved by an update that
        # names none, it takes those of the step it is now.
        proposal = self._reading_call()
        self._instances(proposal, {"input_steps": ["technical_assessment"]})
        call = proposal.round.call
        CallWorkflowStep.objects.get(call=call, key="panel_review").input_steps.set(
            [CallWorkflowStep.objects.get(call=call, key="expert_review")]
        )
        self._instances(proposal, {"step": "panel_review"}, update=True)
        self.assertEqual(
            self._input_keys("cf000000000000000000000000000012"), ["expert_review"]
        )

    def test_an_export_of_a_reordered_call_imports_with_its_inputs(self):
        # Submitted while its review read the administrative check; then the
        # call's review stopped reading it and the check moved after it. The
        # export names the check, which the call now orders after the review:
        # the row imports, and the instance keeps the input. (The importer
        # orders instances by the call's current order, so the engine does
        # not read it.)
        proposal = proposal_factories.ProposalFactory()
        call = proposal.round.call
        review = CallWorkflowStep.objects.get(call=call, key="expert_review")
        check = CallWorkflowStep.objects.get(call=call, key="administrative_check")
        review.input_steps.set([check])
        workflow_service.create_step_instances(proposal)
        instance = ProposalWorkflowStepInstance.objects.get(
            proposal=proposal, call_step=review
        )
        review.input_steps.clear()
        CallWorkflowStep.check_reader_order(check.pk, 99)
        check.order = 99
        check.save(update_fields=["order"])

        exported = os.path.join(self.temp_dir, "exported.json")
        call_command("export_structure", "-o", exported, stdout=StringIO())
        with open(exported) as f:
            rows = [
                row
                for row in json.load(f)["proposal_workflow_step_instances"]
                if row["proposal_uuid"] == proposal.uuid.hex
            ]
        ProposalWorkflowStepInstance.objects.filter(proposal=proposal).delete()

        output = self._run({"proposal_workflow_step_instances": rows})
        self.assertNotIn("Failed to import", output)
        self.assertEqual(
            ProposalWorkflowStepInstance.objects.filter(proposal=proposal).count(),
            len(rows),
        )
        self.assertEqual(self._input_keys(instance.uuid.hex), ["administrative_check"])

    def test_an_instance_naming_an_input_it_cannot_read_is_not_imported(self):
        proposal = self._reading_call()
        for input_steps in (["no_such_step"], ["expert_review"]):
            output = self._instances(proposal, {"input_steps": input_steps})
            self.assertIn(
                "Failed to import workflow step instance "
                "cf000000000000000000000000000012",
                output,
            )
            self.assertFalse(
                ProposalWorkflowStepInstance.objects.filter(
                    uuid="cf000000000000000000000000000012"
                ).exists()
            )

    def test_an_active_step_is_due_as_the_engine_makes_it(self):
        proposal = proposal_factories.ProposalFactory()
        call = proposal.round.call
        started = "2026-10-01T12:00:00+00:00"
        self._run(
            {
                "call_workflow_steps": [
                    {
                        "call_uuid": call.uuid.hex,
                        "step": "expert_review",
                        "is_enabled": True,
                        "duration_in_days": 21,
                    },
                ],
                "proposal_workflow_step_instances": [
                    {
                        "uuid": "cf000000000000000000000000000009",
                        "proposal_uuid": proposal.uuid.hex,
                        "step": "expert_review",
                        "status": "active",
                        "started_at": started,
                    },
                ],
            }
        )
        instance = ProposalWorkflowStepInstance.objects.get(
            uuid="cf000000000000000000000000000009"
        )
        self.assertEqual(
            instance.deadline,
            datetime.datetime.fromisoformat(started) + datetime.timedelta(days=21),
        )

    def test_evaluator_roles_and_a_step_assigning_two_of_them(self):
        call = proposal_factories.CallFactory()
        role_values = {
            "call_uuid": call.uuid.hex,
            "eligible_from": "call_role:panel_member",
            "max_holders": 1,
        }
        self._run(
            {
                "call_proposal_roles": [
                    {**role_values, "key": "lead", "name": "Lead rapporteur"},
                    {**role_values, "key": "second", "name": "Second rapporteur"},
                    # No call: skipped, and the rest still imports.
                    {"key": "orphan", "name": "Orphan"},
                ],
                "call_workflow_steps": [
                    {
                        "call_uuid": call.uuid.hex,
                        "key": "rapporteur-assignment",
                        "kind": "assignment",
                        "name": "Rapporteur assignment",
                        "assigns_roles": ["lead", "second"],
                        "order": 1,
                    },
                ],
            }
        )
        roles = {role.key: role for role in call.proposal_roles.all()}
        self.assertEqual(set(roles), {"lead", "second"})
        self.assertEqual(roles["lead"].name, "Lead rapporteur")
        self.assertEqual(roles["second"].max_holders, 1)
        step = CallWorkflowStep.objects.get(call=call, key="rapporteur-assignment")
        self.assertEqual(set(step.assigns_roles.all()), set(roles.values()))

        # Importing again updates a role in place rather than adding one.
        self._run(
            {
                "call_proposal_roles": [
                    {**role_values, "key": "lead", "name": "Lead", "min_holders": 1},
                ],
            }
        )
        self.assertEqual(call.proposal_roles.count(), 2)
        self.assertEqual(call.proposal_roles.get(key="lead").name, "Lead")

    def _role_and_steps(self, call, *steps):
        return self._run(
            {
                "call_proposal_roles": [
                    {
                        "call_uuid": call.uuid.hex,
                        "key": "rapporteur",
                        "name": "Rapporteur",
                        "eligible_from": "any_user",
                    }
                ],
                "call_workflow_steps": [
                    {
                        "call_uuid": call.uuid.hex,
                        "kind": "assessment",
                        "outcome_set": "done",
                        "contributor_source": "proposal_role:rapporteur",
                        "collects_reviewer_suggestions": True,
                        "completer": "proposal_role",
                        "completer_proposal_role": "rapporteur",
                        **step,
                    }
                    for step in steps
                ],
            }
        )

    def test_a_step_names_its_evaluator_role_by_key(self):
        call = proposal_factories.CallFactory()
        output = self._role_and_steps(
            call,
            {"key": "suggestions", "name": "Reviewer suggestions", "order": 1},
            {
                "key": "unknown-role",
                "name": "Unknown role",
                "contributor_source": "proposal_role:nobody",
            },
        )
        role = call.proposal_roles.get(key="rapporteur")
        step = CallWorkflowStep.objects.get(call=call, key="suggestions")
        # Stored by the identity the evaluator-role resolver reads.
        self.assertEqual(step.contributor_source, f"proposal_role:{role.pk}")
        self.assertTrue(step.collects_reviewer_suggestions)
        self.assertFalse(
            CallWorkflowStep.objects.filter(call=call, key="unknown-role").exists()
        )
        self.assertIn("Failed to import call workflow step unknown-role", output)

    def test_a_lead_only_step_needs_a_role_with_a_lead(self):
        call = proposal_factories.CallFactory()
        lead_only = {
            "collects_reviewer_suggestions": False,
            "contributors_lead_only": True,
        }
        output = self._role_and_steps(
            call, {"key": "no-lead", "name": "No lead", **lead_only}
        )
        self.assertFalse(
            CallWorkflowStep.objects.filter(call=call, key="no-lead").exists()
        )
        self.assertIn("Failed to import call workflow step no-lead", output)

        call.proposal_roles.update(allows_lead=True)
        self._run(
            {
                "call_workflow_steps": [
                    {
                        "call_uuid": call.uuid.hex,
                        "key": "consolidated",
                        "name": "Consolidated report",
                        "kind": "assessment",
                        "outcome_set": "done",
                        "contributor_source": "proposal_role:rapporteur",
                        "completer": "proposal_role",
                        "completer_proposal_role": "rapporteur",
                        **lead_only,
                    }
                ]
            }
        )
        step = CallWorkflowStep.objects.get(call=call, key="consolidated")
        self.assertTrue(step.contributors_lead_only)

    def test_steps_are_checked_as_the_api_checks_them(self):
        call = proposal_factories.CallFactory()
        output = self._role_and_steps(
            call,
            # Its completer would read every suggestion.
            {
                "key": "read-by-reviewers",
                "name": "Read by reviewers",
                "completer": "reviewer",
                "completer_proposal_role": None,
            },
            # Only an assessment step's report is released.
            {
                "key": "released-decision",
                "name": "Released decision",
                "kind": "decision",
                "outcome_set": "",
                "contributor_source": "none",
                "collects_reviewer_suggestions": False,
                "completer": "call_manager",
                "completer_proposal_role": None,
                "release_to_applicant": True,
            },
        )
        for key in ("read-by-reviewers", "released-decision"):
            self.assertFalse(
                CallWorkflowStep.objects.filter(call=call, key=key).exists(), key
            )
            self.assertIn(f"Failed to import call workflow step {key}", output)

    def test_steps_of_one_kind_under_names_of_their_own(self):
        proposal = proposal_factories.ProposalFactory()
        call = proposal.round.call

        self._run(
            {
                "call_workflow_steps": [
                    {
                        "call_uuid": call.uuid.hex,
                        "key": "individual-report",
                        "kind": "assessment",
                        "name": "Individual report",
                        "completer": "reviewer",
                        "order": 1,
                    },
                    {
                        "call_uuid": call.uuid.hex,
                        "key": "consolidated-report",
                        "kind": "assessment",
                        "name": "Consolidated report",
                        "outcome_set": "done",
                        "order": 2,
                    },
                ],
                "proposal_workflow_step_instances": [
                    {
                        "uuid": "cf000000000000000000000000000003",
                        "proposal_uuid": proposal.uuid.hex,
                        "step": "consolidated-report",
                        "status": "active",
                    },
                    # The call was never given an award response step.
                    {
                        "uuid": "cf000000000000000000000000000004",
                        "proposal_uuid": proposal.uuid.hex,
                        "step": "award_response",
                        "status": "skipped",
                    },
                ],
            }
        )

        self.assertEqual(
            list(
                CallWorkflowStep.objects.filter(call=call).values_list(
                    "key", "kind", "name", "order"
                )
            ),
            [
                ("administrative_check", "decision", "Administrative check", 0),
                ("individual-report", "assessment", "Individual report", 1),
                ("consolidated-report", "assessment", "Consolidated report", 2),
                ("technical_assessment", "assessment", "Technical assessment", 3),
                ("expert_review", "assessment", "Expert review", 4),
                ("panel_review", "decision", "Panel review", 5),
                ("allocation_decision", "decision", "Allocation decision", 6),
                ("award_response", "applicant_action", "Award response", 7),
            ],
        )
        self.assertFalse(
            CallWorkflowStep.objects.get(call=call, key="award_response").is_enabled
        )
        consolidated = CallWorkflowStep.objects.get(
            call=call, key="consolidated-report"
        )
        self.assertEqual(consolidated.outcome_set, "done")
        self.assertEqual(consolidated.completer, "reviewer")
        proposal.refresh_from_db()
        self.assertEqual(proposal.current_step.call_step, consolidated)

    def test_contribution_settings_and_review_contributions(self):
        proposal = proposal_factories.ProposalFactory()
        call = proposal.round.call
        review = proposal_factories.ReviewFactory(proposal=proposal, state="submitted")

        self._run(
            {
                "call_workflow_steps": [
                    {
                        "call_uuid": call.uuid.hex,
                        "key": "technical_assessment",
                        "is_enabled": True,
                        "contributor_source": "requested_offering_team",
                        "per_requested_offering": True,
                        "outcome_set": "per_offering",
                        "on_negative": "continue",
                    },
                    {
                        "call_uuid": call.uuid.hex,
                        "key": "expert_review",
                        "is_enabled": True,
                        "min_reviewers": 2,
                        "max_contributions": 3,
                    },
                ],
                "proposal_workflow_step_instances": [
                    {
                        "uuid": "cf000000000000000000000000000005",
                        "proposal_uuid": proposal.uuid.hex,
                        "step": "expert_review",
                        "status": "active",
                    },
                ],
            }
        )

        technical = CallWorkflowStep.objects.get(call=call, key="technical_assessment")
        self.assertEqual(technical.contributor_source, "requested_offering_team")
        self.assertTrue(technical.per_requested_offering)
        self.assertEqual(technical.outcome_set, "per_offering")
        self.assertEqual(technical.on_negative, "continue")
        expert = CallWorkflowStep.objects.get(call=call, key="expert_review")
        self.assertEqual(expert.min_contributions, 2)
        self.assertEqual(expert.max_contributions, 3)
        review.refresh_from_db()
        self.assertEqual(review.contribution.proposal_step.call_step, expert)

    def test_a_step_the_api_would_refuse_is_not_imported(self):
        # A step assessed per requested offering takes one contribution from
        # each: a maximum is refused by the API, and so on import.
        proposal = proposal_factories.ProposalFactory()
        call = proposal.round.call
        self._run(
            {
                "call_workflow_steps": [
                    {
                        "call_uuid": call.uuid.hex,
                        "key": "technical_assessment",
                        "is_enabled": True,
                        "contributor_source": "requested_offering_team",
                        "per_requested_offering": True,
                        "max_contributions": 3,
                    },
                ],
            }
        )
        technical = CallWorkflowStep.objects.get(call=call, key="technical_assessment")
        self.assertIsNone(technical.max_contributions)

    def test_step_answers_kept_on_the_proposal_become_contributions(self):
        proposal = proposal_factories.ProposalFactory()
        call = proposal.round.call
        checklist = checklist_factories.ChecklistFactory()
        question = checklist_factories.QuestionFactory(
            checklist=checklist, required=True
        )
        CallWorkflowStep.objects.filter(call=call, key="technical_assessment").update(
            is_enabled=True, checklist=checklist
        )
        completion = ChecklistCompletion.objects.create(
            scope_content_type=ContentType.objects.get_for_model(Proposal),
            scope_object_id=proposal.id,
            checklist=checklist,
        )
        first, second = structure_factories.UserFactory.create_batch(2)
        for user in (first, second):
            checklist_factories.AnswerFactory(
                completion=completion, question=question, user=user
            )

        self._run(
            {
                "proposal_workflow_step_instances": [
                    {
                        "uuid": "cf000000000000000000000000000006",
                        "proposal_uuid": proposal.uuid.hex,
                        "step": "technical_assessment",
                        "status": "active",
                    },
                ],
            }
        )

        instance = ProposalWorkflowStepInstance.objects.get(
            uuid="cf000000000000000000000000000006"
        )
        self.assertFalse(ChecklistCompletion.objects.filter(pk=completion.pk).exists())
        for user in (first, second):
            contribution = instance.contributions.get(contributor=user)
            self.assertEqual(contribution.status, "pending")
            answers = contribution.get_checklist_completion(checklist).answers.all()
            self.assertEqual([a.user for a in answers], [user])

    def test_contribution_answers_round_trip_by_uuid(self):
        from waldur_mastermind.demo_presets.management.commands.export_structure import (
            Command as ExportCommand,
        )
        from waldur_mastermind.proposal.models import StepContribution

        proposal = proposal_factories.ProposalFactory()
        other = proposal_factories.ProposalFactory()
        checklist = checklist_factories.ChecklistFactory()
        question = checklist_factories.QuestionFactory(checklist=checklist)
        user = structure_factories.UserFactory()
        completion = proposal_factories.contribution_completion(
            proposal, "technical_assessment", user, checklist
        )
        checklist_factories.AnswerFactory(
            completion=completion, question=question, user=user, answer_data="Fits"
        )
        blank = checklist_factories.QuestionFactory(checklist=checklist)
        completion.left_blank.add(blank)
        contribution = StepContribution.objects.get(id=completion.scope_object_id)
        exporter = ExportCommand()
        data = {
            "step_contributions": exporter.export_step_contributions(),
            "checklist_completions": exporter.export_checklist_completions(),
            "answers": exporter.export_answers(),
        }
        self.assertEqual(
            data["checklist_completions"][0]["scope_object_uuid"],
            contribution.uuid.hex,
        )

        # Another deployment: the contribution's id is another proposal's.
        old_id, old_uuid = contribution.id, contribution.uuid.hex
        completion.delete()
        contribution.delete()
        other_instance = proposal_factories.ProposalWorkflowStepInstanceFactory(
            proposal=other, step="technical_assessment"
        )
        squatter = StepContribution.objects.create(
            id=old_id, proposal_step=other_instance, contributor=user
        )

        self._run(data)

        restored = StepContribution.objects.get(uuid=old_uuid)
        self.assertEqual(restored.proposal_step.proposal, proposal)
        self.assertEqual(
            restored.get_checklist_completion(checklist).answers.get().answer_data,
            "Fits",
        )
        self.assertEqual(
            list(restored.get_checklist_completion(checklist).left_blank.all()),
            [blank],
        )
        self.assertIsNone(squatter.get_checklist_completion(checklist))

    def _assessments(self, *extra):
        """A step with an offering's own slot, and rows for it and ``extra``."""
        proposal = proposal_factories.ProposalFactory()
        instance = proposal_factories.ProposalWorkflowStepInstanceFactory(
            proposal=proposal,
            step="technical_assessment",
            status=WorkflowStepInstanceStatuses.COMPLETED,
            outcome="feasible",
        )
        requested = proposal_factories.RequestedOfferingFactory(
            call=proposal.round.call
        )
        rows = [
            {
                "uuid": f"cf5000000000000000000000000000{number:02d}",
                "proposal_uuid": proposal.uuid.hex,
                "step": "technical_assessment",
                "requested_offering_uuid": requested.uuid.hex,
                "contributor_uuid": structure_factories.UserFactory().uuid.hex,
                "status": "submitted",
                "outcome": outcome,
                **values,
            }
            for number, (outcome, values) in enumerate([("accepted", {}), *extra])
        ]
        return instance, rows

    def test_additional_assessments_of_an_offering_round_trip(self):
        from waldur_mastermind.demo_presets.management.commands.export_structure import (
            Command as ExportCommand,
        )

        instance, rows = self._assessments(
            ("rejected", {"is_additional": True}),
            ("accepted", {"is_additional": True}),
        )
        self._run({"step_contributions": rows})

        def stored():
            return {
                c.uuid.hex: (c.is_additional, c.outcome, c.contributor.uuid.hex)
                for c in instance.contributions.all()
            }

        expected = {
            row["uuid"]: (
                row.get("is_additional", False),
                row["outcome"],
                row["contributor_uuid"],
            )
            for row in rows
        }
        self.assertEqual(stored(), expected)
        instance.refresh_from_db()
        self.assertEqual(instance.outcome, "feasible")

        exported = ExportCommand().export_step_contributions()
        instance.contributions.all().delete()
        self._run({"step_contributions": exported})
        self.assertEqual(stored(), expected)

    def test_the_picked_assessment_round_trips(self):
        from waldur_mastermind.demo_presets.management.commands.export_structure import (
            Command as ExportCommand,
        )

        picker = structure_factories.UserFactory()
        picked = {
            "is_picked": True,
            "picked_by_uuid": picker.uuid.hex,
            "picked_at": "2026-05-04T10:00:00+00:00",
        }
        instance, rows = self._assessments(
            ("rejected", {"is_additional": True, **picked})
        )
        self._run({"step_contributions": rows})

        exported = ExportCommand().export_step_contributions()
        instance.contributions.all().delete()
        self._run({"step_contributions": exported})
        stored = instance.contributions.get(is_picked=True)
        self.assertEqual(stored.uuid.hex, rows[1]["uuid"])
        self.assertEqual(stored.picked_by, picker)
        self.assertEqual(stored.picked_at.isoformat(), picked["picked_at"])

        # A file with another pick moves it, on updating.
        for row in rows:
            row["is_picked"] = not row.get("is_picked")
        self._run({"step_contributions": rows}, update=True)
        self.assertEqual(
            instance.contributions.get(is_picked=True).uuid.hex, rows[0]["uuid"]
        )

    def test_a_stored_pick_changes_only_when_updating_with_another(self):
        instance, (own, other) = self._assessments(
            ("rejected", {"is_additional": True})
        )
        self._run({"step_contributions": [{**own, "is_picked": True}]})

        output = self._run({"step_contributions": [{**other, "is_picked": True}]})
        self.assertIn("without its pick", output)
        # A file from before there was a pick says nothing of it.
        self._run({"step_contributions": [own, other]}, update=True)
        self.assertEqual(
            instance.contributions.get(is_picked=True).uuid.hex, own["uuid"]
        )

    def test_a_second_unmarked_assessment_never_replaces_the_first(self):
        instance, rows = self._assessments(("rejected", {}))
        output = self._run({"step_contributions": rows})
        self.assertIn("mark a further assessment of an offering is_additional", output)
        kept = instance.contributions.get()
        self.assertEqual((kept.uuid.hex, kept.outcome), (rows[0]["uuid"], "accepted"))

        # Nor on importing the same file again, with or without updating.
        for options in ({}, {"update": True}):
            with self.subTest(options=options):
                self._run({"step_contributions": rows}, **options)
                kept = instance.contributions.get()
                self.assertEqual(
                    (kept.uuid.hex, kept.outcome), (rows[0]["uuid"], "accepted")
                )

    def test_a_dry_run_tells_a_second_unmarked_assessment_too(self):
        instance, rows = self._assessments(("rejected", {}))
        output = self._run({"step_contributions": rows}, dry_run=True)
        self.assertIn("mark a further assessment of an offering is_additional", output)
        self.assertFalse(instance.contributions.exists())

    def _stored_assessments(self, instance):
        return {
            c.uuid.hex: (c.is_additional, c.outcome)
            for c in instance.contributions.all()
        }

    def test_an_earlier_unmarked_row_never_replaces_the_stored_one(self):
        instance, (own, other) = self._assessments(("rejected", {}))
        self._run({"step_contributions": [own]})
        for options in ({"dry_run": True}, {}, {"update": True}):
            with self.subTest(options=options):
                output = self._run({"step_contributions": [other, own]}, **options)
                self.assertIn("of this file is stored in its slot", output)
                self.assertEqual(
                    self._stored_assessments(instance),
                    {own["uuid"]: (False, "accepted")},
                )

    def test_a_later_file_replaces_a_submitted_one_only_when_updating(self):
        instance, (own, other) = self._assessments(("rejected", {}))
        self._run({"step_contributions": [own]})
        for options in ({"dry_run": True}, {}):
            with self.subTest(options=options):
                output = self._run({"step_contributions": [other]}, **options)
                self.assertIn("already submitted, holds its slot", output)
                self.assertEqual(
                    self._stored_assessments(instance),
                    {own["uuid"]: (False, "accepted")},
                )
        self._run({"step_contributions": [other]}, update=True)
        self.assertEqual(
            self._stored_assessments(instance), {other["uuid"]: (False, "rejected")}
        )

    def test_a_row_with_a_review_keeps_its_offerings_slot(self):
        instance, (own, other) = self._assessments(("rejected", {}))
        review = proposal_factories.ReviewFactory(proposal=instance.proposal)
        own["review_uuid"] = review.uuid.hex
        self._run({"step_contributions": [own, other]}, update=True)
        self.assertEqual(
            self._stored_assessments(instance), {own["uuid"]: (False, "accepted")}
        )

    def test_marking_the_stored_one_additional_later(self):
        instance, (first, second) = self._assessments(("rejected", {}))
        self._run({"step_contributions": [first]})
        first["is_additional"] = True
        for rows in ([first, second], [second, first]):
            with self.subTest(first=rows[0]["uuid"]):
                # Without updating, the stored one stays the offering's own.
                self._run({"step_contributions": rows})
                self.assertEqual(
                    self._stored_assessments(instance),
                    {first["uuid"]: (False, "accepted")},
                )
        output = self._run(
            {"step_contributions": [second, first]}, dry_run=True, update=True
        )
        self.assertNotIn("Skipping step contribution", output)
        self._run({"step_contributions": [second, first]}, update=True)
        self.assertEqual(
            self._stored_assessments(instance),
            {first["uuid"]: (True, "accepted"), second["uuid"]: (False, "rejected")},
        )

        # And the other way round, both of them stored.
        first["is_additional"], second["is_additional"] = False, True
        self._run({"step_contributions": [first, second]}, update=True)
        self.assertEqual(
            self._stored_assessments(instance),
            {first["uuid"]: (False, "accepted"), second["uuid"]: (True, "rejected")},
        )

    def test_a_dry_run_takes_an_author_the_file_brings(self):
        instance, rows = self._assessments(
            ("rejected", {"is_additional": True, "contributor_uuid": "cf" * 16})
        )
        output = self._run({"step_contributions": rows}, dry_run=True)
        self.assertNotIn("Skipping step contribution", output)
        self.assertIn("is not in the database yet", output)
        self.assertFalse(instance.contributions.exists())

    def test_an_additional_assessment_needs_its_author(self):
        instance, rows = self._assessments(
            ("rejected", {"is_additional": True, "contributor_uuid": None})
        )
        output = self._run({"step_contributions": rows})
        self.assertIn("needs its requested offering and its contributor", output)
        self.assertEqual(instance.contributions.count(), 1)

    def test_answers_of_an_unknown_contribution_are_skipped(self):
        proposal = proposal_factories.ProposalFactory()
        checklist = checklist_factories.ChecklistFactory()
        completion = proposal_factories.contribution_completion(
            proposal,
            "technical_assessment",
            structure_factories.UserFactory(),
            checklist,
        )
        output = self._run(
            {
                "checklist_completions": [
                    {
                        "uuid": "cf0000000000000000000000000000aa",
                        "checklist_uuid": checklist.uuid.hex,
                        "scope_content_type": "proposal.stepcontribution",
                        "scope_object_id": completion.scope_object_id,
                    }
                ]
            }
        )
        self.assertIn("contribution (not named) not found", output)
        self.assertFalse(
            ChecklistCompletion.objects.filter(
                uuid="cf0000000000000000000000000000aa"
            ).exists()
        )

    def test_instance_without_uuid_is_skipped(self):
        proposal = proposal_factories.ProposalFactory()
        self._run(
            {
                "proposal_workflow_step_instances": [
                    {
                        "proposal_uuid": proposal.uuid.hex,
                        "step": "expert_review",
                        "status": "active",
                    },
                ],
            }
        )
        self.assertEqual(
            ProposalWorkflowStepInstance.objects.filter(proposal=proposal).count(), 0
        )


class ImportRetiredProposalFieldsTest(TestCase):
    """Dumps written before the proposal duration fields were dropped still
    carry their keys; the importer must load them and ignore those keys.
    """

    PROPOSAL_UUID = "cf100000000000000000000000000001"
    REVIEW_UUID = "cf200000000000000000000000000001"

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.test_file_path = os.path.join(self.temp_dir, "test_structure.json")

    def tearDown(self):
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    def test_old_duration_keys_are_ignored(self):
        round_obj = proposal_factories.RoundFactory()
        reviewer = structure_factories.UserFactory()
        data = {
            "proposals": [
                {
                    "uuid": self.PROPOSAL_UUID,
                    "round_uuid": round_obj.uuid.hex,
                    "name": "Legacy proposal",
                    "project_summary": "Summary",
                    "project_duration": 365,
                    "duration_in_days": 365,
                }
            ],
            "reviews": [
                {
                    "uuid": self.REVIEW_UUID,
                    "proposal_uuid": self.PROPOSAL_UUID,
                    "reviewer_uuid": reviewer.uuid.hex,
                    "comment_project_summary": "Well written",
                    "comment_project_duration": "Timeline seems optimistic",
                }
            ],
        }
        with open(self.test_file_path, "w") as f:
            json.dump(data, f)

        call_command("import_structure", input=self.test_file_path, stdout=StringIO())

        proposal = Proposal.objects.get(uuid=self.PROPOSAL_UUID)
        self.assertEqual(proposal.project_summary, "Summary")
        review = Review.objects.get(uuid=self.REVIEW_UUID)
        self.assertEqual(review.proposal, proposal)
        self.assertEqual(review.comment_project_summary, "Well written")


class ImportReviewCriteriaScoresTest(TestCase):
    """A dump names a review's criteria: their UUIDs are minted anew each time
    the call's workflow is imported."""

    REVIEW_UUID = "cf300000000000000000000000000001"

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.test_file_path = os.path.join(self.temp_dir, "test_structure.json")
        fixture = proposal_fixtures.ProposalFixture()
        self.proposal = fixture.proposal
        self.reviewer = fixture.reviewer_1
        step = CallWorkflowStep.review_step_for(self.proposal.round.call)
        self.relevance = WorkflowCriterion.objects.create(
            workflow_step=step, name="Relevance", order=0
        )
        self.feasibility = WorkflowCriterion.objects.create(
            workflow_step=step, name="Feasibility", order=1
        )

    def tearDown(self):
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    def _import(self, scores, update=False, state="submitted", **sections):
        data = {
            "reviews": [
                {
                    "uuid": self.REVIEW_UUID,
                    "proposal_uuid": self.proposal.uuid.hex,
                    "reviewer_uuid": self.reviewer.uuid.hex,
                    "state": state,
                    "summary_score": 4,
                    "criteria_scores": scores,
                }
            ],
            **sections,
        }
        with open(self.test_file_path, "w") as f:
            json.dump(data, f)
        output = StringIO()
        call_command(
            "import_structure",
            input=self.test_file_path,
            update=update,
            stdout=output,
        )
        return output.getvalue()

    def _key(self, criterion):
        return uuid.UUID(str(criterion.uuid)).hex

    def test_scores_are_stored_under_the_named_criteria(self):
        self._import({"Relevance": 5, "Feasibility": 3})
        review = Review.objects.get(uuid=self.REVIEW_UUID)
        self.assertEqual(
            review.criteria_scores,
            {self._key(self.relevance): 5, self._key(self.feasibility): 3},
        )

    def test_a_review_the_import_skips_keeps_its_scores(self):
        self._import({"Relevance": 5, "Feasibility": 3})
        self._import({"Relevance": 1, "Feasibility": 1})
        review = Review.objects.get(uuid=self.REVIEW_UUID)
        self.assertEqual(
            review.criteria_scores,
            {self._key(self.relevance): 5, self._key(self.feasibility): 3},
        )

    def test_an_update_rewrites_the_scores(self):
        self._import({"Relevance": 5, "Feasibility": 3})
        self._import({"Relevance": 1, "Feasibility": 2}, update=True)
        review = Review.objects.get(uuid=self.REVIEW_UUID)
        self.assertEqual(
            review.criteria_scores,
            {self._key(self.relevance): 1, self._key(self.feasibility): 2},
        )

    def test_a_score_the_database_refuses_fails_only_its_review(self):
        """jsonb holds no NaN: the review scored NaN fails, the next one is
        still scored."""
        other_uuid = "cf300000000000000000000000000002"
        with open(self.test_file_path, "w") as f:
            json.dump(
                {
                    "reviews": [
                        {
                            "uuid": review_uuid,
                            "proposal_uuid": self.proposal.uuid.hex,
                            "reviewer_uuid": reviewer.uuid.hex,
                            "state": "submitted",
                            "criteria_scores": {"Relevance": score},
                        }
                        for review_uuid, reviewer, score in [
                            (self.REVIEW_UUID, self.reviewer, float("nan")),
                            (other_uuid, structure_factories.UserFactory(), 4),
                        ]
                    ]
                },
                f,
            )
        output = StringIO()
        call_command("import_structure", input=self.test_file_path, stdout=output)

        self.assertEqual(
            Review.objects.get(uuid=other_uuid).criteria_scores,
            {self._key(self.relevance): 4},
        )
        failed = [
            line.split(":")[0]
            for line in output.getvalue().splitlines()
            if line.startswith("Failed to import review")
        ]
        self.assertEqual(failed, [f"Failed to import review {self.REVIEW_UUID}"])

    def test_scores_name_the_criteria_of_the_review_s_own_step(self):
        """Made, the review contributes to the active review step; its
        contribution, imported after it, moves it to a later one."""
        call = self.proposal.round.call
        main_step = self.relevance.workflow_step
        main_step.contributor_source = ContributorSources.ASSIGNED_REVIEWERS
        main_step.save(update_fields=["contributor_source"])
        later_step = proposal_factories.CallWorkflowStepFactory(
            call=call,
            key="second_review",
            kind=StepKinds.ASSESSMENT,
            contributor_source=ContributorSources.ASSIGNED_REVIEWERS,
            order=CallWorkflowStep.next_order(call.pk),
        )
        novelty = WorkflowCriterion.objects.create(
            workflow_step=later_step, name="Novelty", order=0
        )
        proposal_factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal,
            step=main_step.key,
            call_step=main_step,
            status=WorkflowStepInstanceStatuses.ACTIVE,
        )
        proposal_factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal,
            step=later_step.key,
            call_step=later_step,
            status=WorkflowStepInstanceStatuses.PENDING,
        )
        self._import(
            {"Novelty": 4},
            step_contributions=[
                {
                    "uuid": "cf400000000000000000000000000001",
                    "proposal_uuid": self.proposal.uuid.hex,
                    "step": later_step.key,
                    "review_uuid": self.REVIEW_UUID,
                    "contributor_uuid": self.reviewer.uuid.hex,
                }
            ],
        )
        review = Review.objects.get(uuid=self.REVIEW_UUID)
        self.assertEqual(review.contribution.proposal_step.call_step, later_step)
        self.assertEqual(review.criteria_scores, {self._key(novelty): 4})

    def test_scores_leave_the_imported_contribution_as_it_is(self):
        """Saved, a review would set its contribution's status from its own
        state, over the one the dump gives."""
        main_step = self.relevance.workflow_step
        main_step.contributor_source = ContributorSources.ASSIGNED_REVIEWERS
        main_step.save(update_fields=["contributor_source"])
        proposal_factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal,
            step=main_step.key,
            call_step=main_step,
            status=WorkflowStepInstanceStatuses.ACTIVE,
        )
        self._import(
            {"Relevance": 4},
            state="in_review",
            step_contributions=[
                {
                    "uuid": "cf400000000000000000000000000002",
                    "proposal_uuid": self.proposal.uuid.hex,
                    "step": main_step.key,
                    "review_uuid": self.REVIEW_UUID,
                    "contributor_uuid": self.reviewer.uuid.hex,
                    "status": StepContributionStatuses.DECLINED,
                }
            ],
        )
        review = Review.objects.get(uuid=self.REVIEW_UUID)
        self.assertEqual(review.criteria_scores, {self._key(self.relevance): 4})
        self.assertEqual(review.contribution.status, StepContributionStatuses.DECLINED)

    def test_a_criterion_the_step_lacks_is_reported(self):
        output = self._import({"Relevance": 5, "Novelty": 4})
        self.assertIn("no criterion named Novelty", output)
        review = Review.objects.get(uuid=self.REVIEW_UUID)
        self.assertEqual(review.criteria_scores, {})

    def test_export_names_the_criteria(self):
        self._import({"Relevance": 5, "Feasibility": 3})
        export_path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", export_path, stdout=StringIO())
        with open(export_path) as f:
            reviews = json.load(f)["reviews"]
        [exported] = [r for r in reviews if r["uuid"] == self.REVIEW_UUID]
        self.assertEqual(
            exported["criteria_scores"], {"Relevance": 5, "Feasibility": 3}
        )


class ImportStepCriteriaTest(TestCase):
    """A step entry's criteria are matched by name, as a review's scores name
    them, and stand for all of the step's criteria, as in the API."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.path = os.path.join(self.temp_dir, "test_structure.json")
        fixture = proposal_fixtures.ProposalFixture()
        self.proposal = fixture.proposal
        self.step = CallWorkflowStep.review_step_for(self.proposal.round.call)
        self.merit = WorkflowCriterion.objects.create(
            workflow_step=self.step, name="Merit", order=0, weight=3
        )

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _import(self, criteria, update=False, **sections):
        with open(self.path, "w") as f:
            json.dump(
                {
                    "call_workflow_steps": [
                        {
                            "call_uuid": self.step.call.uuid.hex,
                            "key": self.step.key,
                            "criteria": criteria,
                        }
                    ],
                    **sections,
                },
                f,
            )
        output = StringIO()
        call_command("import_structure", input=self.path, update=update, stdout=output)
        return output.getvalue()

    def _criteria(self):
        return sorted((c.name, c.order, c.weight) for c in self.step.criteria.all())

    def test_unlisted_criterion_goes(self):
        self._import([{"name": "Scientific merit", "order": 0, "weight": 1}])
        self.assertEqual(self._criteria(), [("Scientific merit", 0, 1)])

    def test_a_field_the_entry_leaves_out_keeps_its_value(self):
        self._import([{"name": "Merit", "order": 2}])
        self.assertEqual(self._criteria(), [("Merit", 2, 3)])

    def test_a_name_listed_twice_is_one_criterion(self):
        self._import(
            [
                {"name": "Impact", "order": 0, "weight": 1},
                {"name": "Impact", "order": 1, "weight": 2},
            ]
        )
        self.assertEqual(self._criteria(), [("Impact", 1, 2)])

    def test_an_entry_without_a_name_is_refused(self):
        output = self._import([{"order": 0, "weight": 2}])
        failures = [line for line in output.splitlines() if "Failed" in line]
        self.assertEqual(
            failures,
            [
                f"Failed to import call workflow step {self.step.key}: "
                "a criterion has no name"
            ],
        )
        self.assertEqual(self._criteria(), [("Merit", 0, 3)])

    def test_a_later_entry_for_the_step_stands(self):
        entry = {"call_uuid": self.step.call.uuid.hex, "key": self.step.key}
        with open(self.path, "w") as f:
            json.dump(
                {
                    "call_workflow_steps": [
                        {**entry, "criteria": []},
                        {**entry, "criteria": [{"name": "Merit"}]},
                    ]
                },
                f,
            )
        call_command("import_structure", input=self.path, stdout=StringIO())
        self.assertEqual(self._criteria(), [("Merit", 0, 3)])

    def test_unlisted_criterion_its_review_is_rescored_off_goes(self):
        review = proposal_factories.ReviewFactory(
            proposal=self.proposal,
            criteria_scores={contributions.criterion_key(self.merit): 4},
        )
        self._import(
            [{"name": "Impact", "order": 0, "weight": 1}],
            update=True,
            reviews=[
                {
                    "uuid": review.uuid.hex,
                    "proposal_uuid": self.proposal.uuid.hex,
                    "reviewer_uuid": review.reviewer.uuid.hex,
                    "state": review.state,
                    "criteria_scores": {"Impact": 3},
                }
            ],
        )
        self.assertEqual(self._criteria(), [("Impact", 0, 1)])
        review.refresh_from_db()
        impact = self.step.criteria.get(name="Impact")
        self.assertEqual(
            review.criteria_scores, {contributions.criterion_key(impact): 3}
        )

    def test_unlisted_criterion_a_review_is_scored_on_stays(self):
        proposal_factories.ReviewFactory(
            proposal=self.proposal,
            criteria_scores={contributions.criterion_key(self.merit): 4},
        )
        self._import([{"name": "Scientific merit", "order": 1, "weight": 1}])
        self.assertEqual(
            self._criteria(), [("Merit", 0, 3), ("Scientific merit", 1, 1)]
        )


class ImportConflictOfInterestTest(TestCase):
    """The importer writes past the model's validation, so what it fills in
    has to be a value the model knows [#1925]."""

    COI_UUID = "cc200000000000000000000000000001"

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        self.call = proposal_factories.CallFactory()
        self.reviewer = proposal_factories.ReviewerProfileFactory()

    def _run(self, **values):
        path = os.path.join(self.temp_dir, "test_structure.json")
        data = {
            "conflicts_of_interest": [
                {
                    "uuid": self.COI_UUID,
                    "reviewer_uuid": self.reviewer.uuid.hex,
                    "call_uuid": self.call.uuid.hex,
                    **values,
                }
            ]
        }
        with open(path, "w") as f:
            json.dump(data, f)
        output = StringIO()
        call_command("import_structure", input=path, stdout=output)
        return output.getvalue()

    def test_missing_values_are_filled_in_with_known_ones(self):
        self._run(coi_type=COITypes.SOC_MEMBER)
        conflict = ConflictOfInterest.objects.get(uuid=self.COI_UUID)
        self.assertEqual(conflict.severity, COISeverityLevels.POTENTIAL)
        self.assertEqual(
            conflict.detection_method, COIDetectionMethods.MANAGER_IDENTIFIED
        )
        self.assertEqual(conflict.status, COIStatuses.PENDING)

    def test_missing_severity_follows_the_rules_of_the_call(self):
        CallCOIConfiguration.objects.create(
            call=self.call, recusal_required_types=[COITypes.SOC_MEMBER]
        )
        self._run(coi_type=COITypes.SOC_MEMBER)
        conflict = ConflictOfInterest.objects.get(uuid=self.COI_UUID)
        self.assertEqual(conflict.severity, COISeverityLevels.REAL)

    def test_a_conflict_without_a_known_type_is_skipped(self):
        for values in ({}, {"coi_type": "coauthorship"}):
            with self.subTest(values=values):
                output = self._run(**values)
                self.assertIn("unknown coi_type", output)
                self.assertFalse(
                    ConflictOfInterest.objects.filter(uuid=self.COI_UUID).exists()
                )


class ImportCallCOIConfigurationTest(TestCase):
    """The importer writes the COI type-handling rules straight to the ORM, so
    it has to enforce the same invariant the API serializer does (WAL-9601).
    """

    CONFIG_UUID = "cc100000-0000-0000-0000-000000000001"

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.test_file_path = os.path.join(self.temp_dir, "test_structure.json")
        self.call = proposal_factories.CallFactory()

    def tearDown(self):
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    def _run(self, **rules):
        data = {
            "call_coi_configurations": [
                {
                    "uuid": self.CONFIG_UUID,
                    "call_uuid": self.call.uuid.hex,
                    **rules,
                }
            ]
        }
        with open(self.test_file_path, "w") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        output = StringIO()
        call_command("import_structure", input=self.test_file_path, stdout=output)
        return output.getvalue()

    def test_disjoint_rules_are_imported(self):
        self._run(
            recusal_required_types=[COITypes.INST_SAME],
            management_allowed_types=[COITypes.COMPET],
        )

        config = CallCOIConfiguration.objects.get(call=self.call)
        self.assertEqual(config.recusal_required_types, [COITypes.INST_SAME])
        self.assertEqual(config.management_allowed_types, [COITypes.COMPET])

    def test_type_used_in_two_rules_is_skipped(self):
        output = self._run(
            recusal_required_types=[COITypes.INST_SAME],
            management_allowed_types=[COITypes.INST_SAME],
        )

        self.assertFalse(CallCOIConfiguration.objects.filter(call=self.call).exists())
        self.assertIn("only be assigned to one rule", output)
        self.assertIn(COITypes.INST_SAME, output)

    def test_unknown_conflict_type_is_skipped(self):
        output = self._run(recusal_required_types=["NOT_A_REAL_COI_TYPE"])

        self.assertFalse(CallCOIConfiguration.objects.filter(call=self.call).exists())
        self.assertIn("unknown conflict types", output)
        self.assertIn("NOT_A_REAL_COI_TYPE", output)

    def test_every_problem_is_reported_in_one_pass(self):
        """A preset author should not have to fix one error to discover the next."""
        output = self._run(
            recusal_required_types=[COITypes.INST_SAME, "NOT_A_REAL_COI_TYPE"],
            management_allowed_types=[COITypes.INST_SAME],
        )

        self.assertIn("unknown conflict types", output)
        self.assertIn("only be assigned to one rule", output)

    def test_invitation_disclosure_level_is_imported(self):
        self._run(invitation_proposal_disclosure=ProposalDisclosureLevels.FULL_DETAILS)

        config = CallCOIConfiguration.objects.get(call=self.call)
        self.assertEqual(
            config.invitation_proposal_disclosure,
            ProposalDisclosureLevels.FULL_DETAILS,
        )

    def test_unknown_invitation_disclosure_level_is_skipped(self):
        output = self._run(invitation_proposal_disclosure="everything")

        self.assertFalse(CallCOIConfiguration.objects.filter(call=self.call).exists())
        self.assertIn("everything", output)


class ImportCallAssignmentConfigurationTest(TestCase):
    CONFIG_UUID = "c9100000000000000000000000000001"

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.test_file_path = os.path.join(self.temp_dir, "test_structure.json")
        self.call = proposal_factories.CallFactory()

    def tearDown(self):
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    def _run(self, *args, **fields):
        data = {
            "call_assignment_configurations": [
                {
                    "uuid": self.CONFIG_UUID,
                    "call_uuid": self.call.uuid.hex,
                    **fields,
                }
            ]
        }
        with open(self.test_file_path, "w") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        output = StringIO()
        call_command(
            "import_structure", *args, input=self.test_file_path, stdout=output
        )
        return output.getvalue()

    def test_non_default_values_are_imported(self):
        self._run(
            auto_reassign_on_decline=True,
            max_auto_reassign_attempts=5,
            assignment_expiration_days=14,
            send_reminder_before_expiry_days=3,
        )

        config = CallAssignmentConfiguration.objects.get(call=self.call)
        self.assertEqual(config.uuid.hex, self.CONFIG_UUID)
        self.assertTrue(config.auto_reassign_on_decline)
        self.assertEqual(config.max_auto_reassign_attempts, 5)
        self.assertEqual(config.assignment_expiration_days, 14)
        self.assertEqual(config.send_reminder_before_expiry_days, 3)

    def test_missing_fields_fall_back_to_model_defaults(self):
        self._run(assignment_expiration_days=10)

        config = CallAssignmentConfiguration.objects.get(call=self.call)
        self.assertEqual(config.assignment_expiration_days, 10)
        self.assertFalse(config.auto_reassign_on_decline)
        self.assertEqual(config.max_auto_reassign_attempts, 3)
        self.assertEqual(config.send_reminder_before_expiry_days, 2)

    def test_existing_configuration_is_updated_with_update_flag(self):
        self._run(assignment_expiration_days=10)
        self._run("--update", assignment_expiration_days=21)

        config = CallAssignmentConfiguration.objects.get(call=self.call)
        self.assertEqual(config.assignment_expiration_days, 21)

    def test_existing_configuration_is_kept_without_update_flag(self):
        self._run(assignment_expiration_days=10)
        self._run(assignment_expiration_days=21)

        config = CallAssignmentConfiguration.objects.get(call=self.call)
        self.assertEqual(config.assignment_expiration_days, 10)

    def test_invalid_value_is_skipped(self):
        output = self._run(assignment_expiration_days=-1)

        self.assertFalse(
            CallAssignmentConfiguration.objects.filter(call=self.call).exists()
        )
        self.assertIn("assignment_expiration_days", output)

    def test_unknown_call_is_skipped(self):
        self.call.delete()
        output = self._run(assignment_expiration_days=10)

        self.assertFalse(CallAssignmentConfiguration.objects.exists())
        self.assertIn("not found", output)


class CallConfigurationRoundTripTest(TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.export_path = os.path.join(self.temp_dir, "export.json")
        self.call = proposal_factories.CallFactory()

    def tearDown(self):
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    def test_export_then_import_preserves_both_configurations(self):
        coi = CallCOIConfiguration.objects.create(
            call=self.call,
            coauthorship_lookback_years=6,
            include_same_institution=False,
            recusal_required_types=[COITypes.INST_SAME],
            invitation_proposal_disclosure=ProposalDisclosureLevels.TITLES_AND_SUMMARIES,
        )
        assignment = CallAssignmentConfiguration.objects.create(
            call=self.call,
            auto_reassign_on_decline=True,
            max_auto_reassign_attempts=4,
            assignment_expiration_days=14,
            send_reminder_before_expiry_days=3,
        )
        fields = [
            f.name
            for model in (CallCOIConfiguration, CallAssignmentConfiguration)
            for f in model._meta.concrete_fields
        ]
        self.assertIn("invitation_proposal_disclosure", fields)

        def snapshot(instance):
            return {
                f.name: f.value_from_object(instance)
                for f in type(instance)._meta.concrete_fields
                if f.name not in {"id", "created", "modified"}
            }

        expected_coi = snapshot(coi)
        expected_assignment = snapshot(assignment)

        call_command("export_structure", "-o", self.export_path, stdout=StringIO())
        CallCOIConfiguration.objects.all().delete()
        CallAssignmentConfiguration.objects.all().delete()
        call_command("import_structure", "-i", self.export_path, stdout=StringIO())

        self.assertEqual(
            snapshot(CallCOIConfiguration.objects.get(call=self.call)), expected_coi
        )
        self.assertEqual(
            snapshot(CallAssignmentConfiguration.objects.get(call=self.call)),
            expected_assignment,
        )

    def test_export_then_import_keeps_where_the_team_is_named(self):
        Call.objects.filter(pk=self.call.pk).update(
            team_scope=TeamScopes.ROUND, panel_reads=PanelReads.OWN_PANEL
        )
        call_command("export_structure", "-o", self.export_path, stdout=StringIO())
        with open(self.export_path, encoding="utf-8") as f:
            exported = json.load(f)
        [row] = [c for c in exported["calls"] if c["uuid"] == self.call.uuid.hex]
        self.assertEqual(row["team_scope"], TeamScopes.ROUND)
        self.assertEqual(row["panel_reads"], PanelReads.OWN_PANEL)

        Call.objects.filter(pk=self.call.pk).update(
            team_scope=TeamScopes.CALL, panel_reads=PanelReads.ALL
        )
        call_command(
            "import_structure", "-i", self.export_path, "--update", stdout=StringIO()
        )
        self.call.refresh_from_db()
        self.assertEqual(self.call.team_scope, TeamScopes.ROUND)
        self.assertEqual(self.call.panel_reads, PanelReads.OWN_PANEL)

    def test_export_then_import_keeps_expert_contracts(self):
        Call.objects.filter(pk=self.call.pk).update(requires_expert_contract=True)
        call_round = proposal_factories.RoundFactory(call=self.call)
        expert = structure_factories.UserFactory()
        signed = ExpertContract.objects.create(
            call=self.call,
            round=call_round,
            user=expert,
            signed_on=datetime.date(2026, 12, 1),
            reference="EHPC-2026-123",
        )
        ExpertContract.objects.create(call=self.call, user=expert)
        call_command("export_structure", "-o", self.export_path, stdout=StringIO())
        ExpertContract.objects.all().delete()
        Call.objects.filter(pk=self.call.pk).update(requires_expert_contract=False)
        call_command(
            "import_structure", "-i", self.export_path, "--update", stdout=StringIO()
        )
        self.call.refresh_from_db()
        self.assertTrue(self.call.requires_expert_contract)
        restored = ExpertContract.objects.get(uuid=signed.uuid)
        self.assertEqual(
            (restored.round, restored.user, restored.signed_on, restored.reference),
            (call_round, expert, datetime.date(2026, 12, 1), "EHPC-2026-123"),
        )
        unsigned = ExpertContract.objects.get(round__isnull=True)
        self.assertIsNone(unsigned.signed_on)


class AwardedResourcesRoundTripTest(TestCase):
    """What an allocation decision awards travels with the proposal."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.path = os.path.join(self.temp_dir, "structure.json")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_export_then_import_restores_the_award(self):
        requested = proposal_factories.RequestedResourceFactory(
            resource=None, limits={"cpu": 100}
        )
        proposal = requested.proposal
        proposal.awarded_resources_prefilled_at = timezone.now()
        proposal.save()
        awarded = AwardedResource.objects.create(
            proposal=proposal,
            requested_resource=requested,
            requested_offering=requested.requested_offering,
            plan=requested.requested_offering.plan,
            limits={"cpu": 40},
            attributes={"prepaid_duration_months": 3},
        )
        awarded_uuid = awarded.uuid.hex

        call_command("export_structure", "-o", self.path, stdout=StringIO())
        with open(self.path, encoding="utf-8") as f:
            data = json.load(f)
        exported = [
            row for row in data["awarded_resources"] if row["uuid"] == awarded_uuid
        ]
        self.assertEqual(len(exported), 1)
        self.assertEqual(exported[0]["limits"], {"cpu": 40})
        self.assertEqual(exported[0]["requested_resource_uuid"], requested.uuid.hex)

        awarded.delete()
        Proposal.objects.filter(pk=proposal.pk).update(
            awarded_resources_prefilled_at=None
        )
        call_command("import_structure", input=self.path, stdout=StringIO())

        restored = AwardedResource.objects.get(uuid=awarded_uuid)
        self.assertEqual(restored.proposal, proposal)
        self.assertEqual(restored.requested_resource, requested)
        self.assertEqual(restored.plan, requested.requested_offering.plan)
        self.assertEqual(restored.limits, {"cpu": 40})
        self.assertEqual(restored.attributes, {"prepaid_duration_months": 3})
        proposal.refresh_from_db()
        self.assertIsNotNone(proposal.awarded_resources_prefilled_at)

    def test_a_reference_that_is_not_found_is_reported(self):
        requested = proposal_factories.RequestedResourceFactory(
            resource=None, limits={"cpu": 100}
        )
        missing_plan = uuid.uuid4().hex
        missing_request = uuid.uuid4().hex
        missing_resource = uuid.uuid4().hex
        awarded_uuid = uuid.uuid4().hex
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "awarded_resources": [
                        {
                            "uuid": awarded_uuid,
                            "proposal_uuid": requested.proposal.uuid.hex,
                            "requested_offering_uuid": (
                                requested.requested_offering.uuid.hex
                            ),
                            "plan_uuid": missing_plan,
                            "requested_resource_uuid": missing_request,
                            "resource_uuid": missing_resource,
                            "limits": {"cpu": 40},
                        }
                    ]
                },
                f,
            )

        out = StringIO()
        call_command("import_structure", input=self.path, stdout=out)

        restored = AwardedResource.objects.get(uuid=awarded_uuid)
        self.assertIsNone(restored.plan)
        self.assertIsNone(restored.requested_resource)
        self.assertIsNone(restored.resource)
        output = out.getvalue()
        for missing in (missing_plan, missing_request, missing_resource):
            self.assertIn(missing, output)


class ImportCallPanelSeatsTest(TestCase):
    """The preset's panel seats: a call's chair and vice-chair, and the members
    and chair of its panels. Each must hold the panel member role on the call,
    as the API requires."""

    def setUp(self):
        self.call = proposal_fixtures.ProposalFixture().call
        self.members = [structure_factories.UserFactory() for _ in range(2)]
        for user in self.members:
            self.call.add_user(user, RoleEnum.CALL_PANEL_MEMBER)
        self.outsider = structure_factories.UserFactory()
        self.panel = CallPanel.objects.create(
            call=self.call, key="physics", name="Physics"
        )
        self.temp_dir = tempfile.mkdtemp()
        self.path = os.path.join(self.temp_dir, "seats.json")

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _import(self, data):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        output = StringIO()
        call_command("import_structure", "-i", self.path, stdout=output)
        return output.getvalue()

    def test_seats_the_chairs_and_the_panel(self):
        first, second = self.members
        self._import(
            {
                "call_panel_chairs": [
                    {
                        "call_uuid": self.call.uuid.hex,
                        "chair_uuid": first.uuid.hex,
                        "vice_chair_uuid": second.uuid.hex,
                    }
                ],
                "call_panels": [
                    {
                        "call_uuid": self.call.uuid.hex,
                        "key": "physics",
                        "member_uuids": [first.uuid.hex, second.uuid.hex],
                        "chair_uuid": second.uuid.hex,
                    }
                ],
            }
        )
        self.call.refresh_from_db()
        self.panel.refresh_from_db()
        self.assertEqual(self.call.panel_chair, first)
        self.assertEqual(self.call.panel_vice_chair, second)
        self.assertEqual(set(self.panel.members.all()), {first, second})
        self.assertEqual(self.panel.chair, second)

    def test_refuses_seats_for_someone_off_the_panel(self):
        output = self._import(
            {
                "call_panel_chairs": [
                    {
                        "call_uuid": self.call.uuid.hex,
                        "chair_uuid": self.outsider.uuid.hex,
                    }
                ],
                "call_panels": [
                    {
                        "call_uuid": self.call.uuid.hex,
                        "key": "physics",
                        "member_uuids": [self.outsider.uuid.hex],
                    }
                ],
            }
        )
        self.call.refresh_from_db()
        self.assertIsNone(self.call.panel_chair)
        self.assertFalse(self.panel.members.exists())
        self.assertIn("not a panel member of the call", output)


class ImportOpenStackNetworkingTest(TestCase):
    """The OpenStack data a tenant needs before a VM can be ordered in it."""

    NETWORK = "ae000000000000000000000000000001"
    SUBNET = "af000000000000000000000000000001"
    SECURITY_GROUP = "a6000000000000000000000000000001"
    INSTANCE = "ac000000000000000000000000000001"
    PORT = "a7000000000000000000000000000001"
    FLOATING_IP = "a8000000000000000000000000000001"

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.path = os.path.join(self.temp_dir, "structure.json")
        self.tenant = openstack_factories.TenantFactory()

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _import(self, data, *args):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        call_command("import_structure", "-i", self.path, *args, stdout=StringIO())

    def _structure(self, rules=None):
        settings_uuid = self.tenant.service_settings.uuid.hex
        tenant_uuid = self.tenant.uuid.hex
        return {
            "openstack_flavors": [
                {
                    "name": "m1.small",
                    "backend_id": "flavor-small",
                    "cores": 1,
                    "ram": 2048,
                    "disk": 20480,
                    "settings_uuid": settings_uuid,
                    "tenant_uuids": [tenant_uuid],
                }
            ],
            "openstack_images": [
                {
                    "name": "Ubuntu 22.04",
                    "backend_id": "image-ubuntu",
                    "min_disk": 10240,
                    "min_ram": 1024,
                    "settings_uuid": settings_uuid,
                    "tenant_uuids": [tenant_uuid],
                }
            ],
            "openstack_volume_types": [
                {
                    "name": "ssd",
                    "backend_id": "volume-type-ssd",
                    "settings_uuid": settings_uuid,
                    "tenant_uuids": [tenant_uuid],
                }
            ],
            "openstack_networks": [
                {
                    "uuid": self.NETWORK,
                    "name": "int-net",
                    "backend_id": "net-1",
                    "tenant_uuid": tenant_uuid,
                }
            ],
            "openstack_subnets": [
                {
                    "uuid": self.SUBNET,
                    "name": "sub-net",
                    "backend_id": "subnet-1",
                    "network_uuid": self.NETWORK,
                    "cidr": "192.168.10.0/24",
                    "gateway_ip": "192.168.10.1",
                    "allocation_pools": [
                        {"start": "192.168.10.10", "end": "192.168.10.200"}
                    ],
                }
            ],
            "openstack_security_groups": [
                {
                    "uuid": self.SECURITY_GROUP,
                    "name": "ssh",
                    "backend_id": "sg-ssh",
                    "tenant_uuid": tenant_uuid,
                    "rules": rules
                    or [
                        {
                            "direction": "ingress",
                            "protocol": "tcp",
                            "from_port": 22,
                            "to_port": 22,
                            "cidr": "0.0.0.0/0",
                        }
                    ],
                }
            ],
            "openstack_instances": [
                {
                    "uuid": self.INSTANCE,
                    "name": "vm-1",
                    "state": 3,
                    "tenant_uuid": tenant_uuid,
                    "cores": 1,
                    "ram": 2048,
                    "security_group_uuids": [self.SECURITY_GROUP],
                }
            ],
            "openstack_ports": [
                {
                    "uuid": self.PORT,
                    "name": "vm-1-port",
                    "backend_id": "port-1",
                    "tenant_uuid": tenant_uuid,
                    "network_uuid": self.NETWORK,
                    "subnet_uuid": self.SUBNET,
                    "instance_uuid": self.INSTANCE,
                    "fixed_ips": [
                        {"ip_address": "192.168.10.11", "subnet_id": "subnet-1"}
                    ],
                    "security_group_uuids": [self.SECURITY_GROUP],
                }
            ],
            "openstack_floating_ips": [
                {
                    "uuid": self.FLOATING_IP,
                    "name": "203.0.113.21",
                    "backend_id": "fip-1",
                    "tenant_uuid": tenant_uuid,
                    "address": "203.0.113.21",
                    "runtime_state": "ACTIVE",
                    "port_uuid": self.PORT,
                }
            ],
        }

    def test_flavors_images_and_volume_types_are_offered_in_listed_tenants(self):
        self._import(self._structure())

        self.assertEqual(
            list(self.tenant.flavors.values_list("name", flat=True)), ["m1.small"]
        )
        self.assertEqual(
            list(self.tenant.images.values_list("name", flat=True)), ["Ubuntu 22.04"]
        )
        self.assertEqual(
            list(self.tenant.volume_types.values_list("name", flat=True)), ["ssd"]
        )

    def test_instance_is_connected_to_subnet_security_group_and_floating_ip(self):
        self._import(self._structure())

        subnet = openstack_models.SubNet.objects.get(uuid=self.SUBNET)
        self.assertEqual(subnet.tenant, self.tenant)
        self.assertEqual(subnet.network.uuid.hex, self.NETWORK)
        self.assertEqual(subnet.cidr, "192.168.10.0/24")

        security_group = openstack_models.SecurityGroup.objects.get(
            uuid=self.SECURITY_GROUP
        )
        rule = security_group.rules.get()
        self.assertEqual((rule.protocol, rule.from_port, rule.to_port), ("tcp", 22, 22))

        instance = openstack_models.Instance.objects.get(uuid=self.INSTANCE)
        self.assertEqual(list(instance.security_groups.all()), [security_group])
        self.assertEqual(list(instance.internal_ips), ["192.168.10.11"])
        self.assertEqual(list(instance.external_ips), ["203.0.113.21"])
        port = openstack_models.Port.objects.get(uuid=self.PORT)
        self.assertEqual(list(port.security_groups.all()), [security_group])

    def test_reimport_skips_existing_rows_unless_updating(self):
        self._import(self._structure())
        http_rules = [
            {"direction": "ingress", "protocol": "tcp", "from_port": port}
            for port in (80, 443)
        ]

        self._import(self._structure(rules=http_rules))
        security_group = openstack_models.SecurityGroup.objects.get(
            uuid=self.SECURITY_GROUP
        )
        self.assertEqual(
            list(security_group.rules.values_list("from_port", flat=True)), [22]
        )
        self.assertEqual(openstack_models.Port.objects.count(), 1)

        self._import(self._structure(rules=http_rules), "--update")
        self.assertEqual(
            sorted(security_group.rules.values_list("from_port", flat=True)),
            [80, 443],
        )

    def test_export_import_roundtrip_keeps_tenant_networking(self):
        self._import(self._structure())
        export_path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", export_path, stdout=StringIO())

        call_command("cleanup_structure", stdout=StringIO())
        self.assertFalse(openstack_models.SubNet.objects.exists())

        call_command("import_structure", "-i", export_path, stdout=StringIO())

        tenant = openstack_models.Tenant.objects.get(uuid=self.tenant.uuid)
        self.assertEqual(tenant.flavors.count(), 1)
        self.assertEqual(tenant.images.count(), 1)
        self.assertEqual(tenant.volume_types.count(), 1)
        instance = openstack_models.Instance.objects.get(uuid=self.INSTANCE)
        self.assertEqual(
            [group.uuid.hex for group in instance.security_groups.all()],
            [self.SECURITY_GROUP],
        )
        self.assertEqual(list(instance.internal_ips), ["192.168.10.11"])
        self.assertEqual(list(instance.external_ips), ["203.0.113.21"])
        self.assertEqual(
            openstack_models.SecurityGroup.objects.get(
                uuid=self.SECURITY_GROUP
            ).rules.count(),
            1,
        )


class ImportProposalRecordTest(TestCase):
    """Proposals and rounds keep their identifiers and history dates, so a
    migrated or copied proposal is the one people already know."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.test_file_path = os.path.join(self.temp_dir, "test_structure.json")
        self.call = proposal_factories.CallFactory()

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _run(self, data, *args):
        with open(self.test_file_path, "w") as f:
            json.dump(data, f)
        output = StringIO()
        call_command(
            "import_structure", "-i", self.test_file_path, *args, stdout=output
        )
        return output.getvalue()

    def _round(self, **extra):
        return {
            "uuid": "ad000000000000000000000000000001",
            "call_uuid": self.call.uuid.hex,
            "start_time": "2026-01-01T00:00:00+00:00",
            "cutoff_time": "2026-02-01T00:00:00+00:00",
            **extra,
        }

    def _proposal(self, **extra):
        return {
            "uuid": "ae000000000000000000000000000001",
            "round_uuid": "ad000000000000000000000000000001",
            "name": "Imported proposal",
            "state": "accepted",
            **extra,
        }

    def test_slugs_and_dates_are_kept(self):
        sub_domain = structure_factories.ScienceSubDomainFactory(code="1.3")
        completer = structure_factories.UserFactory()
        self._run(
            {
                "rounds": [self._round(slug="2026B01")],
                "proposals": [
                    self._proposal(
                        slug="EHPC-BEN-2026B01-080",
                        submitted_at="2026-01-15T10:00:00+00:00",
                        science_sub_domain_code="1.3",
                        completed_by_uuid=completer.uuid.hex,
                        decision_held=True,
                    )
                ],
            }
        )

        round_obj = self.call.round_set.get()
        self.assertEqual(round_obj.slug, "2026B01")
        proposal = Proposal.objects.get(uuid="ae000000000000000000000000000001")
        self.assertEqual(proposal.slug, "EHPC-BEN-2026B01-080")
        self.assertEqual(
            proposal.submitted_at,
            datetime.datetime(2026, 1, 15, 10, tzinfo=datetime.UTC),
        )
        # A dump from before proposals had several fields: one at 100%.
        self.assertEqual(
            [(f.sub_domain, f.share) for f in proposal.science_fields.all()],
            [(sub_domain, 100)],
        )
        self.assertEqual(proposal.completed_by, completer)
        self.assertTrue(proposal.decision_held)

    def test_slug_is_generated_when_not_given(self):
        self._run({"rounds": [self._round()], "proposals": [self._proposal()]})

        proposal = Proposal.objects.get(uuid="ae000000000000000000000000000001")
        self.assertTrue(proposal.slug)

    def test_unknown_sub_domain_imports_the_proposal_without_one(self):
        output = self._run(
            {
                "rounds": [self._round()],
                "proposals": [self._proposal(science_sub_domain_code="9.99")],
            }
        )

        proposal = Proposal.objects.get(uuid="ae000000000000000000000000000001")
        self.assertFalse(proposal.science_fields.exists())
        self.assertIn("science sub-domain 9.99 not found", output)

    def test_science_fields_are_imported_with_their_shares(self):
        astro = structure_factories.ScienceSubDomainFactory(code="1.3")
        plasma = structure_factories.ScienceSubDomainFactory(code="1.4")
        output = self._run(
            {
                "rounds": [self._round()],
                "proposals": [
                    self._proposal(
                        science_fields=[
                            {"code": "1.4", "share": 70},
                            {"code": "9.99", "share": 10},
                            {"code": "1.3", "share": 20},
                        ]
                    )
                ],
            }
        )

        proposal = Proposal.objects.get(uuid="ae000000000000000000000000000001")
        self.assertEqual(
            [(f.sub_domain, f.share) for f in proposal.science_fields.all()],
            [(plasma, 70), (astro, 20)],
        )
        self.assertIn("science sub-domain 9.99 not found", output)

    def test_science_fields_over_100_are_left_out(self):
        structure_factories.ScienceSubDomainFactory(code="1.3")
        structure_factories.ScienceSubDomainFactory(code="1.4")
        output = self._run(
            {
                "rounds": [self._round()],
                "proposals": [
                    self._proposal(
                        science_fields=[
                            {"code": "1.3", "share": 70},
                            {"code": "1.4", "share": 70},
                        ]
                    )
                ],
            }
        )

        proposal = Proposal.objects.get(uuid="ae000000000000000000000000000001")
        self.assertFalse(proposal.science_fields.exists())
        self.assertIn("science fields refused", output)

    def test_a_share_out_of_range_or_missing_keeps_the_proposal(self):
        structure_factories.ScienceSubDomainFactory(code="1.3")
        structure_factories.ScienceSubDomainFactory(code="1.4")
        output = self._run(
            {
                "rounds": [self._round()],
                "proposals": [
                    self._proposal(
                        science_fields=[
                            {"code": "1.3", "share": 0},
                            {"code": "1.4"},
                        ]
                    )
                ],
            }
        )

        # The proposal is imported; only its fields are refused.
        proposal = Proposal.objects.get(uuid="ae000000000000000000000000000001")
        self.assertFalse(proposal.science_fields.exists())
        self.assertIn("science field 1.4 has no valid share", output)
        self.assertIn("science fields refused", output)

    def test_update_without_the_new_keys_keeps_stored_values(self):
        self._run(
            {
                "rounds": [self._round(slug="2026B01")],
                "proposals": [
                    self._proposal(
                        slug="EHPC-BEN-2026B01-080",
                        submitted_at="2026-01-15T10:00:00+00:00",
                    )
                ],
            }
        )

        # An older dump has neither key: an update must not blank them.
        self._run(
            {"rounds": [self._round()], "proposals": [self._proposal()]},
            "--update",
        )

        proposal = Proposal.objects.get(uuid="ae000000000000000000000000000001")
        self.assertEqual(proposal.slug, "EHPC-BEN-2026B01-080")
        self.assertIsNotNone(proposal.submitted_at)
        self.assertEqual(proposal.round.slug, "2026B01")

    def test_proposal_answers_follow_the_proposal_uuid(self):
        round_obj = proposal_factories.RoundFactory(call=self.call)
        named = proposal_factories.ProposalFactory(round=round_obj)
        other = proposal_factories.ProposalFactory(round=round_obj)
        checklist = checklist_factories.ChecklistFactory(
            checklist_type="proposal_compliance"
        )
        self._run(
            {
                "checklist_completions": [
                    {
                        "uuid": "ac000000000000000000000000000001",
                        "checklist_uuid": checklist.uuid.hex,
                        "scope_content_type": "proposal.proposal",
                        # The id it had in the deployment it came from.
                        "scope_object_id": other.id,
                        "scope_object_uuid": named.uuid.hex,
                    }
                ]
            }
        )
        completion = ChecklistCompletion.objects.get(
            uuid="ac000000000000000000000000000001"
        )
        self.assertEqual(completion.scope_object_id, named.id)

    def test_export_then_import_keeps_proposal_record(self):
        sub_domain = structure_factories.ScienceSubDomainFactory(code="2.1")
        round_obj = proposal_factories.RoundFactory(
            call=self.call,
            lifecycle_state="closed",
            closed_at=timezone.now(),
        )
        other = structure_factories.ScienceSubDomainFactory(code="2.2")
        proposal = proposal_factories.ProposalFactory(round=round_obj, state="accepted")
        proposal_factories.set_science_fields(proposal, (sub_domain, 60), (other, 40))
        Proposal.objects.filter(pk=proposal.pk).update(
            submitted_at=timezone.now(), slug="EHPC-REG-2026-001"
        )
        export_path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", export_path, stdout=StringIO())
        with open(export_path) as f:
            exported = json.load(f)
        Proposal.objects.filter(pk=proposal.pk).update(submitted_at=None, slug="X")
        proposal_factories.set_science_fields(proposal)
        type(round_obj).objects.filter(pk=round_obj.pk).update(
            lifecycle_state=None, closed_at=None
        )

        self._run(
            {"rounds": exported["rounds"], "proposals": exported["proposals"]},
            "--update",
        )

        proposal.refresh_from_db()
        round_obj.refresh_from_db()
        self.assertEqual(proposal.slug, "EHPC-REG-2026-001")
        self.assertIsNotNone(proposal.submitted_at)
        self.assertEqual(
            [(f.sub_domain, f.share) for f in proposal.science_fields.all()],
            [(sub_domain, 60), (other, 40)],
        )
        self.assertEqual(round_obj.lifecycle_state, "closed")
        self.assertIsNotNone(round_obj.closed_at)


class CallWorkflowRoundTripTest(TestCase):
    """A call's workflow and where its proposals stand in it survive an
    export into an empty deployment."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        manager = proposal_factories.CallManagingOrganisationFactory()
        self.call, _, _ = call_templates.import_template("extreme_scale", manager, None)
        round_obj = proposal_factories.RoundFactory(call=self.call)
        self.proposal = proposal_factories.ProposalFactory(
            round=round_obj, state="in_review"
        )
        self.applicant = structure_factories.UserFactory()
        self.proposal.add_user(self.applicant, ProposalRole.MANAGER)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _workflow(self):
        call = Call.objects.get(uuid=self.call.uuid)
        steps = {
            step.key: (
                step.kind,
                step.order,
                step.is_enabled,
                step.contributor_source.replace(
                    f"proposal_role:{step.completer_proposal_role_id}",
                    "proposal_role:<role>",
                )
                if step.completer_proposal_role_id
                else step.contributor_source,
                present(step.completer_proposal_role).key
                if step.completer_proposal_role_id
                else None,
                sorted(r.key for r in step.assigns_roles.all()),
                sorted(s.key for s in step.input_steps.all()),
                [(c.name, c.order, c.weight) for c in step.criteria.all()],
            )
            for step in CallWorkflowStep.objects.filter(call=call)
        }
        roles = sorted(CallProposalRole.objects.filter(call=call).values_list("key"))
        instances = sorted(
            ProposalWorkflowStepInstance.objects.filter(
                proposal__uuid=self.proposal.uuid
            ).values_list("step", "status", "outcome")
        )
        return steps, roles, instances

    def test_workflow_and_step_instances_round_trip(self):
        path = os.path.join(self.temp_dir, "seed.json")
        with open(path, "w") as f:
            json.dump(
                {
                    "proposal_workflow_step_instances": [
                        {
                            "uuid": "af000000000000000000000000000001",
                            "proposal_uuid": self.proposal.uuid.hex,
                            "step": "administrative_check",
                            "status": "completed",
                            "outcome": "eligible",
                        },
                        {
                            "uuid": "af000000000000000000000000000002",
                            "proposal_uuid": self.proposal.uuid.hex,
                            "step": "technical_assessment",
                            "status": "active",
                        },
                    ]
                },
                f,
            )
        call_command("import_structure", "-i", path, stdout=StringIO())
        CallWorkflowStep.objects.filter(call=self.call, key="scientific_review").update(
            is_enabled=False
        )
        before = self._workflow()
        self.assertIn(("technical_assessment", "active", None), before[2])

        export_path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", export_path, stdout=StringIO())
        call_command("cleanup_structure", stdout=StringIO())
        self.assertFalse(Call.objects.exists())
        call_command("import_structure", "-i", export_path, stdout=StringIO())

        self.assertEqual(self._workflow(), before)
        proposal = Proposal.objects.get(uuid=self.proposal.uuid)
        self.assertEqual(proposal.current_step.step, "technical_assessment")
        # The applicant's role keeps its proposal as its scope.
        self.assertTrue(
            UserRole.objects.filter(
                user__uuid=self.applicant.uuid,
                role__name=RoleEnum.PROPOSAL_MANAGER,
                object_id=proposal.pk,
                is_active=True,
            ).exists()
        )

    def _scores_by_name(self, review):
        names = {
            contributions.criterion_key(c): c.name
            for c in contributions.review_criteria(review)
        }
        return {names[key]: score for key, score in review.criteria_scores.items()}

    def test_criteria_scores_round_trip(self):
        step = CallWorkflowStep.review_step_for(self.call)
        criteria = list(step.criteria.all())
        self.assertTrue(criteria)
        review = proposal_factories.ReviewFactory(
            proposal=self.proposal,
            criteria_scores={
                contributions.criterion_key(c): index + 1
                for index, c in enumerate(criteria)
            },
        )
        before = self._scores_by_name(review)

        export_path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", export_path, stdout=StringIO())
        call_command("cleanup_structure", stdout=StringIO())
        call_command("import_structure", "-i", export_path, stdout=StringIO())

        imported = Review.objects.get(uuid=review.uuid)
        self.assertEqual(self._scores_by_name(imported), before)


class CreditDrawdownRoundTripTest(TestCase):
    """Usage can draw an organization credit below what its projects were
    allocated; that state survives an export into an empty deployment."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        customer = structure_factories.CustomerFactory()
        project = structure_factories.ProjectFactory(customer=customer)
        self.customer_credit = invoices_factories.CustomerCreditFactory(
            customer=customer, value=1000
        )
        self.project_credit = invoices_factories.ProjectCreditFactory(
            project=project, value=800
        )
        CustomerCredit.objects.filter(pk=self.customer_credit.pk).update(value=300)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_drawn_down_credit_round_trips(self):
        export_path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", export_path, stdout=StringIO())
        call_command("cleanup_structure", stdout=StringIO())
        self.assertFalse(ProjectCredit.objects.exists())
        call_command("import_structure", "-i", export_path, stdout=StringIO())

        customer_credit = CustomerCredit.objects.get(uuid=self.customer_credit.uuid)
        self.assertEqual(customer_credit.value, 300)
        project_credit = ProjectCredit.objects.get(uuid=self.project_credit.uuid)
        self.assertEqual(project_credit.value, 800)
        # The drawdown is in the credit's ledger, so the ledger and the lots
        # add up to its value.
        ledger_total = CreditTransaction.objects.filter(
            credit=customer_credit
        ).aggregate(sum=Sum("amount"))["sum"]
        self.assertEqual(ledger_total, 300)
        lots_total = customer_credit.lots.aggregate(sum=Sum("remaining"))["sum"]
        self.assertEqual(lots_total, 300)

    def test_drawn_down_credit_keeps_its_modified(self):
        modified = datetime.datetime(2024, 2, 1, tzinfo=datetime.UTC)
        CustomerCredit.objects.filter(pk=self.customer_credit.pk).update(
            modified=modified
        )
        export_path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", export_path, stdout=StringIO())
        call_command("cleanup_structure", stdout=StringIO())
        call_command("import_structure", "-i", export_path, stdout=StringIO())

        customer_credit = CustomerCredit.objects.get(uuid=self.customer_credit.uuid)
        self.assertEqual(customer_credit.value, 300)
        self.assertEqual(customer_credit.modified, modified)

    def test_updated_credit_keeps_its_ledger_at_its_value(self):
        export_path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", export_path, stdout=StringIO())
        call_command("cleanup_structure", stdout=StringIO())
        call_command("import_structure", "-i", export_path, stdout=StringIO())

        call_command(
            "import_structure", "-i", export_path, update=True, stdout=StringIO()
        )

        customer_credit = CustomerCredit.objects.get(uuid=self.customer_credit.uuid)
        self.assertEqual(customer_credit.value, 300)
        ledger_total = CreditTransaction.objects.filter(
            credit=customer_credit
        ).aggregate(sum=Sum("amount"))["sum"]
        self.assertEqual(ledger_total, 300)
        lots_total = customer_credit.lots.aggregate(sum=Sum("remaining"))["sum"]
        self.assertEqual(lots_total, 300)

    def test_a_malformed_drawdown_leaves_the_other_credits_drawn_down(self):
        customers = [structure_factories.CustomerFactory() for _ in range(3)]
        path = os.path.join(self.temp_dir, "credits.json")
        with open(path, "w") as f:
            json.dump(
                {
                    "customer_credits": [
                        {
                            "uuid": f"afc0000000000000000000000000000{i}",
                            "customer_uuid": customer.uuid.hex,
                            "value": "500",
                            "value_after_allocations": after,
                        }
                        for i, (customer, after) in enumerate(
                            zip(customers, ["lots", "-1", "200"]), start=1
                        )
                    ]
                },
                f,
            )
        output = StringIO()
        call_command("import_structure", "-i", path, stdout=output)

        self.assertEqual(
            [CustomerCredit.objects.get(customer=c).value for c in customers],
            [500, 500, 200],
        )
        failures = [line for line in output.getvalue().splitlines() if "Failed" in line]
        self.assertEqual(
            failures,
            [
                "Failed to import the drawdown of organization credit "
                "afc00000000000000000000000000001: value_after_allocations "
                "lots is not an amount of 0 or more",
                "Failed to import the drawdown of organization credit "
                "afc00000000000000000000000000002: value_after_allocations "
                "-1 is not an amount of 0 or more",
            ],
        )
        # A preset load counts them as errors.
        self.assertEqual(DemoPresetManager._count_import_errors(output.getvalue()), 2)

    def test_skipped_credit_keeps_its_value_and_lots(self):
        export_path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", export_path, stdout=StringIO())
        CustomerCredit.objects.filter(pk=self.customer_credit.pk).update(value=250)
        lots = sorted(self.customer_credit.lots.values_list("pk", flat=True))

        call_command("import_structure", "-i", export_path, stdout=StringIO())

        self.customer_credit.refresh_from_db()
        self.assertEqual(self.customer_credit.value, 250)
        self.assertEqual(
            sorted(self.customer_credit.lots.values_list("pk", flat=True)), lots
        )

    def test_credit_above_its_allocations_is_exported_as_it_is(self):
        CustomerCredit.objects.filter(pk=self.customer_credit.pk).update(value=900)
        export_path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", export_path, stdout=StringIO())
        with open(export_path) as f:
            [exported] = json.load(f)["customer_credits"]
        self.assertEqual(exported["value"], "900.00000")
        self.assertNotIn("value_after_allocations", exported)


class ImportCallTemplateLinkTest(TestCase):
    """A call built from a shipped template is linked to the template loaded
    from that preset, as a call created from a template in the UI is."""

    CALL_UUID = "cf400000000000000000000000000001"

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.path = os.path.join(self.temp_dir, "test_structure.json")
        manager = proposal_factories.CallManagingOrganisationFactory()
        with open(self.path, "w") as f:
            json.dump(
                {
                    "call_templates": [
                        {
                            "uuid": self.CALL_UUID,
                            "manager_uuid": manager.uuid.hex,
                            "template": "benchmark_access",
                        }
                    ]
                },
                f,
            )

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _template(self):
        return CallTemplate.objects.get(
            name=call_templates.template_name("benchmark_access")
        )

    def test_imported_call_is_linked_to_its_template(self):
        call_command("import_structure", input=self.path, stdout=StringIO())

        call = Call.objects.get(uuid=self.CALL_UUID)
        template = self._template()
        self.assertEqual(call.template, template)
        self.assertEqual(call.template_version, template.version)
        self.assertEqual(
            list(
                WorkflowVersion.objects.filter(call=call)
                .order_by("number")
                .values_list("reason", flat=True)
            ),
            [
                WorkflowVersion.Reasons.CREATED_FROM_TEMPLATE,
                WorkflowVersion.Reasons.IMPORTED,
            ],
        )

    def test_update_links_a_call_imported_without_its_template(self):
        call_command("import_structure", input=self.path, stdout=StringIO())
        Call.objects.filter(uuid=self.CALL_UUID).update(
            template=None, template_version=None
        )

        call_command("import_structure", input=self.path, stdout=StringIO())
        self.assertIsNone(Call.objects.get(uuid=self.CALL_UUID).template)

        call_command(
            "import_structure", input=self.path, update=True, stdout=StringIO()
        )
        call = Call.objects.get(uuid=self.CALL_UUID)
        self.assertEqual(call.template, self._template())
        self.assertEqual(call.template_version, self._template().version)


class ImportAnswersTest(TestCase):
    """Answers are written in bulk and each form is recounted once."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.path = os.path.join(self.temp_dir, "answers.json")
        proposal = proposal_factories.ProposalFactory()
        self.checklist = checklist_factories.ChecklistFactory()
        self.questions = [
            checklist_factories.QuestionFactory(checklist=self.checklist, required=True)
            for _ in range(2)
        ]
        self.completion = ChecklistCompletion.objects.create(
            scope_content_type=ContentType.objects.get_for_model(Proposal),
            scope_object_id=proposal.id,
            checklist=self.checklist,
        )
        self.user = structure_factories.UserFactory()

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _answer(self, question, **extra):
        return {
            "uuid": uuid.uuid4().hex,
            "user_uuid": self.user.uuid.hex,
            "question_uuid": question.uuid.hex,
            "completion_uuid": self.completion.uuid.hex,
            "answer_data": "yes",
            **extra,
        }

    def _run(self, answers, **options):
        with open(self.path, "w") as f:
            json.dump({"answers": answers}, f)
        output = StringIO()
        call_command("import_structure", input=self.path, stdout=output, **options)
        return output.getvalue()

    def test_answers_are_created_and_the_form_recounted(self):
        created = "2024-03-01T10:00:00+00:00"
        self._run([self._answer(q, created=created) for q in self.questions])

        answers = Answer.objects.filter(completion=self.completion)
        self.assertEqual(answers.count(), 2)
        self.assertTrue(all(a.created.isoformat() == created for a in answers))
        self.completion.refresh_from_db()
        self.assertTrue(self.completion.is_completed)

    def test_the_review_flag_is_computed_from_the_question(self):
        question = self.questions[0]
        question.always_requires_review = True
        question.save()

        self._run([self._answer(question, requires_review=False)])

        self.assertTrue(Answer.objects.get(question=question).requires_review)
        self.completion.refresh_from_db()
        self.assertTrue(self.completion.requires_review)
        self.assertFalse(self.completion.is_completed)

    def test_existing_answers_are_updated_only_with_update(self):
        answer = self._answer(self.questions[0])
        self._run([answer])

        self._run([{**answer, "answer_data": "no"}])
        self.assertEqual(Answer.objects.get(uuid=answer["uuid"]).answer_data, "yes")

        self._run([{**answer, "answer_data": "no"}], update=True)
        self.assertEqual(Answer.objects.get(uuid=answer["uuid"]).answer_data, "no")
        self.assertEqual(Answer.objects.count(), 1)

    def test_an_answer_of_an_unknown_user_is_skipped(self):
        output = self._run(
            [
                self._answer(self.questions[0], user_uuid=uuid.uuid4().hex),
                self._answer(self.questions[1]),
            ]
        )

        self.assertIn("not found", output)
        self.assertEqual(
            list(Answer.objects.values_list("question", flat=True)),
            [self.questions[1].pk],
        )

    def test_a_second_answer_to_a_question_in_a_form_is_skipped(self):
        stored = self._answer(self.questions[0])
        self._run([stored])

        output = self._run(
            [
                self._answer(self.questions[0]),
                self._answer(self.questions[1]),
                self._answer(self.questions[1]),
            ]
        )

        self.assertEqual(output.count("already has an answer"), 2)
        self.assertEqual(Answer.objects.filter(completion=self.completion).count(), 2)
        self.assertTrue(Answer.objects.filter(uuid=stored["uuid"]).exists())

    def test_a_dry_run_writes_nothing(self):
        self._run([self._answer(q) for q in self.questions], dry_run=True)

        self.assertFalse(Answer.objects.exists())
        self.completion.refresh_from_db()
        self.assertFalse(self.completion.is_completed)

    def test_queries_do_not_grow_with_the_answers(self):
        def queries(count):
            questions = checklist_factories.QuestionFactory.create_batch(
                count, checklist=self.checklist
            )
            with CaptureQueriesContext(connection) as context:
                self._run([self._answer(q) for q in questions])
            return len(context.captured_queries)

        queries(1)  # warm caches
        self.assertEqual(queries(3), queries(30))


class ImportProposalHistoryTest(TestCase):
    """What happened to a proposal: who held its evaluator roles, the
    requests for changes, its post-award runs, the steps' due dates in its
    round and the events filed on it, written as recorded."""

    ADMIN = "a1000000000000000000000000000001"
    RAPPORTEURS = "a1000000000000000000000000000002"
    EXTENSION = "a1000000000000000000000000000003"
    RUN = "a2000000000000000000000000000001"
    LEAD = "a3000000000000000000000000000001"
    REVOKED = "a3000000000000000000000000000002"
    CHANGES = "a4000000000000000000000000000001"
    ROUND_STEP = "a5000000000000000000000000000001"
    EVENT = "a6000000000000000000000000000001"

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        manager = proposal_factories.CallManagingOrganisationFactory()
        self.call, _, _ = call_templates.import_template("extreme_scale", manager, None)
        self.round = proposal_factories.RoundFactory(call=self.call)
        self.proposal = proposal_factories.ProposalFactory(
            round=self.round, state="accepted"
        )
        self.chair = structure_factories.UserFactory()
        self.rapporteur = structure_factories.UserFactory()
        self.former = structure_factories.UserFactory()
        # Rapporteurs are drawn from the call's panel members.
        self.call.add_user(self.rapporteur, CallRole.PANEL_MEMBER)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _import(self, data, *args):
        path = os.path.join(self.temp_dir, "history.json")
        with open(path, "w") as f:
            json.dump(data, f)
        output = StringIO()
        call_command("import_structure", "-i", path, *args, stdout=output)
        return output.getvalue()

    def _history(self, **changes):
        proposal = self.proposal.uuid.hex
        data = {
            "round_steps": [
                {
                    "uuid": self.ROUND_STEP,
                    "round_uuid": self.round.uuid.hex,
                    "step": "committee_meeting",
                    "due_at": "2024-05-31T12:00:00+00:00",
                    "opened_at": "2024-05-20T09:00:00+00:00",
                    "opened_by_uuid": self.chair.uuid.hex,
                }
            ],
            "proposal_runs": [
                {
                    "uuid": self.RUN,
                    "proposal_uuid": proposal,
                    "phase": "extension",
                    "state": "approved",
                    "closed_at": "2025-02-01T00:00:00+00:00",
                    "requested_end_date": "2025-12-31",
                    "granted_end_date": "2025-10-31",
                    "granted_by_uuid": self.chair.uuid.hex,
                    "created": "2025-01-10T08:00:00+00:00",
                }
            ],
            "proposal_workflow_step_instances": [
                {
                    "uuid": self.ADMIN,
                    "proposal_uuid": proposal,
                    "step": "administrative_check",
                    "status": "completed",
                    "outcome": "eligible",
                },
                {
                    "uuid": self.RAPPORTEURS,
                    "proposal_uuid": proposal,
                    "step": "rapporteur_assignment",
                    "status": "completed",
                    "outcome": "done",
                },
                {
                    "uuid": self.EXTENSION,
                    "proposal_uuid": proposal,
                    "step": "extension_request",
                    "status": "completed",
                    "outcome": "submitted",
                    "run_uuid": self.RUN,
                },
            ],
            "proposal_role_assignments": [
                {
                    "uuid": self.LEAD,
                    "proposal_uuid": proposal,
                    "role": "rapporteur",
                    "user_uuid": self.rapporteur.uuid.hex,
                    "is_lead": True,
                    "assigned_by_uuid": self.chair.uuid.hex,
                    "assigned_in_uuid": self.RAPPORTEURS,
                    "coi_confirmation_required": True,
                    "coi_confirmed_at": "2024-04-02T10:00:00+00:00",
                    "created": "2024-04-01T10:00:00+00:00",
                },
                {
                    "uuid": self.REVOKED,
                    "proposal_uuid": proposal,
                    "role": "rapporteur",
                    "user_uuid": self.former.uuid.hex,
                    "assigned_in_uuid": self.RAPPORTEURS,
                    "revoked_at": "2024-04-03T10:00:00+00:00",
                    "revoked_by_uuid": self.chair.uuid.hex,
                    "revoked_reason": "Declined",
                    "created": "2024-04-01T11:00:00+00:00",
                },
            ],
            "proposal_change_requests": [
                {
                    "uuid": self.CHANGES,
                    "proposal_uuid": proposal,
                    "step_instance_uuid": self.ADMIN,
                    "requested_by_uuid": self.chair.uuid.hex,
                    "message": "Attach the scope document.",
                    "unlocked_parts": ["documents"],
                    "closed_at": "2024-03-05T10:00:00+00:00",
                    "closed_by_uuid": self.chair.uuid.hex,
                    "resolution": "submitted",
                    "created": "2024-03-01T10:00:00+00:00",
                }
            ],
            "events": [
                {
                    "uuid": self.EVENT,
                    "event_type": EventType.PROPOSAL_STEP_COMPLETED.value,
                    "message": "Step Administrative check was completed.",
                    "context": {"proposal_uuid": proposal},
                    "created": "2024-03-06T10:00:00+00:00",
                    "scopes": [{"type": "proposal.proposal", "uuid": proposal}],
                }
            ],
        }
        for section, rows in changes.items():
            data[section] = rows
        return data

    def _snapshot(self):
        proposal = Proposal.objects.get(uuid=self.proposal.uuid)
        return {
            "assignments": sorted(
                ProposalRoleAssignment.objects.filter(proposal=proposal).values_list(
                    "uuid",
                    "role__key",
                    "user__uuid",
                    "is_lead",
                    "assigned_by__uuid",
                    "assigned_in__uuid",
                    "revoked_at",
                    "revoked_by__uuid",
                    "revoked_reason",
                    "coi_confirmed_at",
                    "created",
                )
            ),
            "runs": list(
                ProposalRun.objects.filter(proposal=proposal).values_list(
                    "uuid",
                    "phase",
                    "state",
                    "closed_at",
                    "requested_end_date",
                    "granted_end_date",
                    "granted_by__uuid",
                    "created",
                )
            ),
            "run_steps": sorted(
                ProposalWorkflowStepInstance.objects.filter(
                    proposal=proposal, run__isnull=False
                ).values_list("uuid", "step", "run__uuid")
            ),
            "changes": list(
                ProposalChangeRequest.objects.filter(proposal=proposal).values_list(
                    "uuid",
                    "step_instance__uuid",
                    "requested_by__uuid",
                    "message",
                    "unlocked_parts",
                    "closed_at",
                    "resolution",
                    "created",
                )
            ),
            "round_steps": list(
                RoundStep.objects.filter(round__uuid=self.round.uuid).values_list(
                    "uuid", "call_step__key", "due_at", "opened_at", "opened_by__uuid"
                )
            ),
            "feeds": sorted(
                (event.uuid.hex, event.created.isoformat())
                for event in Event.objects.filter(
                    feed__content_type=ContentType.objects.get_for_model(Proposal),
                    feed__object_id=proposal.pk,
                )
            ),
        }

    def test_a_part_named_before_its_field_was_renamed_is_renamed(self):
        data = self._history()
        data["proposal_change_requests"][0]["unlocked_parts"] = [
            "field:science_sub_domain",
            "documents",
        ]

        self._import(data)

        (change,) = self._snapshot()["changes"]
        self.assertEqual(change[4], ["field:science_fields", "documents"])

    def test_history_is_written_as_recorded(self):
        self._import(self._history())

        snapshot = self._snapshot()
        lead, revoked = snapshot["assignments"]
        self.assertEqual(lead[0].hex, self.LEAD)
        self.assertTrue(lead[3])
        self.assertEqual(lead[5].hex, self.RAPPORTEURS)
        self.assertEqual(lead[10].isoformat(), "2024-04-01T10:00:00+00:00")
        self.assertEqual(revoked[8], "Declined")
        self.assertIsNotNone(revoked[6])
        (run,) = snapshot["runs"]
        self.assertEqual(run[1:3], ("extension", "approved"))
        self.assertEqual(run[5], datetime.date(2025, 10, 31))
        self.assertEqual(
            snapshot["run_steps"],
            [(uuid.UUID(self.EXTENSION), "extension_request", uuid.UUID(self.RUN))],
        )
        (change,) = snapshot["changes"]
        self.assertEqual(change[1].hex, self.ADMIN)
        self.assertEqual(change[4], ["documents"])
        self.assertEqual(change[6], "submitted")
        self.assertEqual(change[7].isoformat(), "2024-03-01T10:00:00+00:00")
        (round_step,) = snapshot["round_steps"]
        self.assertEqual(round_step[1], "committee_meeting")
        self.assertEqual(round_step[2].isoformat(), "2024-05-31T12:00:00+00:00")
        self.assertEqual(snapshot["feeds"], [(self.EVENT, "2024-03-06T10:00:00+00:00")])

    def test_history_round_trips(self):
        self._import(self._history())
        before = self._snapshot()

        export_path = os.path.join(self.temp_dir, "export.json")
        call_command(
            "export_structure", "-o", export_path, "--include-events", stdout=StringIO()
        )
        call_command("cleanup_structure", stdout=StringIO())
        self.assertFalse(ProposalRoleAssignment.objects.exists())
        call_command("import_structure", "-i", export_path, stdout=StringIO())

        self.assertEqual(self._snapshot(), before)

    def test_round_step_the_round_has_is_updated_in_place(self):
        existing = RoundStep.objects.create(
            round=self.round,
            call_step=CallWorkflowStep.objects.get(
                call=self.call, key="committee_meeting"
            ),
        )

        self._import(self._history(), "--update")

        existing.refresh_from_db()
        self.assertEqual(RoundStep.objects.filter(round=self.round).count(), 1)
        self.assertEqual(
            present(existing.due_at).isoformat(), "2024-05-31T12:00:00+00:00"
        )

    def test_rows_are_kept_unless_updating(self):
        self._import(self._history())
        changed = self._history()
        changed["proposal_role_assignments"][1]["revoked_reason"] = "Conflict"

        self._import(changed)
        self.assertEqual(
            ProposalRoleAssignment.objects.get(uuid=self.REVOKED).revoked_reason,
            "Declined",
        )

        self._import(changed, "--update")
        self.assertEqual(
            ProposalRoleAssignment.objects.get(uuid=self.REVOKED).revoked_reason,
            "Conflict",
        )

    def test_a_broken_row_is_reported_and_the_others_imported(self):
        data = self._history()
        data["proposal_role_assignments"][1]["role"] = "chairperson"
        data["proposal_change_requests"][0]["step_instance_uuid"] = (
            self.EXTENSION.replace("3", "9")
        )
        data["events"].append(
            {
                "uuid": "a6000000000000000000000000000002",
                "event_type": EventType.PROPOSAL_STEP_COMPLETED.value,
                "message": "Filed on a proposal the file does not have.",
                "scopes": [
                    {
                        "type": "proposal.proposal",
                        "uuid": "a7000000000000000000000000000001",
                    }
                ],
            }
        )

        output = self._import(data)

        self.assertIn("call has no evaluator role chairperson", output)
        self.assertEqual(
            list(ProposalRoleAssignment.objects.values_list("uuid", flat=True)),
            [uuid.UUID(self.LEAD)],
        )
        self.assertFalse(ProposalChangeRequest.objects.exists())
        self.assertEqual(Feed.objects.filter(event__uuid=self.EVENT).count(), 1)
        # Kept, filed on no proposal: its only scope is missing.
        self.assertFalse(
            Feed.objects.filter(event__uuid="a6000000000000000000000000000002").exists()
        )
        self.assertIn("Event scope proposal.proposal", output)

    def test_a_dry_run_writes_nothing(self):
        output = self._import(self._history(), "--dry-run")

        # Rows naming runs, steps and users of the same file are counted,
        # not reported as missing.
        self.assertNotIn("Failed", output)

        self.assertFalse(ProposalRun.objects.exists())
        self.assertFalse(RoundStep.objects.exists())
        self.assertFalse(Event.objects.filter(uuid=self.EVENT).exists())

    HISTORY_SECTIONS = (
        "round_steps",
        "proposal_runs",
        "proposal_role_assignments",
        "proposal_change_requests",
        "events",
    )

    @staticmethod
    def _counts(output, section):
        """A section's Created/Updated/Skipped/Errors from the summary."""
        lines = output.splitlines()
        start = lines.index(f"{section.replace('_', ' ').title()}:") + 1
        counts = {"errors": 0}
        for line in lines[start : start + 4]:
            name, _, value = line.strip().partition(": ")
            if name not in ("Created", "Updated", "Skipped", "Errors"):
                break
            counts[name.lower()] = int(value)
        return counts

    def _history_counts(self, output):
        return {
            section: self._counts(output, section) for section in self.HISTORY_SECTIONS
        }

    def _row_counts(self):
        return {
            "assignments": ProposalRoleAssignment.objects.count(),
            "changes": ProposalChangeRequest.objects.count(),
            "runs": ProposalRun.objects.count(),
            "round_steps": RoundStep.objects.count(),
            "events": Event.objects.filter(uuid=self.EVENT).count(),
            "feeds": Feed.objects.filter(event__uuid=self.EVENT).count(),
        }

    def test_importing_again_creates_no_duplicates(self):
        first = self._history_counts(self._import(self._history()))
        rows = self._row_counts()

        again = self._history_counts(self._import(self._history()))
        changed = self._history()
        changed["proposal_change_requests"][0]["message"] = "Attach the budget."
        changed["round_steps"][0]["due_at"] = "2024-06-30T12:00:00+00:00"
        updated = self._history_counts(self._import(changed, "--update"))

        self.assertEqual(
            first["proposal_role_assignments"],
            {"created": 2, "updated": 0, "skipped": 0, "errors": 0},
        )
        for section in self.HISTORY_SECTIONS:
            created = first[section]["created"]
            self.assertGreater(created, 0, section)
            self.assertEqual(
                again[section],
                {"created": 0, "updated": 0, "skipped": created, "errors": 0},
                section,
            )
            self.assertEqual(
                updated[section],
                {"created": 0, "updated": created, "skipped": 0, "errors": 0},
                section,
            )
        self.assertEqual(self._row_counts(), rows)
        self.assertEqual(
            ProposalChangeRequest.objects.get(uuid=self.CHANGES).message,
            "Attach the budget.",
        )
        self.assertEqual(
            present(RoundStep.objects.get(uuid=self.ROUND_STEP).due_at).isoformat(),
            "2024-06-30T12:00:00+00:00",
        )

    def test_a_dry_run_counts_what_the_import_would_do(self):
        dry = self._history_counts(self._import(self._history(), "--dry-run"))
        self.assertEqual(
            self._row_counts(),
            {
                "assignments": 0,
                "changes": 0,
                "runs": 0,
                "round_steps": 0,
                "events": 0,
                "feeds": 0,
            },
        )

        real = self._history_counts(self._import(self._history()))
        self.assertEqual(dry, real)

        self.assertEqual(
            self._history_counts(self._import(self._history(), "--dry-run")),
            {
                section: {
                    "created": 0,
                    "updated": 0,
                    "skipped": counts["created"],
                    "errors": 0,
                }
                for section, counts in real.items()
            },
        )

    def test_a_dry_run_reports_references_found_nowhere(self):
        nowhere = "a7000000000000000000000000000001"
        data = self._history()
        data["proposal_role_assignments"][0]["user_uuid"] = nowhere
        data["proposal_runs"][0]["proposal_uuid"] = nowhere
        data["proposal_change_requests"][0]["closed_by_uuid"] = nowhere
        data["round_steps"][0]["round_uuid"] = nowhere
        data["events"][0]["scopes"].append(
            {"type": "proposal.proposal", "uuid": nowhere}
        )

        output = self._import(data, "--dry-run")

        self.assertIn(
            f"Failed to import proposal_role_assignments entry {self.LEAD}: "
            f"user {nowhere} not found",
            output,
        )
        self.assertIn(f"proposal {nowhere} not found", output)
        self.assertIn(f"closed_by_uuid {nowhere} not found", output)
        self.assertIn(f"round {nowhere} not found", output)
        self.assertIn(f"Event scope proposal.proposal {nowhere} not found", output)
        counts = self._history_counts(output)
        self.assertEqual(counts["proposal_role_assignments"]["errors"], 1)
        # The revoked holder names only people and steps there are.
        self.assertEqual(counts["proposal_role_assignments"]["created"], 1)
        for section in ("proposal_runs", "proposal_change_requests", "round_steps"):
            self.assertEqual(counts[section]["errors"], 1, section)
        # A scope not found does not stop the event, on a dry run as on a real one.
        self.assertEqual(
            counts["events"], {"created": 1, "updated": 0, "skipped": 0, "errors": 0}
        )

    def test_a_dry_run_finds_the_round_step_the_round_has(self):
        RoundStep.objects.create(
            round=self.round,
            call_step=CallWorkflowStep.objects.get(
                call=self.call, key="committee_meeting"
            ),
        )

        output = self._import(self._history(), "--dry-run")

        self.assertEqual(
            self._counts(output, "round_steps"),
            {"created": 0, "updated": 0, "skipped": 1, "errors": 0},
        )

    def test_people_who_have_left_keep_their_history(self):
        self._import(self._history())
        User.objects.filter(pk=self.former.pk).update(is_active=False)
        self.call.add_user(self.former, CallRole.PANEL_MEMBER)
        Event.objects.get(uuid=self.EVENT).feed_set.create(scope=self.former)

        export_path = os.path.join(self.temp_dir, "export.json")
        call_command(
            "export_structure", "-o", export_path, "--include-events", stdout=StringIO()
        )
        with open(export_path) as f:
            exported = json.load(f)
        (event,) = [e for e in exported["events"] if e["uuid"] == self.EVENT]
        self.assertIn(
            {"type": "core.user", "uuid": self.former.uuid.hex}, event["scopes"]
        )
        call_command("cleanup_structure", stdout=StringIO())
        call_command("import_structure", "-i", export_path, stdout=StringIO())

        revoked = ProposalRoleAssignment.objects.get(uuid=self.REVOKED)
        self.assertEqual(revoked.user.uuid, self.former.uuid)
        self.assertFalse(revoked.user.is_active)
        self.assertEqual(Feed.objects.filter(event__uuid=self.EVENT).count(), 2)

    def test_an_active_holder_must_be_eligible(self):
        applicant = structure_factories.UserFactory()
        self.proposal.add_user(applicant, ProposalRole.MANAGER)
        self.call.add_user(applicant, CallRole.PANEL_MEMBER)
        outsider = structure_factories.UserFactory()
        data = self._history()
        lead = data["proposal_role_assignments"][0]
        data["proposal_role_assignments"] = [
            {
                **lead,
                "uuid": "a3000000000000000000000000000003",
                "user_uuid": applicant.uuid.hex,
                "is_lead": False,
            },
            {
                **lead,
                "uuid": "a3000000000000000000000000000004",
                "user_uuid": outsider.uuid.hex,
                "is_lead": False,
            },
            # Revoked: history, kept whoever it names.
            {**data["proposal_role_assignments"][1], "user_uuid": outsider.uuid.hex},
        ]

        output = self._import(data)

        self.assertIn("is on the applicant team", output)
        self.assertIn("may not hold the role rapporteur", output)
        self.assertEqual(
            list(ProposalRoleAssignment.objects.values_list("uuid", flat=True)),
            [uuid.UUID(self.REVOKED)],
        )

    def test_an_active_step_of_the_holders_gets_their_slots_and_round_due_date(self):
        data = self._history()
        data["round_steps"].append(
            {
                "uuid": "a5000000000000000000000000000002",
                "round_uuid": self.round.uuid.hex,
                "step": "individual_reports",
                "due_at": "2024-06-15T12:00:00+00:00",
            }
        )
        data["proposal_workflow_step_instances"].append(
            {
                "uuid": "a1000000000000000000000000000004",
                "proposal_uuid": self.proposal.uuid.hex,
                "step": "individual_reports",
                "status": "active",
            }
        )
        Proposal.objects.filter(pk=self.proposal.pk).update(state="in_review")

        self._import(data)

        step = ProposalWorkflowStepInstance.objects.get(
            uuid="a1000000000000000000000000000004"
        )
        self.assertEqual(
            present(step.deadline).isoformat(), "2024-06-15T12:00:00+00:00"
        )
        self.assertEqual(
            list(
                StepContribution.objects.filter(proposal_step=step).values_list(
                    "contributor__uuid", flat=True
                )
            ),
            [self.rapporteur.uuid],
        )

    def test_a_run_and_its_steps_are_post_award(self):
        data = self._history()
        data["proposal_runs"].append(
            {
                "uuid": "a2000000000000000000000000000002",
                "proposal_uuid": self.proposal.uuid.hex,
                "phase": "evaluation",
            }
        )
        data["proposal_workflow_step_instances"][0]["run_uuid"] = self.RUN

        output = self._import(data)

        self.assertIn("a run is post-award, not evaluation", output)
        self.assertIn(
            "step administrative_check is not of its run's phase extension", output
        )
        self.assertFalse(
            ProposalWorkflowStepInstance.objects.filter(uuid=self.ADMIN).exists()
        )
        self.assertEqual(
            list(ProposalRun.objects.values_list("uuid", flat=True)),
            [uuid.UUID(self.RUN)],
        )

    def test_team_changes_of_the_proposal_round_trip(self):
        applicant = structure_factories.UserFactory()
        self.proposal.add_user(applicant, ProposalRole.MANAGER)
        granted = Event.objects.get(
            event_type=EventType.ROLE_GRANTED.value,
            feed__content_type=ContentType.objects.get_for_model(Proposal),
            feed__object_id=self.proposal.pk,
        )

        export_path = os.path.join(self.temp_dir, "export.json")
        call_command(
            "export_structure", "-o", export_path, "--include-events", stdout=StringIO()
        )
        call_command("cleanup_structure", stdout=StringIO())
        call_command("import_structure", "-i", export_path, stdout=StringIO())

        proposal = Proposal.objects.get(uuid=self.proposal.uuid)
        self.assertTrue(
            Event.objects.filter(
                uuid=granted.uuid,
                created=granted.created,
                feed__content_type=ContentType.objects.get_for_model(Proposal),
                feed__object_id=proposal.pk,
            ).exists()
        )

    def test_a_step_completed_by_someone_who_has_left_keeps_them(self):
        User.objects.filter(pk=self.chair.pk).update(is_active=False)
        data = self._history()
        data["proposal_workflow_step_instances"][0]["completed_by_uuid"] = (
            self.chair.uuid.hex
        )

        self._import(data)

        step = ProposalWorkflowStepInstance.objects.get(uuid=self.ADMIN)
        self.assertEqual(step.completed_by_id, self.chair.pk)

    def test_a_scope_without_a_uuid_leaves_the_event_on_the_others(self):
        data = self._history()
        data["events"][0]["scopes"].append(
            {"type": "logging.feed", "uuid": "a8000000000000000000000000000001"}
        )

        output = self._import(data)

        self.assertIn("Event scope logging.feed", output)
        self.assertEqual(Feed.objects.filter(event__uuid=self.EVENT).count(), 1)
        # Imported again without --update: skipped, and not warned about again.
        self.assertNotIn("Event scope", self._import(data))

    def test_a_created_time_that_cannot_be_read_is_reported(self):
        data = self._history()
        data["proposal_runs"][0]["created"] = "10/01/2025"
        started = timezone.now()

        output = self._import(data)

        self.assertIn(
            f"Entry {self.RUN}: created '10/01/2025' is not a date and time", output
        )
        self.assertGreaterEqual(ProposalRun.objects.get(uuid=self.RUN).created, started)

    # A call matches these by key, not uuid.
    KEYED_MODELS = (CallProposalRole, CallWorkflowStep, CallPanel)
    CREATED_MODELS = (
        CallManagingOrganisation,
        Call,
        CallCOIConfiguration,
        CallAssignmentConfiguration,
        RequestedOffering,
        CallResourceTemplate,
        CallOfferingComponent,
        Round,
        CallResourcePool,
        RoundStep,
        Proposal,
        ProposalRun,
        ProposalWorkflowStepInstance,
        ProposalRoleAssignment,
        RequestedResource,
        AwardedResource,
        Review,
        StepContribution,
        ProposalChangeRequest,
    )
    ASSIGNMENT_MODELS = (AssignmentBatch, AssignmentItem, ReviewerSuggestion)
    # The export sections of those models.
    CREATED_SECTIONS = (
        "call_managing_organisations",
        "calls",
        "call_proposal_roles",
        "call_workflow_steps",
        "call_coi_configurations",
        "call_assignment_configurations",
        "requested_offerings",
        "call_resource_templates",
        "call_offering_components",
        "rounds",
        "call_resource_pools",
        "round_steps",
        "call_panels",
        "proposals",
        "proposal_runs",
        "proposal_workflow_step_instances",
        "proposal_role_assignments",
        "requested_resources",
        "awarded_resources",
        "reviews",
        "step_contributions",
        "proposal_change_requests",
        "assignment_batches",
        "assignment_items",
        "reviewer_suggestions",
    )

    def _backdate(self, models):
        """Give each row a created time of its own, long before the import."""
        start = datetime.datetime(2024, 1, 1, tzinfo=datetime.UTC)
        pks = [
            (model, pk)
            for model in models
            for pk in model.objects.values_list("pk", flat=True)
        ]
        for hours, (model, pk) in enumerate(pks):
            model.objects.filter(pk=pk).update(
                created=start + datetime.timedelta(hours=hours)
            )

    def _created_times(self, models):
        return {
            model.__name__: sorted(
                model.objects.values_list(
                    "key" if model in self.KEYED_MODELS else "uuid", "created"
                )
            )
            for model in models
        }

    def _export(self):
        path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", path, stdout=StringIO())
        return path

    def _add_call_rows(self):
        """A row of each call and proposal model the history leaves out."""
        requested_offering = proposal_factories.RequestedOfferingFactory(call=self.call)
        proposal_factories.CallResourceTemplateFactory(
            call=self.call, requested_offering=requested_offering
        )
        rule = CallOfferingComponent.objects.create(
            requested_offering=requested_offering,
            component_type="cpu",
            max_per_proposal=100,
        )
        CallResourcePool.objects.create(
            offering_component=rule, round=self.round, offered_total=1000
        )
        CallCOIConfiguration.objects.get_or_create(call=self.call)
        CallAssignmentConfiguration.objects.get_or_create(call=self.call)
        CallPanel.objects.create(call=self.call, key="physics", name="Physics")
        requested = proposal_factories.RequestedResourceFactory(
            proposal=self.proposal,
            requested_offering=requested_offering,
            resource=None,
        )
        AwardedResource.objects.create(
            proposal=self.proposal,
            requested_offering=requested_offering,
            requested_resource=requested,
        )
        proposal_factories.ReviewFactory(
            proposal=self.proposal, reviewer=self.rapporteur
        )
        StepContribution.objects.create(
            proposal_step=ProposalWorkflowStepInstance.objects.get(uuid=self.ADMIN),
            contributor=self.chair,
        )

    def _add_assignment_rows(self):
        pool_entry = proposal_factories.CallReviewerPoolFactory(call=self.call)
        batch = proposal_factories.AssignmentBatchFactory(
            call=self.call, reviewer_pool_entry=pool_entry
        )
        proposal_factories.AssignmentItemFactory(batch=batch, proposal=self.proposal)
        ReviewerSuggestion.objects.create(
            call=self.call, reviewer=pool_entry.reviewer, affinity_score=0.8
        )

    def test_call_and_proposal_rows_keep_their_created_times(self):
        self._import(self._history())
        self._add_call_rows()
        models = self.KEYED_MODELS + self.CREATED_MODELS
        self._backdate(models)
        before = self._created_times(models)
        self.assertTrue(all(before.values()))

        path = self._export()
        call_command("cleanup_structure", stdout=StringIO())
        self.assertFalse(Proposal.objects.exists())
        call_command("import_structure", "-i", path, stdout=StringIO())

        self.assertEqual(self._created_times(models), before)

    def test_reviewer_assignments_keep_their_created_times(self):
        self._add_assignment_rows()
        self._backdate(self.ASSIGNMENT_MODELS)
        before = self._created_times(self.ASSIGNMENT_MODELS)
        self.assertTrue(all(before.values()))

        path = self._export()
        call_command("cleanup_structure", stdout=StringIO())
        self.assertFalse(AssignmentBatch.objects.exists())
        call_command("import_structure", "-i", path, stdout=StringIO())

        self.assertEqual(self._created_times(self.ASSIGNMENT_MODELS), before)

    def test_an_update_import_takes_the_created_times_of_the_file(self):
        self._import(self._history())
        self._add_call_rows()
        self._add_assignment_rows()
        models = self.KEYED_MODELS + self.CREATED_MODELS + self.ASSIGNMENT_MODELS
        self._backdate(models)
        # Each row's time is its own, so the times alone show every row moved.
        before = {
            model.__name__: sorted(model.objects.values_list("created", flat=True))
            for model in models
        }

        with open(self._export()) as f:
            data = json.load(f)
        a_day = datetime.timedelta(days=1)
        for section in self.CREATED_SECTIONS:
            for entry in data[section]:
                entry["created"] = (
                    datetime.datetime.fromisoformat(entry["created"]) + a_day
                ).isoformat()
        # Found by their customer and by their slot rather than by uuid.
        (organisation,) = data["call_managing_organisations"]
        organisation["uuid"] = uuid.uuid4().hex
        (contribution,) = data["step_contributions"]
        contribution["uuid"] = uuid.uuid4().hex
        self._import(data, "--update")

        self.assertEqual(
            {
                model.__name__: sorted(model.objects.values_list("created", flat=True))
                for model in models
            },
            {name: [time + a_day for time in times] for name, times in before.items()},
        )


class ReviewerSideRoundTripTest(TestCase):
    """A call's reviewers survive an export into an empty deployment: their
    profiles and standing, the call's pool and how each invitation was
    answered, the conflicts of interest recorded and the matching data, and
    with the pool the assignment batches that hang off it."""

    # Fields the export leaves behind: credentials for the reviewer's ORCID
    # account, and the time of the last save.
    NOT_EXPORTED = {
        "id",
        "modified",
        "orcid_access_token",
        "orcid_refresh_token",
        "orcid_last_sync",
    }
    MODELS = (
        ExpertiseCategory,
        ReviewerProfile,
        ReviewerAffiliation,
        ReviewerExpertise,
        ReviewerPublication,
        MatchingConfiguration,
        CallReviewerPool,
        ConflictOfInterest,
        COIDisclosureForm,
        ReviewerProposalAffinity,
        ReviewerBid,
        AssignmentBatch,
        AssignmentItem,
    )
    PAST = datetime.datetime(2024, 3, 1, 9, 0, tzinfo=datetime.UTC)

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        manager = proposal_factories.CallManagingOrganisationFactory()
        self.call, _, _ = call_templates.import_template("extreme_scale", manager, None)
        self.proposal = proposal_factories.ProposalFactory(
            round=proposal_factories.RoundFactory(call=self.call), state="in_review"
        )
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.call_manager = structure_factories.UserFactory()

        parent = proposal_factories.ExpertiseCategoryFactory()
        child = proposal_factories.ExpertiseCategoryFactory(parent=parent, level=1)
        self.profile = proposal_factories.ReviewerProfileFactory(
            is_published=True,
            published_at=self.PAST,
            alternative_names=["A. Reviewer"],
            orcid_access_token="secret",
        )
        proposal_factories.ReviewerAffiliationFactory(
            reviewer_profile=self.profile,
            organization=structure_factories.CustomerFactory(),
        )
        proposal_factories.ReviewerExpertiseFactory(
            reviewer_profile=self.profile, expertise_category=child
        )
        proposal_factories.ReviewerPublicationFactory(
            reviewer_profile=self.profile, coauthors=["B. Author"]
        )
        # Suspended by the operator, and has left since.
        self.former = proposal_factories.ReviewerProfileFactory(
            standing=ReviewerStandings.SUSPENDED,
            standing_reason="Missed three deadlines.",
            standing_changed_by=self.staff,
            standing_changed_at=self.PAST,
        )

        proposal_factories.MatchingConfigurationFactory(call=self.call)
        self.accepted = proposal_factories.CallReviewerPoolFactory(
            call=self.call,
            reviewer=self.profile,
            invited_by=self.call_manager,
            response_date=self.PAST,
            override_reason="Accepted by phone.",
            overridden_by=self.call_manager,
            overridden_at=self.PAST,
        )
        proposal_factories.CallReviewerPoolFactory(
            call=self.call,
            reviewer=self.former,
            invited_by=self.call_manager,
            invitation_status=ReviewerPoolInvitationStatuses.DECLINED,
            decline_reason="No time.",
        )
        proposal_factories.CallReviewerPoolFactory(
            call=self.call,
            reviewer=None,
            invited_email="newcomer@example.com",
            invitation_status=ReviewerPoolInvitationStatuses.PENDING,
        )
        proposal_factories.ConflictOfInterestFactory(
            reviewer=self.former,
            proposal=self.proposal,
            conflicting_user=self.former.user,
            status=COIStatuses.DISMISSED,
            reviewed_by=self.call_manager,
            reviewed_at=self.PAST,
            review_notes="Different department.",
        )
        # Reported by an evaluator role's holder with no reviewer profile.
        proposal_factories.ConflictOfInterestFactory(
            reviewer=None,
            user=self.call_manager,
            proposal=self.proposal,
            detection_method=COIDetectionMethods.SELF_DISCLOSED,
        )
        proposal_factories.COIDisclosureFormFactory(
            reviewer=self.profile,
            call=self.call,
            certified=True,
            certification_date=self.PAST,
        )
        # One the expert withdrew: it stays on record, withdrawn.
        proposal_factories.COIDisclosureFormFactory(
            reviewer=self.profile,
            call=self.call,
            certified=True,
            certification_date=self.PAST,
            is_current=False,
            withdrawn_at=self.PAST,
        )
        ReviewerProposalAffinity.objects.create(
            call=self.call,
            reviewer=self.profile,
            proposal=self.proposal,
            affinity_score=0.7,
            keyword_score=0.5,
            text_score=0.9,
        )
        ReviewerBid.objects.create(
            call=self.call,
            reviewer=self.profile,
            proposal=self.proposal,
            bid=ReviewerBidChoices.EAGER,
            comment="My field.",
        )
        batch = proposal_factories.AssignmentBatchFactory(
            call=self.call, reviewer_pool_entry=self.accepted
        )
        proposal_factories.AssignmentItemFactory(batch=batch, proposal=self.proposal)

        User.objects.filter(pk=self.former.user.pk).update(is_active=False)
        # Times the models stamp themselves on save, long before the import.
        for hours, model in enumerate(self.MODELS):
            model.objects.update(
                created=self.PAST - datetime.timedelta(days=30, hours=hours)
            )
        CallReviewerPool.objects.update(invited_at=self.PAST)
        ConflictOfInterest.objects.update(detected_at=self.PAST)
        ReviewerBid.objects.update(submitted_at=self.PAST, modified_at=self.PAST)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _rows(self):
        """Every exported field of every row, related rows named by uuid; a
        call's workflow steps round-trip by key, so by key."""

        def value(row, field):
            if field.is_relation:
                related = getattr(row, field.name)
                if related is None:
                    return None
                if isinstance(related, CallWorkflowStep):
                    return related.key
                return related.uuid.hex
            return getattr(row, field.attname)

        return {
            model.__name__: sorted(
                (
                    {
                        field.name: value(row, field)
                        for field in model._meta.concrete_fields
                        if field.name not in self.NOT_EXPORTED
                    }
                    for row in model.objects.all()
                ),
                key=lambda row: row["uuid"].hex,
            )
            for model in self.MODELS
        }

    def _reviewer_roles(self):
        """The call's reviewer roles; the call is a new row after a round trip."""
        call = Call.objects.get(uuid=self.call.uuid)
        return list(
            UserRole.objects.filter(
                role__name=RoleEnum.CALL_REVIEWER,
                content_type=ContentType.objects.get_for_model(Call),
                object_id=call.pk,
            ).values_list("uuid", "user__uuid", "is_active")
        )

    def _round_trip(self):
        path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", path, stdout=StringIO())
        call_command("cleanup_structure", stdout=StringIO())
        self.assertFalse(ReviewerProfile.objects.exists())
        output = StringIO()
        call_command("import_structure", "-i", path, stdout=output)
        return output.getvalue()

    def test_the_reviewer_side_comes_back_as_it_was(self):
        before = self._rows()
        self.assertTrue(all(before.values()))

        output = self._round_trip()

        self.assertNotIn("Failed", output)
        self.assertNotIn("Skipping", output)
        # The call is a new row, so rows that name it are compared by uuid.
        self.assertEqual(self._rows(), before)

    def test_a_rounds_pool_and_panel_seats_come_back(self):
        """On a call whose team is per round, each round's pool entries and
        panel chair seats come back on that round."""
        Call.objects.filter(pk=self.call.pk).update(team_scope=TeamScopes.ROUND)
        call_round = self.proposal.round
        entry = proposal_factories.CallReviewerPoolFactory(
            call=self.call,
            round=call_round,
            reviewer=proposal_factories.ReviewerProfileFactory(),
            invited_by=self.call_manager,
        )
        CallReviewerPool.objects.filter(pk=entry.pk).update(
            created=self.PAST, invited_at=self.PAST
        )
        chair, vice = (structure_factories.UserFactory() for _ in range(2))
        for user in (chair, vice):
            call_round.add_user(user, RoundRole.PANEL_MEMBER)
        Round.objects.filter(pk=call_round.pk).update(
            panel_chair=chair, panel_vice_chair=vice
        )
        before = self._rows()

        output = self._round_trip()

        self.assertNotIn("Failed", output)
        self.assertNotIn("Skipping", output)
        self.assertEqual(self._rows(), before)
        self.assertEqual(
            CallReviewerPool.objects.get(uuid=entry.uuid).round.uuid, call_round.uuid
        )
        imported = Round.objects.get(uuid=call_round.uuid)
        self.assertEqual(
            (imported.panel_chair.uuid, imported.panel_vice_chair.uuid),
            (chair.uuid, vice.uuid),
        )

    def test_the_orcid_credentials_stay_behind(self):
        self._round_trip()

        profile = ReviewerProfile.objects.get(uuid=self.profile.uuid)
        self.assertEqual(profile.orcid_access_token, "")
        self.assertEqual(profile.orcid_id, self.profile.orcid_id)

    def test_profiles_updated_without_an_orcid_do_not_collide(self):
        """An export with two blank ORCIDs, imported over the profiles, stores
        none for both: orcid_id is unique and the update bypasses save()."""
        path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", path, stdout=StringIO())
        with open(path) as f:
            data = json.load(f)
        for row in data["reviewer_profiles"]:
            row["orcid_id"] = ""
        with open(path, "w") as f:
            json.dump(data, f)

        output = StringIO()
        call_command("import_structure", "-i", path, "--update", stdout=output)

        self.assertNotIn("Failed", output.getvalue())
        self.assertEqual(
            set(
                ReviewerProfile.objects.filter(
                    uuid__in=[self.profile.uuid, self.former.uuid]
                ).values_list("orcid_id", flat=True)
            ),
            {None},
        )

    def test_an_accepted_reviewer_keeps_the_reviewer_role_they_had(self):
        before = self._reviewer_roles()
        self.assertEqual(len(before), 1)

        self._round_trip()

        self.assertEqual(self._reviewer_roles(), before)

    def test_an_accepted_reviewer_without_a_role_in_the_file_is_given_it(self):
        path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", path, stdout=StringIO())
        with open(path) as f:
            data = json.load(f)
        reviewer_role_uuids = {
            role_uuid.hex for role_uuid, _, _ in self._reviewer_roles()
        }
        data["user_roles"] = [
            row for row in data["user_roles"] if row["uuid"] not in reviewer_role_uuids
        ]
        with open(path, "w") as f:
            json.dump(data, f)
        call_command("cleanup_structure", stdout=StringIO())

        call_command("import_structure", "-i", path, stdout=StringIO())

        # Given anew, to the reviewer who accepted and not to the one who
        # declined.
        ((role_uuid, user_uuid, is_active),) = self._reviewer_roles()
        self.assertNotIn(role_uuid.hex, reviewer_role_uuids)
        self.assertEqual(user_uuid, self.profile.user.uuid)
        self.assertTrue(is_active)


class ScienceDomainsRoundTripTest(TestCase):
    """The science domain taxonomy, descriptions included, survives an export
    into an empty deployment; a file from before domains had descriptions
    still imports."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.path = os.path.join(self.temp_dir, "domains.json")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _import(self, data=None, *args):
        if data is not None:
            with open(self.path, "w") as f:
                json.dump(data, f)
        call_command("import_structure", "-i", self.path, *args, stdout=StringIO())

    def test_export_then_import_keeps_descriptions(self):
        domain = structure_factories.ScienceDomainFactory(
            code="PX", name="Matter", description="Particle and plasma physics"
        )
        structure_factories.ScienceSubDomainFactory(
            code="PX_1", name="Lattice dynamics", domain=domain
        )
        call_command("export_structure", "-o", self.path, stdout=StringIO())
        ScienceDomain.objects.all().delete()

        self._import()

        domain = ScienceDomain.objects.get(code="PX")
        self.assertEqual(domain.name, "Matter")
        self.assertEqual(domain.description, "Particle and plasma physics")
        self.assertEqual(
            list(domain.subdomains.values_list("code", "name")),
            [("PX_1", "Lattice dynamics")],
        )

    def test_a_file_without_descriptions_still_imports(self):
        self._import(
            {
                "science_domains": [
                    {
                        "code": "PX",
                        "name": "Matter",
                        "sub_domains": [{"code": "PX_1", "name": "Lattice dynamics"}],
                    }
                ]
            }
        )

        domain = ScienceDomain.objects.get(code="PX")
        self.assertEqual(domain.description, "")
        self.assertTrue(
            ScienceSubDomain.objects.filter(code="PX_1", domain=domain).exists()
        )

    def test_an_update_from_a_file_without_descriptions_keeps_them(self):
        structure_factories.ScienceDomainFactory(
            code="PX", name="Matter", description="Particle and plasma physics"
        )
        self._import(
            {"science_domains": [{"code": "PX", "name": "Matter renamed"}]},
            "--update",
        )

        domain = ScienceDomain.objects.get(code="PX")
        self.assertEqual(domain.name, "Matter renamed")
        self.assertEqual(domain.description, "Particle and plasma physics")

    def test_an_update_takes_the_description_from_the_file(self):
        structure_factories.ScienceDomainFactory(code="PX", name="Matter")
        self._import(
            {
                "science_domains": [
                    {"code": "PX", "name": "Matter", "description": "Plasma"}
                ]
            },
            "--update",
        )

        self.assertEqual(ScienceDomain.objects.get(code="PX").description, "Plasma")


class CallPanelsRoundTripTest(TestCase):
    """A call's panels, who sits on them and the panel each proposal is
    evaluated by survive an export into an empty deployment, so the
    proposal's panel-based evaluators still qualify there."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        manager = proposal_factories.CallManagingOrganisationFactory()
        self.call, _, _ = call_templates.import_template(
            "regular_access", manager, None
        )
        round_obj = proposal_factories.RoundFactory(call=self.call)
        self.proposal = proposal_factories.ProposalFactory(
            round=round_obj, state="in_review"
        )
        self.chair, self.member, self.vice = (
            structure_factories.UserFactory() for _ in range(3)
        )
        for user in (self.chair, self.member, self.vice):
            self.call.add_user(user, CallRole.PANEL_MEMBER)
        Call.objects.filter(pk=self.call.pk).update(
            panel_chair=self.chair, panel_vice_chair=self.vice
        )
        self.panel = CallPanel.objects.get(call=self.call, key="life-sciences")
        self.panel.members.set([self.chair, self.member])
        self.panel.chair = self.chair
        self.panel.save(update_fields=["chair"])

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _import(self, data):
        path = os.path.join(self.temp_dir, "panels.json")
        with open(path, "w") as f:
            json.dump(data, f)
        output = StringIO()
        call_command("import_structure", "-i", path, stdout=output)
        return output.getvalue()

    def _holders(self):
        proposal = self.proposal.uuid.hex
        return [
            {
                "uuid": "a3000000000000000000000000000011",
                "proposal_uuid": proposal,
                "role": "domain_panel_chair",
                "user_uuid": self.chair.uuid.hex,
            },
            {
                "uuid": "a3000000000000000000000000000012",
                "proposal_uuid": proposal,
                "role": "rapporteur",
                "user_uuid": self.member.uuid.hex,
                "is_lead": True,
            },
        ]

    def _snapshot(self):
        call = Call.objects.get(uuid=self.call.uuid)
        return {
            "chairs": (call.panel_chair.uuid, call.panel_vice_chair.uuid),
            "panels": sorted(
                (
                    panel.key,
                    panel.name,
                    present(panel.chair).uuid if panel.chair_id else None,
                    sorted(u.uuid for u in panel.members.all()),
                )
                for panel in CallPanel.objects.filter(call=call)
            ),
            "proposal_panel": present(
                Proposal.objects.get(uuid=self.proposal.uuid).panel
            ).key,
            "holders": sorted(
                ProposalRoleAssignment.objects.filter(
                    proposal__uuid=self.proposal.uuid
                ).values_list("role__key", "user__uuid", "is_lead")
            ),
        }

    def test_a_proposal_is_put_on_the_panel_its_entry_names(self):
        output = self._import(
            {
                "proposals": [
                    {
                        "uuid": self.proposal.uuid.hex,
                        "round_uuid": self.proposal.round.uuid.hex,
                        "name": self.proposal.name,
                        "panel_key": "life-sciences",
                    }
                ],
                "proposal_role_assignments": self._holders(),
            }
        )

        self.assertNotIn("Failed", output)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.panel, self.panel)
        # On the panel, its chair and member may hold its panel-based roles.
        self.assertEqual(
            ProposalRoleAssignment.objects.filter(proposal=self.proposal).count(), 2
        )

    def test_a_panel_the_call_lacks_is_reported(self):
        output = self._import(
            {
                "proposals": [
                    {
                        "uuid": self.proposal.uuid.hex,
                        "round_uuid": self.proposal.round.uuid.hex,
                        "name": self.proposal.name,
                        "panel_key": "astrology",
                    }
                ]
            }
        )

        self.assertIn("the call has no panel astrology", output)
        self.proposal.refresh_from_db()
        self.assertIsNone(self.proposal.panel)

    def test_panels_and_proposal_panels_round_trip(self):
        Proposal.objects.filter(pk=self.proposal.pk).update(panel=self.panel)
        self._import({"proposal_role_assignments": self._holders()})
        before = self._snapshot()

        export_path = os.path.join(self.temp_dir, "export.json")
        call_command("export_structure", "-o", export_path, stdout=StringIO())
        call_command("cleanup_structure", stdout=StringIO())
        self.assertFalse(CallPanel.objects.exists())
        call_command("import_structure", "-i", export_path, stdout=StringIO())

        self.assertEqual(self._snapshot(), before)


class QuestionDependencyValidationTest(TestCase):
    """The import stores only the dependencies the API would: one it would
    refuse breaks every replay of the call (its mail, dry run, scenarios)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.path = os.path.join(self.temp_dir, "structure.json")
        checklist = checklist_factories.ChecklistFactory()
        self.question = checklist_factories.QuestionFactory(checklist=checklist)
        self.yes_no = checklist_factories.QuestionFactory(
            checklist=checklist, question_type="boolean"
        )
        self.text = checklist_factories.QuestionFactory(
            checklist=checklist, question_type="text_input"
        )
        self.single_select = checklist_factories.QuestionFactory(
            checklist=checklist, question_type="single_select"
        )

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _import(self, depends_on, operator, value):
        dependency_uuid = uuid.uuid4().hex
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "question_dependencies": [
                        {
                            "uuid": dependency_uuid,
                            "question_uuid": self.question.uuid.hex,
                            "depends_on_question_uuid": depends_on.uuid.hex,
                            "operator": operator,
                            "required_answer_value": value,
                        }
                    ]
                },
                f,
            )
        output = StringIO()
        call_command("import_structure", "-i", self.path, stdout=output)
        return (
            QuestionDependency.objects.filter(uuid=dependency_uuid).first(),
            output.getvalue(),
        )

    def test_an_operator_the_question_does_not_take_is_refused(self):
        dependency, output = self._import(self.yes_no, "in", [False])

        self.assertIsNone(dependency)
        self.assertIn("is not valid for the question", output)

    def test_a_text_question_takes_contains_not_in(self):
        dependency, output = self._import(self.text, "in", ["Other"])

        self.assertIsNone(dependency)
        self.assertIn("Invalid operator 'in'", output)

    def test_a_valid_dependency_is_stored(self):
        dependency, _ = self._import(self.yes_no, "equals", False)

        self.assertEqual(dependency.depends_on_question, self.yes_no)
        self.assertIs(dependency.required_answer_value, False)

    def test_not_empty_stores_no_value(self):
        dependency, _ = self._import(self.text, "not_empty", None)

        self.assertEqual(dependency.required_answer_value, [])

    def test_a_single_select_condition_may_name_several_options(self):
        options = [uuid.uuid4().hex, uuid.uuid4().hex, uuid.uuid4().hex]
        for operator in ("in", "not_in"):
            with self.subTest(operator=operator):
                dependency, output = self._import(self.single_select, operator, options)

                self.assertIsNotNone(dependency, output)
                self.assertEqual(dependency.operator, operator)
                self.assertEqual(dependency.required_answer_value, options)

    def test_a_single_select_condition_names_at_least_one_option(self):
        dependency, output = self._import(self.single_select, "in", [])

        self.assertIsNone(dependency)
        self.assertIn("is not valid for the question", output)


class QuestionSectionTest(TestCase):
    """The import places a question in its section wherever the file lists it,
    and an exported form comes back in the order it had."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir)
        self.path = os.path.join(self.temp_dir, "structure.json")
        self.checklist = checklist_factories.ChecklistFactory(
            checklist_type="proposal_compliance"
        )

    def _import(self, *questions, **options):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"questions": questions}, f)
        output = StringIO()
        call_command("import_structure", "-i", self.path, stdout=output, **options)
        return output.getvalue()

    def _row(self, description, question_type="text_input", section=None, **values):
        return {
            "uuid": uuid.uuid4().hex,
            "checklist_uuid": self.checklist.uuid.hex,
            "description": description,
            "question_type": question_type,
            "section_uuid": section and section["uuid"],
            **values,
        }

    def _section_of(self, row):
        return Question.objects.get(uuid=row["uuid"]).section

    def test_question_listed_before_its_section_is_placed_in_it(self):
        team = self._row("Team", "section")
        lead = self._row("Lead", section=team)
        self._import(lead, team)
        self.assertEqual(self._section_of(lead).description, "Team")

    def test_missing_section_is_reported(self):
        other = checklist_factories.QuestionFactory(question_type="section")
        plain = self._row("Plain")
        for section in (
            {"uuid": uuid.uuid4().hex},
            {"uuid": "not a uuid"},
            {"uuid": other.uuid.hex},
            plain,
        ):
            with self.subTest(section=section):
                lead = self._row("Lead", section=section)
                output = self._import(plain, lead)
                self.assertIsNone(self._section_of(lead))
                self.assertIn(
                    f"Question {lead['uuid']} is left outside a section", output
                )

    def test_existing_question_moves_only_when_updating(self):
        team, budget = self._row("Team", "section"), self._row("Budget", "section")
        lead = self._row("Lead", section=team)
        self._import(team, budget, lead)
        moved = {**lead, "section_uuid": budget["uuid"]}
        self._import(moved)
        self.assertEqual(self._section_of(lead).description, "Team")
        self._import(moved, update=True)
        self.assertEqual(self._section_of(lead).description, "Budget")
        self._import({**lead, "section_uuid": None}, update=True)
        self.assertIsNone(self._section_of(lead))

    def test_questions_of_the_same_order_keep_their_places(self):
        def question(description, **values):
            return checklist_factories.QuestionFactory(
                checklist=self.checklist, description=description, order=0, **values
            )

        question("First")
        section = question("Team", question_type="section")
        question("Lead", section=section)
        question("Last")
        call_command("export_structure", "-o", self.path, stdout=StringIO())
        self.checklist.questions.all().delete()
        with open(self.path, encoding="utf-8") as f:
            self._import(*json.load(f)["questions"])
        self.assertEqual(
            [
                (
                    question.description,
                    question.section and question.section.description,
                )
                for question in self.checklist.get_questions()
            ],
            [("First", None), ("Team", None), ("Lead", "Team"), ("Last", None)],
        )

    def test_page_limit_round_trips_with_the_file_restrictions(self):
        plan = checklist_factories.QuestionFactory(
            checklist=self.checklist,
            question_type="file",
            allowed_file_types=[".pdf"],
            allowed_mime_types=["application/pdf"],
            max_file_size_mb=5,
            max_pdf_pages=3,
        )
        call_command("export_structure", "-o", self.path, stdout=StringIO())
        self.checklist.questions.all().delete()
        with open(self.path, encoding="utf-8") as f:
            self._import(*json.load(f)["questions"])
        imported = Question.objects.get(uuid=plan.uuid)
        self.assertEqual(imported.max_pdf_pages, 3)
        self.assertEqual(imported.allowed_file_types, [".pdf"])
        self.assertEqual(imported.allowed_mime_types, ["application/pdf"])
        self.assertEqual(imported.max_file_size_mb, 5)


class QuestionSettingsImportTest(TestCase):
    """The import, and an export read back, keep the settings of a question
    beyond its type: guidance, the answer that sends it to review, and the
    rich text and Likert options."""

    # Settings that differ from the defaults, by the question type they suit.
    SETTINGS = {
        "boolean": {
            "user_guidance": "Living individuals the project collects data about.",
            "review_answer_value": True,
            "operator": "not_equals",
            "always_show_guidance": False,
            "guidance_answer_value": True,
            "guidance_operator": "not_equals",
        },
        "rich_text": {
            "rich_text_char_limit": 2000,
            "rich_text_toolbar_level": "minimal",
        },
        "likert": {
            "likert_scale_length": 7,
            "likert_low_label": "Strongly disagree",
            "likert_high_label": "Strongly agree",
            "likert_allow_na": True,
        },
        "number": {"integer_only": True},
        "rating": {"step_value": 0.5},
        "text_area": {"min_length": 200, "max_length": 2500},
    }
    DEFAULTS = {
        "user_guidance": "",
        "review_answer_value": [],
        "operator": "equals",
        "always_show_guidance": True,
        "guidance_answer_value": [],
        "guidance_operator": "equals",
        "rich_text_char_limit": None,
        "rich_text_toolbar_level": "standard",
        "likert_scale_length": None,
        "likert_low_label": "",
        "likert_high_label": "",
        "likert_allow_na": False,
        "integer_only": False,
        "step_value": None,
        "min_length": None,
        "max_length": None,
        "required_when_question": None,
        "required_when_operator": "",
        "required_when_value": [],
    }

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir)
        self.path = os.path.join(self.temp_dir, "structure.json")
        self.checklist = checklist_factories.ChecklistFactory(
            checklist_type="proposal_compliance"
        )

    def _import(self, *questions, **options):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"questions": list(questions)}, f)
        call_command("import_structure", "-i", self.path, stdout=StringIO(), **options)

    def _row(self, question_type, **values):
        return {
            "uuid": uuid.uuid4().hex,
            "checklist_uuid": self.checklist.uuid.hex,
            "description": f"A {question_type} question",
            "question_type": question_type,
            **values,
        }

    def assert_settings(self, question, settings):
        for name, value in settings.items():
            with self.subTest(question_type=question.question_type, setting=name):
                self.assertEqual(getattr(question, name), value)

    def test_settings_are_imported(self):
        for question_type, settings in self.SETTINGS.items():
            row = self._row(question_type, **settings)
            self._import(row)
            self.assert_settings(Question.objects.get(uuid=row["uuid"]), settings)

    def test_question_without_them_takes_the_defaults(self):
        row = self._row("boolean")
        self._import(row)
        self.assert_settings(Question.objects.get(uuid=row["uuid"]), self.DEFAULTS)

    def test_settings_round_trip(self):
        questions = self._existing()
        call_command("export_structure", "-o", self.path, stdout=StringIO())
        self.checklist.questions.all().delete()
        with open(self.path, encoding="utf-8") as f:
            self._import(*json.load(f)["questions"])

        for question in questions:
            self.assert_settings(
                Question.objects.get(uuid=question.uuid),
                self.SETTINGS[question.question_type],
            )

    def _required_when(self):
        """A question required while another, listed after it, is "Other"."""
        details, kind = (
            checklist_factories.QuestionFactory(
                checklist=self.checklist,
                description=description,
                question_type=question_type,
                operator="",
                order=order,
            )
            for order, (description, question_type) in enumerate(
                (("Details", "text_input"), ("Kind", "single_select"))
            )
        )
        option = checklist_factories.QuestionOptionFactory(question=kind, label="Other")
        details.required_when_question = kind
        details.required_when_operator = "in"
        details.required_when_value = [option.uuid.hex]
        details.save()
        return details, kind

    def test_condition_that_makes_a_question_required_round_trips(self):
        details, kind = self._required_when()
        expected = details.required_when_value
        call_command("export_structure", "-o", self.path, stdout=StringIO())
        self.checklist.questions.all().delete()
        with open(self.path, encoding="utf-8") as f:
            self._import(*json.load(f)["questions"])

        imported = Question.objects.get(uuid=details.uuid)
        self.assertEqual(imported.required_when_question.uuid, kind.uuid)
        self.assertEqual(imported.required_when_operator, "in")
        self.assertEqual(imported.required_when_value, expected)

    def test_a_sum_round_trips(self):
        total, first, second = (
            checklist_factories.QuestionFactory(
                checklist=self.checklist,
                description=description,
                question_type="number",
                operator="",
                order=order,
            )
            for order, description in enumerate(("Total", "First", "Second"))
        )
        total.sum_of.set([first, second])
        call_command("export_structure", "-o", self.path, stdout=StringIO())
        self.checklist.questions.all().delete()
        with open(self.path, encoding="utf-8") as f:
            self._import(*json.load(f)["questions"])

        imported = Question.objects.get(uuid=total.uuid)
        self.assertEqual(
            set(imported.sum_of.values_list("uuid", flat=True)),
            {first.uuid, second.uuid},
        )
        self.assertFalse(Question.objects.get(uuid=first.uuid).sum_of.exists())

    def test_update_keeps_the_condition_a_file_leaves_out_and_clears_one_it_empties(
        self,
    ):
        details, kind = self._required_when()
        row = {**self._row("text_input"), "uuid": details.uuid.hex}
        self._import(row, update=True)
        details.refresh_from_db()
        self.assertEqual(details.required_when_question, kind)

        self._import({**row, "required_when_question_uuid": None}, update=True)
        details.refresh_from_db()
        self.assertIsNone(details.required_when_question)
        self.assertEqual(details.required_when_operator, "")

    def test_condition_the_api_would_refuse_is_left_out(self):
        details, kind = self._required_when()
        elsewhere = checklist_factories.QuestionFactory()
        base = {
            **self._row("text_input"),
            "required_when_question_uuid": kind.uuid.hex,
            "required_when_operator": "not_empty",
        }
        for values in (
            {"required_when_question_uuid": elsewhere.uuid.hex},
            {"required_when_operator": "contains"},
            {"required_when_operator": ""},
            {"required": True},
        ):
            with self.subTest(values=values):
                row = {**base, "uuid": uuid.uuid4().hex, **values}
                self._import(row)
                imported = Question.objects.get(uuid=row["uuid"])
                self.assertIsNone(imported.required_when_question)

    def _existing(self):
        return [
            checklist_factories.QuestionFactory(
                checklist=self.checklist, question_type=question_type, **settings
            )
            for question_type, settings in self.SETTINGS.items()
        ]

    def test_update_from_a_file_without_them_keeps_them(self):
        # As a file exported before the settings were.
        questions = self._existing()
        self._import(
            *[
                {**self._row(question.question_type), "uuid": question.uuid.hex}
                for question in questions
            ],
            update=True,
        )
        for question in questions:
            self.assert_settings(
                Question.objects.get(uuid=question.uuid),
                self.SETTINGS[question.question_type],
            )

    def test_update_from_a_file_with_them_writes_them(self):
        questions = self._existing()
        self._import(
            *[
                {
                    **self._row(question.question_type),
                    "uuid": question.uuid.hex,
                    **self.DEFAULTS,
                }
                for question in questions
            ],
            update=True,
        )
        for question in questions:
            self.assert_settings(
                Question.objects.get(uuid=question.uuid), self.DEFAULTS
            )


class ImportCategoryComponentsTest(TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.temp_dir)
        self.path = os.path.join(self.temp_dir, "structure.json")
        self.category = Category.objects.create(title="Virtual machines")

    def test_a_failed_row_does_not_lose_the_rows_after_it(self):
        # The category already has a ram component under another uuid, so
        # the first row breaks the (type, category) uniqueness.
        CategoryComponent.objects.create(
            category=self.category, type="ram", name="RAM", measured_unit="GB"
        )
        category_uuid = self.category.uuid.hex
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "category_components": [
                        {
                            "uuid": "e5000000000000000000000000000001",
                            "category_uuid": category_uuid,
                            "type": "ram",
                            "name": "RAM",
                        },
                        {
                            "uuid": "e5000000000000000000000000000002",
                            "category_uuid": category_uuid,
                            "type": "cores",
                            "name": "Cores",
                        },
                    ]
                },
                f,
            )
        call_command("import_structure", input=self.path, stdout=StringIO())
        self.assertEqual(
            set(self.category.components.values_list("type", flat=True)),
            {"ram", "cores"},
        )
        self.assertTrue(
            CategoryComponent.objects.filter(
                uuid="e5000000000000000000000000000002"
            ).exists()
        )
