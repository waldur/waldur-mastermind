from __future__ import annotations

from dataclasses import dataclass

from waldur_core.core.typed_options import option
from waldur_mastermind.marketplace.enums import S3BrowserFlavors
from waldur_mastermind.marketplace.plugin_options import PluginOptions


@dataclass(frozen=True)
class S3BrowserPluginOptions(PluginOptions):
    enable_s3_browser: bool = option(
        default=False,
        help_text="Lets consumers browse, download from and manage the buckets "
        "of an S3 resource in HomePort, through one of its API keys. "
        "Mastermind signs the S3 calls itself, so it must reach the resource's "
        "s3_endpoint, and staff must list that host in "
        "S3_BROWSER_ALLOWED_ENDPOINTS.",
    )
    s3_browser_flavor: S3BrowserFlavors = option(
        default=S3BrowserFlavors.GENERIC,
        help_text="The kind of S3 gateway behind the resources, which decides "
        "what the bucket browser reads and shows: bucket sizes only on Ceph, "
        "and on Garage none of the versioning, ACL, policy, lock, encryption or "
        "tag details it does not implement. 'generic' (the default) asks for "
        "every detail and hides those the gateway refuses.",
    )
