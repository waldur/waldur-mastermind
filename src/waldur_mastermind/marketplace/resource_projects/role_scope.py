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

    def unavailable_reason(self, offering) -> str | None:
        if not offering.plugin_options.get("enable_resource_projects"):
            return "Resource projects are not enabled for this offering."
        return None
