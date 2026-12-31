"""What happened to a project or a resource in the structure layer.

Published with ``waldur_core.core.events``:

- ``ProjectMoving`` by ``structure.utils.move_project``, before it changes
  anything. A subscriber that cannot let the project go raises, in the
  transaction; a refusal later on would come after messages about revoked roles
  were sent.
- ``ProjectMoved`` by ``structure.utils.move_project``, inside its transaction.
  Subscribers that keep other rows in step with the move (quotas, invoice
  items, offerings, infosystem environments) subscribe in the transaction, so
  that the move and they hold or fall together; the site agent's messages
  subscribe on commit.
- ``ResourceImported`` when a plugin's resource was taken in from its backend
  or restored from a snapshot or backup: by the marketplace importer
  (``marketplace.resources.importers``), the OpenStack restore actions and the
  Rancher node task. Each of them has already created the resource's
  marketplace resource with an explicit call, since it depends on it; the
  subscribers only react (the audit log, importing a tenant's instances and
  volumes) and subscribe in the transaction.

The events carry instances, and a subscriber tells by the type of
``ResourceImported.resource`` whether the resource is one of its own, as it did
with the ``sender`` of the signals these replace. Nothing is published under
``skip_side_effects()``.
"""

import dataclasses
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from django.db.models import Model

    from waldur_core.structure.models import BaseResource, Customer, Project


@dataclasses.dataclass(frozen=True, kw_only=True)
class ProjectMoving:
    """The project is about to be moved to ``new_customer``."""

    project: "Project"
    new_customer: "Customer"


@dataclasses.dataclass(frozen=True, kw_only=True)
class ProjectMoved:
    """The project now belongs to ``new_customer``."""

    project: "Project"
    old_customer: "Customer"
    new_customer: "Customer"


@dataclasses.dataclass(frozen=True, kw_only=True)
class ResourceImported:
    """``resource`` was taken in from its backend. ``offering`` and ``plan``
    (a marketplace ``Offering`` and ``Plan``, which structure does not import)
    are set when it was imported through the marketplace."""

    resource: "BaseResource"
    offering: "Model | None" = None
    plan: "Model | None" = None
