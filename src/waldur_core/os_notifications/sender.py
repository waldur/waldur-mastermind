import base64
import hashlib
from dataclasses import dataclass, field

from django.utils import timezone

from waldur_core.os_notifications import tasks
from waldur_core.os_notifications.models import WebPushSubscription
from waldur_core.os_notifications.settings_groups import OsNotificationSettings


@dataclass(frozen=True)
class Notification:
    title: str
    body: str
    url: str
    tag: str
    kind: str
    ttl: int
    urgency: str = "normal"
    silent: bool = False
    data: dict = field(default_factory=dict)


def payload(notification: Notification) -> dict:
    """Declarative Web Push, so Safari can show it even without the worker."""
    return {
        "web_push": 8030,
        # Asks Safari to hand the push to the worker when one is installed.
        "mutable": True,
        "notification": {
            "title": notification.title,
            "body": notification.body,
            "navigate": notification.url,
            "tag": notification.tag,
            "silent": notification.silent,
        },
        "waldur": {
            "v": 1,
            "kind": notification.kind,
            "exp": int(timezone.now().timestamp()) + notification.ttl,
            **notification.data,
        },
    }


def topic(tag: str) -> str:
    # The push service keeps only the latest undelivered message per Topic, which
    # must be at most 32 url-safe base64 characters: 24 bytes encode to exactly 32.
    digest = hashlib.sha256(tag.encode()).digest()[:24]
    return base64.urlsafe_b64encode(digest).decode()


def send(user, notification: Notification) -> int:
    if not OsNotificationSettings.load().enabled:
        return 0
    message = payload(notification)
    message_topic = topic(notification.tag)
    pks = list(
        WebPushSubscription.objects.filter(user=user).values_list("pk", flat=True)
    )
    for pk in pks:
        tasks.deliver.delay(
            pk, user.pk, message, notification.ttl, notification.urgency, message_topic
        )
    return len(pks)
