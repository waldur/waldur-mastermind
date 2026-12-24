"""The two-tier domain event dispatcher (waldur_core.core.events)."""

import dataclasses
from unittest import mock

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.test import TestCase

from waldur_core.core import events
from waldur_core.core.middleware import skip_side_effects
from waldur_core.core.models import User


@dataclasses.dataclass(frozen=True, kw_only=True)
class Placed:
    name: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class Canceled:
    name: str


class Boom(Exception):
    pass


class DispatcherTestCase(TestCase):
    def setUp(self):
        # Each test starts from an empty registry and leaves the real one alone.
        self.enterContext(mock.patch.dict(events._subscriptions, clear=True))
        self.calls = []

    def recorder(self, label):
        def handler(event):
            self.calls.append((label, event))

        return handler


class InTransactionTest(DispatcherTestCase):
    def test_subscribers_run_at_once_in_subscription_order(self):
        events.subscribe_in_transaction(
            Placed, self.recorder("first"), dispatch_uid="first"
        )
        events.subscribe_in_transaction(
            Placed, self.recorder("second"), dispatch_uid="second"
        )
        event = Placed(name="x")

        events.publish(event)

        self.assertEqual(self.calls, [("first", event), ("second", event)])

    def test_subscriber_receives_only_its_event_types(self):
        events.subscribe_in_transaction(
            Placed | Canceled, self.recorder("both"), dispatch_uid="both"
        )
        events.subscribe_in_transaction(
            Canceled, self.recorder("canceled"), dispatch_uid="canceled"
        )
        placed, canceled = Placed(name="p"), Canceled(name="c")

        events.publish(placed)
        events.publish(canceled)

        self.assertEqual(
            self.calls,
            [("both", placed), ("both", canceled), ("canceled", canceled)],
        )

    def test_a_raising_subscriber_rolls_back_the_command(self):
        def refuse(event):
            raise Boom

        events.subscribe_in_transaction(Placed, refuse, dispatch_uid="refuse")

        with self.assertRaises(Boom):
            with transaction.atomic():
                User.objects.create(username="rolled-back")
                events.publish(Placed(name="x"))

        self.assertFalse(User.objects.filter(username="rolled-back").exists())

    def test_nothing_is_dispatched_under_skip_side_effects(self):
        events.subscribe_in_transaction(Placed, self.recorder("t1"), dispatch_uid="t1")
        events.subscribe_on_commit(Placed, self.recorder("t2"), dispatch_uid="t2")

        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            with skip_side_effects():
                events.publish(Placed(name="x"))

        self.assertEqual(self.calls, [])
        self.assertEqual(callbacks, [])


def _django_on_commit(func, using=None, robust=False):
    transaction.get_connection(using).on_commit(func, robust)


class OnCommitTest(DispatcherTestCase):
    def setUp(self):
        super().setUp()
        # conftest runs on_commit callbacks the moment they are registered;
        # these tests need Django's own, which captureOnCommitCallbacks runs
        # when its block ends, as a commit would.
        self.enterContext(
            mock.patch.object(transaction, "on_commit", _django_on_commit)
        )

    def test_subscriber_runs_only_once_the_transaction_commits(self):
        events.subscribe_on_commit(Placed, self.recorder("t2"), dispatch_uid="t2")
        event = Placed(name="x")

        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                events.publish(event)
                self.assertEqual(self.calls, [])

        self.assertEqual(self.calls, [("t2", event)])

    def test_subscriber_never_runs_when_the_transaction_rolls_back(self):
        events.subscribe_on_commit(Placed, self.recorder("t2"), dispatch_uid="t2")

        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            with self.assertRaises(Boom):
                with transaction.atomic():
                    events.publish(Placed(name="x"))
                    raise Boom

        self.assertEqual(callbacks, [])
        self.assertEqual(self.calls, [])

    def test_a_failing_subscriber_does_not_stop_the_others(self):
        def fail(event):
            raise Boom

        events.subscribe_on_commit(Placed, fail, dispatch_uid="fail")
        events.subscribe_on_commit(Placed, self.recorder("next"), dispatch_uid="next")
        event = Placed(name="x")
        # As in production: the test suite turns this off (see conftest).
        self.enterContext(mock.patch.object(events, "robust_on_commit", True))

        # captureOnCommitCallbacks logs a robust failure as a commit would.
        with self.assertLogs("django.test", level="ERROR"):
            with self.captureOnCommitCallbacks(execute=True):
                events.publish(event)

        self.assertEqual(self.calls, [("next", event)])


class TestSuiteTest(DispatcherTestCase):
    def test_a_failing_on_commit_subscriber_fails_the_test(self):
        def fail(event):
            raise Boom

        events.subscribe_on_commit(Placed, fail, dispatch_uid="fail")

        with self.assertRaises(Boom):
            events.publish(Placed(name="x"))


class RegistrationTest(DispatcherTestCase):
    def test_subscribing_again_with_the_same_uid_is_a_no_op(self):
        handler = self.recorder("h")
        events.subscribe_in_transaction(Placed, handler, dispatch_uid="h")
        events.subscribe_in_transaction(Placed, handler, dispatch_uid="h")

        events.publish(Placed(name="x"))

        self.assertEqual(len(self.calls), 1)

    def test_a_different_subscription_under_a_taken_uid_is_refused(self):
        events.subscribe_in_transaction(Placed, self.recorder("a"), dispatch_uid="h")

        with self.assertRaises(ImproperlyConfigured):
            events.subscribe_on_commit(Placed, self.recorder("b"), dispatch_uid="h")

    def test_unsubscribe_returns_the_subscription_to_restore(self):
        events.subscribe_in_transaction(Placed, self.recorder("h"), dispatch_uid="h")

        subscription = events.unsubscribe("h")
        assert subscription is not None
        events.publish(Placed(name="x"))
        self.assertEqual(self.calls, [])

        events.subscribe_in_transaction(
            subscription.event_type, subscription.handler, dispatch_uid="h"
        )
        events.publish(Placed(name="y"))
        self.assertEqual(len(self.calls), 1)

    def test_captured_records_what_is_dispatched(self):
        with events.captured() as published:
            events.publish(Placed(name="x"))
            with skip_side_effects():
                events.publish(Placed(name="skipped"))

        events.publish(Placed(name="after"))

        self.assertEqual(published, [Placed(name="x")])
        self.assertEqual(events.subscriptions(), [])
