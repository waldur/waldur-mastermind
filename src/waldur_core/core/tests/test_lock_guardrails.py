"""Unit tests for ``waldur_core.core.tests.lock_guardrails``."""

from typing import Any, cast

from django.db import connection, transaction
from django.db.models.signals import post_save, pre_delete
from django.test import TestCase

from waldur_core.core.tests.lock_guardrails import (
    SignalLockInversionError,
    UnorderedMultiRowLockError,
    allow_unordered_for_update,
    detect_signal_lock_inversions,
    guard_unordered_multi_row_for_update,
)
from waldur_core.structure.models import Customer, Project
from waldur_core.structure.tests import factories as structure_factories


class UnorderedMultiRowForUpdateGuardTest(TestCase):
    def setUp(self):
        self.customers = [
            structure_factories.CustomerFactory(),
            structure_factories.CustomerFactory(),
        ]
        self.pks = [c.pk for c in self.customers]

    def test_raises_on_unordered_multi_row_for_update(self):
        with (
            self.assertRaises(UnorderedMultiRowLockError),
            guard_unordered_multi_row_for_update(),
            transaction.atomic(),
        ):
            # Clear Customer.Meta.ordering to emit an unordered SELECT ... FOR UPDATE.
            list(
                Customer.objects.select_for_update().filter(pk__in=self.pks).order_by()
            )

    def test_allows_ordered_multi_row_for_update(self):
        with guard_unordered_multi_row_for_update(), transaction.atomic():
            rows = list(
                Customer.objects.select_for_update()
                .filter(pk__in=self.pks)
                .order_by("pk")
            )
        self.assertEqual(len(rows), 2)

    def test_allows_single_row_unordered_for_update(self):
        with guard_unordered_multi_row_for_update(), transaction.atomic():
            row = Customer.objects.select_for_update().get(pk=self.pks[0])
        self.assertEqual(row.pk, self.pks[0])

    def test_allows_skip_locked_and_nowait(self):
        with guard_unordered_multi_row_for_update(), transaction.atomic():
            rows = list(
                Customer.objects.select_for_update(skip_locked=True).filter(
                    pk__in=self.pks
                )
            )
            self.assertEqual(len(rows), 2)
            rows = list(
                Customer.objects.select_for_update(nowait=True).filter(pk__in=self.pks)
            )
            self.assertEqual(len(rows), 2)

    def test_opt_out_context_manager_allows_unordered(self):
        with (
            guard_unordered_multi_row_for_update(),
            allow_unordered_for_update(),
            transaction.atomic(),
        ):
            rows = list(
                Customer.objects.select_for_update().filter(pk__in=self.pks).order_by()
            )
        self.assertEqual(len(rows), 2)

    def test_swallowed_exception_still_fails_at_teardown(self):
        with (
            self.assertRaises(UnorderedMultiRowLockError),
            guard_unordered_multi_row_for_update(),
        ):
            try:
                with transaction.atomic():
                    list(
                        Customer.objects.select_for_update()
                        .filter(pk__in=self.pks)
                        .order_by()
                    )
            except Exception:
                pass


class SignalLockInversionDetectorTest(TestCase):
    def setUp(self):
        self.customer = structure_factories.CustomerFactory()
        self.project = structure_factories.ProjectFactory(customer=self.customer)

    def test_detects_post_save_locking_unlocked_foreign_table(self):
        def receiver(sender, instance, **kwargs):
            Customer.objects.select_for_update(no_key=True).get(pk=instance.customer_id)

        post_save.connect(receiver, sender=Project, weak=False)
        try:
            with detect_signal_lock_inversions(strict=False) as report:
                with transaction.atomic():
                    self.project.name = "Renamed"
                    self.project.save(update_fields=["name"])

            edges = report.unique_edges()
            self.assertEqual(len(edges), 1)
            self.assertEqual(edges[0].signal_name, "post_save")
            self.assertEqual(edges[0].sender_table, Project._meta.db_table)
            self.assertEqual(edges[0].target_table, Customer._meta.db_table)
            self.assertEqual(edges[0].mode, "FOR NO KEY UPDATE")

            with (
                self.assertRaises(SignalLockInversionError),
                detect_signal_lock_inversions(strict=True),
                transaction.atomic(),
            ):
                self.project.name = "Renamed again"
                self.project.save(update_fields=["name"])
        finally:
            post_save.disconnect(receiver, sender=Project)

    def test_allows_post_save_when_foreign_table_was_already_locked(self):
        def receiver(sender, instance, **kwargs):
            Customer.objects.filter(pk=instance.customer_id).update(abbreviation="UPD")

        post_save.connect(receiver, sender=Project, weak=False)
        try:
            with detect_signal_lock_inversions(strict=True) as report:
                with transaction.atomic():
                    Customer.objects.select_for_update().get(pk=self.customer.pk)
                    self.project.name = "Safe"
                    self.project.save(update_fields=["name"])

            self.assertEqual(report.inversions, [])
        finally:
            post_save.disconnect(receiver, sender=Project)

    def test_allows_foreign_lock_deferred_via_on_commit(self):
        def receiver(sender, instance, **kwargs):
            customer_id = instance.customer_id
            transaction.on_commit(
                lambda: Customer.objects.select_for_update().get(pk=customer_id)
            )

        post_save.connect(receiver, sender=Project, weak=False)
        try:
            with detect_signal_lock_inversions(strict=True) as report:
                with transaction.atomic():
                    self.project.name = "Deferred"
                    self.project.save(update_fields=["name"])

            self.assertEqual(report.inversions, [])
        finally:
            post_save.disconnect(receiver, sender=Project)

    def test_committed_savepoint_preserves_locked_tables_while_rollback_discards_them(
        self,
    ):
        def receiver(sender, instance, **kwargs):
            Customer.objects.filter(pk=instance.customer_id).update(abbreviation="SP")

        post_save.connect(receiver, sender=Project, weak=False)
        try:
            with detect_signal_lock_inversions(strict=True) as report:
                with transaction.atomic():
                    with transaction.atomic():
                        Customer.objects.select_for_update().get(pk=self.customer.pk)
                    # Committed savepoint still holds the Customer lock.
                    self.project.name = "After savepoint"
                    self.project.save(update_fields=["name"])
            self.assertEqual(report.inversions, [])

            with detect_signal_lock_inversions(strict=False) as report:
                with transaction.atomic():
                    try:
                        with transaction.atomic():
                            Customer.objects.select_for_update().get(
                                pk=self.customer.pk
                            )
                            raise RuntimeError("abort savepoint")
                    except RuntimeError:
                        pass
                    # Rolled-back savepoint released Customer lock.
                    self.project.name = "After rollback"
                    self.project.save(update_fields=["name"])
            self.assertEqual(len(report.unique_edges()), 1)
        finally:
            post_save.disconnect(receiver, sender=Project)

    def test_detects_pre_delete_locking_unlocked_foreign_table(self):
        def receiver(sender, instance, **kwargs):
            Customer.objects.select_for_update(no_key=True).get(pk=instance.customer_id)

        pre_delete.connect(receiver, sender=Project, weak=False)
        try:
            with detect_signal_lock_inversions(strict=False) as report:
                with transaction.atomic():
                    self.project.delete()
            edges = report.unique_edges()
            self.assertTrue(
                any(
                    e.signal_name == "pre_delete"
                    and e.sender_table == Project._meta.db_table
                    and e.target_table == Customer._meta.db_table
                    for e in edges
                )
            )
        finally:
            pre_delete.disconnect(receiver, sender=Project)

    def test_testcase_rollback_atomic_does_not_leak_locks_across_transactions(self):
        def receiver(sender, instance, **kwargs):
            Customer.objects.filter(pk=instance.customer_id).update(abbreviation="LEAK")

        post_save.connect(receiver, sender=Project, weak=False)
        try:
            with detect_signal_lock_inversions(strict=False) as report:
                # Simulate pytest-django entering TestCase._enter_atomics()
                # after the autouse fixture has already started.
                tc_atomic = transaction.atomic()
                cast(Any, tc_atomic)._from_testcase = True
                with tc_atomic:
                    # Earlier lock in setUp or a previous transaction must not
                    # mask a later signal inversion in a separate transaction.
                    Customer.objects.select_for_update().get(pk=self.customer.pk)
                    with transaction.atomic():
                        Customer.objects.select_for_update().get(pk=self.customer.pk)
                    with transaction.atomic():
                        self.project.name = "Separate tx"
                        self.project.save(update_fields=["name"])

            edges = report.unique_edges()
            self.assertEqual(len(edges), 1)
            self.assertEqual(edges[0].target_table, Customer._meta.db_table)
        finally:
            post_save.disconnect(receiver, sender=Project)

    def test_allows_foreign_lock_deferred_via_connection_on_commit(self):
        def receiver(sender, instance, **kwargs):
            customer_id = instance.customer_id
            connection.on_commit(
                lambda: Customer.objects.select_for_update().get(pk=customer_id)
            )

        post_save.connect(receiver, sender=Project, weak=False)
        try:
            with detect_signal_lock_inversions(strict=True) as report:
                with transaction.atomic():
                    self.project.name = "Conn on_commit"
                    self.project.save(update_fields=["name"])

            self.assertEqual(report.inversions, [])
        finally:
            post_save.disconnect(receiver, sender=Project)
