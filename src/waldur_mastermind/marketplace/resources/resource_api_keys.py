"""The API keys of resources, as the resource serializer sees them.

A resource lists whether it has API keys and how many it has in each state.
The keys are ``api_keys``', which sits downstream of ``resources``: it reads
resources to issue and check keys. So ``resources`` asks the questions below,
and ``api_keys.resource_api_keys`` answers them, registered in
``MarketplaceConfig.ready()``, so ``resources`` imports nothing of
``api_keys``.
"""

from typing import Any, Protocol

from django.core.exceptions import ImproperlyConfigured


class ResourceApiKeys(Protocol):
    def exist(self) -> Any:
        """An ``Exists`` expression: the resource ``OuterRef("pk")`` has an API
        key, in any state."""

    def has_keys(self, resource) -> bool:
        """Whether ``resource`` has an API key, in any state."""

    def state_counts(self, resources) -> dict[int, dict[str, int]]:
        """How many keys each of ``resources`` has per state, as
        {resource_id: {state: count}}, deleted keys left out; resources
        without keys are absent. One grouped query."""


_api_keys: ResourceApiKeys | None = None


def register(api_keys: ResourceApiKeys) -> None:
    global _api_keys
    _api_keys = api_keys


def get() -> ResourceApiKeys:
    if _api_keys is None:
        raise ImproperlyConfigured(
            "No resource API keys are registered: "
            "MarketplaceConfig.ready() registers the api_keys ones."
        )
    return _api_keys
