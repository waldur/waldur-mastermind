import logging
import time
from typing import cast

from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.reverse import reverse

from waldur_core.core.enums import CoreStates
from waldur_core.core.models import User
from waldur_core.core.utils import get_system_robot
from waldur_core.structure.models import Project
from waldur_mastermind.common.utils import acting_as, create_request
from waldur_mastermind.marketplace.catalog.models import Offering, Plan
from waldur_mastermind.marketplace.enums import OrderStates
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders.models import Order
from waldur_mastermind.marketplace.orders.views import OrderViewSet
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.resources.models import Resource
from waldur_openstack.models import Instance, Tenant
from waldur_rancher.exceptions import RancherException
from waldur_rancher.models import Cluster

logger = logging.getLogger(__name__)


def is_order_ready(uuid):
    order = Order.objects.get(uuid=uuid)
    if order.state == OrderStates.ERRED:
        if order.error_message:
            raise RancherException(order.error_message)
        else:
            raise RancherException("Order is in erred state.")
    return order.state == OrderStates.DONE


def wait_for_order(uuid, interval=10, timeout=600):
    ready = is_order_ready(uuid)
    waited = 0
    while not ready:
        time.sleep(interval)
        ready = is_order_ready(uuid)
        waited += interval
        if waited >= timeout:
            raise RancherException(
                f'Order id "{uuid}" has not changed state to stable.'
            )


def is_tenant_ready(uuid):
    tenant = Tenant.objects.get(uuid=uuid)
    if tenant.state == CoreStates.ERRED:
        raise RancherException("Tenant is in erred state.")
    return tenant.state == CoreStates.OK


def wait_for_tenant(uuid, interval=10, timeout=600):
    ready = is_tenant_ready(uuid)
    waited = 0
    while not ready:
        time.sleep(interval)
        ready = is_tenant_ready(uuid)
        waited += interval
        if waited >= timeout:
            raise RancherException(f'Tenant "{uuid}" has not changed state to stable.')


def submit_creation_order(
    user: User,
    offering: Offering,
    plan: Plan | None,
    project: Project,
    attributes,
    limits=None,
    order_wait_timeout=600,
) -> str:
    post_data = {
        "project": reverse("project-detail", kwargs={"uuid": project.uuid.hex}),
        "offering": reverse(
            "marketplace-public-offering-detail",
            kwargs={"uuid": offering.uuid.hex},
        ),
        "attributes": dict(effective_user_uuid=user.uuid.hex, **attributes),
    }
    if plan:
        post_data["plan"] = reverse(
            "marketplace-public-offering-plan-detail",
            kwargs={"uuid": plan.uuid.hex, "plan_uuid": plan.uuid.hex},
        )

    if limits:
        post_data["limits"] = limits

    view = OrderViewSet.as_view({"post": "create"})
    response = create_request(view, get_system_robot(), post_data)
    data = cast(dict, response.data)

    if response.status_code != status.HTTP_201_CREATED:
        raise ValidationError(data)
    order_uuid = data["uuid"]
    wait_for_order(order_uuid, timeout=order_wait_timeout)
    return order_uuid


def _order_as_robot(command, resource: Resource, **kwargs) -> str:
    """Order ``command`` for ``resource`` as the system robot and wait for it.

    Any refusal is a ValidationError carrying what the endpoint would have
    answered, as when this replayed the endpoint.
    """
    try:
        with acting_as(get_system_robot()) as request:
            order = command(
                resource=resource,
                actor=orders_services.OrderActor.from_request(request),
                **kwargs,
            )
    except APIException as exc:
        raise ValidationError(exc.detail) from exc
    order_uuid = order.uuid.hex
    wait_for_order(order_uuid)
    return order_uuid


def submit_termination_order(resource: Resource):
    return _order_as_robot(resources_services.request_termination, resource)


def submit_update_order(resource: Resource, new_limits: dict):
    return _order_as_robot(
        resources_services.request_limit_update, resource, limits=new_limits
    )


class UnifiedRancherUsageCollector:
    def collect_usage(self, resource: Resource) -> dict[str, int]:
        deployment_mode = resource.offering.plugin_options.get("deployment_mode")
        cluster = cast(Cluster, resource.scope)

        if deployment_mode == "managed":
            return self._collect_managed_usage(cluster)
        else:
            return self._collect_self_managed_usage(cluster)

    def _collect_managed_usage(self, cluster: Cluster) -> dict:
        """Aggregate usage from all linked OpenStack tenants."""
        total_cpu = 0
        total_ram = 0
        total_storage = 0

        for tenant_id in cluster.linked_tenant_ids:
            for instance in Instance.objects.filter(
                tenant_id=tenant_id, state=CoreStates.OK
            ):
                total_cpu += instance.cores
                total_ram += instance.ram / 1024
                for volume in instance.volumes.filter(state=CoreStates.OK):
                    total_storage += volume.size / 1024

        return {
            "cpu_hours": total_cpu,
            "ram_hours": total_ram,
            "storage_hours": total_storage,
        }

    def _collect_self_managed_usage(self, cluster: Cluster) -> dict:
        """Calculate usage from cluster nodes."""
        total_cpu = 0
        total_ram = 0
        total_storage = 0

        for node in cluster.node_set.filter(state=CoreStates.OK):
            instance = node.instance
            if not instance:
                continue
            if instance.state != CoreStates.OK:
                continue
            total_cpu += instance.cores
            total_ram += instance.ram / 1024
            for volume in instance.volumes.filter(state=CoreStates.OK):
                total_storage += volume.size / 1024

        return {
            "cpu_hours": total_cpu,
            "ram_hours": total_ram,
            "storage_hours": total_storage,
        }
