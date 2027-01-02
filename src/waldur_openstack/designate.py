"""
Designate (DNS) API client, and the sync of a tenant's zones and recordsets.
"""

import logging
from contextlib import contextmanager

from django.db import transaction
from keystoneauth1 import exceptions as keystone_exceptions
from openstack import exceptions as openstack_exceptions
from openstack.connection import Connection

from waldur_core.core.enums import CoreStates
from waldur_core.structure.utils import update_pulled_fields
from waldur_openstack import enums, models
from waldur_openstack.exceptions import OpenStackBackendError
from waldur_openstack.session import create_session, get_credentials, get_verify_ssl

logger = logging.getLogger(__name__)

# Designate applies changes asynchronously: a zone or recordset is PENDING until
# its pool has it, then ACTIVE. A create or update waits for that, so the
# resource is not reported OK before it resolves.
WAIT_INTERVAL = 2
WAIT_TIMEOUT = 300

SERVICE_TYPE = "dns"


def get_designate_client(tenant):
    return DesignateClient(tenant)


@contextmanager
def designate_backend_errors():
    try:
        yield
    except (
        openstack_exceptions.SDKException,
        keystone_exceptions.ClientException,
    ) as e:
        raise OpenStackBackendError(e)


class DesignateClient:
    def __init__(self, tenant: models.Tenant):
        self.tenant = tenant
        self._connection = None
        self._dns_proxy = None
        self._is_available = None

    def _get_connection(self):
        if not self._connection:
            # Admin credentials of the service settings, scoped to the tenant's
            # project, as for Octavia: Designate scopes zones to the token's
            # project, so this sees and creates exactly the tenant's zones.
            credentials = get_credentials(self.tenant.service_settings)
            credentials.pop("project_name", None)
            credentials.pop("project_domain_name", None)
            credentials["project_id"] = self.tenant.backend_id
            verify = get_verify_ssl(self.tenant.service_settings)
            # An explicit session rather than openstack.connect(verify=...),
            # which installs a process-global warning filter when verify is off
            # (see octavia.py).
            session = create_session(credentials, verify)
            self._connection = Connection(session=session)
        return self._connection

    @property
    def dns(self):
        if not self._dns_proxy:
            if not self.is_available():
                raise OpenStackBackendError(
                    "Designate DNS service is not available for tenant %s."
                    % self.tenant
                )
            self._dns_proxy = self._get_connection().dns
        return self._dns_proxy

    def is_available(self) -> bool:
        """Whether the Designate (dns) service is in the catalog."""
        if self._is_available is None:
            self._is_available = self._check_availability()
        return self._is_available

    def _check_availability(self) -> bool:
        try:
            conn = self._get_connection()
            # The keystone catalog, not Connection.has_service(), which logs a
            # warning on every miss: this runs for each tenant on every pull.
            return bool(
                conn.session.get_endpoint(
                    service_type=SERVICE_TYPE,
                    interface=conn.config.get_interface(SERVICE_TYPE),
                    region_name=conn.config.get_region_name(SERVICE_TYPE),
                )
            )
        except keystone_exceptions.EndpointNotFound:
            return False
        except Exception as e:
            logger.warning(
                "Failed to check Designate availability for tenant %s: %s",
                self.tenant,
                e,
            )
            return False

    def _wait_active(self, resource):
        return self.dns.wait_for_status(
            resource,
            status="ACTIVE",
            failures=["ERROR"],
            interval=WAIT_INTERVAL,
            wait=WAIT_TIMEOUT,
        )

    # Zones

    def list_zones(self):
        return list(self.dns.zones())

    def create_zone(self, zone: models.DnsZone):
        attrs = {
            "name": zone.name,
            "email": zone.email,
            "type": zone.zone_type,
        }
        # 0 is a valid TTL.
        if zone.ttl is not None:
            attrs["ttl"] = zone.ttl
        if zone.description:
            attrs["description"] = zone.description
        backend_zone = self.dns.create_zone(**attrs)
        # The id goes in before the wait, so a zone that never turns ACTIVE can
        # still be pulled and deleted.
        zone.backend_id = backend_zone.id
        zone.save(update_fields=["backend_id"])
        backend_zone = self._wait_active(backend_zone)
        apply_backend_zone(zone, backend_zone)
        zone.save()
        self.pull_recordsets(zone)

    def update_zone(self, zone: models.DnsZone):
        attrs = {
            "email": zone.email,
            "description": zone.description or None,
        }
        # 0 is a valid TTL.
        if zone.ttl is not None:
            attrs["ttl"] = zone.ttl
        backend_zone = self.dns.update_zone(zone.backend_id, **attrs)
        backend_zone = self._wait_active(backend_zone)
        apply_backend_zone(zone, backend_zone)
        zone.save()

    def delete_zone(self, zone: models.DnsZone):
        # Its shares go with it: Designate refuses a shared zone otherwise.
        self.dns.delete_zone(zone.backend_id, ignore_missing=True, delete_shares=True)

    def pull_zone(self, zone: models.DnsZone):
        backend_zone = self.dns.get_zone(zone.backend_id)
        imported = models.DnsZone()
        apply_backend_zone(imported, backend_zone)
        update_pulled_fields(zone, imported, models.DnsZone.get_backend_fields())
        self.pull_recordsets(zone)
        if zone.is_owned:
            self.pull_shares(zone)

    # Shares

    def create_share(self, zone: models.DnsZone, target_project_id: str):
        self.dns.create_zone_share(zone.backend_id, target_project_id=target_project_id)
        self.pull_shares(zone)
        self.pull_zone_flags(zone)

    def delete_share(self, zone: models.DnsZone, target_project_id: str):
        for share in self.dns.zone_shares(
            zone.backend_id, target_project_id=target_project_id
        ):
            self.dns.delete_zone_share(zone.backend_id, share.id, ignore_missing=True)
        self.pull_shares(zone)
        self.pull_zone_flags(zone)

    def project_has_recordsets(self, zone: models.DnsZone, project_id: str) -> bool:
        """Whether the project has recordsets of its own in the zone, as
        Designate has them now: Waldur's copy is as old as the last pull."""
        with designate_backend_errors():
            return any(
                getattr(recordset, "project_id", "") == project_id
                for recordset in self.dns.recordsets(zone.backend_id)
            )

    def pull_shares(self, zone: models.DnsZone):
        backend_shares = list(self.dns.zone_shares(zone.backend_id))
        with transaction.atomic():
            sync_zone_shares(zone, backend_shares)

    def pull_zone_flags(self, zone: models.DnsZone):
        backend_zone = self.dns.get_zone(zone.backend_id)
        zone.is_shared = bool(backend_zone.is_shared)
        zone.save(update_fields=["is_shared"])

    # Recordsets

    def create_recordset(self, recordset: models.DnsRecordSet):
        attrs = {
            "name": recordset.name,
            "type": recordset.record_type,
            "records": list(recordset.records),
        }
        if recordset.ttl is not None:
            attrs["ttl"] = recordset.ttl
        if recordset.description:
            attrs["description"] = recordset.description
        backend_recordset = self.dns.create_recordset(
            recordset.zone.backend_id, **attrs
        )
        recordset.backend_id = backend_recordset.id
        recordset.save(update_fields=["backend_id"])
        backend_recordset = self._wait_active(backend_recordset)
        apply_backend_recordset(recordset, backend_recordset)
        recordset.save()

    def update_recordset(self, recordset: models.DnsRecordSet):
        backend_recordset = self.dns.get_recordset(
            recordset.backend_id, recordset.zone.backend_id
        )
        backend_recordset = self.dns.update_recordset(
            backend_recordset,
            records=list(recordset.records),
            ttl=recordset.ttl,
            description=recordset.description or None,
        )
        backend_recordset = self._wait_active(backend_recordset)
        apply_backend_recordset(recordset, backend_recordset)
        recordset.save()

    def delete_recordset(self, recordset: models.DnsRecordSet):
        try:
            self.dns.delete_recordset(
                recordset.backend_id,
                zone=recordset.zone.backend_id,
                ignore_missing=True,
            )
        except openstack_exceptions.NotFoundException:
            # delete_recordset looks the recordset up first, and that lookup
            # does not honour ignore_missing: gone is what was asked for.
            pass

    def pull_recordset(self, recordset: models.DnsRecordSet):
        backend_recordset = self.dns.get_recordset(
            recordset.backend_id, recordset.zone.backend_id
        )
        imported = models.DnsRecordSet(zone=recordset.zone)
        apply_backend_recordset(imported, backend_recordset)
        update_pulled_fields(
            recordset, imported, models.DnsRecordSet.get_backend_fields()
        )

    def pull_recordsets(self, zone: models.DnsZone):
        """Bring the zone's recordsets in line with Designate: import new ones,
        update stable ones and drop those Designate no longer has."""
        backend_recordsets = list(self.dns.recordsets(zone.backend_id))
        with transaction.atomic():
            sync_zone_recordsets(zone, backend_recordsets)

    # Tenant

    def pull_tenant_zones(self):
        backend_zones = self.list_zones()
        with transaction.atomic():
            zones = sync_tenant_zones(self.tenant, backend_zones)
        for zone in zones:
            try:
                with designate_backend_errors():
                    self.pull_recordsets(zone)
                    if zone.is_owned:
                        self.pull_shares(zone)
            except OpenStackBackendError as e:
                logger.warning("Failed to pull DNS zone %s: %s", zone, e)

    def delete_tenant_zones(self):
        """Delete the zones the tenant owns, with their shares, and its own
        recordsets in zones other projects share with it. A shared zone is the
        owner's: it stays."""
        for backend_zone in self.list_zones():
            if backend_zone.project_id and backend_zone.project_id != (
                self.tenant.backend_id
            ):
                for backend_recordset in self.dns.recordsets(backend_zone.id):
                    if backend_recordset.project_id == self.tenant.backend_id:
                        self.dns.delete_recordset(
                            backend_recordset, zone=backend_zone.id, ignore_missing=True
                        )
                continue
            logger.info(
                "Deleting DNS zone %s of tenant %s",
                backend_zone.name,
                self.tenant.backend_id,
            )
            self.dns.delete_zone(
                backend_zone.id, ignore_missing=True, delete_shares=True
            )


def apply_backend_zone(zone: models.DnsZone, backend_zone):
    zone.backend_id = backend_zone.id
    zone.name = backend_zone.name
    zone.description = backend_zone.description or ""
    zone.email = backend_zone.email or ""
    zone.ttl = backend_zone.ttl
    zone.zone_type = backend_zone.type or enums.DnsZoneTypes.PRIMARY
    zone.serial = backend_zone.serial
    zone.backend_status = backend_zone.status or ""
    zone.owner_project_id = backend_zone.project_id or ""
    zone.is_shared = bool(getattr(backend_zone, "is_shared", False))


def apply_backend_recordset(recordset: models.DnsRecordSet, backend_recordset):
    recordset.backend_id = backend_recordset.id
    recordset.name = backend_recordset.name
    recordset.description = backend_recordset.description or ""
    recordset.record_type = backend_recordset.type
    recordset.records = list(backend_recordset.records or [])
    recordset.ttl = backend_recordset.ttl
    recordset.backend_status = backend_recordset.status or ""
    recordset.owner_project_id = backend_recordset.project_id or ""


def _stable(resource) -> bool:
    return resource.state in (CoreStates.OK, CoreStates.ERRED)


def sync_tenant_zones(tenant: models.Tenant, backend_zones) -> list[models.DnsZone]:
    """Import, update and drop the tenant's zones to match ``backend_zones``.

    Zones in a transitional state are left to the operation running on them.
    A zone Designate is deleting counts as gone. Returns the tenant's zones
    that exist in Designate.
    """
    backend_zones = [z for z in backend_zones if getattr(z, "action", "") != "DELETE"]
    local = {z.backend_id: z for z in tenant.dns_zones.filter(backend_id__isnull=False)}
    zones = []
    for backend_zone in backend_zones:
        zone = local.get(backend_zone.id)
        if zone is None:
            zone = models.DnsZone(
                tenant=tenant,
                service_settings=tenant.service_settings,
                project=tenant.project,
                state=CoreStates.OK,
            )
            apply_backend_zone(zone, backend_zone)
            zone.save()
            logger.info("DNS zone %s has been imported from Designate.", zone.name)
        elif _stable(zone):
            imported = models.DnsZone()
            apply_backend_zone(imported, backend_zone)
            update_pulled_fields(zone, imported, models.DnsZone.get_backend_fields())
        zones.append(zone)

    remote_ids = {z.id for z in backend_zones}
    # A zone without a backend_id never reached Designate: an ERRED one is a
    # failed create, kept so the user sees it.
    stale = tenant.dns_zones.filter(
        state__in=[CoreStates.OK, CoreStates.ERRED], backend_id__isnull=False
    ).exclude(backend_id__in=remote_ids)
    for zone in stale:
        logger.info("DNS zone %s has been cleaned from cache.", zone.name)
    stale.delete()
    return zones


def sync_zone_recordsets(zone: models.DnsZone, backend_recordsets):
    """Import, update and drop the zone's recordsets to match Designate."""
    local = {
        rs.backend_id: rs for rs in zone.recordsets.filter(backend_id__isnull=False)
    }
    for backend_recordset in backend_recordsets:
        recordset = local.get(backend_recordset.id)
        if recordset is None:
            recordset = models.DnsRecordSet(
                zone=zone,
                tenant=zone.tenant,
                service_settings=zone.service_settings,
                project=zone.project,
                state=CoreStates.OK,
            )
            apply_backend_recordset(recordset, backend_recordset)
            recordset.save()
        elif _stable(recordset):
            imported = models.DnsRecordSet(zone=zone)
            apply_backend_recordset(imported, backend_recordset)
            update_pulled_fields(
                recordset, imported, models.DnsRecordSet.get_backend_fields()
            )

    remote_ids = {rs.id for rs in backend_recordsets}
    zone.recordsets.filter(
        state__in=[CoreStates.OK, CoreStates.ERRED], backend_id__isnull=False
    ).exclude(backend_id__in=remote_ids).delete()


def sync_zone_shares(zone: models.DnsZone, backend_shares):
    """Bring the zone's shares in line with Designate. The target tenant is
    resolved when Waldur has the target project as a tenant of the same cloud."""
    remote = {share.target_project_id: share for share in backend_shares}
    zone.shares.exclude(target_project_id__in=remote).delete()
    tenants = {
        tenant.backend_id: tenant
        for tenant in models.Tenant.objects.filter(
            service_settings=zone.service_settings, backend_id__in=remote
        )
    }
    for target_project_id, backend_share in remote.items():
        models.DnsZoneShare.objects.update_or_create(
            zone=zone,
            target_project_id=target_project_id,
            defaults={
                "backend_id": backend_share.id,
                "target_tenant": tenants.get(target_project_id),
            },
        )
