import base64
import gzip
import hashlib
import http.server
import json
import random
import tempfile
import threading
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import yaml
from django.test import SimpleTestCase

from waldur_mastermind.infosystem import enums, models
from waldur_mastermind.infosystem.drim import builtin, package, transfer
from waldur_mastermind.marketplace.s3client import signer
from waldur_mastermind.marketplace.s3client.client import S3Client

from .test_drim_protocol import DrimApiBase, FakeCloud, FakeS3

DISK_BYTES = 3 * 1024 * 1024


def plan_of(user_data: str) -> dict:
    """The plan a transfer VM finds in its user-data."""
    document = yaml.safe_load(user_data)
    entry = next(
        f for f in document["write_files"] if f["path"] == "/run/drim/plan.json"
    )
    return json.loads(base64.b64decode(entry["content"]))


def disk_bytes(serial: str) -> bytes:
    return (serial.encode() * (DISK_BYTES // len(serial) + 1))[:DISK_BYTES]


class FakeSigner:
    def presign_upload_parts(self, Bucket, Key, UploadId, Parts, ExpiresIn):
        return {
            "Base": f"http://10.98.0.10:3900/{Bucket}/{Key}?uploadId={UploadId}",
            "Signatures": [f"sig{n}" for n in range(1, Parts + 1)],
        }


class TransferCloud(FakeCloud):
    """A cloud whose transfer VM does what the real script does, writing
    into the test's store, and reports on its console."""

    s3: FakeS3 = None
    servers: list = []
    fail_reason = None
    status_after_boot = "ACTIVE"

    def volume_size_bytes(self, volume_id):
        return DISK_BYTES

    def create_transfer_server(
        self, name, image, flavor, network, volume_ids, user_data
    ):
        server_id = self._id("server")
        plan = plan_of(user_data)
        assert [d["serial"] for d in plan["disks"]] == [v[:20] for v in volume_ids]
        lines = []
        for index, disk in enumerate(plan["disks"]):
            if TransferCloud.fail_reason:
                lines.append(
                    f'DRIM-ERROR {{"disk": {index}, "reason": "{TransferCloud.fail_reason}"}}'
                )
                break
            raw = disk_bytes(disk["serial"])
            sent = gzip.compress(raw, compresslevel=1)
            upload_id = parse_qs(urlsplit(disk["base"]).query)["uploadId"][0]
            TransferCloud.s3.uploads[upload_id][1][1] = sent
            lines.append(
                "DRIM-DISK "
                + json.dumps(
                    {
                        "disk": index,
                        "etags": ['"e1"'],
                        "sizeBytes": len(sent),
                        "sha256": hashlib.sha256(sent).hexdigest(),
                        "uncompressedSizeBytes": len(raw),
                        "uncompressedSha256": hashlib.sha256(raw).hexdigest(),
                    }
                )
            )
        else:
            lines.append("DRIM-DONE")
        TransferCloud.servers.append(
            {"id": server_id, "network": network, "console": "\n".join(lines)}
        )
        return server_id

    def server_status(self, server_id):
        return TransferCloud.status_after_boot

    def console(self, server_id):
        return next(s for s in TransferCloud.servers if s["id"] == server_id)["console"]

    def delete_server(self, server_id):
        FakeCloud.deleted.append(server_id)


class TransferBackupTest(DrimApiBase):
    def setUp(self):
        super().setUp()
        FakeS3.objects, FakeS3.fail_on_put = {}, False
        FakeCloud.made, FakeCloud.deleted = [], []
        FakeCloud.started, FakeCloud.stopped = [], []
        TransferCloud.servers, TransferCloud.fail_reason = [], None
        TransferCloud.status_after_boot = "ACTIVE"
        TransferCloud.s3 = FakeS3()
        store = self.policy.store
        store.transfer_network = "drim-transfer"
        store.transfer_image = "Rocky 9"
        store.transfer_flavor = "2vcpu-10gb"
        store.save()
        for target, value in (
            ("client_for", lambda store: TransferCloud.s3),
            ("transfer_client_for", lambda store: FakeSigner()),
        ):
            patch = mock.patch.object(package, target, value)
            patch.start()
            self.addCleanup(patch.stop)

    def run_backup(self):
        operation = self.enqueue()
        builtin.run(operation.uuid.hex, cloud_factory=TransferCloud)
        operation.refresh_from_db()
        return operation

    def test_disks_go_through_one_transfer_vm_per_cloud(self):
        operation = self.run_backup()
        self.assertEqual(
            operation.state, enums.DRStates.COMPLETED, operation.reason_code
        )
        self.assertEqual(len(TransferCloud.servers), 1)
        self.assertEqual(TransferCloud.servers[0]["network"], "drim-transfer")
        stored = models.DRPackage.objects.get()
        prefix = f"{self.infosystem.uuid}/{stored.revision}/"
        index = stored.index
        self.assertEqual(index["capture"]["method"], "volume-transfer-vm")
        for path, entry in index["artifacts"].items():
            data = FakeS3.objects[prefix + path]
            self.assertEqual(hashlib.sha256(data).hexdigest(), entry["sha256"], path)
        disk = index["artifacts"]["snapshots/vm/db-1/disk-1"]
        raw = gzip.decompress(FakeS3.objects[prefix + "snapshots/vm/db-1/disk-1"])
        self.assertEqual(hashlib.sha256(raw).hexdigest(), disk["uncompressedSha256"])
        self.assertEqual(disk["uncompressedSizeBytes"], DISK_BYTES)
        # Five snapshots and five volumes, and the VM: all deleted, no
        # upload left open.
        self.assertEqual(len(FakeCloud.made), 11)
        self.assertEqual(sorted(FakeCloud.deleted), sorted(FakeCloud.made))
        self.assertEqual(TransferCloud.s3.uploads, {})

    def test_an_upload_error_on_the_vm_is_a_storage_error(self):
        TransferCloud.fail_reason = "HTTPError"
        operation = self.run_backup()
        self.assertEqual(operation.reason_code, enums.DRReasonCodes.STORAGE_ERROR)
        self.assertEqual(sorted(FakeCloud.deleted), sorted(FakeCloud.made))
        self.assertEqual(TransferCloud.s3.uploads, {})
        self.assertFalse(models.DRPackage.objects.exists())

    def test_a_missing_disk_on_the_vm_is_an_internal_error(self):
        TransferCloud.fail_reason = "FileNotFoundError"
        operation = self.run_backup()
        self.assertEqual(operation.reason_code, enums.DRReasonCodes.INTERNAL_ERROR)

    def test_a_vm_that_stops_without_reporting_fails(self):
        # The VM never reports, and is already off.
        TransferCloud.status_after_boot = "SHUTOFF"
        with mock.patch.object(TransferCloud, "console", lambda self, server: ""):
            operation = self.run_backup()
        self.assertEqual(operation.state, enums.DRStates.FAILED)
        self.assertEqual(sorted(FakeCloud.deleted), sorted(FakeCloud.made))
        self.assertEqual(TransferCloud.s3.uploads, {})


class Recorder(http.server.BaseHTTPRequestHandler):
    received: list = []

    def do_PUT(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        Recorder.received.append((self.path, body))
        self.send_response(200)
        self.send_header("ETag", f'"etag-{len(Recorder.received)}"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class TransferScriptTest(SimpleTestCase):
    """The script the VM runs, run here against a disk file and a server
    that records the parts."""

    def setUp(self):
        Recorder.received = []
        self.server = http.server.HTTPServer(("127.0.0.1", 0), Recorder)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        self.reports = []
        namespace = {}
        # Everything but the call to main(), which reads the plan and powers
        # the machine off.
        source = transfer.SCRIPT.rsplit("main()", 1)[0]
        exec(compile(source, "transfer.py", "exec"), namespace)  # noqa: S102
        namespace["say"] = lambda kind, **fields: self.reports.append((kind, fields))
        self.namespace = namespace

    def test_a_disk_goes_up_in_parts_with_its_checksums(self):
        raw = random.Random(1).randbytes(1024 * 1024) + b"tail"  # incompressible
        with tempfile.TemporaryDirectory() as directory:
            device = Path(directory) / "disk"
            device.write_bytes(raw)
            self.namespace["device"] = lambda serial: str(device)
            port = self.server.server_address[1]
            plan = {
                "serial": "vol",
                "partSize": 256 * 1024,
                "base": f"http://127.0.0.1:{port}/bucket/key?uploadId=u1",
                "signatures": ["s1", "s2", "s3", "s4", "s5", "s6"],
            }
            self.namespace["disk"](0, plan, str(Path(directory) / "spool"))
        kind, report = self.reports[-1]
        self.assertEqual(kind, "DISK")
        sent = b"".join(body for _, body in Recorder.received)
        self.assertEqual(gzip.decompress(sent), raw)
        self.assertEqual(report["uncompressedSha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(report["sha256"], hashlib.sha256(sent).hexdigest())
        self.assertEqual(report["sizeBytes"], len(sent))
        self.assertEqual(len(report["etags"]), len(Recorder.received))
        # Every part but the last is exactly the part size.
        self.assertGreater(len(Recorder.received), 2)
        for _, body in Recorder.received[:-1]:
            self.assertEqual(len(body), 256 * 1024)
        first = parse_qs(urlsplit(Recorder.received[0][0]).query)
        self.assertEqual(first["partNumber"], ["1"])
        self.assertEqual(first["X-Amz-Signature"], ["s1"])
        self.assertEqual(first["uploadId"], ["u1"])

    def test_more_parts_than_signed_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            device = Path(directory) / "disk"
            device.write_bytes(random.Random(2).randbytes(256 * 1024))
            self.namespace["device"] = lambda serial: str(device)
            port = self.server.server_address[1]
            plan = {
                "serial": "vol",
                "partSize": 64 * 1024,
                "base": f"http://127.0.0.1:{port}/b/k?uploadId=u1",
                "signatures": ["s1"],
            }
            with self.assertRaises(RuntimeError):
                self.namespace["disk"](0, plan, str(Path(directory) / "spool"))


class TransferPlanTest(SimpleTestCase):
    def test_console_reports_are_read_among_boot_noise(self):
        report = transfer.read_console(
            "[  OK  ] Started cloud-init\n"
            '[ 12.3] DRIM-PROGRESS {"disk":0,"bytes":1073741824}\n'
            'DRIM-DISK {"disk":0,"etags":["a"],"sizeBytes":1}\n'
            "DRIM-DISK {broken\n"
            "DRIM-DONE\n"
        )
        self.assertEqual(report["progress"], {0: 1073741824})
        self.assertEqual(report["disks"][0]["etags"], ["a"])
        self.assertTrue(report["done"])
        self.assertIsNone(report["error"])

    @staticmethod
    def plan(raw_bytes: int, serial: str = "0" * 20) -> dict:
        part_size = transfer.part_size_for(raw_bytes)
        return {
            "serial": serial,
            "partSize": part_size,
            # As long as a real one: the query of a presigned URL.
            "base": "http://10.98.0.10:3900/drim-packages/"
            + "x" * 80
            + "?uploadId="
            + "u" * 64
            + "&X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential="
            + "c" * 60
            + "&X-Amz-Date=20261124T000000Z&X-Amz-Expires=43200"
            "&X-Amz-SignedHeaders=host",
            "signatures": ["f" * 64] * transfer.parts_for(raw_bytes, part_size),
        }

    def test_a_large_disk_gets_larger_parts_and_still_fits(self):
        # S3's 5 GiB parts, 400 of them: just under 2 TiB.
        plan = self.plan(int(1.9 * 1024**4))
        self.assertLessEqual(len(plan["signatures"]), transfer.MAX_PARTS + 1)
        self.assertLessEqual(plan["partSize"], transfer.MAX_PART_SIZE)
        self.assertIn("#cloud-config", transfer.user_data([plan]))
        self.assertEqual(transfer.part_size_for(10 * 1024**3), transfer.PART_SIZE)
        with self.assertRaises(ValueError):
            transfer.part_size_for(3 * 1024**4)

    def test_many_disks_are_split_among_vms(self):
        plans = [self.plan(100 * 1024**3, f"{n:020d}") for n in range(10)]
        batches = transfer.batches(plans)
        self.assertGreater(len(batches), 1)
        self.assertEqual([p for batch in batches for p in batch], plans)
        for batch in batches:
            transfer.user_data(batch)

    def test_compact_urls_rebuild_the_presigned_ones(self):
        client = S3Client(
            endpoint_url="http://10.98.0.10:3900",
            region_name="garage",
            aws_access_key_id="GKtest",
            aws_secret_access_key="secret",
        )
        real = signer.presign_v4
        with mock.patch.object(signer, "presign_v4", wraps=real) as presign:
            urls = client.presign_upload_parts(
                Bucket="b", Key="p/k", UploadId="up", Parts=3, ExpiresIn=600
            )
        self.assertEqual(len(urls["Signatures"]), 3)
        for number, call in enumerate(presign.call_args_list, 1):
            full = parse_qs(real(**call.kwargs).query)
            rebuilt = parse_qs(
                urlsplit(
                    f"{urls['Base']}&partNumber={number}"
                    f"&X-Amz-Signature={urls['Signatures'][number - 1]}"
                ).query
            )
            self.assertEqual(rebuilt, full)
