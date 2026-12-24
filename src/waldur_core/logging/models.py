import logging
from functools import lru_cache
from typing import TYPE_CHECKING, Any

import requests
from django.apps import apps
from django.conf import settings
from django.contrib.contenttypes import fields as ct_fields
from django.contrib.contenttypes import models as ct_models
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import models
from django.db.models import Value
from django.db.models.functions import Upper
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from model_utils.fields import AutoCreatedField
from model_utils.models import TimeStampedModel

from waldur_core.core import auth_utils
from waldur_core.core import models as core_models
from waldur_core.core.fields import JSONField, UUIDField
from waldur_core.core.managers import GenericKeyMixin
from waldur_core.core.utils import (
    SECRET_MARKERS,
    fold_address_case,
    send_mail,
    validate_outbound_url,
)
from waldur_core.logging.context_rules import contexts_for
from waldur_core.logging.enums import ConsumerAuthorization, ObservableObjectType
from waldur_core.logging.log import scrub_sensitive

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager

logger = logging.getLogger(__name__)


class UuidMixin(models.Model):
    # There is circular dependency between logging and core applications.
    # Core models are loggable. So we cannot use UUID mixin here.

    class Meta:
        abstract = True

    uuid = UUIDField()


class EventTypesMixin(models.Model):
    """
    Mixin to add a event_types and event_groups fields.
    """

    class Meta:
        abstract = True

    event_types = models.JSONField("List of event types")
    event_groups = models.JSONField("List of event groups", default=list)

    @classmethod
    @lru_cache(maxsize=1)
    def get_all_models(cls):
        return [model for model in apps.get_models() if issubclass(model, cls)]


class BaseHook(EventTypesMixin, UuidMixin, TimeStampedModel):
    class Meta:
        ordering = ["-created", "id"]

    user = models.ForeignKey[core_models.User](
        on_delete=models.CASCADE, to=settings.AUTH_USER_MODEL
    )
    is_active = models.BooleanField(default=True)

    # This timestamp would be updated periodically when event is sent via this hook
    last_published = models.DateTimeField(default=timezone.now)

    @property
    def all_event_types(self):
        from waldur_core.logging import event_logger

        self_types = set(self.event_types)
        try:
            hook_ct = ct_models.ContentType.objects.get_for_model(self)
            base_types = SystemNotification.objects.get(hook_content_type=hook_ct)
        except SystemNotification.DoesNotExist:
            return self_types
        else:
            return (
                self_types
                | set(event_logger.expand_event_groups(base_types.event_groups))
                | set(base_types.event_types)
            )

    @classmethod
    def get_active_hooks(cls):
        return [
            obj
            for hook in cls.__subclasses__()
            for obj in hook.objects.filter(is_active=True)
        ]

    @classmethod
    @lru_cache(maxsize=1)
    def get_all_models(cls):
        return [model for model in apps.get_models() if issubclass(model, cls)]

    @classmethod
    def get_all_content_types(cls):
        ctypes = ct_models.ContentType.objects.get_for_models(*cls.get_all_models())
        ids = [ctype.id for ctype in ctypes.values()]
        return ct_models.ContentType.objects.filter(id__in=ids)


class WebHook(BaseHook):
    class ContentTypeChoices:
        JSON = 1
        FORM = 2
        CHOICES = ((JSON, "json"), (FORM, "form"))

    destination_url = models.URLField(validators=[validate_outbound_url])
    content_type = models.SmallIntegerField(
        choices=ContentTypeChoices.CHOICES, default=ContentTypeChoices.JSON
    )

    # Hard cap on outbound webhook latency. Operators can lower this via
    # settings.WEBHOOK_REQUEST_TIMEOUT (defaults applied below).
    _DEFAULT_TIMEOUT_SECONDS = 10

    def process(self, event):
        logger.debug(
            "Submitting web hook to URL %s, payload: %s", self.destination_url, event
        )
        # Re-validate at request time to defeat DNS rebinding between
        # validation (at save) and connect (here). Skip the call if the
        # destination is no longer safe.
        try:
            validate_outbound_url(self.destination_url)
        except DjangoValidationError as exc:
            logger.warning(
                "Skipping webhook %s — destination %s is no longer safe: %s",
                self.uuid,
                self.destination_url,
                exc,
            )
            return

        # Scrub credential-named keys from the context before it leaves for an
        # external URL — defence in depth against a secret ever reaching a context.
        # The hook owner reads the context as they would through the events API;
        # a hook without an owner gets what any ordinary reader gets.
        owner = self.user if self.user_id else None
        payload = dict(
            created=event.created.isoformat(),
            message=event.message,
            context=scrub_sensitive(contexts_for(owner, [event])[event.pk]),
            event_type=event.event_type,
        )

        timeout = getattr(
            settings, "WEBHOOK_REQUEST_TIMEOUT", self._DEFAULT_TIMEOUT_SECONDS
        )
        # `allow_redirects=False` prevents a public destination from
        # redirecting (302/307) to an internal address mid-flight.
        common_kwargs: dict[str, Any] = dict(
            verify=settings.VERIFY_WEBHOOK_REQUESTS,
            timeout=timeout,
            allow_redirects=False,
        )

        if self.content_type == WebHook.ContentTypeChoices.JSON:
            requests.post(self.destination_url, json=payload, **common_kwargs)
        elif self.content_type == WebHook.ContentTypeChoices.FORM:
            requests.post(self.destination_url, data=payload, **common_kwargs)


class EmailHook(BaseHook):
    email = models.EmailField(max_length=320)

    def process(self, event):
        if (event.context or {}).get("suppress_email"):
            logger.info(
                "Skipping email hook (PK=%s) for event %s: its source asked for no email",
                self.pk,
                event.uuid.hex,
            )
            return
        if not self.email:
            logger.info(
                "Skipping processing of email hook (PK=%s) because email is not defined"
                % self.pk
            )
            return
        subject = settings.WALDUR_CORE.get(
            "NOTIFICATION_SUBJECT", "Notifications from Waldur"
        )
        text_message = event.message
        html_message = render_to_string("logging/email.html", {"events": [event]})
        logger.info(
            "Submitting email hook to %s, payload: %s", self.email, text_message
        )
        if settings.EMAIL_HOOK_FROM_EMAIL:
            send_mail(
                subject,
                text_message,
                [self.email],
                html_message=html_message,
                from_email=settings.EMAIL_HOOK_FROM_EMAIL,
            )
        else:
            send_mail(
                subject,
                text_message,
                [self.email],
                html_message=html_message,
            )


class SystemNotification(EventTypesMixin, models.Model):
    # Model doesn't inherit NameMixin, because this is circular dependence.
    name = models.CharField(_("name"), max_length=150)
    hook_content_type = models.ForeignKey(
        on_delete=models.CASCADE, to=ct_models.ContentType, related_name="+"
    )
    roles = JSONField("List of roles", default=list)

    @staticmethod
    def get_valid_roles():
        return "admin", "manager", "owner"

    def __str__(self):
        return f"{self.hook_content_type} | {self.name}"


class Event(UuidMixin):
    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        feed_set: RelatedManager["Feed"]

    created = AutoCreatedField(db_index=True)
    event_type = models.CharField(max_length=100, db_index=True)
    message = models.TextField()
    context = models.JSONField(blank=True)

    class Meta:
        ordering = ["-created", "id"]
        indexes = [
            models.Index(fields=["-created", "event_type"]),
            # Sorting a page out of many matched ids needs each one's created
            # time, and a type filter its event type: covered here, the table
            # itself is not read for them.
            models.Index(
                fields=["id"],
                include=["created", "event_type"],
                name="logging_event_id_created_idx",
            ),
        ]

    def __str__(self):
        return f"{self.event_type}: {self.message}"


class FeedManager(GenericKeyMixin, models.Manager):
    pass


class Feed(models.Model):
    event = models.ForeignKey(on_delete=models.CASCADE, to=Event)
    content_type = models.ForeignKey(
        on_delete=models.CASCADE, to=ct_models.ContentType, db_index=True
    )
    object_id = models.PositiveIntegerField(db_index=True)
    scope = ct_fields.GenericForeignKey("content_type", "object_id")
    objects = FeedManager()

    class Meta:
        indexes = [
            models.Index(fields=["content_type", "object_id"]),
        ]

    def __str__(self):
        return f"{self.event} for {self.scope}"


# DEPRECATED: EventSubscription + EventSubscriptionQueue are the legacy
# per-(subscription x offering x object_type) queue model, superseded by the
# unified EventConsumer path (one consumer_{uuid} queue, demultiplexed on the
# envelope's object_type). Kept running untouched during the deprecation window.
# Removal is tracked in WAL-10111 and gated on drain telemetry, not a date.
# See "The legacy path" in docs/design/pubsub-architecture.md.
class EventSubscription(UuidMixin, TimeStampedModel, core_models.DescribableMixin):
    user = models.ForeignKey(to=core_models.User, on_delete=models.CASCADE)
    source_ip = models.GenericIPAddressField(protocol="IPv4", null=True, blank=True)
    # observable_objects is a list of dicts, where each dict contains:
    # object_type - string with model name of an observable object
    # object_uuid - UUID of an object; if None, the subscriber observes all the existing objects of object_type
    observable_objects = models.JSONField(
        default=list,
        help_text=_("List of observable objects"),
    )


class EventSubscriptionQueue(UuidMixin, TimeStampedModel):
    """Represents a RabbitMQ queue for an event subscription.

    This model tracks queues that have been explicitly created via the API.
    Receivers must create queues before subscribing via STOMP to ensure
    queues are created with correct arguments (DLX, max-length, etc.).
    """

    event_subscription = models.ForeignKey(
        EventSubscription,
        on_delete=models.CASCADE,
        related_name="queues",
    )
    offering_uuid = models.UUIDField(
        help_text=_("UUID of the offering this queue receives events for"),
    )
    object_type = models.CharField(
        max_length=50,
        help_text=_("Observable object type (e.g., 'resource', 'order')"),
    )

    class Meta:
        unique_together = ("event_subscription", "offering_uuid", "object_type")
        verbose_name = _("Subscription queue")
        ordering = ["-created", "id"]

    @property
    def queue_name(self) -> str:
        """Generate the RabbitMQ queue name."""
        return f"subscription_{self.event_subscription.uuid.hex}_offering_{self.offering_uuid.hex}_{self.object_type}"

    @property
    def vhost(self) -> str:
        """Get the RabbitMQ vhost (user UUID hex)."""
        return self.event_subscription.user.uuid.hex

    def __str__(self):
        return self.queue_name


def validate_observable_object_types(value):
    valid_values = set(ObservableObjectType.values)
    for item in value:
        if item not in valid_values:
            raise DjangoValidationError(
                f"Invalid object type '{item}'. Valid types: {sorted(valid_values)}"
            )


def validate_payload_filters(value):
    """``{field: [allowed values]}`` — a flat allow-list over envelope fields."""
    if not isinstance(value, dict):
        raise DjangoValidationError("Payload filters must be an object.")
    for field, allowed in value.items():
        if not isinstance(field, str) or not field:
            raise DjangoValidationError("Payload filter keys must be field names.")
        if not isinstance(allowed, list) or not allowed:
            raise DjangoValidationError(
                f"Payload filter '{field}' must be a non-empty list of values."
            )
        for item in allowed:
            if item is None or isinstance(item, dict | list):
                raise DjangoValidationError(
                    f"Payload filter '{field}' may only list strings, numbers "
                    "or booleans."
                )


class EventConsumer(UuidMixin, TimeStampedModel):
    """A generic pub/sub consumer draining a single unified queue.

    One RabbitMQ queue (``consumer_{uuid}``) per consumer. Scope is expressed as
    a *list* of entity bindings in :class:`EventConsumerScope` (PAT-style) —
    a consumer may be bound to several projects, a customer, an offering, etc.
    Bindings are GenericForeignKeys so ``waldur_core`` stays free of marketplace
    imports. Any external integration (a site agent, an IdM/IGA sync, the
    keycloak operator) owns an EventConsumer; the site-agent case links it from
    ``AgentIdentity.event_consumer``.

    **An empty ``scopes`` set means global (unrestricted) and is staff/support
    only** — it receives the all-user PII firehose, so a consumer must never be
    left bindingless by accident. Create the consumer and its bindings in one
    transaction.

    ``delivery`` picks the transport. A ``webhook`` consumer has no queue: the
    same messages are POSTed as JSON to ``webhook_url`` instead, so a receiver
    that can only accept HTTP calls (an ITSM or CRM listener) needs no STOMP
    client. Matching and authorization are identical for both transports.
    """

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        scopes: RelatedManager["EventConsumerScope"]

    class Delivery(models.TextChoices):
        RMQ = "rmq", "RabbitMQ queue"
        WEBHOOK = "webhook", "HTTP webhook"

    user = models.ForeignKey(
        to=core_models.User,
        on_delete=models.CASCADE,
        related_name="event_consumers",
        help_text=_("Owner/registrant; the RabbitMQ vhost is the user UUID hex."),
    )
    rmq_username = models.CharField(
        max_length=32,
        blank=True,
        help_text=_("RabbitMQ username (UUID hex) for the consumer queue."),
    )
    queue_created = models.BooleanField(default=False)
    object_types = models.JSONField(
        default=list,
        blank=True,
        help_text=_(
            "List of observable object types this consumer receives. "
            "Empty list means all types."
        ),
        validators=[validate_observable_object_types],
    )
    payload_filters = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Allow-list over message fields, e.g. "
            '{"role_name": ["CUSTOMER.OWNER"]}. A message is delivered only if '
            "every listed field holds one of its values. Empty means no filter."
        ),
        validators=[validate_payload_filters],
    )
    delivery = models.CharField(
        max_length=16, choices=Delivery.choices, default=Delivery.RMQ
    )
    # A TextField, not a URLField: signed listener URLs carry their credential
    # in the query string and routinely exceed URLField's 200 characters.
    webhook_url = models.TextField(
        blank=True,
        default="",
        validators=[validate_outbound_url],
        help_text=_("Destination of a webhook consumer. Treated as a secret."),
    )
    last_delivered_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    last_error_at = models.DateTimeField(null=True, blank=True)
    # A browser tab's consumer: it lives only as long as someone reads it. The
    # UI cannot deregister a tab that is closed rather than logged out of, so
    # the sweep (``delete_idle_ephemeral_event_consumers``) removes an
    # ephemeral consumer once its queue has gone unread for long enough.
    # Integrations never set it, so a long-offline integration keeps its queue.
    ephemeral = models.BooleanField(
        default=False,
        help_text=_(
            "Registered by a short-lived client (a browser tab). Deleted "
            "automatically once its queue has had no reader for "
            "EVENT_CONSUMER_EPHEMERAL_IDLE_HOURS."
        ),
    )
    unread_since = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_(
            "When the sweep first saw this ephemeral consumer's queue without a "
            "reader. Cleared when a reader returns or the client re-registers."
        ),
    )
    # How and by what right the consumer was registered. Refreshed on EVERY
    # (re-)registration: these describe the credential the queue currently runs
    # on, not the one it was first created with. Blank on rows that predate the
    # attribution, and on any path that does not record it.
    auth_kind = models.CharField(
        max_length=16,
        blank=True,
        default="",
        choices=auth_utils.auth_method_choices(),
        help_text=_(
            "How the registering request authenticated: pat, token (DRF), "
            "session, oidc or unknown."
        ),
    )
    auth_token_prefix = models.CharField(
        # The Personal Access Token is referenced by its denormalized prefix and
        # name rather than by FK on purpose: tracing a consumer back to a
        # credential matters most once that credential has been revoked or
        # deleted, which is exactly when a FK would be gone.
        max_length=10,
        blank=True,
        default="",
        help_text=_("Prefix of the Personal Access Token used, when auth_kind is pat."),
    )
    auth_token_name = models.CharField(
        max_length=150,
        blank=True,
        default="",
        help_text=_("Name of the Personal Access Token used, when auth_kind is pat."),
    )
    authorized_via = models.CharField(
        max_length=32,
        blank=True,
        default="",
        choices=ConsumerAuthorization.choices,
        help_text=_(
            "Which permission branch authorized the registration "
            "(see ConsumerAuthorization)."
        ),
    )

    @property
    def queue_name(self) -> str:
        return f"consumer_{self.uuid.hex}"

    @property
    def vhost(self) -> str:
        return self.user.uuid.hex

    @property
    def is_global(self) -> bool:
        """No bindings = unrestricted (staff/support only)."""
        return not self.scopes.exists()

    @property
    def is_webhook(self) -> bool:
        return self.delivery == self.Delivery.WEBHOOK

    def accepts(self, object_type: str, envelope: dict) -> bool:
        """Whether this consumer's object-type and payload filters admit a message."""
        if self.object_types and object_type not in self.object_types:
            return False
        # Type-strict: plain `in` would let True match 1. A filter value must
        # have the same JSON type as the message value it is compared with.
        return all(
            any(
                type(value) is type(envelope.get(field))
                and value == envelope.get(field)
                for value in allowed
            )
            for field, allowed in (self.payload_filters or {}).items()
        )

    def __str__(self):
        return f"EventConsumer {self.uuid.hex} (user={self.user_id})"


class EventConsumerScope(models.Model):
    """One entity binding of an :class:`EventConsumer`.

    Normalized rather than JSON (which is how ``PersonalAccessToken`` stores
    ``allowed_scopes``) because pub/sub fan-out is the inverse problem: one
    event is matched against *many* consumers, so the dispatcher needs an
    indexed ``(content_type, object_id)`` to intersect against the event's
    scope-keys.
    """

    consumer = models.ForeignKey(
        EventConsumer,
        on_delete=models.CASCADE,
        related_name="scopes",
    )
    content_type = models.ForeignKey(
        on_delete=models.CASCADE, to=ct_models.ContentType, db_index=True
    )
    object_id = models.PositiveIntegerField(db_index=True)
    scope = ct_fields.GenericForeignKey("content_type", "object_id")

    class Meta:
        indexes = [
            models.Index(fields=["content_type", "object_id"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["consumer", "content_type", "object_id"],
                name="unique_event_consumer_scope",
            )
        ]

    def __str__(self):
        return f"{self.consumer} -> {self.scope}"


class EmailLog(UuidMixin):
    sent_at = models.DateTimeField(auto_now_add=True)
    subject = models.CharField(max_length=255)
    body = models.TextField()
    emails = ArrayField(models.EmailField())
    # Derived from the fields above whenever a row is saved, so that a user
    # who matches notifications by address (logging.matching) finds the rows
    # sent to it through an index rather than by reading every recipient
    # list and body. A row written without save() -- bulk_create, or a
    # process still running the code from before these columns -- gets the
    # defaults, kept in the database too, which match nobody.
    recipients_folded = ArrayField(
        models.CharField(max_length=320),
        default=list,
        db_default=Value([], output_field=ArrayField(models.CharField(max_length=320))),
        blank=True,
        editable=False,
        help_text="The recipients with A-Z lower-cased (fold_address_case).",
    )
    may_carry_secret = models.BooleanField(
        default=True,
        db_default=True,
        editable=False,
        help_text="Whether the subject or body shows a removed secret or a "
        "link that carried one (SECRET_MARKERS).",
    )

    def __str__(self):
        return f"Email to {self.emails} at {self.sent_at}"

    class Meta:
        ordering = ["-sent_at", "id"]
        # The table is append-only and grows with every notification ever sent,
        # so both the log listing and the email diagnostics — which read the
        # most recent row and count the last week — would otherwise sort or
        # scan the whole of it.
        indexes = [
            models.Index(fields=["-sent_at"]),
            GinIndex(fields=["recipients_folded"], name="logging_emaillog_rcpt_gin"),
        ]

    def save(self, *args, **kwargs):
        self.recipients_folded = sorted(
            {fold_address_case(str(address)) for address in self.emails or []}
        )
        self.may_carry_secret = any(
            marker in (self.subject or "") or marker in (self.body or "")
            for marker in SECRET_MARKERS
        )
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            kwargs["update_fields"] = {
                *update_fields,
                "recipients_folded",
                "may_carry_secret",
            }
        super().save(*args, **kwargs)


class NotificationSource(models.TextChoices):
    """Where a row of a user's notification list comes from."""

    RECORD = "record", _("Per-recipient record")
    EMAIL_LOG = "email_log", _("Email log")


class NotificationDelivery(UuidMixin):
    """One notification as one recipient received it, or would have.

    ``broadcast_mail`` writes a row per recipient whatever the outcome: handed
    to the mail server, failed, or not sent because the notification is
    switched off on this site. A recipient given as a ``User`` is recorded
    with the user, who reads the row in the portal; a bare address has no
    user, and no user's list shows it. A notification that carries a secret
    (a password, a token, a link with one) is stored with it removed, as in
    the email log.
    """

    class Status(models.TextChoices):
        SENT = "sent", _("Sent")
        FAILED = "failed", _("Failed")
        DISABLED = "disabled", _("Disabled on this site")
        OPTED_OUT = "opted_out", _("Opted out by the user")

    user = models.ForeignKey["core_models.User | None"](
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="notification_deliveries",
        # Covered by the (user, created) index.
        db_index=False,
    )
    email = models.CharField(max_length=320, blank=True)
    notification_key = models.CharField(max_length=255)
    subject = models.CharField(max_length=255, blank=True)
    body_text = models.TextField(blank=True)
    # As rendered; sanitised when it is served.
    body_html = models.TextField(blank=True)
    content_type = models.ForeignKey(
        ct_models.ContentType, on_delete=models.CASCADE, null=True, blank=True
    )
    object_id = models.PositiveIntegerField(null=True, blank=True)
    scope = ct_fields.GenericForeignKey("content_type", "object_id")
    email_log = models.ForeignKey(
        EmailLog,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="notification_deliveries",
    )
    message_id = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices)
    seen_at = models.DateTimeField(null=True, blank=True)
    # The default is kept in the database too, so that a process still on
    # the code from before the column can insert a row.
    redacted = models.BooleanField(
        default=False,
        db_default=False,
        help_text="Whether a secret the notification carried (a password, a "
        "token, a link with one) was removed from the subject or a body "
        "stored here: the mail itself has it.",
    )
    created = AutoCreatedField()

    # A row of a user's list is their own record unless it is shown because
    # it was sent to their address (``logging.matching``), which sets these.
    notification_source = NotificationSource.RECORD
    matched_by_address = False

    class Meta:
        ordering = ["-created", "-id"]
        indexes = [
            models.Index(fields=["user", "-created"], name="logging_notif_user_idx"),
            models.Index(
                fields=["user"],
                condition=models.Q(seen_at__isnull=True),
                name="logging_notif_unseen_idx",
            ),
            # The daily retention cleanup deletes by age.
            models.Index(fields=["created"], name="logging_notif_created_idx"),
            # A user who matches notifications by address reads the rows sent
            # to it without a user (email__iexact compares upper-cased).
            models.Index(
                Upper("email"),
                condition=models.Q(user__isnull=True),
                name="logging_notif_address_idx",
            ),
        ]

    def __str__(self):
        return f"{self.notification_key} to {self.email} ({self.status})"


class MatchedNotificationSeen(models.Model):
    """When a user opened a notification their list shows only because it
    was sent to their address: a record without a user, or an email log row.

    Those rows are not the user's, so their read state is kept here. A
    user's rows are deleted when their address changes or another account
    takes or leaves it, and every row when staff turn matching off
    (NOTIFICATIONS_MATCH_BY_ADDRESS).
    """

    # Indexed on its own: the partial unique constraints below cannot serve
    # "every row of this user", which a change of the address deletes.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    delivery = models.ForeignKey(
        NotificationDelivery,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    email_log = models.ForeignKey(
        EmailLog, on_delete=models.CASCADE, null=True, blank=True, related_name="+"
    )
    seen_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(delivery__isnull=False, email_log__isnull=True)
                    | models.Q(delivery__isnull=True, email_log__isnull=False)
                ),
                name="logging_matched_seen_one_row",
            ),
            models.UniqueConstraint(
                fields=["user", "delivery"],
                condition=models.Q(delivery__isnull=False),
                name="logging_matched_seen_delivery",
            ),
            models.UniqueConstraint(
                fields=["user", "email_log"],
                condition=models.Q(email_log__isnull=False),
                name="logging_matched_seen_email_log",
            ),
        ]

    def __str__(self):
        return f"{self.user_id} saw {self.delivery_id or self.email_log_id}"


class SystemLog(TimeStampedModel):
    """Stores system logs from API, Worker, and Beat processes for staff viewing."""

    class SourceChoices(models.TextChoices):
        API = "api", "API"
        WORKER = "worker", "Worker"
        BEAT = "beat", "Beat"

    class Meta:
        ordering = ["-created", "id"]
        indexes = [
            models.Index(
                fields=["-created", "source"], name="logging_syslog_created_idx"
            ),
            models.Index(
                fields=["source", "instance", "-created"],
                name="logging_syslog_instance_idx",
            ),
        ]

    source = models.CharField(max_length=10, choices=SourceChoices.choices)
    instance = models.CharField(
        max_length=255,
        help_text=_("Pod name (K8s) or container name (Docker)"),
    )
    level = models.CharField(max_length=10)
    level_number = models.PositiveSmallIntegerField()
    logger_name = models.CharField(max_length=255)
    message = models.TextField()
    context = models.JSONField(default=dict, blank=True)

    def __str__(self):
        return f"[{self.level}] {self.source}/{self.instance}: {self.message[:50]}"


class UserDataAccessLog(UuidMixin):
    """
    Log of user profile data access events.

    Tracks when and by whom a user's profile data was accessed via the API.
    Used for GDPR compliance and audit purposes.
    """

    class AccessorType:
        STAFF = "staff"
        SUPPORT = "support"
        ORGANIZATION_MEMBER = "organization_member"
        SERVICE_PROVIDER = "service_provider"
        SELF = "self"

        CHOICES = (
            (STAFF, "Staff"),
            (SUPPORT, "Support"),
            (ORGANIZATION_MEMBER, "Organization member"),
            (SERVICE_PROVIDER, "Service provider"),
            (SELF, "Self"),
        )

    target_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="data_access_logs",
        help_text=_("The user whose data was accessed"),
    )
    accessor = models.ForeignKey["core_models.User | None"](
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="performed_data_accesses",
        help_text=_("The user who accessed the data"),
    )
    timestamp = models.DateTimeField(
        auto_now_add=True,
        db_index=True,
        help_text=_("When the access occurred"),
    )
    ip_address = models.GenericIPAddressField(
        null=True,
        blank=True,
        help_text=_("IP address of the accessor"),
    )
    accessor_type = models.CharField(
        max_length=50,
        choices=AccessorType.CHOICES,
        help_text=_("Type of accessor"),
    )
    accessed_fields = models.JSONField(
        default=list,
        help_text=_("List of user profile fields that were accessed"),
    )
    context = models.JSONField(
        default=dict,
        help_text=_("Additional context (endpoint, offering UUID for providers, etc.)"),
    )

    class Meta:
        ordering = ["-timestamp", "id"]
        indexes = [
            models.Index(fields=["target_user", "-timestamp"]),
        ]
        verbose_name = _("User data access log")
        verbose_name_plural = _("User data access logs")

    def __str__(self):
        accessor_name = self.accessor.username if self.accessor else "Unknown"
        return f"{accessor_name} accessed {self.target_user.username} data at {self.timestamp}"
