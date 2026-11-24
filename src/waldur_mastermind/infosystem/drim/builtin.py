"""The DR service that runs in Waldur's own workers.

It is a DR service like any other: it claims an operation through
``protocol.claim`` and reports only through ``protocol.apply_event``, with the
same events and the same §9.5 boundary. What it does in between stays here
and in the package's ``logs/``.

**Backup** (milestone 1) uses the OpenStack APIs only, so it works against
any OpenStack with the tenant's credentials and no access to the storage
backend: per volume, a Cinder snapshot, a temporary volume from it, Cinder's
upload-to-image (raw; ``openstack image create --volume`` is broken on
RHOSP 17), then the Glance image streamed into the package. It is slow — the
download moves the volume's provisioned size (measured: ~560 s per 10 GiB on
the lab) — which is why a DR service next to the storage exports natively.

Consistency is recorded, not assumed (§6.6): ``crash`` takes every volume's
snapshot in one tight loop (``independent-snapshots``, order-dependent, so
never reported ``quiesced``); ``quiesced`` powers the infosystem's VMs off,
snapshots them and starts them again in boot order (``vm-poweroff``, the only
order-independent method available without a guest agent).

Every temporary snapshot, volume and image is deleted, and a stopped VM
started again, on every exit path.
"""

from __future__ import annotations

import copy
import logging
import time
from datetime import UTC, datetime

from cinderclient import exceptions as cinder_exceptions
from glanceclient import exc as glance_exceptions

from waldur_core import __version__ as waldur_version
from waldur_core.core.utils import get_system_robot
from waldur_mastermind.marketplace.s3client.client import (
    S3ClientError,
    S3ConnectionError,
    S3TimeoutError,
)
from waldur_openstack import models as openstack_models
from waldur_openstack.backend import get_tenant_session
from waldur_openstack.session import (
    get_cinder_client,
    get_glance_client,
    get_nova_client,
)

from .. import enums, models
from . import manifest as manifest_module
from . import package, protocol

logger = logging.getLogger(__name__)

POLL_SECONDS = 3
SNAPSHOT_TIMEOUT = 30 * 60
VOLUME_TIMEOUT = 30 * 60
IMAGE_TIMEOUT = 3 * 60 * 60
SERVER_TIMEOUT = 15 * 60

STORAGE_ERRORS = (S3ClientError, S3ConnectionError, S3TimeoutError)


class Aborted(Exception):
    pass


class Precondition(Exception):
    pass


class Cloud:
    """The OpenStack calls a capture needs, with the tenant's own session."""

    def __init__(self, tenant: openstack_models.Tenant):
        session = get_tenant_session(tenant)
        self.cinder = get_cinder_client(session)
        self.glance = get_glance_client(session)
        self.nova = get_nova_client(session)

    def _wait(self, read, wanted, timeout, what):
        deadline = time.monotonic() + timeout
        while True:
            status = read()
            if status in wanted:
                return status
            if status in ("error", "ERROR", "killed", "deleted"):
                raise RuntimeError(f"{what} went to {status}")
            if time.monotonic() > deadline:
                raise TimeoutError(f"{what} still {status}")
            time.sleep(POLL_SECONDS)

    def snapshot(self, volume_id: str, name: str) -> str:
        return self.cinder.volume_snapshots.create(volume_id, force=True, name=name).id

    def wait_snapshot(self, snapshot_id: str):
        self._wait(
            lambda: self.cinder.volume_snapshots.get(snapshot_id).status,
            ("available",),
            SNAPSHOT_TIMEOUT,
            f"snapshot {snapshot_id}",
        )

    def volume_from_snapshot(self, snapshot_id: str, name: str) -> str:
        snapshot = self.cinder.volume_snapshots.get(snapshot_id)
        volume = self.cinder.volumes.create(
            size=snapshot.size, snapshot_id=snapshot_id, name=name
        )
        self.wait_volume(volume.id)
        return volume.id

    def wait_volume(self, volume_id: str):
        self._wait(
            lambda: self.cinder.volumes.get(volume_id).status,
            ("available",),
            VOLUME_TIMEOUT,
            f"volume {volume_id}",
        )

    def upload_to_image(self, volume_id: str, name: str) -> str:
        volume = self.cinder.volumes.get(volume_id)
        _, body = self.cinder.volumes.upload_to_image(
            volume, False, name, "bare", "raw"
        )
        image_id = body["os-volume_upload_image"]["image_id"]
        self._wait(
            lambda: self.glance.images.get(image_id).status,
            ("active",),
            IMAGE_TIMEOUT,
            f"image {image_id}",
        )
        self.wait_volume(volume_id)
        return image_id

    def image_chunks(self, image_id: str):
        return self.glance.images.data(image_id)

    def delete_image(self, image_id: str):
        try:
            self.glance.images.delete(image_id)
        except glance_exceptions.NotFound:
            pass

    def delete_volume(self, volume_id: str):
        try:
            self.cinder.volumes.delete(volume_id)
        except cinder_exceptions.NotFound:
            pass

    def delete_snapshot(self, snapshot_id: str):
        try:
            self.cinder.volume_snapshots.delete(snapshot_id)
        except cinder_exceptions.NotFound:
            pass

    def server_status(self, server_id: str) -> str:
        return self.nova.servers.get(server_id).status

    def stop(self, server_id: str):
        if self.server_status(server_id) != "SHUTOFF":
            self.nova.servers.stop(server_id)
        self._wait(
            lambda: self.server_status(server_id),
            ("SHUTOFF",),
            SERVER_TIMEOUT,
            f"server {server_id}",
        )

    def start(self, server_id: str):
        if self.server_status(server_id) == "SHUTOFF":
            self.nova.servers.start(server_id)


class Emitter:
    """Posts events for the operation through the protocol, numbering them."""

    def __init__(self, operation, user):
        self.operation, self.user = operation, user
        self.seq = operation.last_seq

    def __call__(self, event: str, **fields):
        self.seq += 1
        protocol.apply_event(
            self.operation,
            self.user,
            {
                "protocolVersion": enums.DRIM_PROTOCOL_VERSION,
                "taskId": self.operation.uuid.hex,
                "seq": self.seq,
                "event": event,
                "emittedAt": datetime.now(UTC).isoformat(),
                **fields,
            },
        )


def revision_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%SZ")


class Backup:
    """One backup run: the infosystem's VMs as one package revision."""

    def __init__(
        self, operation: models.DROperation, emit: Emitter, cloud_factory=Cloud
    ):
        self.operation, self.emit = operation, emit
        self.cloud_factory = cloud_factory
        self.journal: list[str] = []
        self.started = time.monotonic()

    def log(self, line: str):
        self.journal.append(f"{time.monotonic() - self.started:8.1f}s {line}")

    def check_abort(self):
        if protocol.abort_requested(self.operation):
            raise Aborted()

    def _vms(self, manifest: dict):
        """Each VM component with its instance, cloud and volumes in disk order."""
        result, clouds = [], {}
        for component in manifest["spec"]["components"]:
            if component.get("type") != "vm":
                continue
            server_id = component["source"]["serverId"]
            instance = (
                openstack_models.Instance.objects.filter(backend_id=server_id)
                .select_related("tenant")
                .first()
            )
            if instance is None:
                raise Precondition(f"{component['name']}: the instance is gone")
            volumes = manifest_module.ordered_volumes(instance)
            if len(volumes) != len(component["disks"]):
                raise Precondition(
                    f"{component['name']}: its volumes changed since the manifest"
                )
            if instance.tenant_id not in clouds:
                clouds[instance.tenant_id] = self.cloud_factory(instance.tenant)
            result.append((component, instance, clouds[instance.tenant_id], volumes))
        return result

    def run(self):
        operation = self.operation
        policy = operation.infosystem.dr_policy
        store = policy.store
        if store is None:
            raise Precondition("the DR policy names no package store")
        manifest = copy.deepcopy(operation.manifest)
        vms = self._vms(manifest)
        quiesced = (
            manifest["spec"]["components"][0].get("consistency", {}).get("requested")
            == enums.DRConsistency.QUIESCED
        )

        client = package.client_for(store)
        writer = package.PackageWriter(
            client, store.bucket, manifest["metadata"]["id"], revision_now()
        )
        snapshots: list[tuple[Cloud, str]] = []
        volumes: list[tuple[Cloud, str]] = []
        images: list[tuple[Cloud, str]] = []
        stopped: list[tuple[Cloud, str, int]] = []
        try:
            # --- snapshot: all of them together, as close in time as possible
            self.emit("progress", stage=enums.DRStages.SNAPSHOT, progressPercent=2)
            if quiesced:
                for component, instance, cloud, _ in vms:
                    cloud.stop(instance.backend_id)
                    stopped.append(
                        (cloud, instance.backend_id, component["restore"]["bootOrder"])
                    )
                    self.log(f"stopped {component['name']}")
            taken = {}
            first = last = None
            for component, instance, cloud, ordered in vms:
                for index, volume in enumerate(ordered):
                    snapshot_id = cloud.snapshot(
                        volume.backend_id,
                        f"drim-{operation.uuid.hex[:8]}-{component['name']}-{index}",
                    )
                    now = time.monotonic()
                    first = first or now
                    last = now
                    snapshots.append((cloud, snapshot_id))
                    taken[(component["name"], index)] = snapshot_id
            for cloud, snapshot_id in snapshots:
                cloud.wait_snapshot(snapshot_id)
            skew_ms = int(((last or 0) - (first or 0)) * 1000)
            self.log(f"{len(snapshots)} snapshots, {skew_ms} ms apart at most")
            for cloud, server_id, _ in sorted(stopped, key=lambda s: s[2]):
                cloud.start(server_id)
                self.log(f"started {server_id}")
            stopped.clear()
            consistency = {
                "achieved": enums.DRConsistency.QUIESCED if quiesced else "crash",
                "method": "vm-poweroff" if quiesced else "independent-snapshots",
            }
            if not quiesced:
                consistency["skewObservedMs"] = skew_ms

            # --- upload: each snapshot through a temporary volume and image
            total = len(snapshots) or 1
            done = 0
            for component, instance, cloud, ordered in vms:
                component["consistency"].update(consistency)
                for index, volume in enumerate(ordered):
                    self.check_abort()
                    snapshot_id = taken[(component["name"], index)]
                    name = f"drim-{operation.uuid.hex[:8]}-{component['name']}-{index}"
                    temporary = cloud.volume_from_snapshot(snapshot_id, name)
                    volumes.append((cloud, temporary))
                    image_id = cloud.upload_to_image(temporary, name)
                    images.append((cloud, image_id))
                    path = f"snapshots/vm/{component['name']}/disk-{index}"
                    stream = writer.stream(path)
                    try:
                        for chunk in cloud.image_chunks(image_id):
                            stream.write(chunk)
                        entry = stream.finish()
                    except BaseException:
                        stream.abort()
                        raise
                    writer.add_streamed(path, entry)
                    writer.put_json(
                        f"{path}.meta.json",
                        {
                            "role": component["disks"][index]["role"],
                            "name": component["disks"][index]["name"],
                            "virtualSizeBytes": entry["uncompressedSizeBytes"],
                            "format": entry["format"],
                            "compression": entry["compression"],
                            "uncompressedSha256": entry["uncompressedSha256"],
                            "source": {
                                "volumeId": volume.backend_id,
                                "snapshotId": snapshot_id,
                            },
                        },
                    )
                    self.log(
                        f"{path}: {entry['uncompressedSizeBytes']} B raw, "
                        f"{entry['sizeBytes']} B gzip"
                    )
                    done += 1
                    self.emit(
                        "progress",
                        stage=enums.DRStages.UPLOAD,
                        progressPercent=min(95, 5 + int(90 * done / total)),
                    )
                    cloud.delete_image(image_id)
                    images.remove((cloud, image_id))
                    cloud.delete_volume(temporary)
                    volumes.remove((cloud, temporary))

            self.emit("progress", stage=enums.DRStages.UPLOAD, progressPercent=96)
            writer.put(
                "logs/backup.log",
                "\n".join(self.journal).encode() + b"\n",
                "text/plain",
            )
            stored = writer.finish(
                manifest,
                capture={"mode": "full", "method": "volume-upload-to-image"},
                producer={
                    "name": "waldur-mastermind built-in DR service",
                    "version": waldur_version,
                },
                tools={
                    "waldur-mastermind": waldur_version,
                    "export": "cinder upload-to-image (raw), glance image-data",
                    "compression": "zlib gzip, level 1",
                },
                encryption=store.encryption,
            )
            self.emit(
                "package-stored",
                consistency={
                    component["name"]: component["consistency"]
                    for component, _, _, _ in vms
                },
                **stored,
            )
        finally:
            for cloud, server_id, _ in sorted(stopped, key=lambda s: s[2]):
                try:
                    cloud.start(server_id)
                except Exception:  # noqa: BLE001 — cleanup goes on regardless
                    logger.exception("DR backup could not restart %s", server_id)
            for cloud, image_id in images:
                try:
                    cloud.delete_image(image_id)
                except Exception:  # noqa: BLE001
                    logger.exception("DR backup could not delete image %s", image_id)
            for cloud, volume_id in volumes:
                try:
                    cloud.delete_volume(volume_id)
                except Exception:  # noqa: BLE001
                    logger.exception("DR backup could not delete volume %s", volume_id)
            for cloud, snapshot_id in snapshots:
                try:
                    cloud.delete_snapshot(snapshot_id)
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "DR backup could not delete snapshot %s", snapshot_id
                    )


def run(operation_uuid: str, cloud_factory=Cloud):
    """Claim and execute one operation for the built-in DR service."""
    operation = models.DROperation.objects.filter(
        uuid=operation_uuid, executor=enums.DRExecutors.BUILTIN
    ).first()
    if operation is None or operation.state in enums.DRStates.TERMINAL:
        return
    robot = get_system_robot()
    if not protocol.claim(operation, robot):
        return
    emit = Emitter(operation, robot)
    emit("accepted")
    emit("started", stage=enums.DRStages.SNAPSHOT)
    try:
        if operation.operation != enums.DROperations.BACKUP:
            raise Precondition(
                f"the built-in DR service cannot {operation.operation} yet"
            )
        Backup(operation, emit, cloud_factory).run()
    except Aborted:
        emit("aborted")
        return
    except Precondition as e:
        logger.warning("DR operation %s: %s", operation.uuid.hex, e)
        emit("failed", reasonCode=enums.DRReasonCodes.PRECONDITION_FAILED)
        return
    except STORAGE_ERRORS:
        logger.exception("DR operation %s: package store error", operation.uuid.hex)
        emit("failed", reasonCode=enums.DRReasonCodes.STORAGE_ERROR)
        return
    except Exception:
        logger.exception("DR operation %s failed", operation.uuid.hex)
        emit("failed", reasonCode=enums.DRReasonCodes.INTERNAL_ERROR)
        return
    emit("completed")
