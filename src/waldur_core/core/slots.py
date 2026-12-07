"""One registration point for a provider that a higher-layer app supplies.

A lower layer that needs behaviour from a higher one declares a ``Slot`` and
calls through it; the higher app fills it from its ``AppConfig.ready()``::

    invoices_billing = Slot[InvoicesBillingProvider](
        "invoices_billing", providing_app="waldur_mastermind.invoices"
    )

    # invoices/apps.py
    marketplace_hooks.invoices_billing.register(INVOICES_BILLING)

    # marketplace (optional cross-app slot with fallback + E001 check)
    provider = marketplace_hooks.invoices_billing.get()

    # intra-package mandatory port
    provider = offering_resources_slot.require()

Every slot names the app that fills it, so ``missing()`` can tell a deployment
without that app (the slot is legitimately empty) from one whose ``ready()``
broke (an error: see the system checks that call it).
"""

from __future__ import annotations

import weakref
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured

if TYPE_CHECKING:
    from django.dispatch import Signal


class Slot[T]:
    def __init__(self, name: str, *, providing_app: str) -> None:
        self.name = name
        self.providing_app = providing_app
        self._provider: T | None = None

    def __repr__(self) -> str:
        return f"Slot({self.name!r}, providing_app={self.providing_app!r})"

    def register(self, provider: T) -> None:
        """Fill the slot. Registering an equal provider again is a no-op; a
        different one is an error, since the second ``ready()`` would silently
        replace the first. Tests swap providers with ``override()``."""
        if self._provider is not None and self._provider != provider:
            raise ImproperlyConfigured(
                f"{self.name} is already registered with {self._provider!r}; "
                f"refusing to replace it with {provider!r}."
            )
        self._provider = provider

    def get(self) -> T | None:
        return self._provider

    def require(self) -> T:
        """Return the registered provider, or raise when the slot is empty."""
        if self._provider is None:
            raise ImproperlyConfigured(
                f"{self.name} has no provider registered "
                f"(expected from {self.providing_app})."
            )
        return self._provider

    @property
    def is_missing(self) -> bool:
        """Empty although the app that should fill it is installed."""
        return self._provider is None and apps.is_installed(self.providing_app)

    @contextmanager
    def override(self, provider: T | None) -> Iterator[None]:
        """Replace the provider (``None`` empties the slot) for the block."""
        previous = self._provider
        self._provider = provider
        try:
            yield
        finally:
            self._provider = previous


def missing(slots: Iterable[Slot]) -> list[Slot]:
    return [slot for slot in slots if slot.is_missing]


def has_app_listener(signal: Signal, sender: object, app: str) -> bool:
    """Whether ``app`` itself has a live listener connected to ``signal`` for ``sender``.

    ``signal.has_listeners(sender)`` only tells whether *some* receiver is
    connected, so a second listener from another app would hide a missing one.
    """
    none_id = id(None)
    sender_id = id(sender)
    prefix = f"{app}."
    with signal.lock:
        entries = list(signal.receivers)
    for (_receiver_key, r_sender_key), receiver, sender_ref, *_ in entries:
        if r_sender_key not in (none_id, sender_id):
            continue
        if isinstance(receiver, weakref.ReferenceType):
            receiver = receiver()
            if receiver is None:
                continue
        if sender_ref is not None and sender_ref() is None:
            continue
        module = getattr(receiver, "__module__", "")
        if module == app or module.startswith(prefix):
            return True
    return False
