"""The api_keys side of what ``resources`` asks about the API keys of
resources.

``resources`` declares the questions in
``waldur_mastermind.marketplace.resources.resource_api_keys``; this is the
answer, registered in ``MarketplaceConfig.ready()``.
"""

from django.db.models import Exists, OuterRef

from waldur_mastermind.marketplace.api_keys import models as api_keys_models


class ApiKeysResourceApiKeys:
    def exist(self):
        return Exists(
            api_keys_models.ResourceApiKey.objects.filter(resource=OuterRef("pk"))
        )

    def has_keys(self, resource) -> bool:
        return api_keys_models.ResourceApiKey.objects.filter(resource=resource).exists()

    def state_counts(self, resources) -> dict[int, dict[str, int]]:
        return api_keys_models.ResourceApiKey.objects.filter(
            resource__in=resources
        ).state_counts()
