import base64
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from waldur_core.core.settings_groups import SiteSettings
from waldur_core.core.utils import format_homeport_link
from waldur_core.os_notifications.models import VapidKey

# A fixed pk makes concurrent first calls collide on insert, so get_or_create
# hands the losers the winner's row instead of a second key.
KEYPAIR_PK = 1


def _generate():
    private_key = ec.generate_private_key(ec.SECP256R1())
    pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    point = private_key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    public_key = base64.urlsafe_b64encode(point).rstrip(b"=").decode()
    return {"private_key": pem, "public_key": public_key}


def get_keypair() -> VapidKey:
    keypair = VapidKey.objects.filter(pk=KEYPAIR_PK).first()
    if keypair:
        return keypair
    keypair, _ = VapidKey.objects.get_or_create(pk=KEYPAIR_PK, defaults=_generate())
    return keypair


def claims_sub() -> str | None:
    """The VAPID contact, or ``None`` when the deployment configures none."""
    # Push services reject a JWT without a mailto: or https: contact, and
    # py_vapid only signs an https: one that is a bare host.
    site_email = SiteSettings.load().site_email
    if site_email:
        return "mailto:" + site_email
    # A HOMEPORT_URL without a scheme has no host.
    hostname = urlsplit(format_homeport_link("")).hostname
    return "https://" + hostname if hostname else None
