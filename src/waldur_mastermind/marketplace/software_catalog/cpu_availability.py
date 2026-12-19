"""Which software versions run on given CPUs, and which an offering's links allow.

A version is built for CPUs through its ``cpu_architecture`` targets. An
offering's link to a catalog (``OfferingSoftwareCatalog``) may restrict the
catalog to CPU families and microarchitectures; each link's restriction
applies to its own catalog only, so restricting EESSI to ``x86_64`` leaves a
linked Spack whole.
"""

from dataclasses import dataclass

from django.db.models import Exists, OuterRef, Q

from . import models


def cpu_available_versions(value: list[str], microarchitecture: bool = False) -> Q:
    """Versions available for any of the given CPU families or microarchitectures.

    A version of a pushed catalog without CPU targets is of unknown
    architecture, as a site agent pushes it from its module tree, and counts
    as available on every CPU. Upstream catalogs are not widened: Spack
    versions carry no CPU targets and so match no CPU filter, as before
    catalogs could be pushed. A CPU target without a microarchitecture
    matches every requested microarchitecture: no microarchitecture is mapped
    to its family, so a client bounds it to one family by also sending
    ``cpu_family``.
    """
    cpu_targets = models.SoftwareTarget.objects.filter(
        version=OuterRef("pk"), target_type="cpu_architecture"
    )
    if microarchitecture:
        matching = cpu_targets.filter(
            Q(target_subtype__in=value) | Q(target_subtype="")
        )
    else:
        matching = cpu_targets.filter(target_name__in=value)
    unknown_architecture = ~Q(Exists(cpu_targets)) & Q(package__catalog__pushed=True)
    return Q(Exists(matching)) | unknown_architecture


def link_allowed_versions(link: models.OfferingSoftwareCatalog) -> Q | None:
    """Versions of the link's catalog the link's CPU restriction allows.

    None when it allows every version: the catalog has no CPU target
    restrictions (Spack, conda), or the link sets neither list. Otherwise a
    version passes each list the link sets, as ``cpu_available_versions``
    decides it.
    """
    if not link.catalog.supports_cpu_target_restrictions:
        return None
    condition = Q()
    if link.enabled_cpu_family:
        condition &= cpu_available_versions(link.enabled_cpu_family)
    if link.enabled_cpu_microarchitectures:
        condition &= cpu_available_versions(
            link.enabled_cpu_microarchitectures, microarchitecture=True
        )
    return condition or None


@dataclass(frozen=True)
class OfferingCpuRule:
    """What an offering's catalog links allow by CPU.

    An offering links a catalog at most once. Rows of catalogs the offering
    does not link match nothing.
    """

    unrestricted_catalog_ids: tuple[int, ...]
    # Versions of the restricted catalogs their link allows; None when no
    # link restricts.
    restricted_versions: Q | None

    @classmethod
    def for_offering(cls, offering_uuid) -> "OfferingCpuRule":
        links = models.OfferingSoftwareCatalog.objects.filter(
            offering__uuid=offering_uuid
        ).select_related("catalog")
        unrestricted = []
        restricted = None
        for link in links:
            condition = link_allowed_versions(link)
            if condition is None:
                unrestricted.append(link.catalog_id)
            else:
                allowed = Q(package__catalog_id=link.catalog_id) & condition
                restricted = allowed if restricted is None else restricted | allowed
        return cls(tuple(unrestricted), restricted)

    def versions(self) -> Q:
        """SoftwareVersion rows the link to their catalog allows."""
        allowed = Q(package__catalog_id__in=self.unrestricted_catalog_ids)
        if self.restricted_versions is not None:
            allowed |= self.restricted_versions
        return allowed

    def packages(self) -> Q:
        """SoftwarePackage rows to list.

        Every package of an unrestricted catalog, with versions or not; a
        package of a restricted one only with a version its link allows.
        """
        allowed = Q(catalog_id__in=self.unrestricted_catalog_ids)
        if self.restricted_versions is not None:
            allowed |= Q(
                Exists(
                    models.SoftwareVersion.objects.filter(
                        package=OuterRef("pk")
                    ).filter(self.restricted_versions)
                )
            )
        return allowed
