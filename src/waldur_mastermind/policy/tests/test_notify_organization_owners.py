"""Whom policies with ``notify_organization_owners`` mail when they fire."""

from ddt import data, ddt
from django.core import mail
from django.test import override_settings
from rest_framework import test

from waldur_core.core.tests.helpers import enable_notifications, mailed_addresses
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.policy import tasks
from waldur_mastermind.policy.tests import factories

LIMIT = 7654
FACTORIES = {
    "usage": factories.OfferingUsagePolicyFactory,
    "cost": factories.OfferingEstimatedCostPolicyFactory,
}


@ddt
@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class NotifyOrganizationOwnersTest(test.APITestCase):
    def setUp(self):
        enable_notifications(
            "marketplace_policy.notification_about_project_cost_exceeded_limit"
        )
        self.offering = marketplace_factories.OfferingFactory()
        self._owner(self.offering.customer, "provider")
        self.resources = [self._resource(name) for name in ("one", "two")]
        # Uses another offering only.
        self._owner(marketplace_factories.ResourceFactory().project.customer, "three")

    def _owner(self, customer, name):
        user = structure_factories.UserFactory(email=f"{name}@example.com")
        customer.add_user(user, CustomerRole.OWNER)
        return user

    def _resource(self, name, **kwargs):
        customer = structure_factories.CustomerFactory(name=f"Organization {name}")
        self._owner(customer, name)
        project = structure_factories.ProjectFactory(customer=customer)
        member = structure_factories.UserFactory(email=f"{name}-member@example.com")
        project.add_user(member, ProjectRole.MEMBER)
        return marketplace_factories.ResourceFactory(
            offering=self.offering, project=project, state=ResourceStates.OK, **kwargs
        )

    def _policy(self, kind, **kwargs):
        if kind == "cost":
            kwargs["limit_cost"] = LIMIT
        return FACTORIES[kind](
            scope=self.offering, actions="notify_organization_owners", **kwargs
        )

    def _fire(self, policy):
        for action in policy.get_immediate_actions():
            action.method(policy)

    def assertMailed(self, *names):
        self.assertEqual(
            sorted(mailed_addresses(mail.outbox)),
            sorted(f"{name}@example.com" for name in names),
        )
        scheduled = Event.objects.filter(
            event_type=EventType.NOTIFY_ORGANIZATION_OWNERS
        )
        self.assertEqual(scheduled.exists(), bool(names))

    @data("usage", "cost")
    def test_owners_of_the_organizations_that_use_the_offering(self, kind):
        self._fire(self._policy(kind, apply_to_all=True))
        self.assertMailed("one", "two")
        for message in mail.outbox:
            self.assertEqual(len(message.to), 1)
            self.assertIn(self.offering.name, message.body)
            self.assertIn(f"{kind} has exceeded the limit", message.body)
            self.assertIn("total of all organizations", message.body)
            self.assertIn(
                f"/marketplace-public-offering/{self.offering.uuid.hex}/", message.body
            )
            for text in ("Organization", str(LIMIT), "/providers/"):
                self.assertNotIn(text, message.body)

    @data("usage", "cost")
    def test_only_covered_organizations(self, kind):
        # An organization in two groups of the policy gets one mail.
        groups = structure_factories.OrganizationGroupFactory.create_batch(2)
        self.resources[0].project.customer.organization_groups.add(*groups)
        policy = self._policy(kind, apply_to_all=False)
        policy.organization_groups.add(*groups)
        self._fire(policy)
        self.assertMailed("one")

    def test_owner_of_two_organizations_gets_one_mail(self):
        owner = (
            self.resources[0].project.customer.get_users(RoleEnum.CUSTOMER_OWNER).get()
        )
        self.resources[1].project.customer.add_user(owner, CustomerRole.OWNER)
        self._fire(self._policy("usage", apply_to_all=True))
        self.assertMailed("one", "two")

    @data(ResourceStates.TERMINATING, ResourceStates.TERMINATED)
    def test_organization_that_no_longer_uses_the_offering(self, state):
        self.resources[0].state = state
        self.resources[0].save()
        self._fire(self._policy("usage", apply_to_all=True))
        self.assertMailed("two")

    @data("blocked", "archived")
    def test_organization_that_is_not_active(self, field):
        customer = self.resources[0].project.customer
        setattr(customer, field, True)
        customer.save()
        self._fire(self._policy("usage", apply_to_all=True))
        self.assertMailed("two")

    def test_nobody_to_notify(self):
        self.resources[0].delete()
        self.resources[1].delete()
        self._fire(self._policy("usage", apply_to_all=True))
        self.assertMailed()

    def test_owner_who_is_not_to_be_mailed(self):
        owner = self.resources[0].project.customer.get_users(RoleEnum.CUSTOMER_OWNER)
        owner.update(notifications_enabled=False)
        self._fire(self._policy("usage", apply_to_all=True))
        self.assertMailed("two")

    def test_one_query_for_all_owners(self):
        policy = self._policy("usage", apply_to_all=True)
        self._resource("four")
        with self.assertNumQueries(1):
            owners = list(tasks.organization_owners(policy))
        self.assertEqual(len(owners), 3)

    def test_one_mail_while_the_policy_stays_fired(self):
        policy = self._policy("usage", apply_to_all=True)
        component = marketplace_factories.OfferingComponentFactory(
            offering=self.offering, type="cpu"
        )
        factories.OfferingUsageComponentLimitFactory(
            policy=policy, component=component, limit=10
        )
        marketplace_factories.ComponentUsageFactory(
            resource=self.resources[0], component=component, usage=11
        )
        tasks.check_polices()
        self.assertMailed("one", "two")
        tasks.check_polices()
        self.assertMailed("one", "two")

    def test_project_policy(self):
        policy = factories.ProjectEstimatedCostPolicyFactory(
            scope=self.resources[0].project,
            actions="notify_organization_owners",
            limit_cost=LIMIT,
        )
        self._fire(policy)
        self.assertMailed("one")
        self.assertIn(f"cost has exceeded the limit of {LIMIT}", mail.outbox[0].body)

    def test_owner_in_the_project_team_gets_one_mail(self):
        project = self.resources[0].project
        owner = project.customer.get_users(RoleEnum.CUSTOMER_OWNER).get()
        project.add_user(owner, ProjectRole.MANAGER)
        policy = factories.ProjectEstimatedCostPolicyFactory(
            scope=project, actions="notify_project_team,notify_organization_owners"
        )
        self._fire(policy)
        self.assertMailed("one", "one-member")

    def test_slurm_policy_mails_about_each_resource_only(self):
        policy = factories.SlurmPeriodicUsagePolicyFactory(scope=self.offering)
        self._fire(policy)
        self.assertMailed()
        self.assertFalse(tasks.organization_owners(policy).exists())
