from django.conf import settings
from django.db import models
from django.utils import timezone
from model_utils.models import TimeStampedModel

from waldur_core.core.fields import EncryptedTextField
from waldur_core.core.models import UuidMixin
from waldur_core.os_notifications import endpoints


class WebPushSubscription(UuidMixin, TimeStampedModel):
    """One browser's push subscription, as ``PushManager.subscribe`` returns it."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="web_push_subscriptions",
    )
    endpoint = models.URLField(max_length=2048, unique=True)
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)
    user_agent = models.CharField(max_length=255, blank=True)
    # Not auto_now: recording a failed send must not count as the browser being seen.
    last_seen_at = models.DateTimeField(default=timezone.now)
    last_success_at = models.DateTimeField(null=True, blank=True)
    failures = models.PositiveSmallIntegerField(default=0)

    def __str__(self):
        return f"{self.user} at {endpoints.redact(self.endpoint)}"


class VapidKey(models.Model):
    """The deployment's single VAPID keypair; see ``vapid.get_keypair``.

    Every subscription is bound to this public key, so replacing it breaks them all.
    """

    private_key = EncryptedTextField()
    public_key = models.TextField()
    created = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"VAPID key created {self.created}"
