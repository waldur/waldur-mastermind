"""The transfer VM: how a capture's disks reach the package store without
passing through Waldur.

Waldur attaches the temporary volumes (made from the capture's snapshots) to
a short-lived VM in the infosystem's own cloud, on a network that reaches the
store, and gives it — in its user-data, nothing else — the multipart upload
of each disk as presigned part URLs. The VM holds no credential: a URL lets it
write one part of one object, for a few hours. It reads each disk by its
virtio serial (the volume id), hashes the raw bytes, compresses them with
gzip, hashes what it sends, uploads the parts, and reports on its serial
console, which Waldur reads through the compute API:

    DRIM-PROGRESS {"disk": 0, "bytes": 1073741824}
    DRIM-DISK {"disk": 0, "etags": [...], "sizeBytes": …, "sha256": …,
               "uncompressedSizeBytes": …, "uncompressedSha256": …}
    DRIM-DONE
    DRIM-ERROR {"disk": 0, "reason": "HTTPError"}

Waldur then completes the uploads with the ETags and writes the package's
small objects. The VM powers itself off at the end.

Nova caps user-data at 64 KiB, which is why the URLs travel compacted (a base
and a signature per part, ``S3Client.presign_upload_parts``), why a disk's
parts grow with it (at most ``MAX_PARTS`` of them), and why a capture with
many disks takes several VMs (``batches``). The VM spools a part to its own
disk rather than holding it in memory, so its root disk must hold one part:
at most ``MAX_PART_SIZE``.
"""

from __future__ import annotations

import base64
import json
import math

MIB = 1024 * 1024
# The smallest part used; S3 allows parts of 5 MiB to 5 GiB.
PART_SIZE = 256 * MIB
MAX_PART_SIZE = 5 * 1024 * MIB
# Signatures per disk: ~400 fit one VM's user-data with room for the script.
MAX_PARTS = 400
URL_LIFETIME_SECONDS = 12 * 3600
# Nova refuses user-data above 64 KiB, base64-encoded.
USER_DATA_LIMIT = 65535

PREFIX = "DRIM-"

SCRIPT = r"""
import hashlib, json, os, time, urllib.request, zlib

SPOOL = "/var/tmp/drim-part"

def say(kind, **fields):
    line = "DRIM-" + kind + (" " + json.dumps(fields, separators=(",", ":")) if fields else "")
    for target in ("/dev/ttyS0", "/dev/console"):
        try:
            with open(target, "w") as console:
                console.write(line + "\n")
            break
        except OSError:
            continue

def device(serial):
    path = "/dev/disk/by-id/virtio-" + serial
    for _ in range(120):
        if os.path.exists(path):
            return path
        time.sleep(2)
    raise FileNotFoundError(path)

def upload(url, spool, size, attempts=5):
    for attempt in range(attempts):
        try:
            spool.seek(0)
            request = urllib.request.Request(url, data=spool, method="PUT",
                                             headers={"Content-Length": str(size)})
            with urllib.request.urlopen(request, timeout=900) as response:
                return response.headers["ETag"]
        except Exception:
            if attempt + 1 == attempts:
                raise
            time.sleep(5 * (attempt + 1))

def disk(index, plan, spool_path=SPOOL):
    part_size = plan["partSize"]
    raw, sent = hashlib.sha256(), hashlib.sha256()
    raw_size = sent_size = spooled = 0
    compressor = zlib.compressobj(1, zlib.DEFLATED, 31)
    etags = []

    with open(spool_path, "w+b") as spool:
        def flush():
            nonlocal spooled
            number = len(etags) + 1
            if number > len(plan["signatures"]):
                raise RuntimeError("more parts than were signed")
            url = "%s&partNumber=%d&X-Amz-Signature=%s" % (plan["base"], number, plan["signatures"][number - 1])
            spool.flush()
            etags.append(upload(url, spool, spooled))
            spool.seek(0)
            spool.truncate()
            spooled = 0

        def push(data):
            nonlocal spooled, sent_size
            sent.update(data)
            sent_size += len(data)
            while data:
                room = part_size - spooled
                spool.write(data[:room])
                spooled += min(room, len(data))
                data = data[room:]
                if spooled == part_size:
                    flush()

        with open(device(plan["serial"]), "rb") as source:
            reported = 0
            while True:
                chunk = source.read(4 * 1024 * 1024)
                if not chunk:
                    break
                raw.update(chunk)
                raw_size += len(chunk)
                push(compressor.compress(chunk))
                if raw_size - reported >= 1024 * 1024 * 1024:
                    reported = raw_size
                    say("PROGRESS", disk=index, bytes=raw_size)
        push(compressor.flush())
        if spooled or not etags:
            flush()
    os.unlink(spool_path)
    say("DISK", disk=index, etags=etags, sizeBytes=sent_size, sha256=sent.hexdigest(),
        uncompressedSizeBytes=raw_size, uncompressedSha256=raw.hexdigest())

def main():
    with open("/run/drim/plan.json") as source:
        plan = json.load(source)
    try:
        for index, entry in enumerate(plan["disks"]):
            try:
                disk(index, entry)
            except Exception as error:
                say("ERROR", disk=index, reason=type(error).__name__)
                return
        say("DONE")
    finally:
        os.system("sync; poweroff")

main()
"""


def part_size_for(raw_bytes: int) -> int:
    """The part size of a disk: the smallest whole MiB, from ``PART_SIZE``
    up, that keeps it within ``MAX_PARTS``."""
    needed = math.ceil(raw_bytes / (MAX_PARTS - 1) / MIB) * MIB
    size = max(PART_SIZE, needed)
    if size > MAX_PART_SIZE:
        raise ValueError("The disk is too large for a transfer VM.")
    return size


def parts_for(raw_bytes: int, part_size: int) -> int:
    """Parts to sign for a disk: gzip may in the worst case grow the data a
    little, so one more than the raw size needs."""
    return max(1, math.ceil(raw_bytes / part_size)) + 1


def batches(disks: list[dict]) -> list[list[dict]]:
    """The disks split, in order, among as few VMs as their user-data allows."""
    result: list[list[dict]] = []
    for disk in disks:
        if result:
            try:
                user_data([*result[-1], disk])
            except ValueError:
                pass
            else:
                result[-1].append(disk)
                continue
        user_data([disk])  # one alone must fit
        result.append([disk])
    return result


def user_data(disks: list[dict]) -> str:
    """The cloud-config of a transfer VM for these disks, each
    ``{serial, partSize, base, signatures}``."""
    plan = json.dumps({"disks": disks}, separators=(",", ":"))
    document = "\n".join(
        [
            "#cloud-config",
            "write_files:",
            "  - path: /run/drim/plan.json",
            "    permissions: '0600'",
            "    encoding: b64",
            f"    content: {base64.b64encode(plan.encode()).decode()}",
            "  - path: /run/drim/transfer.py",
            "    permissions: '0700'",
            "    encoding: b64",
            f"    content: {base64.b64encode(SCRIPT.encode()).decode()}",
            "runcmd:",
            "  - [python3, /run/drim/transfer.py]",
            "",
        ]
    )
    if len(base64.b64encode(document.encode())) > USER_DATA_LIMIT:
        raise ValueError("The transfer plan does not fit in a VM's user-data.")
    return document


def read_console(text: str) -> dict:
    """What the transfer VM has reported so far: per disk its result or the
    bytes read, whether it finished, and the error it stopped at."""
    state = {"disks": {}, "progress": {}, "done": False, "error": None}
    for line in (text or "").splitlines():
        start = line.find(PREFIX)
        if start < 0:
            continue
        kind, _, payload = line[start + len(PREFIX) :].partition(" ")
        try:
            fields = json.loads(payload) if payload.strip() else {}
        except ValueError:
            continue
        if kind == "DISK":
            state["disks"][fields.get("disk")] = fields
        elif kind == "PROGRESS":
            state["progress"][fields.get("disk")] = fields.get("bytes", 0)
        elif kind == "DONE":
            state["done"] = True
        elif kind == "ERROR":
            state["error"] = fields
    return state
