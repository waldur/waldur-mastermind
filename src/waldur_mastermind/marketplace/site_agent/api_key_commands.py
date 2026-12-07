"""The site agent's answer to ``api_keys.agent_commands``."""

from waldur_mastermind.marketplace.api_keys import models as api_keys_models

from . import utils


class SiteAgentApiKeyCommands:
    def publish(
        self, api_key: api_keys_models.ResourceApiKey, action: str, settings
    ) -> bool:
        return utils.publish_api_key_event(api_key, action, settings)
