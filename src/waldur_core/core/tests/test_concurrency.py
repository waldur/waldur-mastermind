"""Unit tests for ``waldur_core.core.tests.concurrency``."""

import threading

from django.db import transaction
from django.test import TestCase, TransactionTestCase

from waldur_core.core.models import User
from waldur_core.core.tests.concurrency import (
    assert_lock_order,
    capture_row_locks,
    inject_before_lock,
    parse_row_lock,
    run_concurrently,
    stale_instance,
    wait_until_blocked_on_us,
)
from waldur_core.structure.models import Customer, Project
from waldur_core.structure.tests import factories as structure_factories


class ParseRowLockTest(TestCase):
    def test_parses_select_for_update_modes_and_order_by(self):
        ordered = parse_row_lock(
            'SELECT "core_user"."id" FROM "core_user" '
            'ORDER BY "core_user"."id" ASC FOR UPDATE OF "core_user"',
            rowcount=2,
        )
        self.assertIsNotNone(ordered)
        self.assertEqual(ordered.table, "core_user")
        self.assertEqual(ordered.mode, "FOR UPDATE")
        self.assertTrue(ordered.ordered)
        self.assertEqual(ordered.rowcount, 2)
        self.assertTrue(ordered.is_select_lock)

        no_key = parse_row_lock(
            'SELECT "core_user"."id" FROM "core_user" '
            'WHERE "core_user"."id" = 1 FOR NO KEY UPDATE NOWAIT',
            rowcount=1,
        )
        self.assertIsNotNone(no_key)
        self.assertEqual(no_key.mode, "FOR NO KEY UPDATE")
        self.assertFalse(no_key.ordered)

    def test_ignores_order_by_inside_subquery(self):
        event = parse_row_lock(
            'SELECT "core_user"."id" FROM "core_user" '
            'WHERE "core_user"."id" IN '
            '(SELECT "u"."id" FROM "core_user" "u" ORDER BY "u"."id") '
            "FOR UPDATE",
            rowcount=2,
        )
        self.assertIsNotNone(event)
        self.assertFalse(event.ordered)

    def test_parses_cte_and_for_update_of_joined_table(self):
        cte = parse_row_lock(
            'WITH candidates AS (SELECT "id" FROM "core_user") '
            'SELECT "core_user"."id" FROM "core_user" '
            'ORDER BY "core_user"."id" FOR UPDATE',
            rowcount=2,
        )
        self.assertIsNotNone(cte)
        self.assertEqual(cte.table, "core_user")
        self.assertTrue(cte.ordered)

        of_joined = parse_row_lock(
            'SELECT "structure_project"."id" FROM "structure_project" '
            'INNER JOIN "structure_customer" ON ("structure_project"."customer_id" = "structure_customer"."id") '
            'FOR UPDATE OF "structure_customer"',
            rowcount=1,
        )
        self.assertIsNotNone(of_joined)
        self.assertEqual(of_joined.table, "structure_customer")

    def test_parses_implicit_update_and_delete(self):
        upd = parse_row_lock(
            'UPDATE "structure_customer" SET "name" = %s WHERE "id" = 1', rowcount=1
        )
        self.assertIsNotNone(upd)
        self.assertEqual(upd.table, "structure_customer")
        self.assertEqual(upd.mode, "UPDATE")
        self.assertFalse(upd.is_select_lock)

        delete = parse_row_lock('DELETE FROM "structure_project" WHERE "id" = 1', 1)
        self.assertIsNotNone(delete)
        self.assertEqual(delete.table, "structure_project")
        self.assertEqual(delete.mode, "DELETE")

    def test_ignores_plain_select_and_insert(self):
        self.assertIsNone(parse_row_lock('SELECT * FROM "core_user"'))
        self.assertIsNone(
            parse_row_lock('INSERT INTO "core_user" ("username") VALUES (%s)')
        )


class CaptureAndInjectionTest(TestCase):
    def test_capture_row_locks_and_assert_order(self):
        customer = structure_factories.CustomerFactory()
        project = structure_factories.ProjectFactory(customer=customer)

        with capture_row_locks() as locks:
            with transaction.atomic():
                Customer.objects.select_for_update(no_key=True).get(pk=customer.pk)
                Project.objects.select_for_update().get(pk=project.pk)

        locks.assert_order([Customer, Project])
        locks.assert_order(["structure_customer"], prefix=True)
        self.assertEqual(locks.events[0].mode, "FOR NO KEY UPDATE")
        self.assertEqual(locks.events[1].mode, "FOR UPDATE")

        with self.assertRaises(AssertionError):
            assert_lock_order(locks, [Project, Customer])

    def test_capture_row_locks_include_dml(self):
        customer = structure_factories.CustomerFactory()

        with capture_row_locks(include_dml=True) as locks:
            Customer.objects.filter(pk=customer.pk).update(name="Updated")

        self.assertEqual(locks.select_tables, [])
        self.assertEqual(locks.tables, [Customer._meta.db_table])
        self.assertEqual(locks.events[0].mode, "UPDATE")

    def test_inject_before_lock_mutates_row_before_select_for_update(self):
        user = structure_factories.UserFactory(first_name="Before")

        def concurrent_commit():
            User.objects.filter(pk=user.pk).update(first_name="Concurrent")

        with inject_before_lock(User, concurrent_commit) as hook:
            with transaction.atomic():
                locked = User.objects.select_for_update().get(pk=user.pk)

        self.assertEqual(hook.triggered, 1)
        self.assertEqual(locked.first_name, "Concurrent")

    def test_stale_instance_leaves_in_memory_copy_unchanged(self):
        user = structure_factories.UserFactory(first_name="Old")
        stale = stale_instance(user, first_name="New")

        self.assertIs(stale, user)
        self.assertEqual(stale.first_name, "Old")
        self.assertEqual(User.objects.get(pk=user.pk).first_name, "New")


class ConcurrentRunnerTest(TransactionTestCase):
    def test_run_concurrently_and_wait_until_blocked_on_us(self):
        customer = structure_factories.CustomerFactory(name="Initial")
        holder_acquired = threading.Event()
        order: list[str] = []

        def holder():
            with transaction.atomic():
                Customer.objects.select_for_update().get(pk=customer.pk)
                holder_acquired.set()
                wait_until_blocked_on_us()
                order.append("holder")

        def waiter():
            self.assertTrue(holder_acquired.wait(10))
            with transaction.atomic():
                Customer.objects.select_for_update().get(pk=customer.pk)
                order.append("waiter")

        run_concurrently(holder, waiter)
        self.assertEqual(order, ["holder", "waiter"])

    def test_run_concurrently_terminates_hung_worker_backend_on_timeout(self):
        customer = structure_factories.CustomerFactory(name="Locked")
        lock_acquired = threading.Event()
        never_set = threading.Event()

        def hung_worker():
            with transaction.atomic():
                Customer.objects.select_for_update().get(pk=customer.pk)
                lock_acquired.set()
                never_set.wait()

        with self.assertRaisesRegex(AssertionError, "did not finish"):
            run_concurrently(hung_worker, timeout=0.3)

        self.assertTrue(lock_acquired.is_set())
        # Hung backend was terminated so its row lock is already released.
        with transaction.atomic():
            locked = Customer.objects.select_for_update(nowait=True).get(pk=customer.pk)
            self.assertEqual(locked.pk, customer.pk)
