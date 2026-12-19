import logging

from django.core.exceptions import ObjectDoesNotExist

from waldur_core.core import utils as core_utils
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace_vmware import CPU_TYPE, DISK_TYPE, RAM_TYPE
from waldur_vmware import events as vmware_events

logger = logging.getLogger(__name__)


def update_marketplace_resource_limits_when_vm_is_updated(
    event: vmware_events.VirtualMachineUpdated,
):
    vm = event.vm
    try:
        resource = resources_models.Resource.objects.get(scope=vm)
    except ObjectDoesNotExist:
        logger.debug(
            "Skipping marketplace resource update for vm "
            "because marketplace resource does not exist. "
            "Resource ID: %s",
            core_utils.serialize_instance(vm),
        )
    else:
        resources_services.sync_resource_from_backend(
            resource=resource,
            merge={
                "limits": {
                    CPU_TYPE: vm.cores,
                    RAM_TYPE: vm.ram,
                    DISK_TYPE: vm.total_disk,
                }
            },
        )
