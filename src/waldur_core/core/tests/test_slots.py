from dataclasses import dataclass
from unittest import mock

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.dispatch import Signal
from django.test import SimpleTestCase

from waldur_core.core.slots import Slot, has_app_listener, missing


def _first():
    return 1


def _second():
    return 2


@dataclass(frozen=True)
class _Provider:
    call: object


class SlotTest(SimpleTestCase):
    def setUp(self):
        self.slot = Slot[_Provider]("example", providing_app="waldur_core.core")

    def test_empty_slot_returns_none(self):
        self.assertIsNone(self.slot.get())

    def test_register_and_get(self):
        provider = _Provider(call=_first)
        self.slot.register(provider)
        self.assertIs(self.slot.get(), provider)

    def test_registering_an_equal_provider_again_is_a_no_op(self):
        # ready() builds a new dataclass around the same functions each time.
        self.slot.register(_Provider(call=_first))
        self.slot.register(_Provider(call=_first))
        self.assertEqual(self.slot.get(), _Provider(call=_first))

    def test_registering_a_different_provider_fails(self):
        self.slot.register(_Provider(call=_first))
        with self.assertRaisesMessage(ImproperlyConfigured, "example"):
            self.slot.register(_Provider(call=_second))
        self.assertEqual(self.slot.get(), _Provider(call=_first))

    def test_override_replaces_and_restores(self):
        original = _Provider(call=_first)
        replacement = _Provider(call=_second)
        self.slot.register(original)

        with self.slot.override(replacement):
            self.assertIs(self.slot.get(), replacement)
        self.assertIs(self.slot.get(), original)

        with self.slot.override(None):
            self.assertIsNone(self.slot.get())
        self.assertIs(self.slot.get(), original)

    def test_override_restores_after_an_exception(self):
        original = _Provider(call=_first)
        self.slot.register(original)
        with self.assertRaises(ZeroDivisionError), self.slot.override(None):
            1 / 0
        self.assertIs(self.slot.get(), original)

    def test_missing_only_when_the_providing_app_is_installed(self):
        self.assertTrue(apps.is_installed("waldur_core.core"))
        self.assertEqual(missing([self.slot]), [self.slot])

        absent = Slot[_Provider]("absent", providing_app="not_an_installed_app")
        self.assertEqual(missing([absent]), [])

        self.slot.register(_Provider(call=_first))
        self.assertEqual(missing([self.slot]), [])

    def test_is_missing_asks_the_app_registry(self):
        with mock.patch.object(apps, "is_installed", return_value=False):
            self.assertFalse(self.slot.is_missing)

    def test_require_returns_provider_or_raises(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "example"):
            self.slot.require()
        provider = _Provider(call=_first)
        self.slot.register(provider)
        self.assertIs(self.slot.require(), provider)

    def test_has_app_listener_checks_the_named_app_not_any_listener(self):
        signal = Signal()
        sender = object()

        def other_app_receiver(**kwargs):
            pass

        other_app_receiver.__module__ = "waldur_mastermind.support.handlers"
        signal.connect(other_app_receiver, sender=sender, weak=False)

        # Another app listening must not mask that waldur_core.core has not connected.
        self.assertTrue(signal.has_listeners(sender))
        self.assertFalse(has_app_listener(signal, sender, "waldur_core.core"))
        self.assertTrue(has_app_listener(signal, sender, "waldur_mastermind.support"))
