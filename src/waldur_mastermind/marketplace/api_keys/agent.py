"""What the site agent is told about a resource API key.

The site agent module carries a command to the agent, through
``agent_commands``; what a command says about the key — its limits and the
models it may call — is decided here, so the transport needs no knowledge of key
governance or model narrowing.
"""

from waldur_mastermind.marketplace.enums import (
    API_KEY_ACTIONS_WITH_SETTINGS,
    ResourceApiKeyActions,
)

from . import agent_commands, key_models, models

Actions = ResourceApiKeyActions


def command_settings(api_key: models.ResourceApiKey, action: str) -> dict | None:
    """The key's settings a command carries, or None for one that carries none.

    Commands that configure the key carry its limits and model allowlist. Without
    key management the key's settings are not shown or applied, so a rotation
    there does not carry them either.
    """
    if action not in API_KEY_ACTIONS_WITH_SETTINGS or (
        action == Actions.ROTATE and not api_key.is_managed
    ):
        return None
    return {
        # limits carries the month limits alone, in the flat shape agents that
        # know only monthly limits read; spending_limits carries every period.
        "limits": api_key.monthly_limits,
        "spending_limits": api_key.spending_limits,
        # The key's list narrowed by its resource's: the agent applies what the
        # key can call, not what it chose.
        "allowed_models": key_models.effective_models(api_key),
    }


def publish(api_key: models.ResourceApiKey, action: str) -> bool:
    """Send the agent a command on the key, with the settings it carries."""
    return agent_commands.get().publish(
        api_key, action, command_settings(api_key, action)
    )
