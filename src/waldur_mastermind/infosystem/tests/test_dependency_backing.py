"""Dependencies kept in step with the security-group rules (#1635).

A change to a rule, or to the groups an instance or a port holds, queues a
re-detection of the environments bound to instances in that tenant. The
re-detection suggests new dependencies and marks the ones the rules no longer
admit, clearing the mark when they admit them again.
"""

from unittest import mock

from django.core.cache import cache

from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_mastermind.infosystem import dependencies, enums, handlers, models, tasks
from waldur_openstack.tests import factories as openstack_factories

from . import factories
from .test_dependencies import SecurityGroupScenario, detail_url


class BackingTestBase(SecurityGroupScenario):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.bind_all()
        dependencies.detect_for_environment(self.environment)
        self.api_to_db = models.Dependency.objects.get(
            from_component=self.api, to_component=self.db, port=5432
        )
        self.api_to_db.confirmed = True
        self.api_to_db.save(update_fields=["confirmed"])
        self.api_rule = self.groups["db"].rules.get(
            from_port=5432, remote_group=self.groups["api"]
        )

    def redetect(self):
        dependencies.detect_for_environment(self.environment)
        self.api_to_db.refresh_from_db()

    def event_types(self):
        return list(
            Event.objects.filter(
                event_type__in=(
                    EventType.INFOSYSTEM_DEPENDENCY_UNBACKED,
                    EventType.INFOSYSTEM_DEPENDENCY_BACKED,
                )
            )
            .order_by("created")
            .values_list("event_type", flat=True)
        )


class BackingTest(BackingTestBase):
    def test_a_removed_rule_marks_the_dependency_unbacked(self):
        self.api_rule.delete()

        self.redetect()

        self.assertIsNotNone(self.api_to_db.unbacked_since)
        self.assertTrue(self.api_to_db.confirmed)
        self.assertEqual(self.event_types(), [EventType.INFOSYSTEM_DEPENDENCY_UNBACKED])

    def test_the_rule_back_clears_the_mark(self):
        self.api_rule.delete()
        self.redetect()
        openstack_factories.SecurityGroupRuleFactory(
            security_group=self.groups["db"],
            protocol="tcp",
            from_port=5432,
            to_port=5432,
            cidr=None,
            remote_group=self.groups["api"],
        )

        self.redetect()

        self.assertIsNone(self.api_to_db.unbacked_since)
        self.assertEqual(
            self.event_types(),
            [
                EventType.INFOSYSTEM_DEPENDENCY_UNBACKED,
                EventType.INFOSYSTEM_DEPENDENCY_BACKED,
            ],
        )

    def test_detecting_again_without_a_change_emits_nothing(self):
        self.redetect()

        self.assertIsNone(self.api_to_db.unbacked_since)
        self.assertEqual(self.event_types(), [])

    def test_a_users_dependency_no_rule_ever_admitted_is_never_marked(self):
        manual = self.edge(self.worker, self.lb, port=7000)

        self.redetect()

        manual.refresh_from_db()
        self.assertIsNone(manual.unbacked_since)

    def test_a_users_dependency_the_rules_admit_is_tracked(self):
        models.Dependency.objects.filter(pk=self.api_to_db.pk).update(
            origin=enums.DependencyOrigins.USER, detail={}
        )
        self.redetect()
        self.assertTrue(self.api_to_db.detail.get("rules"))

        self.api_rule.delete()
        self.redetect()

        self.assertIsNotNone(self.api_to_db.unbacked_since)

    def test_a_dismissed_dependency_is_left_alone(self):
        self.api_to_db.dismissed = True
        self.api_to_db.save(update_fields=["dismissed"])
        self.api_rule.delete()

        self.redetect()

        self.assertIsNone(self.api_to_db.unbacked_since)

    def test_the_api_shows_when_it_lost_its_rule(self):
        self.api_rule.delete()
        self.redetect()
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.get(detail_url(self.api_to_db))

        self.assertIsNotNone(response.data["unbacked_since"])


@mock.patch.object(tasks.redetect_dependencies, "apply_async")
class TriggerTest(BackingTestBase):
    def queued(self, apply_async):
        return [call.kwargs["args"][0] for call in apply_async.call_args_list]

    def test_a_rule_change_queues_the_environment(self, apply_async):
        with self.captureOnCommitCallbacks(execute=True):
            self.api_rule.delete()

        self.assertEqual(self.queued(apply_async), [self.environment.uuid.hex])
        self.assertEqual(
            apply_async.call_args.kwargs["countdown"], handlers.REDETECT_DELAY
        )

    def test_many_changes_queue_one_detection(self, apply_async):
        with self.captureOnCommitCallbacks(execute=True):
            for rule in self.groups["db"].rules.all():
                rule.delete()
            self.rule("db", 6379, remote_group=self.groups["worker"])

        self.assertEqual(self.queued(apply_async), [self.environment.uuid.hex])

    def test_a_change_in_another_tenant_queues_nothing(self, apply_async):
        other = openstack_factories.TenantFactory(project=self.project)
        group = self.group("elsewhere", other)

        with self.captureOnCommitCallbacks(execute=True):
            self.rule(group, 80)

        self.assertEqual(self.queued(apply_async), [])

    def test_groups_an_instance_holds_queue_the_environment(self, apply_async):
        instance = self.resources["api"].scope

        with self.captureOnCommitCallbacks(execute=True):
            instance.security_groups.remove(self.groups["api"])

        self.assertEqual(self.queued(apply_async), [self.environment.uuid.hex])

    def test_groups_a_port_holds_queue_the_environment(self, apply_async):
        port = self.resources["worker"].scope.ports.first()

        with self.captureOnCommitCallbacks(execute=True):
            port.security_groups.clear()

        self.assertEqual(self.queued(apply_async), [self.environment.uuid.hex])

    def test_a_deleted_group_queues_the_environment(self, apply_async):
        with self.captureOnCommitCallbacks(execute=True):
            self.groups["lb"].delete()

        self.assertIn(self.environment.uuid.hex, self.queued(apply_async))

    def test_an_environment_referring_to_a_bound_component_is_queued(self, apply_async):
        other = factories.InfosystemEnvironmentFactory(customer=self.customer)
        factories.ComponentFactory(
            environment=other,
            name="shared-db",
            kind=enums.ComponentKinds.REFERENCE,
            referenced=self.db,
        )

        with self.captureOnCommitCallbacks(execute=True):
            self.api_rule.delete()

        self.assertEqual(
            sorted(self.queued(apply_async)),
            sorted([self.environment.uuid.hex, other.uuid.hex]),
        )

    def test_nothing_is_queued_with_side_effects_off(self, apply_async):
        with mock.patch.object(handlers, "get_skip_side_effects", return_value=True):
            with self.captureOnCommitCallbacks(execute=True):
                self.api_rule.delete()

        self.assertEqual(self.queued(apply_async), [])


class TaskTest(BackingTestBase):
    def test_the_task_detects_again(self):
        self.api_rule.delete()

        tasks.redetect_dependencies(self.environment.uuid.hex)

        self.api_to_db.refresh_from_db()
        self.assertIsNotNone(self.api_to_db.unbacked_since)

    def test_a_deleted_environment_is_skipped(self):
        tasks.redetect_dependencies("0" * 32)
