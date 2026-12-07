"""Accounts on a provider's offerings, as catalog sees them.

A service provider, or one of its offerings, can be switched to share one
account per person across the provider's offerings (``account_scope`` in the
provider's account options or the offering's plugin options). catalog holds
that setting; the accounts themselves are ``accounts``'. So catalog asks the
policy registered here whether a switch is safe and has it adopt the existing
accounts once it is made, and who holds an account on an offering: to show a
user whether they have one, to tell the holders about new terms of service,
and to list a provider's users.

``waldur_mastermind.marketplace.accounts.policy`` implements it, and
``MarketplaceConfig.ready()`` registers it, so catalog imports nothing of
``accounts``.
"""

from typing import Any, Protocol

from django.core.exceptions import ImproperlyConfigured


class ProviderAccountsPolicy(Protocol):
    def username_conflicts(self, service_provider, offerings=None) -> list[dict]:
        """The people whose accounts on ``offerings`` (by default, every
        offering of the provider) disagree about the username, which a switch
        to shared accounts cannot resolve on its own."""

    def adopt(self, service_provider, offerings=None) -> Any:
        """Back the existing accounts on ``offerings`` with the people's shared
        provider accounts, once the switch is made."""

    def has_account(self, user, offering) -> bool:
        """Whether ``user`` holds an account on ``offering``."""

    def holders(self, offering) -> list:
        """The users holding an account on ``offering``, once per account."""

    def holder_ids_on_offerings_without_tos(self, service_provider) -> Any:
        """The ids, as a subquery, of the users holding an account on an
        offering of the provider that lets it create accounts and has no terms
        of service to consent to."""

    def offering_ids_with_account_of(self, user) -> Any:
        """The ids, as a subquery, of the offerings on which ``user`` holds an
        account, in any state."""

    def annotate_account_counts(self, offerings) -> Any:
        """``offerings`` annotated with ``total_users_count``, how many accounts
        each has in any state, and ``active_users_count``, how many are OK."""


_policy: ProviderAccountsPolicy | None = None


def register(policy: ProviderAccountsPolicy) -> None:
    global _policy
    _policy = policy


def get() -> ProviderAccountsPolicy:
    if _policy is None:
        raise ImproperlyConfigured(
            "No provider accounts policy is registered: "
            "MarketplaceConfig.ready() registers the accounts one."
        )
    return _policy
