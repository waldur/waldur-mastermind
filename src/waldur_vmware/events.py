"""What the VMware backend found out about a virtual machine.

The backend publishes these (``waldur_core.core.events``) after it changed a
VM or its disks in vSphere and saved the result. ``marketplace_vmware``
subscribes in the transaction to bring the marketplace resource's limits in
line, at once, as it did when this was a signal.

The event carries the instance. Nothing is published under
``skip_side_effects()``.
"""

import dataclasses
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from waldur_vmware.models import VirtualMachine


@dataclasses.dataclass(frozen=True, kw_only=True)
class VirtualMachineUpdated:
    """The VM's configuration (cores, RAM, disks) changed in the backend."""

    vm: "VirtualMachine"
