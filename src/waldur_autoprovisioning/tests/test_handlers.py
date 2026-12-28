from unittest import mock
from unittest.mock import call, patch

from django.test import SimpleTestCase, TestCase

from waldur_autoprovisioning import handlers, models
from waldur_autoprovisioning.tests import factories as autoprovisioning_factories
from waldur_core.core import events as domain_events
from waldur_core.core import identity_events
from waldur_core.core.middleware import skip_side_effects
from waldur_core.core.models import User
from waldur_core.core.tests.helpers import override_waldur_core_settings, present
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.models import UserRole
from waldur_core.structure import models as structure_models
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import BASIC_OFFERING as MARKETPLACE_BASIC
from waldur_mastermind.marketplace.enums import OPENSTACK_TENANT_OFFERING
from waldur_mastermind.marketplace.tests import factories as marketplace_factories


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

        project = handlers.get_or_create_project(
            self.rule, self.user, present(self.rule.customer)
        )

        assert project is not None
        self.assertEqual(project.name, "test_user")
        self.assertEqual(project.customer, self.rule.customer)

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

    def test_concealed_role_skipped_for_existing_project(self):
        rule = self._concealed_rule()
        user = self._make_user()
        project = structure_models.Project.available_objects.create(
            name=rule.resolve_project_name(user), customer=rule.customer
        )
        result = handlers.get_or_create_project(rule, user, rule.customer)
        assert result is not None
        self.assertEqual(result.pk, project.pk)
        self.assertFalse(project.has_user(user, ProjectRole.ADMIN))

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
