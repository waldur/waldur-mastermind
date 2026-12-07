"""How a command on a resource API key reaches the agents serving its offering.

``api_keys`` decides what a command says (``agent.command_settings``); carrying
it is the site agent's. ``site_agent`` sits downstream of ``api_keys``: it reads
keys to build the command. So ``api_keys`` asks for delivery through this port,
and ``site_agent.api_key_commands`` answers, registered in
``MarketplaceConfig.ready()``, so ``api_keys`` imports nothing of
``site_agent``.
"""

from typing import Protocol

from django.core.exceptions import ImproperlyConfigured

from . import models


class AgentCommands(Protocol):
    def publish(
        self, api_key: models.ResourceApiKey, action: str, settings: dict | None
    ) -> bool:
        """Send ``action`` on ``api_key`` with ``settings`` to the agents.

        True if at least one agent subscription received it."""


_commands: AgentCommands | None = None


def register(commands: AgentCommands) -> None:
    global _commands
    _commands = commands


def get() -> AgentCommands:
    if _commands is None:
        raise ImproperlyConfigured(
            "No API key agent commands are registered: "
            "MarketplaceConfig.ready() registers the site agent ones."
        )
    return _commands
