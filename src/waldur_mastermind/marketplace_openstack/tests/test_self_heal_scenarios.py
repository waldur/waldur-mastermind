"""Scenarios for self-heal of duplicate per-tenant offerings, healthy and broken.

Self-heal runs every few hours on every tenant with orphans, so it has to
converge: each run must leave the tenant no worse than the last, never repeat a
merge staff rejected, never pile up merge records, and keep linking orphans
whatever happens to the merge.
"""

from decimal import Decimal
from unittest import mock

from django.db import OperationalError

from waldur_core.logging.models import Event
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace import offering_merge
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
    OPENSTACK_VOLUME_OFFERING,
    OfferingStates,
    OrderStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_openstack import utils
from waldur_openstack.tests import factories as os_factories
from waldur_openstack.tests.fixtures import OpenStackFixture

from .utils import BaseOpenStackTest

MergeStates = marketplace_models.OfferingMerge.States


class SelfHealScenarioTest(BaseOpenStackTest):
    def setUp(self):
        super().setUp()
        self.fixture = OpenStackFixture()
        self.tenant = self.fixture.tenant
        self.parent = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING, state=OfferingStates.ACTIVE
        )

    # --- helpers ------------------------------------------------------------

    def _offering(self, offering_type=OPENSTACK_INSTANCE_OFFERING, **kwargs):
        kwargs.setdefault("parent", self.parent)
        kwargs.setdefault("customer", self.fixture.customer)
        kwargs.setdefault("project", self.fixture.project)
        return marketplace_factories.OfferingFactory(
            type=offering_type,
            scope=self.tenant,
            state=kwargs.pop("state", OfferingStates.ACTIVE),
            **kwargs,
        )

    def _resource(self, offering, **kwargs):
        return marketplace_factories.ResourceFactory(
            offering=offering, project=self.fixture.project, **kwargs
        )

    def _orphans(self, count, klass=os_factories.InstanceFactory):
        return [
            klass(
                tenant=self.tenant,
                project=self.fixture.project,
                service_settings=self.fixture.settings,
            )
            for _ in range(count)
        ]

    def _heal(self):
        return utils.self_heal_tenant_marketplace_model(self.tenant)

    def _state(self, offering):
        offering.refresh_from_db()
        return offering.state

    def _linked_to(self, orphans):
        return {
            marketplace_models.Resource.objects.get(scope=orphan).offering_id
            for orphan in orphans
        }

    # --- groups the merge resolves -----------------------------------------

    def test_several_empty_duplicates_are_merged_in_one_merge(self):
        keeper = self._offering()
        self._resource(keeper)
        duplicates = [self._offering() for _ in range(3)]

        result = self._heal()

        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "merged")
        merge = marketplace_models.OfferingMerge.objects.get()
        self.assertEqual(set(merge.sources.all()), set(duplicates))
        for duplicate in duplicates:
            self.assertEqual(self._state(duplicate), OfferingStates.ARCHIVED)

    def test_group_where_nothing_is_in_use_keeps_the_oldest(self):
        # A tenant whose offerings were created twice and never used.
        first, second = self._offering(), self._offering()

        result = self._heal()

        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "merged")
        self.assertEqual(self._state(first), OfferingStates.ACTIVE)
        self.assertEqual(self._state(second), OfferingStates.ARCHIVED)

    def test_empty_duplicates_are_merged_even_when_another_is_in_use(self):
        keeper = self._offering()
        self._resource(keeper)
        self._resource(keeper)
        used = self._offering()
        self._resource(used)
        empty = self._offering()

        result = self._heal()

        # The group is smaller but not resolved: staff decide about `used`.
        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "skipped_multiple")
        self.assertEqual(self._state(empty), OfferingStates.ARCHIVED)
        self.assertEqual(self._state(used), OfferingStates.ACTIVE)
        merge = marketplace_models.OfferingMerge.objects.get()
        self.assertEqual(list(merge.sources.all()), [empty])
        self.assertEqual(
            list(utils.tenant_offerings(OPENSTACK_INSTANCE_OFFERING, self.tenant)),
            [keeper, used],
        )

    def test_instance_and_volume_groups_are_resolved_independently(self):
        instance_keeper = self._offering()
        self._resource(instance_keeper)
        self._offering()
        volume_first = self._offering(OPENSTACK_VOLUME_OFFERING)
        self._resource(volume_first)
        volume_second = self._offering(OPENSTACK_VOLUME_OFFERING)
        self._resource(volume_second)

        result = self._heal()

        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "merged")
        self.assertEqual(result[OPENSTACK_VOLUME_OFFERING], "skipped_multiple")

    def test_archived_keeper_with_resources_beats_an_active_empty_duplicate(self):
        keeper = self._offering(state=OfferingStates.ARCHIVED)
        self._resource(keeper)
        duplicate = self._offering()

        result = self._heal()

        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "merged")
        self.assertEqual(self._state(keeper), OfferingStates.ACTIVE)
        self.assertEqual(self._state(duplicate), OfferingStates.ARCHIVED)

    def test_empty_duplicate_with_its_own_plan_is_merged(self):
        keeper = self._offering()
        self._resource(keeper)
        duplicate = self._offering()
        component = marketplace_factories.OfferingComponentFactory(
            offering=duplicate, type="cores"
        )
        plan = marketplace_factories.PlanFactory(offering=duplicate, name="Other")
        marketplace_factories.PlanComponentFactory(
            plan=plan, component=component, price=Decimal(1)
        )

        result = self._heal()

        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "merged")
        self.assertEqual(self._state(duplicate), OfferingStates.ARCHIVED)

    def _plan(self, offering, price):
        component = marketplace_factories.OfferingComponentFactory(
            offering=offering, type="cores"
        )
        plan = marketplace_factories.PlanFactory(offering=offering, name="Default")
        marketplace_factories.PlanComponentFactory(
            plan=plan, component=component, price=Decimal(price)
        )

    def test_duplicate_of_another_customer_is_left_to_staff(self):
        keeper = self._offering()
        self._resource(keeper)
        other_project = structure_factories.ProjectFactory()
        duplicate = self._offering(
            customer=other_project.customer, project=other_project
        )

        result = self._heal()

        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "skipped_multiple")
        self.assertEqual(self._state(duplicate), OfferingStates.ACTIVE)
        self.assertFalse(marketplace_models.OfferingMerge.objects.exists())

    def test_merge_with_warnings_to_acknowledge_is_left_to_staff(self):
        # Same plan name, different price: staff must acknowledge the
        # difference before a merge, so self-heal does not.
        keeper = self._offering()
        self._plan(keeper, 10)
        self._resource(keeper, plan=None)
        duplicate = self._offering()
        self._plan(duplicate, 20)

        result = self._heal()

        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "skipped_multiple")
        self.assertEqual(self._state(duplicate), OfferingStates.ACTIVE)
        self.assertFalse(marketplace_models.OfferingMerge.objects.exists())

    def test_merge_is_announced_in_the_event_log(self):
        keeper = self._offering()
        self._resource(keeper)
        self._offering()

        self._heal()

        self.assertEqual(
            set(
                Event.objects.filter(
                    event_type__startswith="marketplace_offering_merge"
                ).values_list("event_type", flat=True)
            ),
            {
                "marketplace_offering_merge_created",
                "marketplace_offering_merge_executed",
            },
        )

    def test_refused_merge_is_announced_as_failed(self):
        keeper = self._offering()
        self._resource(keeper)
        duplicate = self._offering()
        real_execute = offering_merge.execute

        def execute_after_a_resource_lands(merge):
            self._resource(duplicate)
            return real_execute(merge)

        with mock.patch.object(
            utils.offering_merge, "execute", side_effect=execute_after_a_resource_lands
        ):
            self._heal()

        self.assertTrue(
            Event.objects.filter(
                event_type="marketplace_offering_merge_failed"
            ).exists()
        )

    # --- what counts as "in use" -------------------------------------------

    def test_duplicate_with_only_terminated_resources_is_left_to_staff(self):
        # Terminated resources are billing history; moving it is not
        # self-heal's call.
        keeper = self._offering()
        self._resource(keeper)
        duplicate = self._offering()
        self._resource(duplicate, state=ResourceStates.TERMINATED)

        result = self._heal()

        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "skipped_multiple")
        self.assertEqual(self._state(duplicate), OfferingStates.ACTIVE)

    def test_duplicate_with_only_a_rejected_order_is_left_to_staff(self):
        keeper = self._offering()
        self._resource(keeper)
        duplicate = self._offering()
        marketplace_factories.OrderFactory(
            offering=duplicate,
            project=self.fixture.project,
            state=OrderStates.REJECTED,
        )

        result = self._heal()

        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "skipped_multiple")
        self.assertFalse(marketplace_models.OfferingMerge.objects.exists())

    # --- the merge engine says no -------------------------------------------

    def test_duplicate_with_another_parent_is_not_merged(self):
        # The engine only merges siblings; a duplicate made under a different
        # parent offering is a blocker, not something to force.
        keeper = self._offering()
        self._resource(keeper)
        other_parent = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING
        )
        duplicate = self._offering(parent=other_parent)
        orphans = self._orphans(2)

        result = self._heal()

        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "skipped_multiple")
        self.assertEqual(self._state(duplicate), OfferingStates.ACTIVE)
        self.assertFalse(marketplace_models.OfferingMerge.objects.exists())
        self.assertEqual(self._linked_to(orphans), {keeper.id})

    def test_resource_added_between_check_and_preview_is_not_merged(self):
        keeper = self._offering()
        self._resource(keeper)
        duplicate = self._offering()
        real_preview = offering_merge.preview

        def preview_after_a_resource_lands(merge):
            self._resource(duplicate)
            return real_preview(merge)

        with mock.patch.object(
            utils.offering_merge, "preview", side_effect=preview_after_a_resource_lands
        ):
            result = self._heal()

        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "skipped_multiple")
        self.assertEqual(self._state(duplicate), OfferingStates.ACTIVE)
        self.assertFalse(marketplace_models.OfferingMerge.objects.exists())

    def test_resource_added_between_preview_and_execute_is_refused(self):
        keeper = self._offering()
        self._resource(keeper)
        duplicate = self._offering()
        real_execute = offering_merge.execute
        orphans = self._orphans(1)

        def execute_after_a_resource_lands(merge):
            self._resource(duplicate)
            return real_execute(merge)

        with mock.patch.object(
            utils.offering_merge, "execute", side_effect=execute_after_a_resource_lands
        ):
            result = self._heal()

        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "skipped_multiple")
        self.assertEqual(self._state(duplicate), OfferingStates.ACTIVE)
        self.assertEqual(
            marketplace_models.OfferingMerge.objects.get().state, MergeStates.FAILED
        )
        # Orphans are linked regardless.
        self.assertEqual(self._linked_to(orphans), {keeper.id})

    def test_unexpected_engine_error_does_not_stop_orphan_linking(self):
        keeper = self._offering()
        self._resource(keeper)
        self._offering()
        orphans = self._orphans(2)

        with mock.patch.object(
            utils.offering_merge,
            "execute",
            side_effect=OperationalError("connection lost"),
        ):
            result = self._heal()

        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "skipped_multiple")
        self.assertEqual(result["instances_healed"], 2)
        self.assertEqual(self._linked_to(orphans), {keeper.id})
        # Not left looking in progress, which later runs would wait on.
        self.assertEqual(
            marketplace_models.OfferingMerge.objects.get().state, MergeStates.FAILED
        )

    # --- convergence across runs --------------------------------------------

    def test_repeated_runs_converge(self):
        keeper = self._offering()
        self._resource(keeper)
        self._offering()
        orphans = self._orphans(3)

        first = self._heal()
        second = self._heal()
        third = self._heal()

        self.assertEqual(first[OPENSTACK_INSTANCE_OFFERING], "merged")
        self.assertEqual(second[OPENSTACK_INSTANCE_OFFERING], "ok")
        self.assertEqual(third[OPENSTACK_INSTANCE_OFFERING], "ok")
        self.assertEqual(first["instances_healed"], 3)
        self.assertEqual(second["instances_healed"], 0)
        self.assertEqual(marketplace_models.OfferingMerge.objects.count(), 1)
        self.assertEqual(self._linked_to(orphans), {keeper.id})

    def test_refused_merge_is_not_retried_every_run(self):
        keeper = self._offering()
        self._resource(keeper)
        self._offering()

        with mock.patch.object(
            utils.offering_merge,
            "execute",
            side_effect=offering_merge.OfferingMergeError("refused"),
        ):
            self._heal()
            self._heal()
            self._heal()

        self.assertEqual(marketplace_models.OfferingMerge.objects.count(), 1)

    def test_merge_undone_by_staff_is_not_redone(self):
        keeper = self._offering()
        self._resource(keeper)
        duplicate = self._offering()
        self._heal()
        merge = marketplace_models.OfferingMerge.objects.get()
        merge.set_undoing()
        merge.save()
        offering_merge.undo(merge)
        self.assertEqual(self._state(duplicate), OfferingStates.ACTIVE)

        result = self._heal()

        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "skipped_multiple")
        self.assertEqual(self._state(duplicate), OfferingStates.ACTIVE)
        self.assertEqual(marketplace_models.OfferingMerge.objects.count(), 1)

    def test_empty_duplicate_appearing_later_is_merged(self):
        # A group left to staff still absorbs a new unused duplicate.
        keeper = self._offering()
        self._resource(keeper)
        used = self._offering()
        self._resource(used)
        self._heal()  # in use, nothing merged
        newcomer = self._offering()

        result = self._heal()

        self.assertEqual(self._state(newcomer), OfferingStates.ARCHIVED)
        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "skipped_multiple")

    def test_overlapping_runs_merge_a_duplicate_once(self):
        # The periodic sweep and a tenant pull can heal one tenant at once.
        keeper = self._offering()
        self._resource(keeper)
        duplicate = self._offering()
        real_preview_selection = offering_merge.preview_selection
        overlapped = []

        def other_run_meanwhile(*args, **kwargs):
            if not overlapped:
                overlapped.append(True)
                self._heal()
            return real_preview_selection(*args, **kwargs)

        with mock.patch.object(
            utils.offering_merge,
            "preview_selection",
            side_effect=other_run_meanwhile,
        ):
            result = self._heal()

        # The run that lost the claim sees the group the other one resolved.
        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "merged")

        self.assertEqual(
            list(
                marketplace_models.OfferingMerge.objects.values_list("state", flat=True)
            ),
            [MergeStates.DONE],
        )
        self.assertEqual(self._state(duplicate), OfferingStates.ARCHIVED)

    def test_offering_staff_are_merging_into_is_left_alone(self):
        # Staff prepare a merge of the used offering into the empty one:
        # they mean to keep the empty one.
        used = self._offering()
        self._resource(used)
        wanted = self._offering()
        draft = marketplace_models.OfferingMerge.objects.create(target=wanted)
        draft.sources.set([used])
        self._offering(OPENSTACK_VOLUME_OFFERING)
        orphans = self._orphans(1)

        with self.assertNoLogs(
            "waldur_mastermind.marketplace_openstack.utils", level="ERROR"
        ):
            result = self._heal()

        # Not an error for staff to act on: they are already acting on it.
        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "merging")
        self.assertEqual(self._state(wanted), OfferingStates.ACTIVE)
        self.assertEqual(self._linked_to(orphans), {used.id})

    def test_pair_staff_separated_by_undo_is_not_merged_back(self):
        # Staff merged the used offering into the empty one, then undid it.
        used = self._offering()
        self._resource(used, plan=None)
        empty = self._offering()
        merge = marketplace_models.OfferingMerge.objects.create(target=empty)
        merge.sources.set([used])
        merge = offering_merge.execute(offering_merge.preview(merge))
        merge.set_undoing()
        merge.save()
        offering_merge.undo(merge)

        result = self._heal()

        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "skipped_multiple")
        self.assertEqual(self._state(empty), OfferingStates.ACTIVE)
        self.assertEqual(marketplace_models.OfferingMerge.objects.count(), 1)

    # --- orphans ------------------------------------------------------------

    def test_orphans_follow_the_keeper_when_both_offerings_are_used(self):
        keeper = self._offering()
        self._resource(keeper)
        self._resource(keeper)
        duplicate = self._offering()
        self._resource(duplicate)
        instances = self._orphans(2)
        volumes = self._orphans(2, os_factories.VolumeFactory)
        volume_offering = self._offering(OPENSTACK_VOLUME_OFFERING)

        result = self._heal()

        self.assertEqual(result["instances_healed"], 2)
        self.assertEqual(result["volumes_healed"], 2)
        self.assertEqual(self._linked_to(instances), {keeper.id})
        self.assertEqual(self._linked_to(volumes), {volume_offering.id})

    def test_archived_keeper_is_unarchived_when_orphans_are_linked_to_it(self):
        keeper = self._offering(state=OfferingStates.ARCHIVED)
        self._resource(keeper)
        self._resource(keeper)
        duplicate = self._offering()
        self._resource(duplicate)
        orphans = self._orphans(1)

        result = self._heal()

        self.assertEqual(result[OPENSTACK_INSTANCE_OFFERING], "skipped_multiple")
        self.assertEqual(self._state(keeper), OfferingStates.ACTIVE)
        self.assertEqual(self._linked_to(orphans), {keeper.id})

    def test_orphans_linked_to_keeper_move_with_a_later_staff_merge(self):
        keeper = self._offering()
        self._resource(keeper, plan=None)
        self._resource(keeper, plan=None)
        other = self._offering()
        self._resource(other, plan=None)
        orphans = self._orphans(2)
        self._heal()

        # Staff decide the other offering should be kept after all.
        merge = marketplace_models.OfferingMerge.objects.create(target=other)
        merge.sources.set([keeper])
        merge = offering_merge.preview(merge)
        offering_merge.execute(merge)

        self.assertEqual(self._linked_to(orphans), {other.id})
        self.assertEqual(self._heal()[OPENSTACK_INSTANCE_OFFERING], "ok")

    # --- creation path ------------------------------------------------------

    def test_merged_away_offering_does_not_trigger_or_block_creation(self):
        keeper = self._offering()
        self._resource(keeper)
        self._offering()
        self._heal()
        marketplace_factories.ResourceFactory(
            scope=self.tenant, project=self.fixture.project, offering=self.parent
        )

        utils.create_offerings_for_volume_and_instance(self.tenant)

        self.assertEqual(
            list(utils.tenant_offerings(OPENSTACK_INSTANCE_OFFERING, self.tenant)),
            [keeper],
        )

    def test_creation_brings_back_the_keeper_of_several_archived_offerings(self):
        # A deleted-and-restored tenant: every offering archived, one in use.
        marketplace_factories.ResourceFactory(
            scope=self.tenant, project=self.fixture.project, offering=self.parent
        )
        empty = self._offering(state=OfferingStates.ARCHIVED)
        used = self._offering(state=OfferingStates.ARCHIVED)
        self._resource(used)

        utils.create_offerings_for_volume_and_instance(self.tenant)

        self.assertEqual(self._state(used), OfferingStates.ACTIVE)
        self.assertEqual(self._state(empty), OfferingStates.ARCHIVED)
        self.assertEqual(
            marketplace_models.Offering.objects.filter(
                type=OPENSTACK_INSTANCE_OFFERING, scope=self.tenant
            ).count(),
            2,
        )
