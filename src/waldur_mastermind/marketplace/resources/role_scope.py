"""The offering's resources, as a scope its roles are granted on; see
``catalog.role_scopes``."""

from waldur_mastermind.marketplace.resources import models as resources_models


class ResourceRoleScope:
    model = resources_models.Resource

    def offering_object_ids(self, offering) -> list[int]:
        return list(
            resources_models.Resource.objects.filter(offering=offering).values_list(
                "id", flat=True
            )
        )

    def resource_object_ids(self, resource) -> list[int]:
        return [resource.id]
