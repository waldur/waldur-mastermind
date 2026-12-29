import re
from urllib.parse import urlsplit

# A subscription endpoint is user input that the sender POSTs to, so only the
# browser makers' push services are accepted.
ALLOWED_HOSTS = frozenset(
    {
        "fcm.googleapis.com",
        "updates.push.services.mozilla.com",
        "web.push.apple.com",
    }
)
# Edge on Windows hands out per-region hosts such as wns2-db5p.notify.windows.com.
ALLOWED_HOST_SUFFIXES = (".notify.windows.com",)
# urlsplit keeps characters such as a backslash or ";" in the hostname where
# requests ends the host, so "evil.com\.notify.windows.com" would pass
# the suffix check here and be sent to evil.com. Only plain DNS labels get through.
DNS_HOSTNAME = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")


def is_allowed(url: str) -> bool:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or parts.username is not None:
        return False
    if port not in (None, 443):
        return False
    host = parts.hostname or ""
    if not DNS_HOSTNAME.fullmatch(host):
        return False
    return host in ALLOWED_HOSTS or host.endswith(ALLOWED_HOST_SUFFIXES)


def redact(url: str) -> str:
    """The path is the push token: anyone holding it can push to the browser."""
    try:
        host = urlsplit(url).hostname
    except ValueError:
        host = None
    return f"{host or '?'}/...{url[-6:]}"
