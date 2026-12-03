"""An offering's agent configuration, as catalog sees it.

An offering stores the configuration its site agent loads in
``Offering.agent_configuration``, and catalog's serializers and import take it
in with the rest of the offering. What the configuration may hold, who may
change which part of it, and what a change sets off are the site agent's to
say, not catalog's: catalog stores the value and asks the policy registered
here at every point where it reads or writes it.

``waldur_mastermind.marketplace.site_agent.policy`` implements it, and
``MarketplaceConfig.ready()`` registers it, so catalog imports nothing of the
site agent.
"""

from collections.abc import Iterable
from typing import Any, Protocol

from django.core.exceptions import ImproperlyConfigured
from rest_framework import serializers


class AgentConfigurationPolicy(Protocol):
    def field(self, **kwargs) -> serializers.Field:
        """The serializer field of the configuration, built with ``kwargs``
        (read_only, required, help_text)."""

    def check_type(self, offering_type: str, value: Any) -> None:
        """Refuse a configuration sent for an offering of a type that has none;
        checked before the configuration itself."""

    def complete(self, offering, value: Any) -> Any:
        """What a configuration sent for an existing offering stands for once
        the settings the offering has been served by are filled in."""

    def validate(
        self, offering_type: str, value: dict, component_types: Iterable[str]
    ) -> None:
        """Refuse a configuration that does not fit the offering's type and
        components."""

    def authorize(self, request, offering, customer, old: dict, new: dict) -> None:
        """Refuse a change the caller may not make. ``offering`` is None, and
        ``customer`` its organization, while the offering is being created."""

    def record_change(self, offering, user) -> None:
        """Record that ``user`` changed the offering's configuration."""

    def export(self, request, offering) -> dict | None:
        """The configuration an export of the offering carries, or None."""

    def import_prepare(
        self, offering, value: dict | None, plugin_options: dict | None, warnings
    ) -> tuple[dict | None, dict | None]:
        """The plugin options and configuration an import takes, from those of
        its file: what the offering cannot take is dropped, with a warning
        appended, and settings an older export kept in the plugin options move
        into the configuration."""

    def import_validate(
        self, offering, value: dict, component_types: Iterable[str]
    ) -> dict:
        """The validated configuration of an import; ``component_types`` are
        the components the offering will have."""


_policy: AgentConfigurationPolicy | None = None


def register(policy: AgentConfigurationPolicy) -> None:
    global _policy
    _policy = policy


def get() -> AgentConfigurationPolicy:
    if _policy is None:
        raise ImproperlyConfigured(
            "No agent configuration policy is registered: "
            "MarketplaceConfig.ready() registers the site agent's."
        )
    return _policy
