"""What billing tells the rest of the platform.

``billing_usage.process_component_usage_billing`` publishes these
(``waldur_core.core.events``) from its Celery task, outside any request and
outside a command's transaction. ``policy`` subscribes on commit: evaluating a
usage policy queues tasks and runs actions, and a failure there must not undo
or fail the billing. Invoices does not need to know which policies care.

The events carry the instance. Nothing is published under
``skip_side_effects()``, and the task is not queued under it either.
"""

import dataclasses
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.usage.models import ComponentUsage


@dataclasses.dataclass(frozen=True, kw_only=True)
class ComponentUsageBilled:
    """A component usage save was billed, or found to need no billing: it is
    published for every save, whether or not the usage value changed.
    ``created`` is whether that save created the usage."""

    usage: "ComponentUsage"
    created: bool
