from django.apps import AppConfig

from waldur_mastermind.marketplace.enums import VMWARE_VM_OFFERING, BillingTypes


class MarketplaceVMwareConfig(AppConfig):
    name = "waldur_mastermind.marketplace_vmware"
    verbose_name = "Marketplace VMware"

    def ready(self):
        from waldur_core.core import events as domain_events
        from waldur_mastermind.marketplace.plugins import Component, PluginSpec, manager
        from waldur_mastermind.marketplace.resources import (
            handlers as resources_handlers,
        )
        from waldur_vmware import events as vmware_events
        from waldur_vmware import executors as vmware_executors
        from waldur_vmware import models as vmware_models
        from waldur_vmware.apps import VMwareConfig

        from . import handlers, processors

        resource_models = (vmware_models.VirtualMachine,)

        resources_handlers.connect_resource_handlers(*resource_models)
        resources_handlers.connect_resource_metadata_handlers(*resource_models)

        manager.register(
            PluginSpec(
                offering_type=VMWARE_VM_OFFERING,
                create_resource_processor=processors.VirtualMachineCreateProcessor,
                update_resource_processor=processors.VirtualMachineUpdateProcessor,
                delete_resource_processor=processors.VirtualMachineDeleteProcessor,
                service_type=VMwareConfig.service_name,
                can_update_limits=True,
                # Limits map onto VirtualMachine.cores and .ram, both integer fields.
                max_limit_decimal_places=0,
                components=(
                    Component(
                        type="cpu",
                        name="CPU",
                        measured_unit="vCPU",
                        billing_type=BillingTypes.LIMIT,
                    ),
                    # Price is stored per GiB but size is stored per MiB
                    # therefore we need to divide size by factor when price estimate is calculated.
                    Component(
                        type="ram",
                        name="RAM",
                        measured_unit="GB",
                        billing_type=BillingTypes.LIMIT,
                        factor=1024,
                    ),
                    Component(
                        type="disk",
                        name="Disk",
                        measured_unit="GB",
                        billing_type=BillingTypes.LIMIT,
                        factor=1024,
                    ),
                ),
                pull_resource_executor=vmware_executors.VirtualMachinePullExecutor,
            )
        )

        domain_events.subscribe_in_transaction(
            vmware_events.VirtualMachineUpdated,
            handlers.update_marketplace_resource_limits_when_vm_is_updated,
            dispatch_uid="marketplace_vmware.handlers."
            "update_marketplace_resource_limits_when_vm_is_updated",
        )

        # Disks and ports of a virtual machine are concealed with it.
        from waldur_mastermind.marketplace.resources.filters import (
            register_concealment_parent,
        )

        for model in (vmware_models.Disk, vmware_models.Port):
            register_concealment_parent(model, "vm", vmware_models.VirtualMachine)
