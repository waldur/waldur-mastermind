"""What a pull from OpenStack found out about a tenant or a volume.

The backend and its Celery tasks publish these (``waldur_core.core.events``)
once a pull is done, outside any command's transaction. ``marketplace_openstack``
subscribes to keep the marketplace side in step: the subscribers that write
marketplace rows subscribe in the transaction, so they run at once, as the
signals they replace did, and a failure still fails the pull; the one that only
queues a Celery task subscribes on commit.

The events carry the instance: the subscribers run in the same process and
read the tenant or volume as pulled. Nothing is published under
``skip_side_effects()``.
"""

import dataclasses
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from waldur_openstack.models import Tenant, Volume


@dataclasses.dataclass(frozen=True, kw_only=True)
class TenantPulled:
    """The tenant is in step with OpenStack: a pull of it succeeded, or it
    was just created there."""

    tenant: "Tenant"


@dataclasses.dataclass(frozen=True, kw_only=True)
class TenantResourcesPulled:
    """The tenant's volumes, snapshots and instances known to Waldur were
    refreshed. Those created outside Waldur are not imported yet."""

    tenant: "Tenant"


@dataclasses.dataclass(frozen=True, kw_only=True)
class TenantQuotasPulled:
    """The tenant's quota limits and usages were read from OpenStack, whether
    or not any of them changed."""

    tenant: "Tenant"


@dataclasses.dataclass(frozen=True, kw_only=True)
class TenantMissingInBackend:
    """OpenStack has no project for the tenant any more."""

    tenant: "Tenant"


@dataclasses.dataclass(frozen=True, kw_only=True)
class VolumePulled:
    """The volume's fields were refreshed from OpenStack."""

    volume: "Volume"
