from datetime import timedelta
from unittest import mock

from django.utils import timezone
from rest_framework import status
from rest_framework.reverse import reverse

from waldur_core.core import features
from waldur_core.core.models import Feature
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.users.models import FeatureRule
from waldur_mastermind.infosystem import enums, gating, models, tasks
from waldur_mastermind.infosystem.drim import validation

from . import factories
from .test_drim_protocol import OPERATIONS, DrimApiBase, url

PACKAGES = "infosystem-dr-package"


class InfosystemEnvironmentFeatureRuleTest(DrimApiBase):
    """The infosystems are off for the deployment and on for whom a feature
    rule selects."""

    def setUp(self):
        super().setUp()
        Feature.objects.filter(key__in=(enums.FEATURE, *enums.MODULES)).update(
            value=False
        )
        self.stranger = structure_factories.UserFactory()

    def feature_rule(self, key, users=(), customers=(), roles=None):
        rule = FeatureRule.objects.create(feature_key=key, roles=roles or [])
        rule.users.set(users)
        rule.customers.set(customers)
        return rule

    def get(self, user, path):
        self.client.force_authenticate(user)
        return self.client.get(path)

    def test_the_environment_features_are_user_scoped(self):
        for key in (enums.FEATURE, *enums.MODULES):
            self.assertTrue(features.is_user_scoped(key), key)

    def test_a_module_needs_the_environments_on_too(self):
        Feature.objects.filter(key=enums.RESILIENCE).update(value=True)
        self.assertFalse(gating.is_on(enums.RESILIENCE, None))
        Feature.objects.filter(key=enums.FEATURE).update(value=True)
        self.assertTrue(gating.is_on(enums.RESILIENCE, None))

    def test_concealed_prices_turn_the_cost_estimation_off_for_everyone(self):
        self.feature_rule(enums.FEATURE, users=[self.fixture.owner])
        self.feature_rule(enums.COST_ESTIMATION, users=[self.fixture.owner])
        self.assertTrue(gating.is_on(enums.COST_ESTIMATION, self.fixture.owner))
        Feature.objects.update_or_create(
            key=enums.CONCEAL_PRICES, defaults={"value": True}
        )
        self.assertFalse(gating.is_on(enums.COST_ESTIMATION, self.fixture.owner))
        self.assertFalse(gating.is_on_for_anyone(enums.COST_ESTIMATION))

    def test_a_rule_opens_the_routes_to_the_users_it_selects(self):
        self.feature_rule(enums.FEATURE, users=[self.fixture.owner])
        path = reverse("infosystem-environment-list")
        self.assertEqual(self.get(self.fixture.owner, path).status_code, 200)
        self.assertEqual(
            self.get(self.fixture.manager, path).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_a_rule_by_organization_selects_its_members(self):
        self.feature_rule(enums.FEATURE, customers=[self.customer])
        path = reverse("infosystem-environment-list")
        self.assertEqual(self.get(self.fixture.manager, path).status_code, 200)
        self.assertEqual(
            self.get(self.stranger, path).status_code, status.HTTP_404_NOT_FOUND
        )

    def test_a_module_needs_its_own_rule(self):
        self.feature_rule(enums.FEATURE, users=[self.fixture.owner])
        owner = self.fixture.owner
        policy = self.environment_url("dr_policy")
        self.assertEqual(self.get(owner, policy).status_code, 404)
        self.assertEqual(self.get(owner, url(OPERATIONS)).status_code, 404)
        self.feature_rule(enums.DISASTER_RECOVERY, users=[owner])
        self.assertEqual(self.get(owner, policy).status_code, 200)
        self.assertEqual(self.get(owner, url(OPERATIONS)).status_code, 200)

    def test_a_rule_without_criteria_turns_nothing_on(self):
        self.feature_rule(enums.FEATURE)
        self.assertFalse(gating.is_on(enums.FEATURE, self.fixture.owner))
        self.assertFalse(gating.is_on_for_anyone(enums.FEATURE))

    def test_an_inactive_rule_turns_nothing_on(self):
        rule = self.feature_rule(enums.FEATURE, users=[self.fixture.owner])
        self.assertTrue(gating.is_on_for_anyone(enums.FEATURE))
        rule.is_active = False
        rule.save()
        self.assertFalse(gating.is_on(enums.FEATURE, self.fixture.owner))
        self.assertFalse(gating.is_on_for_anyone(enums.FEATURE))

    def test_the_dr_service_works_without_a_rule_of_its_own(self):
        for key in (enums.FEATURE, enums.DISASTER_RECOVERY):
            self.feature_rule(key, users=[self.fixture.owner])
        operation = self.enqueue()
        response = self.get(self.agent, url(OPERATIONS))
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r["uuid"] for r in response.data], [operation.uuid.hex])
        operation.refresh_from_db()
        self.assertEqual(operation.claimed_by, self.agent)
        response = self.event(operation, 1, "started", stage="snapshot")
        self.assertEqual(response.data["applied"], True, response.data)
        # Only the routes a DR service needs open to it.
        self.assertEqual(self.get(self.agent, url(PACKAGES)).status_code, 404)

    def test_the_dr_service_sees_only_what_it_serves(self):
        for key in (enums.FEATURE, enums.DISASTER_RECOVERY):
            self.feature_rule(key, users=[self.fixture.owner])
        served = self.enqueue()
        elsewhere = factories.InfosystemEnvironmentFactory(
            customer=structure_factories.CustomerFactory()
        )
        elsewhere.customer.add_user(self.agent, CustomerRole.OWNER)
        models.DROperation.objects.create(
            environment=elsewhere,
            operation=enums.DROperations.BACKUP,
            state=enums.DRStates.COMPLETED,
        )
        response = self.get(self.agent, url(OPERATIONS))
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r["uuid"] for r in response.data], [served.uuid.hex])

    def test_the_dr_service_is_shut_out_while_no_one_has_the_module(self):
        self.feature_rule(enums.FEATURE, users=[self.fixture.owner])
        self.assertEqual(self.get(self.agent, url(OPERATIONS)).status_code, 404)

    def test_other_users_are_not_let_in_as_dr_services(self):
        for key in (enums.FEATURE, enums.DISASTER_RECOVERY):
            self.feature_rule(key, users=[self.fixture.owner])
        self.assertEqual(self.get(self.stranger, url(OPERATIONS)).status_code, 404)

    def test_a_status_link_works_while_a_rule_turns_dr_on(self):
        token = validation.new_token()
        models.DRStatusLink.objects.create(
            environment=self.environment,
            token_hash=validation.token_hash(token),
            created_by=self.fixture.owner,
            expires_at=timezone.now() + timedelta(days=1),
        )
        path = reverse("public-dr-status", kwargs={"token": token})
        self.assertEqual(self.get(None, path).status_code, 404)
        for key in (enums.FEATURE, enums.DISASTER_RECOVERY):
            self.feature_rule(key, users=[self.fixture.owner])
        self.assertEqual(self.get(None, path).status_code, 200)

    def test_rules_for_different_users_do_not_add_up(self):
        self.feature_rule(enums.FEATURE, users=[self.fixture.owner])
        self.feature_rule(enums.DISASTER_RECOVERY, users=[self.fixture.manager])
        self.assertFalse(gating.is_on_for_anyone(enums.DISASTER_RECOVERY))
        self.feature_rule(enums.DISASTER_RECOVERY, customers=[self.customer])
        # The owner now has both, through two different kinds of rule.
        self.assertTrue(gating.is_on_for_anyone(enums.DISASTER_RECOVERY))

    @mock.patch("waldur_mastermind.infosystem.tasks.protocol.fail_stale")
    @mock.patch("waldur_mastermind.infosystem.tasks.bindings.sync_environment")
    def test_the_tasks_run_while_a_rule_selects_anyone(self, sync, fail_stale):
        tasks.reevaluate_bindings()
        tasks.fail_stale_dr_operations()
        sync.assert_not_called()
        fail_stale.assert_not_called()
        for key in (enums.FEATURE, enums.DISASTER_RECOVERY):
            self.feature_rule(key, users=[self.fixture.owner])
        tasks.reevaluate_bindings()
        tasks.fail_stale_dr_operations()
        sync.assert_called()
        fail_stale.assert_called_once()
