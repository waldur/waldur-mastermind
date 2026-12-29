import json
import logging
from datetime import timedelta

import requests
import sentry_sdk
from celery import shared_task
from django.core.exceptions import ValidationError
from django.db.models import F
from django.utils import timezone

from waldur_core.core.utils import validate_outbound_url
from waldur_core.os_notifications import endpoints, gates, vapid
from waldur_core.os_notifications.models import WebPushSubscription
from waldur_core.os_notifications.settings_groups import OsNotificationSettings

# pywebpush (with py_vapid and http_ece) is imported inside _post, not here: the
# feature is off by default, see "Lazy imports for heavy optional dependencies"
# in CLAUDE.md.

logger = logging.getLogger(__name__)

MAX_FAILURES = 5
REQUEST_TIMEOUT = 10
EXPIRY_DAYS = 60
# A push service sets Retry-After as it likes, and an ETA task held past the
# broker's consumer timeout gets the worker's channel closed.
MAX_RETRY_DELAY = 300


class NoRedirectSession(requests.Session):
    # The endpoint passed the allowlist, but the host it redirects to did not.
    def request(self, method, url, *args, **kwargs):
        kwargs["allow_redirects"] = False
        return super().request(method, url, *args, **kwargs)


class Unreachable(Exception):
    pass


class UnusableKeys(Exception):
    pass


class BadVapid(Exception):
    pass


def _post(subscription, payload, ttl, urgency, topic):
    """The push service's response to the encrypted, signed push."""
    import pywebpush
    from py_vapid import Vapid, VapidException

    try:
        private_key = Vapid.from_pem(vapid.get_keypair().private_key.encode())
    except (ValueError, IndexError, VapidException):
        private_key = None
    sub = vapid.claims_sub()
    if private_key is None or sub is None:
        # Kept apart from the attempt below, where a ValueError is the subscriber's.
        raise BadVapid

    try:
        # A scope of its own: Sentry's HTTP breadcrumb of this POST holds the
        # endpoint (the push token), and an error logged after it would carry
        # it to Sentry.
        with sentry_sdk.isolation_scope(), NoRedirectSession() as session:
            return pywebpush.webpush(
                subscription_info={
                    "endpoint": subscription.endpoint,
                    "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth},
                },
                data=json.dumps(payload),
                vapid_private_key=private_key,
                # A fresh dict per call: pywebpush writes aud and exp into it.
                vapid_claims={"sub": sub},
                ttl=ttl,
                headers={"Urgency": urgency, "Topic": topic},
                timeout=REQUEST_TIMEOUT,
                requests_session=session,
            )
    # These are swapped for exceptions of our own, raised outside the handler so
    # nothing chains to them: the frames of the originals hold the endpoint (the
    # push token), the subscription keys and the VAPID key, which Sentry would
    # record, and a requests error's message carries the full URL.
    except pywebpush.WebPushException as exc:
        if exc.response is not None:
            return exc.response
        error = UnusableKeys
    except requests.RequestException:
        error = Unreachable
    except VapidException:
        error = BadVapid
    except (ValueError, IndexError):
        # What pywebpush raises for p256dh or auth values that don't decode.
        error = UnusableKeys
    raise error


def _retry_after(response):
    try:
        return max(int(response.headers.get("Retry-After")), 0)
    except (TypeError, ValueError):
        return None


def _retry(task, where, retry_after, left):
    countdown = min(
        task.default_retry_delay if retry_after is None else retry_after,
        MAX_RETRY_DELAY,
    )
    if countdown >= left:
        logger.info("Dropped push to %s: it would expire before a retry.", where)
        return
    try:
        raise task.retry(countdown=countdown)
    except task.MaxRetriesExceededError:
        logger.warning(
            "Giving up on push to %s after %s retries.", where, task.max_retries
        )


def _count_failure(pk, where, reason):
    WebPushSubscription.objects.filter(pk=pk).update(failures=F("failures") + 1)
    deleted, _ = WebPushSubscription.objects.filter(
        pk=pk, failures__gte=MAX_FAILURES
    ).delete()
    if deleted:
        logger.info(
            "Deleted push subscription %s after %s consecutive failures (last: %s).",
            where,
            MAX_FAILURES,
            reason,
        )
    else:
        logger.info("Push to %s failed: %s.", where, reason)


@shared_task(name="waldur_core.os_notifications.deliver", bind=True, max_retries=3)
def deliver(self, subscription_pk, user_pk, payload, ttl, urgency, topic):
    # Checked again here: turning the switch off must also drain what is queued.
    if not OsNotificationSettings.load().enabled:
        return
    if not gates.is_open(payload["waldur"]["kind"]):
        return
    # A browser that another user signed in on since keeps its row, moved to
    # them; what was queued for the previous user is not theirs to see.
    subscription = WebPushSubscription.objects.filter(
        pk=subscription_pk, user_id=user_pk
    ).first()
    if subscription is None:
        return
    where = endpoints.redact(subscription.endpoint)
    # A push service counts the TTL from when it receives the push, so a retry
    # sends only what is left of it.
    left = payload["waldur"]["exp"] - int(timezone.now().timestamp())
    if left <= 0:
        logger.info("Dropped push to %s: it expired before it could be sent.", where)
        return
    ttl = min(ttl, left)
    if not endpoints.is_allowed(subscription.endpoint):
        logger.warning(
            "Deleted push subscription %s: its host is not a push service.", where
        )
        subscription.delete()
        return
    try:
        validate_outbound_url(subscription.endpoint)
    except ValidationError:
        # Kept: a resolver hiccup is not the subscriber's fault.
        logger.warning(
            "Skipped push to %s: it failed the outbound address check.", where
        )
        return

    try:
        response = _post(subscription, payload, ttl, urgency, topic)
    except Unreachable:
        response = None
    except UnusableKeys:
        _count_failure(subscription_pk, where, "unusable keys")
        return
    except BadVapid:
        # The deployment's fault, so the subscription keeps its record.
        logger.error(
            "Push to %s not sent: the VAPID key or claims were refused; check SITE_EMAIL.",
            where,
        )
        return
    if response is None:
        logger.warning(
            "Push to %s failed: the push service could not be reached.", where
        )
        _retry(self, where, None, left)
        return
    status_code = response.status_code
    if 200 <= status_code < 300:
        WebPushSubscription.objects.filter(pk=subscription_pk).update(
            last_success_at=timezone.now(), failures=0
        )
    elif status_code in (404, 410):
        logger.info(
            "Deleted push subscription %s: the push service says it is gone (%s).",
            where,
            status_code,
        )
        WebPushSubscription.objects.filter(pk=subscription_pk).delete()
    elif status_code == 413:
        logger.error("Push to %s was refused as too large.", where)
    elif status_code in (401, 403):
        # Our VAPID JWT or key was refused: the deployment's fault, or a
        # subscription made under another key, which expiry or re-subscribe clears.
        logger.error(
            "Push to %s was refused with %s: the push service rejected our VAPID JWT.",
            where,
            status_code,
        )
    elif status_code == 429 or status_code >= 500:
        _retry(self, where, _retry_after(response), left)
    else:
        _count_failure(subscription_pk, where, f"HTTP {status_code}")


@shared_task(name="waldur_core.os_notifications.expire_subscriptions")
def expire_subscriptions():
    """Delete push subscriptions no browser has renewed for 60 days.

    Homeport renews its subscription on every app load, so one unseen this long
    belongs to a browser that is gone. A successful send does not count as being
    seen: a push service accepts a push whether or not the browser ever
    collects it.
    """
    cutoff = timezone.now() - timedelta(days=EXPIRY_DAYS)
    deleted, _ = WebPushSubscription.objects.filter(last_seen_at__lt=cutoff).delete()
    if deleted:
        logger.info(
            "Deleted %d push subscriptions not seen for %d days.", deleted, EXPIRY_DAYS
        )
