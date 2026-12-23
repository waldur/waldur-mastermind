import logging
from typing import cast

from django.utils.translation import gettext_lazy as _

from waldur_mastermind.marketplace import processors
from waldur_openportal import executors as openportal_executors
from waldur_openportal import models as openportal_models
from waldur_openportal import utils as openportal_utils
from waldur_openportal import views as openportal_views

logger = logging.getLogger(__name__)


class CreateAllocationProcessor(processors.BaseCreateResourceProcessor):
    viewset = openportal_views.AllocationViewSet

    fields = (
        "name",
        "description",
    )

    def validate_order(self, request):
        # we need to use a default name if the user hasn't provided one
        attributes = request.data.get("attributes", {})

        name = attributes.get("name", "").strip()

        if not name:
            attributes["name"] = "Allocation"

            # use the name of the offering as the default
            try:
                # The order's own offering: an edit of a pending order sends
                # no offering in the request.
                attributes["name"] = self.order.offering.name
                logger.info(
                    f"Setting default name for allocation: {attributes['name']}"
                )
            except Exception as e:
                logger.error(f"Failed to set default name for allocation: {e}")

            request.data["attributes"] = attributes

        super().validate_order(request)


class DeleteAllocationProcessor(processors.DeleteScopedResourceProcessor):
    viewset = openportal_views.AllocationViewSet


class UpdateAllocationLimitsProcessor(processors.BasicUpdateResourceProcessor):
    def update_limits_process(self, user):
        node_limit = self.order.limits.get("node")
        if node_limit is None:
            return True

        allocation = cast(openportal_models.Allocation, self.order.resource.scope)
        if openportal_utils.is_limit_set_from_credit(allocation.project):
            self.fail_limit_update(
                _(
                    "The project's credit sets the limit of this allocation. "
                    "Change the credit instead."
                )
            )
            return False

        # The order completes when the allocation is back to OK.
        openportal_executors.AllocationChangeNodeLimitExecutor.execute(
            allocation, node_limit=int(node_limit)
        )
        return False
