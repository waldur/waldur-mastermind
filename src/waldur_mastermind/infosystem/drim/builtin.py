"""The DR service that runs in Waldur's own workers.

It is a DR service like any other: it claims an operation through
``protocol.claim`` and reports only through ``protocol.apply_event``, with the
same events and the same §9.5 boundary. What it does in between stays here
and in the package's ``logs/``.

**Backup** (milestone 1) uses the OpenStack APIs only, so it works against
any OpenStack with the tenant's credentials and no access to the storage
backend. Per volume a Cinder snapshot, then a temporary volume from it, and
the bytes reach the package one of two ways:

- **transfer VM** (when the store names a ``transfer_network``): the
  temporary volumes are attached to a short-lived VM in the same tenant that
  writes them to the store on presigned URLs (``transfer``), so disk bytes
  never pass through Waldur;
- **through Waldur**: Cinder's upload-to-image (raw; ``openstack image create
  --volume`` is broken on RHOSP 17), then the Glance image streamed into the
  package by the worker. It needs nothing in the cloud, but moves every byte
  twice over the worker's network.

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
from novaclient import exceptions as nova_exceptions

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
from . import package, protocol, transfer

logger = logging.getLogger(__name__)

POLL_SECONDS = 3
SNAPSHOT_TIMEOUT = 30 * 60
VOLUME_TIMEOUT = 30 * 60
IMAGE_TIMEOUT = 3 * 60 * 60
SERVER_TIMEOUT = 15 * 60
TRANSFER_POLL_SECONDS = 15
TRANSFER_TIMEOUT = transfer.URL_LIFETIME_SECONDS

STORAGE_ERRORS = (S3ClientError, S3ConnectionError, S3TimeoutError)


class TransferFailed(Exception):
    """The transfer VM failed; ``reason`` is the error it reported, if any."""

    # What the VM reports when the store refused or could not be reached.
    STORAGE_REASONS = ("HTTPError", "URLError", "TimeoutError", "ConnectionError")

    def __init__(self, message: str, reason: str | None = None):
        super().__init__(message)
        self.reason = reason

    @property
    def is_storage(self) -> bool:
        return self.reason in self.STORAGE_REASONS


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

    def volume_size_bytes(self, volume_id: str) -> int:
        return self.cinder.volumes.get(volume_id).size * 1024**3

    def _image(self, name_or_id: str) -> str:
        try:
            return self.glance.images.get(name_or_id).id
        except glance_exceptions.NotFound:
            found = list(self.glance.images.list(filters={"name": name_or_id}))
            if len(found) != 1:
                raise RuntimeError(f"no single image named {name_or_id}")
            return found[0].id

    def _flavor(self, name_or_id: str) -> str:
        try:
            return self.nova.flavors.get(name_or_id).id
        except nova_exceptions.NotFound:
            return self.nova.flavors.find(name=name_or_id).id

    def create_transfer_server(
        self,
        name: str,
        image: str,
        flavor: str,
        network: str,
        volume_ids: list[str],
        user_data: str,
    ) -> str:
        """A VM booting ``image`` with ``volume_ids`` attached, on
        ``network`` only. The volumes are not deleted with it."""
        mapping = [
            {
                "uuid": self._image(image),
                "source_type": "image",
                "destination_type": "local",
                "boot_index": 0,
                "delete_on_termination": True,
            }
        ] + [
            {
                "uuid": volume_id,
                "source_type": "volume",
                "destination_type": "volume",
                "boot_index": -1,
                "delete_on_termination": False,
            }
            for volume_id in volume_ids
        ]
        server = self.nova.servers.create(
            name=name,
            image=None,
            flavor=self._flavor(flavor),
            block_device_mapping_v2=mapping,
            nics=[{"net-id": network}],
            userdata=user_data,
        )
        return server.id

    def console(self, server_id: str) -> str:
        return self.nova.servers.get_console_output(server_id) or ""

    def delete_server(self, server_id: str):
        try:
            self.nova.servers.delete(server_id)
        except nova_exceptions.NotFound:
            return
        deadline = time.monotonic() + SERVER_TIMEOUT
        # The volumes stay attached until the VM is gone, and an attached
        # volume cannot be deleted.
        while time.monotonic() < deadline:
            try:
                self.nova.servers.get(server_id)
            except nova_exceptions.NotFound:
                return
            time.sleep(POLL_SECONDS)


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

    def _name(self, component: dict, index: int) -> str:
        return f"drim-{self.operation.uuid.hex[:8]}-{component['name']}-{index}"

    def _record(self, writer, component, index, volume, snapshot_id, path, entry):
        """The disk's artifact and its sidecar in the package."""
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
                "source": {"volumeId": volume.backend_id, "snapshotId": snapshot_id},
            },
        )
        self.log(
            f"{path}: {entry['uncompressedSizeBytes']} B raw, "
            f"{entry['sizeBytes']} B gzip"
        )

    def _export_through_waldur(self, writer, vms, taken, volumes, images):
        """Each disk as a Glance image, streamed into the package here."""
        total = sum(len(ordered) for _, _, _, ordered in vms) or 1
        done = 0
        for component, _, cloud, ordered in vms:
            for index, volume in enumerate(ordered):
                self.check_abort()
                snapshot_id = taken[(component["name"], index)]
                name = self._name(component, index)
                temporary = cloud.volume_from_snapshot(snapshot_id, name)
                volumes.append((cloud, temporary))
                path = f"snapshots/vm/{component['name']}/disk-{index}"
                self.emit(
                    "progress",
                    stage=enums.DRStages.UPLOAD,
                    progressPercent=min(95, 5 + int(90 * done / total)),
                    detail={
                        "component": component["name"],
                        "artifact": path,
                        "step": enums.DRSteps.PREPARING,
                        "itemsDone": done,
                        "itemsTotal": total,
                    },
                )
                image_id = cloud.upload_to_image(temporary, name)
                images.append((cloud, image_id))
                stream = writer.stream(path)
                try:
                    for chunk in cloud.image_chunks(image_id):
                        stream.write(chunk)
                    entry = stream.finish()
                except BaseException:
                    stream.abort()
                    raise
                self._record(writer, component, index, volume, snapshot_id, path, entry)
                done += 1
                self.emit(
                    "progress",
                    stage=enums.DRStages.UPLOAD,
                    progressPercent=min(95, 5 + int(90 * done / total)),
                    detail={
                        "component": component["name"],
                        "artifact": path,
                        "step": enums.DRSteps.STORED,
                        "bytesDone": entry["uncompressedSizeBytes"],
                        "bytesTotal": entry["uncompressedSizeBytes"],
                        "itemsDone": done,
                        "itemsTotal": total,
                    },
                )
                cloud.delete_image(image_id)
                images.remove((cloud, image_id))
                cloud.delete_volume(temporary)
                volumes.remove((cloud, temporary))

    def _export_by_transfer(self, store, writer, vms, taken, volumes):
        """Every disk of a cloud through one transfer VM there, which writes
        to the store itself; Waldur only opens and completes the uploads."""
        client = writer.client
        signer = package.transfer_client_for(store)
        uploads: list[tuple[str, str]] = []
        servers: list[tuple[Cloud, str]] = []
        groups: dict[int, tuple[Cloud, list[dict]]] = {}
        try:
            for component, _, cloud, ordered in vms:
                for index, volume in enumerate(ordered):
                    self.check_abort()
                    snapshot_id = taken[(component["name"], index)]
                    temporary = cloud.volume_from_snapshot(
                        snapshot_id, self._name(component, index)
                    )
                    volumes.append((cloud, temporary))
                    path = f"snapshots/vm/{component['name']}/disk-{index}"
                    key = writer.key(path)
                    upload_id = client.create_multipart_upload(
                        Bucket=store.bucket, Key=key, ContentType="application/gzip"
                    )["UploadId"]
                    uploads.append((key, upload_id))
                    size = cloud.volume_size_bytes(temporary)
                    try:
                        part_size = transfer.part_size_for(size)
                    except ValueError as e:
                        raise Precondition(f"{path}: {e}")
                    urls = signer.presign_upload_parts(
                        Bucket=store.bucket,
                        Key=key,
                        UploadId=upload_id,
                        Parts=transfer.parts_for(size, part_size),
                        ExpiresIn=transfer.URL_LIFETIME_SECONDS,
                    )
                    groups.setdefault(id(cloud), (cloud, []))[1].append(
                        {
                            "component": component,
                            "index": index,
                            "volume": volume,
                            "snapshot_id": snapshot_id,
                            "temporary": temporary,
                            "path": path,
                            "key": key,
                            "upload_id": upload_id,
                            "size": size,
                            # Nova gives a volume's id, cut to 20 characters,
                            # as the virtio disk's serial.
                            "plan": {
                                "serial": temporary[:20],
                                "partSize": part_size,
                                "base": urls["Base"],
                                "signatures": urls["Signatures"],
                            },
                        }
                    )

            total_bytes = sum(d["size"] for _, g in groups.values() for d in g) or 1
            moved = 0
            runs = [
                (cloud, batch)
                for cloud, disks in groups.values()
                for batch in self._batches(disks)
            ]
            for cloud, disks in runs:
                self.check_abort()
                server_id = cloud.create_transfer_server(
                    name=f"drim-transfer-{self.operation.uuid.hex[:8]}",
                    image=store.transfer_image,
                    flavor=store.transfer_flavor,
                    network=store.transfer_network,
                    volume_ids=[d["temporary"] for d in disks],
                    user_data=transfer.user_data([d["plan"] for d in disks]),
                )
                servers.append((cloud, server_id))
                self.log(f"transfer VM {server_id} for {len(disks)} disks")
                report = self._watch_transfer(
                    cloud, server_id, disks, moved, total_bytes
                )
                for position, disk in enumerate(disks):
                    result = report["disks"][position]
                    if result["uncompressedSizeBytes"] != disk["size"]:
                        raise TransferFailed(
                            f"{disk['path']}: read {result['uncompressedSizeBytes']} "
                            f"of {disk['size']} bytes"
                        )
                    client.complete_multipart_upload(
                        Bucket=store.bucket,
                        Key=disk["key"],
                        UploadId=disk["upload_id"],
                        MultipartUpload={
                            "Parts": [
                                {"PartNumber": number, "ETag": etag}
                                for number, etag in enumerate(result["etags"], 1)
                            ]
                        },
                    )
                    uploads.remove((disk["key"], disk["upload_id"]))
                    self._record(
                        writer,
                        disk["component"],
                        disk["index"],
                        disk["volume"],
                        disk["snapshot_id"],
                        disk["path"],
                        {
                            "sizeBytes": result["sizeBytes"],
                            "sha256": result["sha256"],
                            "format": "raw",
                            "compression": "gzip",
                            "uncompressedSizeBytes": result["uncompressedSizeBytes"],
                            "uncompressedSha256": result["uncompressedSha256"],
                        },
                    )
                    moved += disk["size"]
                cloud.delete_server(server_id)
                servers.remove((cloud, server_id))
                for disk in disks:
                    cloud.delete_volume(disk["temporary"])
                    volumes.remove((cloud, disk["temporary"]))
        finally:
            # A VM still running would keep writing; the volumes it holds
            # are deleted by the caller once it is gone.
            for cloud, server_id in servers:
                try:
                    cloud.delete_server(server_id)
                except Exception:  # noqa: BLE001 — cleanup goes on regardless
                    logger.exception("DR backup could not delete VM %s", server_id)
            for key, upload_id in uploads:
                try:
                    client.abort_multipart_upload(
                        Bucket=store.bucket, Key=key, UploadId=upload_id
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("DR backup could not abort upload of %s", key)

    @staticmethod
    def _batches(disks: list[dict]) -> list[list[dict]]:
        by_plan = {id(d["plan"]): d for d in disks}
        return [
            [by_plan[id(plan)] for plan in batch]
            for batch in transfer.batches([d["plan"] for d in disks])
        ]

    def _watch_transfer(self, cloud, server_id, disks, moved, total_bytes) -> dict:
        """Read the transfer VM's console until it reports every disk."""
        deadline = time.monotonic() + TRANSFER_TIMEOUT
        last_percent = None
        while True:
            self.check_abort()
            # The status first: a VM that finishes between the two reads is
            # then seen done, not stopped without a report.
            status = cloud.server_status(server_id)
            report = transfer.read_console(cloud.console(server_id))
            if report["error"]:
                raise TransferFailed(
                    f"transfer VM {server_id}: {report['error'].get('reason')} "
                    f"on disk {report['error'].get('disk')}",
                    report["error"].get("reason"),
                )
            if all(position in report["disks"] for position in range(len(disks))):
                return report
            if status in ("SHUTOFF", "ERROR"):
                raise TransferFailed(
                    f"transfer VM {server_id} is {status} without reporting"
                )
            if time.monotonic() > deadline:
                raise TransferFailed(f"transfer VM {server_id} timed out")
            read = moved + sum(
                disks[position]["size"]
                if position in report["disks"]
                else report["progress"].get(position, 0)
                for position in range(len(disks))
            )
            percent = min(95, 5 + int(90 * read / total_bytes))
            if percent != last_percent:
                last_percent = percent
                current = next(
                    (p for p in range(len(disks)) if p not in report["disks"]),
                    len(disks) - 1,
                )
                self.emit(
                    "progress",
                    stage=enums.DRStages.UPLOAD,
                    progressPercent=percent,
                    detail={
                        "component": disks[current]["component"]["name"],
                        "artifact": disks[current]["path"],
                        "step": enums.DRSteps.READING,
                        "bytesDone": read,
                        "bytesTotal": total_bytes,
                        "itemsDone": len(report["disks"]),
                        "itemsTotal": len(disks),
                    },
                )
            time.sleep(TRANSFER_POLL_SECONDS)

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

            for component, _, _, _ in vms:
                component["consistency"].update(consistency)

            # --- upload: each snapshot through a temporary volume
            if store.transfer_network:
                self._export_by_transfer(store, writer, vms, taken, volumes)
                capture_method = "volume-transfer-vm"
                export_tool = "transfer VM: dd-equivalent read, presigned multipart"
            else:
                self._export_through_waldur(writer, vms, taken, volumes, images)
                capture_method = "volume-upload-to-image"
                export_tool = "cinder upload-to-image (raw), glance image-data"

            self.emit("progress", stage=enums.DRStages.UPLOAD, progressPercent=96)
            writer.put(
                "logs/backup.log",
                "\n".join(self.journal).encode() + b"\n",
                "text/plain",
            )
            stored = writer.finish(
                manifest,
                capture={"mode": "full", "method": capture_method},
                producer={
                    "name": "waldur-mastermind built-in DR service",
                    "version": waldur_version,
                },
                tools={
                    "waldur-mastermind": waldur_version,
                    "export": export_tool,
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
    except TransferFailed as e:
        logger.warning("DR operation %s: %s", operation.uuid.hex, e)
        emit(
            "failed",
            reasonCode=enums.DRReasonCodes.STORAGE_ERROR
            if e.is_storage
            else enums.DRReasonCodes.INTERNAL_ERROR,
        )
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
