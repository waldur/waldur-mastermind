"""The resource projects of an offering's resources, as a scope its roles are
granted on; see ``catalog.role_scopes``."""

from waldur_mastermind.marketplace.resource_projects import (
    models as resource_projects_models,
)


class ResourceProjectRoleScope:
    model = resource_projects_models.ResourceProject

    def offering_object_ids(self, offering) -> list[int]:
        return list(
            resource_projects_models.ResourceProject.objects.filter(
                resource__offering=offering
            ).values_list("id", flat=True)
        )

    def resource_object_ids(self, resource):
        # A removed resource project no longer gives a role on the resource.
        return resource_projects_models.ResourceProject.available_objects.filter(
            resource_id=resource.id
        ).values("id")
