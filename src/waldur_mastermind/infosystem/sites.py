"""Where an offering's resources run: the failure domain they share, and the
jurisdiction their data stays in.

A site is resolved, in order, from:

1. the offering's own ``OfferingSite`` mapping, set by an administrator;
2. its parent offering's mapping, or else the parent offering itself: the
   per-tenant child offerings of an OpenStack offering (instances, volumes)
   all run where their parent does;
3. the offering itself.

The site's name is the mapping's site, or else that offering's name; its
jurisdiction the mapping's, or else that offering's country (the child's
when the parent states none), or else unknown. Two offerings share a site
when they resolve to the same mapped site, or to the same offering.

For now only OpenStack offerings span sites (``spanned_site``): a tenant, or
the instances and volumes in it. A resource of any other offering (a managed
service, a support offering) is no failure domain of its own, so the sites an
infosystem spans leave it out rather than count each such offering as one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, overload

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.catalog.models import Offering

# What to select_related on an offering, prefixed with its path, so that
# resolving its site reads nothing more.
RELATED = ("infosystem_site", "parent", "parent__infosystem_site")

# The offering types of OpenStack: the provider's, its tenants and the
# per-tenant offerings of instances and volumes.
OPENSTACK_TYPE_PREFIX = "OpenStack."


@dataclass(frozen=True)
class Site:
    # What tells two sites apart: a mapped site by its name, an unmapped one
    # by the offering it stands for.
    key: str
    name: str = field(compare=False)
    jurisdiction: str = field(compare=False)


def related(prefix: str = "") -> list[str]:
    """``RELATED`` under ``prefix``, for select_related."""
    return [f"{prefix}__{path}" if prefix else path for path in RELATED]


def _mapping(offering):
    # A missing one-to-one raises a subclass of AttributeError.
    return getattr(offering, "infosystem_site", None) if offering else None


@overload
def site_of(offering: None) -> None: ...
@overload
def site_of(offering: Offering) -> Site: ...
def site_of(offering: Offering | None) -> Site | None:
    """The site of ``offering``'s resources; None without an offering."""
    if offering is None:
        return None
    parent = offering.parent if offering.parent_id else None
    for mapped in (_mapping(offering), _mapping(parent)):
        if mapped is not None:
            return Site(
                key=f"site:{mapped.site}",
                name=mapped.site,
                jurisdiction=mapped.jurisdiction
                or (parent.country if parent else "")
                or offering.country
                or "",
            )
    home = parent or offering
    return Site(
        key=f"offering:{home.pk}",
        name=home.name,
        jurisdiction=home.country or offering.country or "",
    )


def is_openstack(offering) -> bool:
    """Whether ``offering`` or its parent is an OpenStack offering."""
    if offering is None:
        return False
    parent = offering.parent if offering.parent_id else None
    return any(
        (item.type or "").startswith(OPENSTACK_TYPE_PREFIX)
        for item in (offering, parent)
        if item is not None
    )


def spanned_site(offering) -> Site | None:
    """The site ``offering``'s resources add to an infosystem's sites: its
    ``site_of`` when it is an OpenStack offering, else None."""
    return site_of(offering) if is_openstack(offering) else None
