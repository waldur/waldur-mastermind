import contextlib
import importlib
import threading
from datetime import timedelta
from unittest import mock
from unittest.mock import call, patch

from django.apps import apps
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from waldur_autoprovisioning import evaluators, handlers, models, reconciliation
from waldur_autoprovisioning.reconciliation import REVOKE_REASON
from waldur_autoprovisioning.tests import factories as autoprovisioning_factories
from waldur_core.core import events as domain_events
from waldur_core.core import identity_events
from waldur_core.core.middleware import skip_side_effects
from waldur_core.core.models import User
from waldur_core.core.tests.concurrency import run_concurrently
from waldur_core.core.tests.helpers import override_waldur_core_settings, present
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.models import UserRole
from waldur_core.structure import models as structure_models
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import BASIC_OFFERING as MARKETPLACE_BASIC
from waldur_mastermind.marketplace.enums import OPENSTACK_TENANT_OFFERING
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace.tests.utils import real_on_commit


class HandleNewUserTest(TestCase):
    def setUp(self):
        self.plan_1 = marketplace_factories.PlanFactory()
        self.plan_1.offering.type = MARKETPLACE_BASIC
        self.plan_1.offering.save()

        self.rule_1 = autoprovisioning_factories.RuleFactory(
            plan=self.plan_1, user_email_patterns=[".+@example.com"]
        )

        self.plan_2 = marketplace_factories.PlanFactory()
        self.plan_2.offering.type = OPENSTACK_TENANT_OFFERING
        self.plan_2.offering.save()

        self.rule_2 = autoprovisioning_factories.RuleFactory(
            plan=self.plan_2,
            user_email_patterns=[".+@example.com"],
            plan_limits={"vcpu": 4, "ram": 8192, "storage": 100},
        )

    def test_nothing_is_provisioned_for_a_bulk_imported_user(self):
        with skip_side_effects():
            user = structure_factories.UserFactory(email="test@example.com")

        self.assertFalse(marketplace_models.Order.objects.filter(created_by=user))

    def _verify_creating_order(self, plan, user, mock_process_order):
        self.assertTrue(
            marketplace_models.Order.objects.filter(
                created_by=user, offering=plan.offering
            ).exists()
        )
        order = marketplace_models.Order.objects.get(
            created_by=user, offering=plan.offering
        )

        mock_process_order.assert_has_calls(
            [
                call(order, user),
            ],
            any_order=True,
        )

        self.assertTrue(
            marketplace_models.Resource.objects.filter(
                offering=order.offering
            ).exists(),
            "Resource should be created for the order.",
        )
        resource = marketplace_models.Resource.objects.filter(
            offering=order.offering
        ).get()
        return resource

    @patch("waldur_autoprovisioning.handlers.process_order_on_commit")
    def test_handler(self, mock_process_order: mock.Mock):
        user = User.objects.create(username="testuser", email="test@example.com")
        self.assertEqual(mock_process_order.call_count, 2)

        self._verify_creating_order(self.plan_1, user, mock_process_order)

        resource = self._verify_creating_order(self.plan_2, user, mock_process_order)
        self.assertEqual(resource.limits, self.rule_2.plan_limits)
        self.assertTrue(
            structure_models.Project.available_objects.filter(
                name=user.username, customer=self.rule_1.customer
            ).exists()
        )
        project = structure_models.Project.available_objects.filter(
            name=user.username, customer=self.rule_1.customer
        ).get()
        self.assertFalse(project.is_removed)
        self.assertTrue(project.has_user(user, ProjectRole.ADMIN))


class CreateProjectWithoutResourcesTest(TestCase):
    def setUp(self):
        self.rule = autoprovisioning_factories.RuleFactory(plan=None)
        self.rule.user_email_patterns = [".+@example.com"]
        self.rule.save()

    @patch("waldur_autoprovisioning.handlers.process_order_on_commit")
    def test_create_project_without_resource(self, mock_process_order):
        user = User.objects.create(username="testuser", email="test@example.com")
        self.assertEqual(mock_process_order.call_count, 0)
        project = structure_models.Project.available_objects.filter(
            name=user.username, customer=self.rule.customer
        ).get()
        self.assertFalse(project.is_removed)
        self.assertTrue(project.has_user(user, ProjectRole.ADMIN))

    @patch("waldur_autoprovisioning.handlers.process_order_on_commit")
    def test_not_admin_project_role(self, mock_process_order):
        self.rule.project_role = ProjectRole.MANAGER
        self.rule.save()
        user = User.objects.create(username="testuser", email="test@example.com")
        self.assertEqual(mock_process_order.call_count, 0)
        project = structure_models.Project.available_objects.filter(
            name=user.username, customer=self.rule.customer
        ).get()
        self.assertFalse(project.is_removed)
        self.assertTrue(project.has_user(user, ProjectRole.MANAGER))

    @patch("waldur_autoprovisioning.handlers.process_order_on_commit")
    def test_create_project_with_name_template(self, mock_process_order):
        self.rule.project_name_template = "{username}_auto_project"
        self.rule.save()
        user = User.objects.create(username="testuser", email="test@example.com")
        self.assertEqual(mock_process_order.call_count, 0)
        project = structure_models.Project.available_objects.filter(
            name="testuser_auto_project", customer=self.rule.customer
        ).get()
        self.assertFalse(project.is_removed)
        self.assertTrue(project.has_user(user, ProjectRole.ADMIN))


class InvalidRegexPatternsTest(TestCase):
    def test_is_pattern_match_with_invalid_regex(self):
        self.assertFalse(models.Rule._is_pattern_match("*invalid", "test@example.com"))
        self.assertFalse(models.Rule._is_pattern_match("+invalid", "test@example.com"))
        self.assertFalse(models.Rule._is_pattern_match("?invalid", "test@example.com"))
        self.assertFalse(models.Rule._is_pattern_match("", "test@example.com"))
        self.assertFalse(models.Rule._is_pattern_match(None, "test@example.com"))
        self.assertFalse(models.Rule._is_pattern_match(123, "test@example.com"))

    def test_is_pattern_match_with_valid_regex(self):
        self.assertTrue(
            models.Rule._is_pattern_match(".*@example.com", "test@example.com")
        )
        self.assertFalse(
            models.Rule._is_pattern_match(".*@other.com", "test@example.com")
        )
        self.assertTrue(models.Rule._is_pattern_match("test.*", "test@example.com"))

    def test_is_pattern_match_requires_the_whole_address(self):
        # Matching only at the start let a lookalike domain through.
        self.assertFalse(
            models.Rule._is_pattern_match(
                r".*@example\.com", "alice@example.com.attacker.net"
            )
        )
        self.assertTrue(
            models.Rule._is_pattern_match(r".*@example\.com", "alice@example.com")
        )

    def test_is_pattern_match_ignores_case(self):
        self.assertTrue(
            models.Rule._is_pattern_match(r".*@example\.com", "Alice@Example.COM")
        )

    def test_rule_does_not_provision_a_lookalike_domain(self):
        rule = autoprovisioning_factories.RuleFactory(
            plan=None, user_email_patterns=[r".*@example\.com"]
        )

        user = User.objects.create(
            username="lookalike", email="alice@example.com.attacker.net"
        )

        self.assertFalse(models.Rule.evaluate_for_user(rule, user).matched)
        self.assertFalse(
            structure_models.Project.available_objects.filter(
                customer=rule.customer
            ).exists()
        )

    @patch("waldur_autoprovisioning.handlers.process_order_on_commit")
    def test_get_rules_handles_invalid_regex_patterns(self, mock_process_order):
        rule = autoprovisioning_factories.RuleFactory()
        rule.user_email_patterns = ["*invalid", ".+@example.com", "+alsoinvalid"]
        rule.save()

        user = User.objects.create(username="testuser", email="test@example.com")

        rules = models.Rule.get_objects_by_user_patterns(user)
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0], rule)


class GetOrCreateProjectWithTemplateTest(TestCase):
    def setUp(self):
        self.rule = autoprovisioning_factories.RuleFactory(
            project_name_template="{username}_custom_workspace"
        )
        self.user = User.objects.create(
            username="test_user",
            email="test@example.com",
            first_name="Test",
            last_name="User",
        )

    @patch("waldur_autoprovisioning.handlers.process_order_on_commit")
    def test_get_or_create_project_uses_template(self, mock_process_order):
        project = handlers.get_or_create_project(
            self.rule, self.user, present(self.rule.customer)
        )

        assert project is not None
        self.assertEqual(project.name, "test_user_custom_workspace")
        self.assertEqual(project.customer, self.rule.customer)

    @patch("waldur_autoprovisioning.handlers.process_order_on_commit")
    def test_provisioning_grants_the_project_role(self, mock_process_order):
        """The role is issued by reconciliation, not by project creation, so
        that every rule-issued grant carries the rule's provenance."""
        handlers.provision_for_user(self.user)

        project = structure_models.Project.available_objects.get(
            name="test_user_custom_workspace", customer=self.rule.customer
        )
        self.assertTrue(project.has_user(self.user, ProjectRole.ADMIN))
        grant = UserRole.objects.get(
            user=self.user, role=ProjectRole.ADMIN, is_active=True
        )
        self.assertEqual(grant.source, self.rule.grant_source)

    @patch("waldur_autoprovisioning.handlers.process_order_on_commit")
    def test_get_or_create_project_without_template_uses_username(
        self, mock_process_order
    ):
        self.rule.project_name_template = ""
        self.rule.save()
        user = User.objects.create(username="another", email="another@example.com")

        project = handlers.get_or_create_project(
            self.rule, user, present(self.rule.customer)
        )

        assert project is not None
        self.assertEqual(project.name, "another")
        self.assertEqual(project.customer, self.rule.customer)

    @patch("waldur_autoprovisioning.handlers.process_order_on_commit")
    def test_project_is_kept_when_the_template_changes(self, mock_process_order):
        project = handlers.get_or_create_project(
            self.rule, self.user, present(self.rule.customer)
        )
        self.rule.project_name_template = "{username}_other"
        self.rule.save()
        self.assertEqual(
            handlers.get_or_create_project(
                self.rule, self.user, present(self.rule.customer)
            ),
            project,
        )

    @patch("waldur_autoprovisioning.handlers.process_order_on_commit")
    def test_get_or_create_project_returns_existing_project(self, mock_process_order):
        # Create project first time
        project1 = handlers.get_or_create_project(
            self.rule, self.user, present(self.rule.customer)
        )
        assert project1 is not None

        # Call again should return same project
        project2 = handlers.get_or_create_project(
            self.rule, self.user, present(self.rule.customer)
        )
        assert project2 is not None

        self.assertEqual(project1.id, project2.id)
        self.assertEqual(project1.name, "test_user_custom_workspace")

    @patch("waldur_autoprovisioning.handlers.process_order_on_commit")
    def test_get_or_create_project_with_custom_role(self, mock_process_order):
        self.rule.project_role = ProjectRole.MANAGER
        self.rule.save()

        # Create a new user after setting project_role to MANAGER
        # This avoids the signal handler creating a project with ADMIN role
        # when the user is created in setUp (before project_role is set)
        new_user = User.objects.create(
            username="custom_role_user",
            email="custom_role@example.com",
            first_name="Custom",
            last_name="Role",
        )

        project = handlers.get_or_create_project(
            self.rule, new_user, present(self.rule.customer)
        )

        assert project is not None
        self.assertTrue(project.has_user(new_user, ProjectRole.MANAGER))
        self.assertFalse(project.has_user(new_user, ProjectRole.ADMIN))


class ProjectProvisionByOrganizationTest(TestCase):
    def setUp(self):
        self.organization_name = "OrgFromIdP"
        self.customer = structure_models.Customer.objects.create(
            name=self.organization_name
        )
        self.plan = marketplace_factories.PlanFactory()
        self.plan.offering.type = MARKETPLACE_BASIC
        self.plan.offering.save()
        self.rule = autoprovisioning_factories.RuleFactory(
            plan=self.plan, user_email_patterns=[".+@example.com"], customer=None
        )
        # Enable taking customer from user's organization
        self.rule.use_user_organization_as_customer_name = True
        self.rule.save()

    @override_waldur_core_settings(
        PROTECT_USER_DETAILS_FOR_REGISTRATION_METHODS=["PROTECTED"]
    )
    @patch("waldur_autoprovisioning.handlers.process_order_on_commit")
    def test_project_created_for_user_organization(self, mock_process_order):
        user = User.objects.create(
            username="orguser",
            email="orguser@example.com",
            organization=self.organization_name,
            registration_method="PROTECTED",
        )
        project = structure_models.Project.available_objects.filter(
            name=user.username, customer=self.customer
        ).first()
        self.assertIsNotNone(
            project, "Project should be created for user's organization"
        )
        assert project is not None
        self.assertTrue(
            project.has_user(user, ProjectRole.ADMIN),
            "User should have ADMIN role in the project",
        )


class GetOrCreateProjectPolicyTest(TestCase):
    """The org-scoping policy is respected when auto-provisioning grants a role,
    on both the existing-project and the newly-created-project branches."""

    def _make_user(self):
        # Email does not match the rule pattern, so the post_save signal does not
        # auto-provision — the handler is exercised directly instead.
        return User.objects.create(username="npuser", email="npuser@nowhere.test")

    def _concealed_rule(self):
        from django.contrib.contenttypes.models import ContentType

        from waldur_core.permissions.models import CustomerRoleConcealment
        from waldur_core.structure.models import Customer

        rule = autoprovisioning_factories.RuleFactory(
            project_role=ProjectRole.ADMIN,
            user_email_patterns=[".+@example.com"],
        )
        CustomerRoleConcealment.objects.create(
            role=ProjectRole.ADMIN,
            content_type=ContentType.objects.get_for_model(Customer),
            object_id=present(rule.customer).id,
        )
        return rule

    def test_concealed_role_skipped_when_creating_project(self):
        rule = self._concealed_rule()
        user = self._make_user()
        # No project exists yet -> exercises the Project.DoesNotExist branch.
        project = handlers.get_or_create_project(rule, user, rule.customer)
        assert project is not None
        self.assertFalse(project.has_user(user, ProjectRole.ADMIN))

    def test_no_more_projects_are_created_for_concealed_role(self):
        """The role never tells that a project is the user's, so each login
        would create another one."""
        rule = self._concealed_rule()
        user = User.objects.create(username="matching", email="matching@example.com")
        for _ in range(2):
            handlers.provision_for_user(user, skip_provisioned=True)
        self.assertEqual(
            structure_models.Project.objects.filter(customer=rule.customer).count(), 1
        )

    def test_concealed_role_skipped_by_reconciliation(self):
        """The grant path that actually runs on login must also respect the
        organization's concealment, and must not raise.

        Unlike the other tests here the user *does* match the rule, so the
        post_save handler provisions on creation — which is exactly the path
        under test.
        """
        rule = self._concealed_rule()
        user = User.objects.create(username="matching", email="matching@example.com")

        project = structure_models.Project.available_objects.get(
            name=rule.resolve_project_name(user), customer=rule.customer
        )
        self.assertFalse(project.has_user(user, ProjectRole.ADMIN))
        self.assertFalse(UserRole.objects.filter(user=user, is_active=True).exists())


@patch("waldur_autoprovisioning.handlers.process_order_on_commit")
class ExistingUserProvisioningTest(TestCase):
    """A rule created after an account exists provisions it on the next sync.

    Projects used to be created only when an account was created, and
    reconciliation only grants roles on projects that already exist. A user
    who predated a project rule therefore got nothing at login, while the
    dry-run said the rule would provision.
    """

    def setUp(self):
        self.customer = structure_factories.CustomerFactory()
        # Created before any rule exists, so account creation provisions nothing.
        self.user = User.objects.create(
            username="existing",
            email="existing@example.org",
            details={"schac_home_organization": "example.org"},
        )

    def _rule(self, **kwargs):
        kwargs.setdefault("customer", self.customer)
        kwargs.setdefault("plan", None)
        kwargs.setdefault("project_role", ProjectRole.MANAGER)
        kwargs.setdefault("user_claims", {"schac_home_organization": ["example.org"]})
        return autoprovisioning_factories.RuleFactory(**kwargs)

    def _sync(self):
        domain_events.publish(
            identity_events.UserIdentitySynced(
                user=self.user, source="keycloak", created=False
            )
        )

    def _projects(self):
        return structure_models.Project.available_objects.filter(
            customer=self.customer, name=self.user.username
        )

    def test_project_is_created_on_next_sync(self, _):
        rule = self._rule()
        self.assertFalse(self._projects().exists())

        self._sync()

        project = self._projects().get()
        self.assertTrue(project.has_user(self.user, ProjectRole.MANAGER))
        grant = UserRole.objects.get(user=self.user, is_active=True)
        self.assertEqual(grant.source, rule.grant_source)

    def test_repeated_sync_orders_the_resource_once(self, mock_process_order):
        plan = marketplace_factories.PlanFactory()
        plan.offering.type = MARKETPLACE_BASIC
        plan.offering.save()
        self._rule(plan=plan)

        self._sync()
        self._sync()

        self.assertEqual(
            marketplace_models.Order.objects.filter(created_by=self.user).count(), 1
        )
        self.assertEqual(mock_process_order.call_count, 1)

    def test_deleted_project_is_not_recreated(self, _):
        self._rule()
        self._sync()
        self._projects().get().delete()
        self.assertFalse(UserRole.objects.filter(user=self.user, is_active=True))

        self._sync()

        self.assertFalse(self._projects().exists())
        self.assertFalse(UserRole.objects.filter(user=self.user, is_active=True))

    def test_project_from_before_provenance_is_not_recreated(self, _):
        """Grants made before ``UserRole.source`` existed are empty. Such a user
        must not get back a project they deleted."""
        project = structure_models.Project.available_objects.create(
            customer=self.customer, name=self.user.username
        )
        project.add_user(self.user, ProjectRole.MANAGER)
        project.delete()

        self._rule()
        self._sync()

        self.assertFalse(self._projects().exists())

    def test_unrelated_soft_deleted_project_does_not_block_creation(self, _):
        """A soft-deleted project with the same name that the user never
        belonged to is not theirs, so it does not count as provisioned."""
        structure_models.Project.available_objects.create(
            customer=self.customer, name=self.user.username
        ).delete()

        self._rule()
        self._sync()

        project = self._projects().get()
        self.assertTrue(project.has_user(self.user, ProjectRole.MANAGER))

    def test_sync_revokes_once_no_rule_matches(self, _):
        """Reconciliation must still run when nothing matches: that is when a
        rule that stopped matching revokes its grant."""
        self._rule(
            create_project=False,
            project_role=None,
            customer_role=CustomerRole.OWNER,
            revoke_when_unmatched=True,
        )
        self._sync()
        self.assertTrue(self.customer.has_user(self.user, CustomerRole.OWNER))

        self.user.details = {}
        self.user.save()
        self._sync()

        self.assertFalse(self.customer.has_user(self.user, CustomerRole.OWNER))


class IdentitySyncSubscriptionTest(SimpleTestCase):
    def test_rules_are_applied_in_the_login_transaction(self):
        # The projects and roles rules grant hold or fall with the login.
        self.assertIn(
            (handlers.handle_identity_synced, domain_events.Tier.IN_TRANSACTION),
            [
                (s.handler, s.tier)
                for s in domain_events.subscriptions(identity_events.UserIdentitySynced)
            ],
        )


@patch("waldur_autoprovisioning.handlers.process_order_on_commit")
class ProjectOfOthersTest(TestCase):
    """A name that depends on the user leads to no project of others."""

    def setUp(self):
        self.customer = structure_factories.CustomerFactory()
        self.project = structure_factories.ProjectFactory(
            customer=self.customer, name="Genomics Lab"
        )
        self.user = User.objects.create(
            username="mallory",
            email="mallory@example.com",
            first_name="Mallory",
            last_name="M",
        )

    def _rule(self, **kwargs):
        kwargs.setdefault("project_name_template", "{full_name}")
        kwargs.setdefault("project_role", ProjectRole.MANAGER)
        return autoprovisioning_factories.RuleFactory(
            customer=self.customer,
            plan=None,
            user_email_patterns=[".+@example.com"],
            **kwargs,
        )

    def _login(self):
        handlers.provision_for_user(self.user, skip_provisioned=True)

    def _rename(self):
        self.user.first_name, self.user.last_name = "Genomics", "Lab"
        self.user.save()

    def _projects_of_user(self):
        return set(
            structure_models.Project.available_objects.filter(
                id__in=UserRole.objects.filter(
                    user=self.user, is_active=True, content_type__model="project"
                ).values("object_id")
            ).values_list("name", flat=True)
        )

    def test_user_gets_own_project_after_taking_the_name_of_one(self, _):
        self._rename()
        self._rule()
        for _attempt in range(2):
            self._login()
            self.assertFalse(self.project.has_user(self.user))
            self.assertEqual(self._projects_of_user(), {"Genomics Lab (mallory)"})

    def test_renamed_user_keeps_their_project(self, _):
        self._rule(revoke_when_unmatched=True)
        self._login()
        self._rename()
        self._login()
        self.assertFalse(self.project.has_user(self.user))
        self.assertEqual(self._projects_of_user(), {"Mallory M"})

    def test_new_user_does_not_join_project_with_their_name(self, _):
        self._rule()
        user = User.objects.create(
            username="glab",
            email="glab@example.com",
            first_name="Genomics",
            last_name="Lab",
        )
        self.assertFalse(self.project.has_user(user))
        self.assertTrue(
            structure_models.Project.available_objects.get(
                name="Genomics Lab (glab)"
            ).has_user(user, ProjectRole.MANAGER)
        )

    def test_project_named_like_the_username_is_not_joined(self, _):
        project = structure_factories.ProjectFactory(
            customer=self.customer, name="mallory"
        )
        self._rule(project_name_template="{username}")
        self._login()
        self.assertFalse(project.has_user(self.user))
        self.assertEqual(self._projects_of_user(), {"mallory (2)"})

    def test_member_does_not_get_a_higher_role(self, _):
        self.project.add_user(self.user, ProjectRole.MEMBER)
        self._rename()
        self._rule()
        self._login()
        self.assertFalse(self.project.has_user(self.user, ProjectRole.MANAGER))

    def test_holder_of_the_role_stays_in_the_project(self, _):
        self.project.add_user(self.user, ProjectRole.MANAGER)
        self._rename()
        self._rule()
        self._login()
        self.assertEqual(self._projects_of_user(), {"Genomics Lab"})

    def test_everyone_joins_the_project_of_a_fixed_name(self, _):
        self._rule(project_name_template="Genomics Lab")
        self._login()
        self.assertTrue(self.project.has_user(self.user, ProjectRole.MANAGER))

    def test_membership_by_fixed_name_does_not_open_it_for_other_rules(self, _):
        self._rule(
            project_name_template="Genomics Lab", project_role=ProjectRole.MEMBER
        )
        self._login()
        self._rename()
        self._rule()
        self._login()
        self.assertFalse(self.project.has_user(self.user, ProjectRole.MANAGER))

    def test_rules_lead_a_user_to_the_same_project(self, _):
        self._rename()
        self._rule()
        self._rule(project_role=ProjectRole.ADMIN)
        self._login()
        self._rule(project_role=ProjectRole.MEMBER)
        self._login()
        project = structure_models.Project.available_objects.get(
            name="Genomics Lab (mallory)"
        )
        for role in (ProjectRole.MANAGER, ProjectRole.ADMIN, ProjectRole.MEMBER):
            self.assertTrue(project.has_user(self.user, role))
        self.assertEqual(self._projects_of_user(), {project.name})

    def test_dry_run_names_the_project_to_be_created(self, _):
        self._rename()
        rule = self._rule()
        result = evaluators.compute_test_match(rule, self.user)
        self.assertEqual(result["project_action"], "create")
        self.assertEqual(result["resolved_project_name"], "Genomics Lab (mallory)")
        self._login()
        result = evaluators.compute_test_match(rule, self.user)
        self.assertEqual(result["project_action"], "existing")
        self.assertEqual(result["resolved_project_name"], "Genomics Lab (mallory)")

    def test_removed_user_does_not_return_to_project_of_others(self, _):
        """A role gained through the name does not make the project theirs."""
        rule = self._rule()
        grant = self.project.add_user(
            self.user, ProjectRole.MANAGER, source=rule.grant_source
        )
        grant.revoke(reason="Removed by the owner")
        self._rename()
        self._login()
        self.assertFalse(self.project.has_user(self.user))

    def test_removed_user_does_not_return_to_renamed_project(self, _):
        self._rule()
        self._login()
        project = structure_models.Project.available_objects.get(name="Mallory M")
        project.name = "Handed over"
        project.save()
        self._login()
        self.assertTrue(project.has_user(self.user))

        project.remove_user(self.user)
        self._login()
        self.assertFalse(project.has_user(self.user))
        self.assertEqual(self._projects_of_user(), set())

    def test_role_taken_in_renamed_project_does_not_return(self, _):
        self._rule()
        self._login()
        project = structure_models.Project.available_objects.get(name="Mallory M")
        project.name = "Handed over"
        project.save()
        project.add_user(self.user, ProjectRole.MEMBER)
        project.remove_user(self.user, ProjectRole.MANAGER)
        self._login()
        self.assertFalse(project.has_user(self.user, ProjectRole.MANAGER))
        self.assertTrue(project.has_user(self.user, ProjectRole.MEMBER))

    def test_moved_project_is_not_replaced(self, _):
        rule = self._rule()
        self._login()
        project = structure_models.Project.available_objects.get(name="Mallory M")
        UserRole.objects.filter(user=self.user).update(source="")
        project.customer = structure_factories.CustomerFactory()
        project.save()
        self._login()
        self.assertFalse(
            structure_models.Project.objects.filter(
                customer=rule.customer, name="Mallory M"
            ).exists()
        )

    def test_long_name(self, _):
        self.user.first_name = "M" * 100
        self.user.save()
        self._rule(project_name_template="{full_name}" * 6)
        self._login()
        self._login()
        project = models.ProvisionedProject.objects.get().project
        self.assertEqual(len(project.name), 500)
        self.assertTrue(project.has_user(self.user, ProjectRole.MANAGER))

    def test_shared_project_is_nobodys_own_when_the_template_changes(self, _):
        rule = self._rule(
            project_name_template="Genomics Lab", project_role=ProjectRole.MEMBER
        )
        self._login()
        rule.project_name_template = "{username}"
        rule.project_role = ProjectRole.ADMIN
        rule.save()
        self._login()
        self.assertFalse(self.project.has_user(self.user, ProjectRole.ADMIN))
        # Neither does the name help with another rule.
        self._rename()
        self._rule()
        self._login()
        self.assertFalse(self.project.has_user(self.user, ProjectRole.MANAGER))

    def test_shared_project_created_first_is_not_the_users(self, _):
        self.project.delete()
        self._rename()
        self._rule(
            project_name_template="Genomics Lab", project_role=ProjectRole.MEMBER
        )
        self._rule()
        self._login()
        shared = structure_models.Project.available_objects.get(name="Genomics Lab")
        self.assertFalse(shared.has_user(self.user, ProjectRole.MANAGER))
        self.assertEqual(
            self._projects_of_user(), {"Genomics Lab", "Genomics Lab (mallory)"}
        )

    def test_rules_with_the_same_role_do_not_recreate_a_deleted_project(self, _):
        self._rename()
        self._rule()
        self._rule()
        self._login()
        structure_models.Project.available_objects.get(
            name="Genomics Lab (mallory)"
        ).delete()
        self._login()
        self.assertEqual(self._projects_of_user(), set())

    def test_recreated_rule_finds_the_project(self, _):
        self._rename()
        self._rule().delete()
        rule = self._rule()
        self._login()
        rule.delete()
        self._rule(project_role=ProjectRole.ADMIN)
        self._login()
        self.assertEqual(self._projects_of_user(), {"Genomics Lab (mallory)"})

    def test_dry_run_reports_that_a_member_gets_nothing(self, _):
        self.project.add_user(self.user, ProjectRole.MEMBER)
        self._rename()
        result = evaluators.compute_test_match(self._rule(), self.user)
        self.assertFalse(result["would_provision"])
        self.assertEqual(result["project_action"], "not_recreated")


class RecordProvisionedProjectsTest(TestCase):
    """The migration records only what a rule created for one user."""

    def setUp(self):
        migration = importlib.import_module(
            "waldur_autoprovisioning.migrations.0012_record_provisioned_projects"
        )
        self.record = lambda: migration.record_provisioned_projects(apps, None)
        self.rule = autoprovisioning_factories.RuleFactory(
            plan=None, user_email_patterns=["nobody"]
        )
        self.user = structure_factories.UserFactory()
        self.project = structure_factories.ProjectFactory(
            customer=self.rule.customer, name=self.user.username
        )

    def _grant(self, user=None):
        return self.project.add_user(
            user or self.user, ProjectRole.ADMIN, source=self.rule.grant_source
        )

    def _recorded(self):
        self.record()
        return list(
            models.ProvisionedProject.objects.values_list("rule", "user", "project")
        )

    def test_project_created_with_the_grant(self):
        self._grant()
        self.assertEqual(
            self._recorded(), [(self.rule.pk, self.user.pk, self.project.pk)]
        )

    def test_older_project(self):
        structure_models.Project.objects.filter(pk=self.project.pk).update(
            created=timezone.now() - timedelta(hours=1)
        )
        self._grant()
        self.assertEqual(self._recorded(), [])

    def test_first_user_owns_the_project_others_joined(self):
        self._grant()
        self._grant(structure_factories.UserFactory()).revoke(reason="Removed")
        self.assertEqual(
            self._recorded(), [(self.rule.pk, self.user.pk, self.project.pk)]
        )

    def test_project_of_another_name(self):
        """It was renamed, or was shared before the template changed."""
        self.project.name = "Handed over"
        self.project.save()
        self._grant()
        self.assertEqual(self._recorded(), [])

    def test_names_are_resolved_like_by_the_rule(self):
        migration = importlib.import_module(
            "waldur_autoprovisioning.migrations.0012_record_provisioned_projects"
        )
        for template in ("", "{username}", "{email}-x", "{full_name} lab", "{wrong}"):
            self.rule.project_name_template = template
            self.assertEqual(
                migration.resolve_name(template, self.user),
                self.rule.resolve_project_name(self.user),
            )

    def test_fixed_name(self):
        self.rule.project_name_template = "Shared"
        self.rule.save()
        self._grant()
        self.assertEqual(self._recorded(), [])

    def test_user_removed_by_a_person(self):
        self._grant().revoke(reason="Removed by the owner")
        self.assertEqual(self._recorded(), [])

    def test_role_revoked_by_the_rule(self):
        self._grant().revoke(reason=REVOKE_REASON.format(name=self.rule.name))
        self.assertEqual(len(self._recorded()), 1)


@patch("waldur_autoprovisioning.handlers.process_order_on_commit")
class ProvisionedBeforeSourcesTest(TestCase):
    """Releases before 8.1.3 left no source on the roles the rules granted."""

    def setUp(self):
        self.customer = structure_factories.CustomerFactory()
        self.user = User.objects.create(
            username="ada",
            email="ada@example.com",
            first_name="Ada",
            last_name="Example",
        )
        self.rule = self._rule()

    def _rule(self, **kwargs):
        kwargs.setdefault("project_name_template", "{full_name}")
        kwargs.setdefault(
            "plan",
            marketplace_factories.PlanFactory(
                offering=marketplace_factories.OfferingFactory(type=MARKETPLACE_BASIC)
            ),
        )
        return autoprovisioning_factories.RuleFactory(
            customer=self.customer,
            project_role=ProjectRole.MANAGER,
            user_email_patterns=[".+@example.com"],
            **kwargs,
        )

    def _old_project(self, name="Ada Example", rule=None, role=None, **kwargs):
        project = structure_factories.ProjectFactory(customer=self.customer, name=name)
        project.add_user(self.user, role or ProjectRole.MANAGER, **kwargs)
        self._old_order(project, self.user, rule or self.rule)
        return project

    def _old_order(self, project, user, rule):
        if rule.plan:
            marketplace_factories.OrderFactory(
                project=project,
                offering=rule.plan.offering,
                plan=rule.plan,
                created_by=user,
            )

    def _login(self):
        handlers.provision_for_user(self.user, skip_provisioned=True)

    def _rename(self):
        self.user.last_name = "Sample"
        self.user.save()

    def assertProvisioned(self, projects, orders):
        self.assertEqual(
            structure_models.Project.objects.filter(customer=self.customer).count(),
            projects,
        )
        self.assertEqual(
            marketplace_models.Order.objects.filter(created_by=self.user).count(),
            orders,
        )

    def test_renamed_user_gets_no_second_project(self, _):
        self._old_project()
        self._rename()
        self._login()
        self.assertProvisioned(projects=1, orders=1)

    def test_user_of_renamed_project_gets_no_second_one(self, _):
        project = self._old_project()
        project.name = "Genomics"
        project.save()
        self._login()
        self.assertProvisioned(projects=1, orders=1)

    def test_user_of_deleted_project_gets_no_second_one(self, _):
        project = self._old_project()
        self._rename()
        project.delete()
        self._login()
        self.assertProvisioned(projects=1, orders=1)

    def test_user_gets_no_access_to_the_old_project(self, _):
        project = self._old_project()
        project.remove_user(self.user, ProjectRole.MANAGER)
        self._rename()
        for _attempt in range(2):
            self._login()
        self.assertFalse(project.has_user(self.user))
        self.assertProvisioned(projects=1, orders=1)

    def test_dry_run_says_that_nothing_is_created(self, _):
        self._old_project()
        self._rename()
        self.assertEqual(
            evaluators.compute_test_match(self.rule, self.user)["project_action"],
            "not_recreated",
        )

    def test_newer_rule_creates_its_project(self, _):
        self._old_project()
        self._rename()
        self.rule.delete()
        self._rule()
        self._login()
        self.assertProvisioned(projects=2, orders=2)

    def test_project_of_another_rule_does_not_count(self, _):
        other = self._rule(project_name_template="{username}")
        self._old_project(name="ada", rule=other)
        self._login()
        self.assertProvisioned(projects=2, orders=2)

    def test_role_granted_by_a_person_does_not_count(self, _):
        self._old_project(name="Genomics", created_by=structure_factories.UserFactory())
        self._login()
        self.assertProvisioned(projects=2, orders=2)

    def test_project_that_existed_before_the_role_does_not_count(self, _):
        project = self._old_project(name="Genomics")
        structure_models.Project.objects.filter(pk=project.pk).update(
            created=timezone.now() - timedelta(days=1)
        )
        self._login()
        self.assertProvisioned(projects=2, orders=2)

    def test_project_of_its_first_user_does_not_count_for_others(self, _):
        project = structure_factories.ProjectFactory(
            customer=self.customer, name="Genomics"
        )
        project.add_user(structure_factories.UserFactory(), ProjectRole.MANAGER)
        project.add_user(self.user, ProjectRole.MANAGER)
        self._old_order(project, self.user, self.rule)
        self._login()
        self.assertProvisioned(projects=2, orders=2)

    def test_role_without_source_given_since_does_not_count(self, _):
        structure_factories.ProjectFactory().add_user(
            structure_factories.UserFactory(),
            ProjectRole.MANAGER,
            source=self.rule.grant_source,
        )
        self._old_project(name="Genomics")
        self._login()
        self.assertProvisioned(projects=2, orders=2)

    def test_moved_project_is_recognised(self, _):
        project = self._old_project()
        self._rename()
        project.customer = structure_factories.CustomerFactory()
        project.save()
        self._login()
        self.assertProvisioned(projects=0, orders=1)

    def test_renamed_user_gets_the_project_of_another_rule(self, _):
        # Its name no longer tells which rule created the first project.
        other = self._rule(project_name_template="{username}'s {full_name}")
        self._old_project(name="ada's Ada Example", rule=other)
        self._rename()
        self._login()
        self.assertProvisioned(projects=2, orders=2)

    def test_project_of_a_deleted_rule_does_not_count(self, _):
        other = self._rule(project_name_template="{username}")
        self._old_project(name="ada", rule=other)
        other.delete()
        self._login()
        self.assertProvisioned(projects=2, orders=2)

    def test_project_with_another_role_does_not_count(self, _):
        self._old_project(name="Genomics", role=ProjectRole.ADMIN)
        self._login()
        self.assertProvisioned(projects=2, orders=2)

    def test_another_plan_of_the_offering_does_not_count(self, _):
        other = self._rule(
            project_name_template="{username}'s {full_name}",
            plan=marketplace_factories.PlanFactory(offering=self.rule.plan.offering),
        )
        self._old_project(name="ada's Ada Example", rule=other)
        self._rename()
        self._login()
        self.assertProvisioned(projects=2, orders=2)

    def test_own_project_does_not_count_for_a_shared_rule(self, _):
        other = self._rule(plan=self.rule.plan)
        self.rule.project_name_template = "Everyone"
        self.rule.save()
        self._old_project(rule=other)
        self._login()
        self.assertProvisioned(projects=2, orders=2)

    def _rule_without_plan(self):
        self.rule.plan = None
        self.rule.save()

    def test_rule_without_a_plan_creates_no_second_project(self, _):
        self._rule_without_plan()
        self._old_project()
        self._rename()
        self._login()
        self.assertProvisioned(projects=1, orders=0)

    def test_members_of_renamed_shared_project_order_nothing_again(self, _):
        self.rule.project_name_template = "Everyone"
        self.rule.save()
        project = structure_factories.ProjectFactory(
            customer=self.customer, name="Everyone"
        )
        with skip_side_effects():
            first = User.objects.create(username="bob", email="bob@example.com")
        for user in (first, self.user):
            project.add_user(user, ProjectRole.MANAGER)
            self._old_order(project, user, self.rule)
        project.name = "Renamed"
        project.save()
        for user in (first, self.user):
            handlers.provision_for_user(user, skip_provisioned=True)
        self.assertProvisioned(projects=1, orders=1)
        self.assertEqual(marketplace_models.Order.objects.count(), 2)


class ConcurrentLoginsTest(TransactionTestCase):
    def setUp(self):
        self.customer = structure_factories.CustomerFactory()
        # The first use of a system role creates it.
        self.assertTrue(ProjectRole.MANAGER.is_system_role)

    def _user(self, username):
        with skip_side_effects():
            return User.objects.create(
                username=username, email=f"{username}@example.com"
            )

    def _rule(self, **kwargs):
        return autoprovisioning_factories.RuleFactory(
            customer=self.customer,
            project_role=ProjectRole.MANAGER,
            user_email_patterns=[".+@example.com"],
            **kwargs,
        )

    def _login_together(self, *users):
        """Both look for the project before either goes on, unless a lock keeps
        the second one out."""
        original = handlers.find_project
        both = threading.Barrier(2)

        def wait_for_the_other(*args, **kwargs):
            result = original(*args, **kwargs)
            with contextlib.suppress(threading.BrokenBarrierError):
                both.wait(timeout=2)
            return result

        def login(user):
            return lambda: handlers.provision_for_user(
                User.objects.get(pk=user.pk), skip_provisioned=True
            )

        with (
            mock.patch.object(handlers, "find_project", wait_for_the_other),
            mock.patch.object(handlers, "process_order_on_commit"),
        ):
            run_concurrently(*map(login, users))

    def test_one_project_and_order_for_a_user(self):
        plan = marketplace_factories.PlanFactory(
            offering=marketplace_factories.OfferingFactory(type=MARKETPLACE_BASIC)
        )
        self._rule(plan=plan)
        user = self._user("ada")
        self._login_together(user, user)
        project = structure_models.Project.objects.get(customer=self.customer)
        self.assertEqual(
            marketplace_models.Order.objects.get(created_by=user).project, project
        )
        self.assertEqual(
            UserRole.objects.filter(user=user, object_id=project.pk).count(), 1
        )

    def test_one_shared_project_for_two_users(self):
        self._rule(plan=None, project_name_template="Everyone")
        users = [self._user("ada"), self._user("bob")]
        self._login_together(*users)
        project = structure_models.Project.objects.get(customer=self.customer)
        for user in users:
            self.assertTrue(project.has_user(user, ProjectRole.MANAGER))

    def test_rolled_back_role_is_not_announced(self):
        self._rule(plan=None)
        user = self._user("ada")
        result = mock.Mock(messages=["message"])
        with (
            real_on_commit(),
            mock.patch(
                "waldur_core.logging.event_dispatch.build_messages",
                return_value=result,
            ),
            mock.patch("waldur_core.logging.tasks.publish_messages.delay") as publish,
        ):
            with (
                mock.patch.object(
                    handlers,
                    "reconcile_autoprovisioned_roles",
                    side_effect=self._reconcile_and_fail,
                ),
                self.assertRaises(RuntimeError),
            ):
                handlers.provision_for_user(user)
            self.assertFalse(UserRole.objects.filter(user=user).exists())
            publish.assert_not_called()
            handlers.provision_for_user(user)
            publish.assert_called_with(["message"])

    def _reconcile_and_fail(self, user):
        reconciliation.reconcile_autoprovisioned_roles(user)
        self.assertTrue(UserRole.objects.filter(user=user).exists())
        raise RuntimeError
