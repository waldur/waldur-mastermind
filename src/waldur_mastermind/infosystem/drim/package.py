"""Writing a DRIM package to S3 (spec §4, packageFormatVersion 2.0.0).

A disk export is streamed: each chunk is hashed as it comes (the raw
``uncompressedSha256``), gzip-compressed (gzip, not zstd: v1beta1 §4.2,
the codec targets advertise), hashed again as sent (``sha256``) and uploaded
in multipart parts, so nothing is staged on disk or held whole in memory.
Artifact names carry no codec; ``index.json`` declares format and
compression per artifact.
"""

from __future__ import annotations

import hashlib
import io
import json
import zlib

import yaml

from waldur_mastermind.marketplace.s3client.client import S3Client

from .. import enums
from . import preflight

# S3's minimum part is 5 MiB; larger parts mean fewer requests.
PART_SIZE = 64 * 1024 * 1024


class StreamedArtifact:
    """One artifact uploaded as gzip through a multipart upload."""

    def __init__(self, client: S3Client, bucket: str, key: str):
        self.client, self.bucket, self.key = client, bucket, key
        self.upload_id = client.create_multipart_upload(
            Bucket=bucket, Key=key, ContentType="application/gzip"
        )["UploadId"]
        # wbits 31: a gzip container, which importers recognise.
        self.compressor = zlib.compressobj(1, zlib.DEFLATED, 31)
        self.raw_hash, self.sent_hash = hashlib.sha256(), hashlib.sha256()
        self.raw_size = self.sent_size = 0
        self.buffer = bytearray()
        self.parts: list[dict] = []

    def write(self, chunk: bytes):
        if not chunk:
            return
        self.raw_hash.update(chunk)
        self.raw_size += len(chunk)
        self._push(self.compressor.compress(chunk))

    def _push(self, data: bytes):
        self.buffer += data
        while len(self.buffer) >= PART_SIZE:
            self._send(bytes(self.buffer[:PART_SIZE]))
            del self.buffer[:PART_SIZE]

    def _send(self, data: bytes):
        self.sent_hash.update(data)
        self.sent_size += len(data)
        number = len(self.parts) + 1
        etag = self.client.upload_part(
            Bucket=self.bucket,
            Key=self.key,
            UploadId=self.upload_id,
            PartNumber=number,
            Body=data,
        )["ETag"]
        self.parts.append({"PartNumber": number, "ETag": etag})

    def finish(self) -> dict:
        self._push(self.compressor.flush())
        if self.buffer or not self.parts:
            self._send(bytes(self.buffer))
            self.buffer.clear()
        self.client.complete_multipart_upload(
            Bucket=self.bucket,
            Key=self.key,
            UploadId=self.upload_id,
            MultipartUpload={"Parts": self.parts},
        )
        return {
            "sizeBytes": self.sent_size,
            "sha256": self.sent_hash.hexdigest(),
            "format": "raw",
            "compression": "gzip",
            "uncompressedSizeBytes": self.raw_size,
            "uncompressedSha256": self.raw_hash.hexdigest(),
        }

    def abort(self):
        self.client.abort_multipart_upload(
            Bucket=self.bucket, Key=self.key, UploadId=self.upload_id
        )


class PackageWriter:
    """The objects of one package revision under
    ``<infosystem-id>/<revision>/``, and the index that lists them."""

    def __init__(
        self, client: S3Client, bucket: str, infosystem_id: str, revision: str
    ):
        self.client, self.bucket = client, bucket
        self.revision = revision
        self.prefix = f"{infosystem_id}/{revision}/"
        self.artifacts: dict[str, dict] = {}

    def key(self, path: str) -> str:
        return self.prefix + path

    def stream(self, path: str) -> StreamedArtifact:
        return StreamedArtifact(self.client, self.bucket, self.key(path))

    def add_streamed(self, path: str, entry: dict):
        self.artifacts[path] = entry

    def put(self, path: str, data: bytes, content_type: str, fmt: str = "raw"):
        self.client.put_object(
            Bucket=self.bucket,
            Key=self.key(path),
            Body=io.BytesIO(data),
            ContentLength=len(data),
            ContentType=content_type,
        )
        self.artifacts[path] = {
            "sizeBytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "format": fmt,
            "compression": "none",
        }

    def put_json(self, path: str, value):
        self.put(
            path,
            json.dumps(value, indent=2, sort_keys=True).encode(),
            "application/json",
        )

    def finish(
        self,
        manifest: dict,
        capture: dict,
        producer: dict,
        tools: dict,
        encryption: str,
    ) -> dict:
        """Write the manifest, the representation information, the index
        and the BagIt checksum list; return what ``package-stored`` reports."""
        self.put(
            "manifest.yaml",
            yaml.safe_dump(manifest, sort_keys=False).encode(),
            "application/yaml",
        )
        self.put(
            "representation-info/drim-schema-v1beta1.json",
            preflight.SCHEMA_PATH.read_bytes(),
            "application/json",
        )
        self.put_json("representation-info/producer.json", producer)
        self.put_json("representation-info/tool-versions.json", tools)
        index = {
            "packageFormatVersion": enums.DRIM_PACKAGE_FORMAT_VERSION,
            "revision": self.revision,
            "infosystemId": manifest["metadata"]["id"],
            "manifestApiVersion": manifest["apiVersion"],
            "capture": capture,
            "encryption": {"mode": encryption},
            "artifacts": dict(sorted(self.artifacts.items())),
        }
        index_bytes = json.dumps(index, indent=2, sort_keys=False).encode()
        bagit = "".join(
            f"{entry['sha256']}  {path}\n"
            for path, entry in sorted(self.artifacts.items())
        ).encode()
        self.client.put_object(
            Bucket=self.bucket,
            Key=self.key("manifest-sha256.txt"),
            Body=io.BytesIO(bagit),
            ContentLength=len(bagit),
            ContentType="text/plain",
        )
        self.client.put_object(
            Bucket=self.bucket,
            Key=self.key("index.json"),
            Body=io.BytesIO(index_bytes),
            ContentLength=len(index_bytes),
            ContentType="application/json",
        )
        return {
            "revision": self.revision,
            "sizeBytes": sum(a["sizeBytes"] for a in self.artifacts.values())
            + len(index_bytes)
            + len(bagit),
            "indexChecksum": hashlib.sha256(index_bytes).hexdigest(),
            "packageFormatVersion": enums.DRIM_PACKAGE_FORMAT_VERSION,
            "index": index,
            "capture": capture,
        }


def client_for(store) -> S3Client:
    return S3Client(
        endpoint_url=store.endpoint,
        region_name=store.region or "garage",
        aws_access_key_id=store.access_key,
        aws_secret_access_key=store.secret_key,
        verify=store.verify_ssl,
        read_timeout=300,
    )


def transfer_client_for(store) -> S3Client:
    """Signs URLs for the store's address as a transfer VM reaches it: a
    presigned URL is bound to the host it names."""
    return S3Client(
        endpoint_url=store.transfer_endpoint or store.endpoint,
        region_name=store.region or "garage",
        aws_access_key_id=store.access_key,
        aws_secret_access_key=store.secret_key,
        verify=store.verify_ssl,
    )
