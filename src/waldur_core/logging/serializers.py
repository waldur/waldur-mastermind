import logging
import uuid
from collections import defaultdict
from collections.abc import Callable
from operator import itemgetter
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from waldur_core.core import access, auth_utils, contributions
from waldur_core.core.authentication import refresh_token
from waldur_core.core.clean_html import clean_rendered_html
from waldur_core.core.fields import NaturalChoiceField
from waldur_core.core.serializers import (
    AllowedScopeInputSerializer,
    RestrictedSerializerMixin,
)
from waldur_core.core.utils import validate_outbound_url
from waldur_core.logging import (
    backend,
    enums,
    event_dispatch,
    event_logger,
    models,
)
from waldur_core.logging.context_rules import contexts_for
from waldur_core.permissions.enums import BINDABLE_TYPE_MAP

if TYPE_CHECKING:
    from django.db.models import Model

    from waldur_core.logging.mixins import LoggableMixin

logger = logging.getLogger(__name__)


class EventListSerializer(serializers.ListSerializer):
    """Reads the contexts of a page of events at once, not once per event."""

    def to_representation(self, data):
        events = list(data)
        child = cast(EventSerializer, self.child)
        if "context" in child.fields:
            child.load_contexts(events)
        return super().to_representation(events)


class EventSerializer(RestrictedSerializerMixin, serializers.ModelSerializer):
    # Serializer field name shadows DRF Field attribute.
    context = serializers.JSONField(read_only=True)  # ty: ignore[invalid-assignment]

    class Meta:
        model = models.Event
        fields = ("uuid", "created", "event_type", "message", "context")
        list_serializer_class = EventListSerializer

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._contexts: dict = {}

    def load_contexts(self, events):
        request = self.context.get("request")
        self._contexts = contexts_for(getattr(request, "user", None), events)

    def _context_of(self, event):
        if event.pk not in self._contexts:
            self.load_contexts([event])
        return self._contexts[event.pk]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if "context" in data:
            data["context"] = self._context_of(instance)
        return data


class BaseHookSerializer(serializers.HyperlinkedModelSerializer):
    author_uuid = serializers.UUIDField(read_only=True, source="user.uuid")
    author_fullname = serializers.CharField(read_only=True, source="user.full_name")
    author_username = serializers.CharField(read_only=True, source="user.username")
    author_email = serializers.CharField(read_only=True, source="user.email")
    hook_type = serializers.SerializerMethodField()

    class Meta:
        model = models.BaseHook

        fields = (
            "url",
            "uuid",
            "is_active",
            "author_uuid",
            "event_types",
            "event_groups",
            "created",
            "modified",
            "hook_type",
            "author_fullname",
            "author_username",
            "author_email",
        )

        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
        }

    def get_fields(self):
        """
        When static declaration is used, event type choices are fetched too early -
        even before all apps are initialized. As a result, some event types are missing.
        When dynamic declaration is used, all valid event types are available as choices.
        """
        fields = super().get_fields()
        fields["event_types"] = serializers.MultipleChoiceField(
            choices=event_logger.get_valid_events(), required=False
        )
        fields["event_groups"] = serializers.MultipleChoiceField(
            choices=event_logger.get_event_groups_keys(), required=False
        )
        return fields

    def create(self, validated_data):
        validated_data["user"] = self.context["request"].user
        return super().create(validated_data)

    def validate(self, attrs):
        if (
            not self.instance
            and "event_types" not in attrs
            and "event_groups" not in attrs
        ):
            raise serializers.ValidationError(
                _("Please specify list of event_types or event_groups.")
            )

        if "event_groups" in attrs:
            events = list(attrs.get("event_types", []))
            groups = list(attrs.get("event_groups", []))
            events = sorted(set(event_logger.expand_event_groups(groups)) | set(events))

            attrs["event_types"] = events
            attrs["event_groups"] = groups

        elif "event_types" in attrs:
            attrs["event_types"] = list(attrs["event_types"])

        return attrs

    def get_hook_type(self, hook) -> str:
        raise NotImplementedError


class SummaryHookSerializer(serializers.Serializer):
    def to_representation(self, instance):
        if type(instance) is models.BaseHook:
            for model in models.BaseHook.get_all_models():
                if model == models.BaseHook:
                    continue
                attr = model.__name__.lower()
                if hasattr(instance, attr):
                    instance = getattr(instance, attr)
                    break
        serializer = self.get_hook_serializer(instance.__class__)
        return serializer(instance, context=self.context).data

    def get_hook_serializer(self, cls):
        for serializer in BaseHookSerializer.__subclasses__():
            if serializer.Meta.model == cls:
                return serializer
        raise ValueError("Hook serializer for %s class is not found" % cls)


class WebHookSerializer(BaseHookSerializer):
    content_type = NaturalChoiceField(
        models.WebHook.ContentTypeChoices.choices, required=False
    )

    class Meta(BaseHookSerializer.Meta):
        model = models.WebHook
        fields = BaseHookSerializer.Meta.fields + ("destination_url", "content_type")

    def get_hook_type(self, hook) -> str:
        return "webhook"


class EmailHookSerializer(BaseHookSerializer):
    class Meta(BaseHookSerializer.Meta):
        model = models.EmailHook
        fields = BaseHookSerializer.Meta.fields + ("email",)

    def get_hook_type(self, hook) -> str:
        return "email"


class EventSubscriptionObservableObjectSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField(required=False)
    object_type = serializers.CharField()
    object_id = serializers.IntegerField(required=False)


@extend_schema_field(EventSubscriptionObservableObjectSerializer(many=True))
class ObservableObjectsField(serializers.JSONField):
    pass


class EventSubscriptionSerializer(serializers.HyperlinkedModelSerializer):
    observable_objects = ObservableObjectsField(
        default=list,
        help_text="List of objects to observe. Each item must have 'object_type' "
        "(one of: order, user_role, resource, offering_user, importable_resources, "
        "service_account, course_account, resource_periodic_limits) "
        "and optionally 'object_id' (integer). "
        'Example: [{"object_type": "resource"}, {"object_type": "order", "object_id": 123}]',
    )
    user_uuid = serializers.UUIDField(read_only=True, source="user.uuid")
    user_username = serializers.ReadOnlyField(source="user.username")
    user_full_name = serializers.ReadOnlyField(source="user.full_name")

    class Meta:
        model = models.EventSubscription
        fields = (
            "uuid",
            "url",
            "description",
            "user",
            "user_uuid",
            "user_username",
            "user_full_name",
            "observable_objects",
            "created",
            "modified",
            "source_ip",
        )
        read_only_fields = ("user", "source_ip")
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "event-subscription-detail",
            },
            "user": {
                "lookup_field": "uuid",
                "view_name": "user-detail",
            },
            "description": {"required": False},
        }

    def validate_observable_objects(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError(
                "The observable_objects field must be a list of JSON objects."
            )

        required_keys = {"object_type", "object_id"}
        for item in value:
            request_keys = set(item.keys())
            if not request_keys.issubset(required_keys):
                raise serializers.ValidationError(
                    f"The observable_objects field must contain keys only: {', '.join(required_keys)}"
                )

            if not isinstance(item.get("object_type"), str):
                raise serializers.ValidationError("object_type value must be a string.")

            object_types = enums.ObservableObjectType.values

            if item.get("object_type") not in object_types:
                raise serializers.ValidationError(
                    f"Invalid object_type. Must be one of: {', '.join(object_types)}"
                )

            if item.get("object_id") and not isinstance(item.get("object_id"), int):
                raise serializers.ValidationError("object_id value must be an integer.")

        return value

    @transaction.atomic
    def create(self, validated_data):
        user = validated_data["user"]
        object_uuid = uuid.uuid4().hex
        validated_data["uuid"] = object_uuid
        vhost_name = user.uuid.hex
        rmq_backend = backend.RabbitMQManagementBackend()

        # Create virtual host
        if not rmq_backend.create_rabbitmq_virtual_host(vhost_name):
            logger.error("Failed to create RabbitMQ virtual host: %s", vhost_name)
            raise serializers.ValidationError("Failed to create RabbitMQ virtual host")

        # Create RabbitMQ user. refresh_token get-or-creates the DRF token,
        # avoiding Token.DoesNotExist when the caller authenticated without one.
        if not rmq_backend.create_rabbitmq_user(object_uuid, refresh_token(user).key):
            logger.error("Failed to create RabbitMQ user: %s", object_uuid)
            raise serializers.ValidationError("Failed to create RabbitMQ user")

        # Assign permissions: consumer needs `configure` perm to create a queue in RMQ
        permissions = {"configure": ".*", "write": ".*", "read": ".*"}
        if not rmq_backend.assign_rabbitmq_vhost_permissions(
            object_uuid, vhost_name, permissions
        ):
            logger.error(
                "Failed to assign RabbitMQ permissions for user: %s", object_uuid
            )
            # Cleanup user if permission assignment fails
            rmq_backend.delete_rabbitmq_user(object_uuid)
            raise serializers.ValidationError("Failed to assign RabbitMQ permissions")

        return super().create(validated_data)


class EventSubscriptionQueueSerializer(serializers.HyperlinkedModelSerializer):
    """Serializer for reading EventSubscriptionQueue instances."""

    queue_name = serializers.CharField(read_only=True)
    vhost = serializers.CharField(read_only=True)
    event_subscription_uuid = serializers.CharField(
        read_only=True, source="event_subscription.uuid.hex"
    )
    offering_uuid = serializers.CharField(read_only=True, source="offering_uuid.hex")

    class Meta:
        model = models.EventSubscriptionQueue
        fields = (
            "uuid",
            "url",
            "event_subscription",
            "event_subscription_uuid",
            "offering_uuid",
            "object_type",
            "queue_name",
            "vhost",
            "created",
        )
        read_only_fields = ("queue_name", "vhost", "event_subscription")
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "event-subscription-queue-detail",
            },
            "event_subscription": {
                "lookup_field": "uuid",
                "view_name": "event-subscription-detail",
            },
        }


# What validate_offering_uuid below requires, as the schema publishes it.
QUEUES_FOR_ACCESSIBLE_OFFERING = access.custom(
    "The caller holds a role on the offering, on its organization or service "
    "provider, or on the project it belongs to, or a site-wide grant to list "
    "offerings; staff and global support name any offering. An identity "
    "manager of an ISD names any active, paused or unavailable offering."
)


_offering_access_validator: Callable[[Any, Any], None] | None = None


def register_offering_access_validator(
    validator: Callable[[Any, Any], None],
) -> None:
    """Register ``validator(user, offering_uuid) -> None`` for event subscription queues.

    Higher-layer apps (marketplace) register offering existence and access
    checks in ``AppConfig.ready()`` so ``waldur_core.logging`` does not import
    ``waldur_mastermind.marketplace``.
    """
    global _offering_access_validator
    _offering_access_validator = validator


class EventSubscriptionQueueCreateSerializer(serializers.Serializer):
    """Serializer for creating EventSubscriptionQueue instances."""

    offering_uuid = serializers.UUIDField(
        help_text="UUID of the offering to receive events for"
    )
    object_type = serializers.ChoiceField(
        choices=enums.ObservableObjectType.choices,
        help_text="Type of observable object (e.g., 'resource', 'order')",
    )

    def validate_offering_uuid(self, value):
        """Verify user has access to this offering."""
        request = self.context.get("request")
        if not request or not request.user:
            raise serializers.ValidationError("Authentication required")

        if _offering_access_validator is None:
            raise serializers.ValidationError(
                "Offering access validation is not available"
            )

        _offering_access_validator(request.user, value)
        return value

    @transaction.atomic
    def create(self, validated_data):
        event_subscription = self.context["event_subscription"]
        offering_uuid = validated_data["offering_uuid"]
        object_type = validated_data["object_type"]

        # Create the EventSubscriptionQueue in the database
        queue = models.EventSubscriptionQueue.objects.create(
            event_subscription=event_subscription,
            offering_uuid=offering_uuid,
            object_type=object_type,
        )

        # Create the queue in RabbitMQ with correct arguments
        rmq_backend = backend.RabbitMQManagementBackend()
        queue_created = rmq_backend.create_queue(
            vhost=queue.vhost,
            queue_name=queue.queue_name,
            durable=True,
            auto_delete=False,
            arguments=backend.SUBSCRIPTION_QUEUE_ARGUMENTS,
            replace_mismatched=True,
        )

        if not queue_created:
            logger.error(
                "Failed to create RabbitMQ queue '%s' in vhost '%s'",
                queue.queue_name,
                queue.vhost,
            )
            raise serializers.ValidationError(
                "Failed to create queue in RabbitMQ. Please try again."
            )

        logger.info(
            "Created subscription queue '%s' for subscription %s, offering %s, type %s",
            queue.queue_name,
            event_subscription.uuid.hex,
            offering_uuid,
            object_type,
        )

        return queue


class EventStatsSerializer(serializers.Serializer):
    year = serializers.IntegerField(read_only=True)
    month = serializers.IntegerField(read_only=True)
    count = serializers.IntegerField(read_only=True)


class RmqWaldurUserSerializer(serializers.Serializer):
    full_name = serializers.CharField(read_only=True)
    username = serializers.CharField(read_only=True)
    email = serializers.EmailField(read_only=True)


class RmqSubscriptionSerializer(serializers.Serializer):
    created = serializers.DateTimeField(read_only=True)
    uuid = serializers.UUIDField(read_only=True)
    source_ip = serializers.IPAddressField(read_only=True)


class RmqVHostStatsItemSerializer(serializers.Serializer):
    name = serializers.CharField(read_only=True)
    waldur_user = RmqWaldurUserSerializer(read_only=True)
    subscriptions = RmqSubscriptionSerializer(many=True, read_only=True)


class RmqVHostStatsSerializer(serializers.ListSerializer):
    child = RmqVHostStatsItemSerializer()


class EmailLogSerializer(serializers.HyperlinkedModelSerializer):
    class Meta:
        model = models.EmailLog
        fields = (
            "uuid",
            "url",
            "sent_at",
            "subject",
            "body",
            "emails",
        )

        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "email-log-detail",
            },
        }


# The models a notification record may name as its scope. Each one's
# ``get_permitted_objects`` is a real rule: the structure default lets every
# object through for a model without a ``Permissions`` class, so a model is
# added here only once its rule has been checked. Any other scope shows null.
NOTIFICATION_SCOPE_MODELS = frozenset(
    {
        "invoices.invoice",
        "marketplace.order",
        "marketplace.resource",
        "proposal.proposal",
        "proposal.review",
        "structure.customer",
        "structure.project",
        "support.issue",
    }
)


def visible_scopes(user, deliveries) -> dict:
    """``{(content_type_id, object_id): uuid hex}`` of the scopes of
    ``deliveries`` that ``user`` may see, one query per scope type.

    A scope is visible where its model is one of
    ``NOTIFICATION_SCOPE_MODELS`` and its ``get_permitted_objects(user)`` --
    the same visibility its own event feed uses -- includes it. Any other
    model shows no scope, and neither does a model whose rule fails.
    """
    by_type = defaultdict(set)
    for delivery in deliveries:
        if delivery.content_type_id and delivery.object_id:
            by_type[delivery.content_type_id].add(delivery.object_id)
    result = {}
    for content_type_id, ids in by_type.items():
        model = ContentType.objects.get_for_id(content_type_id).model_class()
        if model is None or model._meta.label_lower not in NOTIFICATION_SCOPE_MODELS:
            continue
        try:
            rows = list(
                cast("type[LoggableMixin]", model)
                .get_permitted_objects(user)
                .filter(pk__in=ids)
                .values_list("pk", "uuid")
            )
        except Exception:
            # One model's rule failing hides its scopes, not the whole page.
            logger.exception(
                "Could not resolve notification scopes of %s", model._meta.label
            )
            continue
        for pk, scope_uuid in rows:
            result[(content_type_id, pk)] = scope_uuid.hex
    return result


def _load_visible_scopes(deliveries, ctx):
    if ctx.request is None:
        return {}
    scopes = visible_scopes(ctx.user, deliveries)
    result = {}
    for (content_type_id, object_id), scope_uuid in scopes.items():
        content_type = ContentType.objects.get_for_id(content_type_id)
        result[(content_type_id, object_id)] = (
            str(cast("type[Model]", content_type.model_class())._meta),
            scope_uuid,
        )
    return result


class NotificationUrlField(serializers.HyperlinkedIdentityField):
    """Links a row by its uuid. An email log row matched by address is shown
    as a record that is never saved, so it has no pk, which would make the
    default field give no link."""

    def get_url(self, obj, view_name, request, format):
        return self.reverse(
            view_name,
            kwargs={self.lookup_url_kwarg: getattr(obj, self.lookup_field)},
            request=request,
            format=format,
        )


class MyNotificationSerializer(
    contributions.BatchFieldsMixin, serializers.HyperlinkedModelSerializer
):
    """A notification as its recipient sees it in the portal."""

    serializer_url_field = NotificationUrlField

    body_html = serializers.SerializerMethodField()
    # Serializer field name shadows DRF Field attribute.
    source = serializers.ChoiceField(  # ty: ignore[invalid-assignment]
        source="notification_source",
        choices=models.NotificationSource.choices,
        read_only=True,
        help_text="The per-recipient record, or the email log for mail sent "
        "before the records were kept or without one.",
    )
    matched_by_address = serializers.BooleanField(
        read_only=True,
        help_text="Shown because it was sent to the user's address, not "
        "recorded for the user: read-only, and its email is the user's own "
        "address, whoever else received it.",
    )

    batch_fields = (
        contributions.FieldBatch(
            key="visible_scope",
            load=_load_visible_scopes,
            obj_key=lambda delivery: (delivery.content_type_id, delivery.object_id),
            fields={
                "scope_type": contributions.Projection(
                    serializers.CharField(
                        read_only=True,
                        allow_null=True,
                        help_text=(
                            "The type of the object the notification is about, as "
                            "``app_label.model``; null unless the caller may see "
                            "the object."
                        ),
                    ),
                    get=itemgetter(0),
                ),
                "scope_uuid": contributions.Projection(
                    contributions.ValueField(
                        schema=serializers.UUIDField(allow_null=True),
                        allow_null=True,
                        help_text=(
                            "The uuid of the object the notification is about; "
                            "null unless the caller may see the object."
                        ),
                    ),
                    get=itemgetter(1),
                ),
            },
        ),
    )

    class Meta:
        model = models.NotificationDelivery
        fields = (
            "uuid",
            "url",
            "created",
            "notification_key",
            "status",
            "email",
            "subject",
            "body_text",
            "body_html",
            "seen_at",
            "redacted",
            "source",
            "matched_by_address",
        )
        read_only_fields = fields
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "my-notification-detail"},
        }

    def get_body_html(self, delivery) -> str:
        # Stored as rendered; only markup that cannot run or restyle the
        # page reaches the client.
        return clean_rendered_html(delivery.body_html) if delivery.body_html else ""


class NotificationDeliverySerializer(MyNotificationSerializer):
    """A notification record as staff and support see it."""

    # Every row here is a record as it is: nothing is matched by address.
    source = None
    matched_by_address = None

    user_uuid = serializers.SlugRelatedField(
        source="user", slug_field="uuid", read_only=True, allow_null=True
    )
    user_username = serializers.CharField(
        source="user.username", read_only=True, allow_null=True, default=None
    )
    email_log_uuid = serializers.SlugRelatedField(
        source="email_log", slug_field="uuid", read_only=True, allow_null=True
    )

    class Meta(MyNotificationSerializer.Meta):
        fields = (
            *(
                field
                for field in MyNotificationSerializer.Meta.fields
                if field not in ("source", "matched_by_address")
            ),
            "user_uuid",
            "user_username",
            "email_log_uuid",
            "message_id",
        )
        read_only_fields = fields
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "notification-delivery-detail",
            },
        }


class NotificationSummarySerializer(serializers.Serializer):
    unseen = serializers.IntegerField(
        read_only=True, help_text="Notifications the user has not opened."
    )
    new_since_last_visit = serializers.IntegerField(
        read_only=True,
        help_text="Notifications created since the user last opened the list.",
    )


class SystemLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.SystemLog
        fields = (
            "id",
            "created",
            "source",
            "instance",
            "level",
            "level_number",
            "logger_name",
            "message",
            "context",
        )
        read_only_fields = fields


class SystemLogStatsInstanceSerializer(serializers.Serializer):
    # Serializer field name shadows DRF Field attribute.
    source = serializers.CharField(read_only=True)  # ty: ignore[invalid-assignment]
    instance = serializers.CharField(read_only=True)
    count = serializers.IntegerField(read_only=True)


class SystemLogStatsResponseSerializer(serializers.Serializer):
    instances = SystemLogStatsInstanceSerializer(many=True, read_only=True)
    total_size_bytes = serializers.IntegerField(read_only=True)
    total_size_mb = serializers.FloatField(read_only=True)


class SystemLogInstanceSerializer(serializers.Serializer):
    # Serializer field name shadows DRF Field attribute.
    source = serializers.CharField(read_only=True)  # ty: ignore[invalid-assignment]
    instance = serializers.CharField(read_only=True)
    last_seen = serializers.DateTimeField(read_only=True)
    count = serializers.IntegerField(read_only=True)


# RabbitMQ Stats API Serializers


class RmqQueueStatsSerializer(serializers.Serializer):
    """Serializer for individual RabbitMQ queue statistics."""

    name = serializers.CharField(
        read_only=True,
        help_text="Queue name (e.g., 'subscription_{uuid}_offering_{uuid}_{type}')",
    )
    messages = serializers.IntegerField(
        read_only=True,
        help_text="Total number of messages in the queue",
    )
    messages_ready = serializers.IntegerField(
        read_only=True,
        help_text="Number of messages ready for delivery",
    )
    messages_unacknowledged = serializers.IntegerField(
        read_only=True,
        help_text="Number of messages awaiting acknowledgement",
    )
    consumers = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Number of active consumers for this queue; null when unknown because RabbitMQ keeps no "
        "statistics (management_agent.disable_metrics_collector, on in the "
        "official rabbitmq image)",
    )
    subscription_uuid = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Parsed subscription UUID from queue name",
    )
    offering_uuid = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Parsed offering UUID from queue name",
    )
    object_type = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Parsed object type from queue name (e.g., 'resource', 'order')",
    )
    consumer_uuid = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Parsed EventConsumer UUID from a unified consumer queue name",
    )
    queue_kind = serializers.ChoiceField(
        choices=enums.QueueKind.choices,
        read_only=True,
        help_text="How Waldur uses the queue: a unified consumer queue, a legacy "
        "subscription queue, or one whose name matches neither",
    )
    message_ttl = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Message TTL in milliseconds",
    )
    max_length = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Maximum number of messages in queue",
    )
    max_length_bytes = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Maximum total size of messages in bytes",
    )
    expires = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Queue TTL - auto-delete after idle in milliseconds",
    )
    overflow = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Behavior when full: 'drop-head', 'reject-publish', or 'reject-publish-dlx'",
    )
    dead_letter_exchange = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Dead letter exchange name",
    )
    dead_letter_routing_key = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Dead letter routing key",
    )
    max_priority = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Maximum priority level (1-255)",
    )
    queue_mode = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Queue mode: 'default' or 'lazy'",
    )
    queue_type = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Queue type: 'classic', 'quorum', or 'stream'",
    )


class RmqStatsUserSerializer(serializers.Serializer):
    """Serializer for Waldur user information linked to a RabbitMQ vhost."""

    uuid = serializers.CharField(
        read_only=True,
        help_text="Waldur user UUID",
    )
    username = serializers.CharField(
        read_only=True,
        help_text="Waldur username",
    )
    full_name = serializers.CharField(
        read_only=True,
        help_text="User's full name",
    )


class RmqVhostStatsSerializer(serializers.Serializer):
    """Serializer for RabbitMQ vhost statistics with queues."""

    name = serializers.CharField(
        read_only=True,
        help_text="Virtual host name (corresponds to Waldur user UUID)",
    )
    user = RmqStatsUserSerializer(
        read_only=True,
        allow_null=True,
        help_text="Waldur user associated with this vhost",
    )
    queues = RmqQueueStatsSerializer(
        many=True,
        read_only=True,
        help_text="List of subscription queues in this vhost",
    )
    total_messages = serializers.IntegerField(
        read_only=True,
        help_text="Total messages across all queues in this vhost",
    )


class RmqStatsResponseSerializer(serializers.Serializer):
    """
    Response serializer for RabbitMQ subscription queue statistics.

    Provides aggregated statistics across all vhosts with subscription queues,
    including Waldur user information and parsed queue name components.
    """

    vhosts = RmqVhostStatsSerializer(
        many=True,
        read_only=True,
        help_text="List of vhosts with their subscription queues",
    )
    total_messages = serializers.IntegerField(
        read_only=True,
        help_text="Total messages across all subscription queues",
    )
    total_queues = serializers.IntegerField(
        read_only=True,
        help_text="Total number of subscription queues",
    )


class RmqPurgeRequestSerializer(serializers.Serializer):
    """Request serializer for purging or deleting RabbitMQ queues."""

    vhost = serializers.CharField(
        required=False,
        help_text="Virtual host name containing the queue(s)",
    )
    queue_name = serializers.CharField(
        required=False,
        help_text="Specific queue name (requires vhost)",
    )
    queue_pattern = serializers.CharField(
        required=False,
        help_text="Glob pattern to match queue names (e.g., '*_resource'). Requires vhost.",
    )
    purge_all_subscription_queues = serializers.BooleanField(
        required=False,
        default=False,
        help_text="If true, purge all subscription queues across all vhosts",
    )
    delete_queue = serializers.BooleanField(
        required=False,
        default=False,
        help_text="If true, delete the queue(s) entirely instead of just purging messages",
    )
    delete_all_subscription_queues = serializers.BooleanField(
        required=False,
        default=False,
        help_text="If true, delete all subscription queues across all vhosts",
    )

    def validate(self, attrs):
        vhost = attrs.get("vhost")
        queue_name = attrs.get("queue_name")
        queue_pattern = attrs.get("queue_pattern")
        purge_all = attrs.get("purge_all_subscription_queues", False)
        delete_all = attrs.get("delete_all_subscription_queues", False)

        if not purge_all and not delete_all and not vhost:
            raise serializers.ValidationError(
                "Must specify 'purge_all_subscription_queues', 'delete_all_subscription_queues', "
                "or 'vhost' with 'queue_name'/'queue_pattern'"
            )

        if purge_all and delete_all:
            raise serializers.ValidationError(
                "Cannot specify both 'purge_all_subscription_queues' and 'delete_all_subscription_queues'."
            )

        if (purge_all or delete_all) and (vhost or queue_name or queue_pattern):
            raise serializers.ValidationError(
                "Cannot combine 'purge_all_subscription_queues' or "
                "'delete_all_subscription_queues' with 'vhost', 'queue_name', or 'queue_pattern'."
            )

        if vhost and not queue_name and not queue_pattern:
            raise serializers.ValidationError(
                "When 'vhost' is specified, must also provide 'queue_name' or 'queue_pattern'"
            )

        return attrs


class RmqPurgeResponseSerializer(serializers.Serializer):
    """Response serializer for queue purge/delete operations."""

    purged_queues = serializers.IntegerField(
        read_only=True,
        help_text="Number of queues that were purged",
    )
    purged_messages = serializers.IntegerField(
        read_only=True,
        help_text="Total number of messages that were purged",
    )
    deleted_queues = serializers.IntegerField(
        read_only=True,
        help_text="Number of queues that were deleted",
    )


class RmqStatsErrorSerializer(serializers.Serializer):
    """Error response serializer for RabbitMQ stats operations."""

    error = serializers.CharField(
        read_only=True,
        help_text="Error message describing what went wrong",
    )


# Enriched Connection Serializers (Part A)


class RmqClientPropertiesSerializer(serializers.Serializer):
    """Serializer for RabbitMQ client properties from connection."""

    product = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Client product name (e.g., 'pika', 'amqp-client')",
    )
    version = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Client library version",
    )
    platform = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Client platform (e.g., 'Python 3.12')",
    )


class RmqEnrichedConnectionSerializer(serializers.Serializer):
    """Serializer for enriched RabbitMQ connection data with traffic stats."""

    source_ip = serializers.CharField(
        read_only=True,
        help_text="Client IP address",
    )
    vhost = serializers.CharField(
        read_only=True,
        help_text="Virtual host name",
    )
    connected_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="Connection establishment timestamp",
    )
    state = serializers.CharField(
        read_only=True,
        help_text="Connection state: 'running', 'blocked', 'blocking'",
    )
    recv_oct = serializers.IntegerField(
        read_only=True,
        help_text="Bytes received on this connection",
    )
    send_oct = serializers.IntegerField(
        read_only=True,
        help_text="Bytes sent on this connection",
    )
    channels = serializers.IntegerField(
        read_only=True,
        help_text="Number of channels on this connection",
    )
    timeout = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Heartbeat timeout in seconds",
    )
    client_properties = RmqClientPropertiesSerializer(
        read_only=True,
        allow_null=True,
        help_text="Client identification properties",
    )


class RmqEnrichedUserStatsItemSerializer(serializers.Serializer):
    """Serializer for RabbitMQ user with enriched connection details."""

    username = serializers.CharField(
        read_only=True,
        help_text="RabbitMQ username (corresponds to EventSubscription UUID)",
    )
    connections = RmqEnrichedConnectionSerializer(
        many=True,
        read_only=True,
        help_text="List of active connections with detailed statistics",
    )


class RmqEnrichedUserStatsSerializer(serializers.ListSerializer):
    """List serializer for enriched RabbitMQ user statistics."""

    child = RmqEnrichedUserStatsItemSerializer()


# RabbitMQ Overview Serializers (Part C)


class RmqMessageStatsSerializer(serializers.Serializer):
    """Serializer for RabbitMQ message throughput statistics."""

    publish = serializers.IntegerField(
        read_only=True,
        help_text="Total messages published",
    )
    publish_rate = serializers.FloatField(
        read_only=True,
        help_text="Messages published per second",
    )
    deliver = serializers.IntegerField(
        read_only=True,
        help_text="Total messages delivered to consumers",
    )
    deliver_rate = serializers.FloatField(
        read_only=True,
        help_text="Messages delivered per second",
    )
    confirm = serializers.IntegerField(
        read_only=True,
        help_text="Total messages confirmed by broker",
    )
    confirm_rate = serializers.FloatField(
        read_only=True,
        help_text="Messages confirmed per second",
    )
    ack = serializers.IntegerField(
        read_only=True,
        help_text="Total messages acknowledged by consumers",
    )
    ack_rate = serializers.FloatField(
        read_only=True,
        help_text="Messages acknowledged per second",
    )


class RmqQueueTotalsSerializer(serializers.Serializer):
    """Serializer for RabbitMQ global queue message totals."""

    messages = serializers.IntegerField(
        read_only=True,
        help_text="Total messages across all queues",
    )
    messages_ready = serializers.IntegerField(
        read_only=True,
        help_text="Messages ready for delivery",
    )
    messages_unacknowledged = serializers.IntegerField(
        read_only=True,
        help_text="Messages awaiting acknowledgement",
    )


class RmqObjectTotalsSerializer(serializers.Serializer):
    """Serializer for RabbitMQ object counts."""

    connections = serializers.IntegerField(
        read_only=True,
        help_text="Total active connections",
    )
    channels = serializers.IntegerField(
        read_only=True,
        help_text="Total active channels",
    )
    exchanges = serializers.IntegerField(
        read_only=True,
        help_text="Total exchanges",
    )
    queues = serializers.IntegerField(
        read_only=True,
        help_text="Total queues",
    )
    consumers = serializers.IntegerField(
        read_only=True,
        help_text="Total active consumers",
    )


class RmqListenerSerializer(serializers.Serializer):
    """Serializer for RabbitMQ protocol listener."""

    protocol = serializers.CharField(
        read_only=True,
        help_text="Protocol name (e.g., 'amqp', 'http', 'clustering')",
    )
    port = serializers.IntegerField(
        read_only=True,
        help_text="Listening port number",
    )


class RmqOverviewSerializer(serializers.Serializer):
    """Serializer for RabbitMQ cluster overview statistics."""

    cluster_name = serializers.CharField(
        read_only=True,
        help_text="Name of the RabbitMQ cluster",
    )
    rabbitmq_version = serializers.CharField(
        read_only=True,
        help_text="RabbitMQ server version",
    )
    erlang_version = serializers.CharField(
        read_only=True,
        help_text="Erlang/OTP runtime version",
    )
    message_stats = RmqMessageStatsSerializer(
        read_only=True,
        help_text="Message throughput statistics with rates",
    )
    queue_totals = RmqQueueTotalsSerializer(
        read_only=True,
        help_text="Global queue message counts",
    )
    object_totals = RmqObjectTotalsSerializer(
        read_only=True,
        help_text="Counts of connections, channels, queues, etc.",
    )
    node = serializers.CharField(
        read_only=True,
        help_text="Current RabbitMQ node name",
    )
    listeners = RmqListenerSerializer(
        many=True,
        read_only=True,
        help_text="Active protocol listeners",
    )


# Pubsub Debug API Serializers


class CircuitBreakerConfigSerializer(serializers.Serializer):
    """Serializer for circuit breaker configuration."""

    failure_threshold = serializers.IntegerField(
        read_only=True,
        help_text="Number of failures before opening circuit",
    )
    recovery_timeout = serializers.IntegerField(
        read_only=True,
        help_text="Seconds to wait before attempting recovery",
    )
    success_threshold = serializers.IntegerField(
        read_only=True,
        help_text="Successful calls needed in half-open state to close",
    )


class CircuitBreakerStateChangeSerializer(serializers.Serializer):
    """Serializer for circuit breaker state change history."""

    timestamp = serializers.FloatField(
        read_only=True,
        help_text="Unix timestamp of state change",
    )
    from_state = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Previous state",
    )
    to_state = serializers.CharField(
        read_only=True,
        help_text="New state",
    )
    reason = serializers.CharField(
        read_only=True,
        help_text="Reason for state change",
    )


class CircuitBreakerStatusSerializer(serializers.Serializer):
    """Serializer for circuit breaker full status."""

    state = serializers.CharField(
        read_only=True,
        help_text="Current state: closed, open, or half_open",
    )
    failure_count = serializers.IntegerField(
        read_only=True,
        help_text="Number of consecutive failures",
    )
    success_count = serializers.IntegerField(
        read_only=True,
        help_text="Successful calls since last state change",
    )
    last_failure_time = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text="Unix timestamp of last failure",
    )
    last_state_change = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text="Unix timestamp of last state change",
    )
    config = CircuitBreakerConfigSerializer(
        read_only=True,
        help_text="Circuit breaker configuration",
    )
    state_history = CircuitBreakerStateChangeSerializer(
        many=True,
        read_only=True,
        help_text="Recent state transitions (last 50)",
    )


class CircuitBreakerResetSerializer(serializers.Serializer):
    """Serializer for circuit breaker reset response."""

    status = serializers.CharField(
        read_only=True,
        help_text="Operation status",
    )
    state = serializers.CharField(
        read_only=True,
        help_text="New circuit breaker state after reset",
    )


class PublishingMetricsSerializer(serializers.Serializer):
    """Serializer for message publishing metrics."""

    messages_sent = serializers.IntegerField(
        read_only=True,
        help_text="Total messages successfully sent",
    )
    messages_failed = serializers.IntegerField(
        read_only=True,
        help_text="Total failed message attempts",
    )
    messages_retried = serializers.IntegerField(
        read_only=True,
        help_text="Messages that required retry",
    )
    messages_skipped = serializers.IntegerField(
        read_only=True,
        help_text="Messages skipped due to circuit breaker",
    )
    circuit_breaker_trips = serializers.IntegerField(
        read_only=True,
        help_text="Number of times circuit breaker opened",
    )
    rate_limiter_rejections = serializers.IntegerField(
        read_only=True,
        help_text="Messages rejected by rate limiter",
    )
    avg_publish_time_ms = serializers.FloatField(
        read_only=True,
        help_text="Average message publish latency in milliseconds",
    )
    last_publish_time = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text="Unix timestamp of last publish attempt",
    )


class MessageStateCacheFilterSerializer(serializers.Serializer):
    """Serializer for message state cache filter params."""

    resource_uuid = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Filter by resource UUID",
    )
    message_type = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Filter by message type",
    )


class MessageStateCacheSerializer(serializers.Serializer):
    """Serializer for message state cache statistics."""

    cache_ttl = serializers.IntegerField(
        read_only=True,
        help_text="Cache TTL in seconds",
    )
    description = serializers.CharField(
        read_only=True,
        help_text="Cache description",
    )
    filter = MessageStateCacheFilterSerializer(
        read_only=True,
        help_text="Applied filters",
    )


class PubsubCircuitBreakerSummarySerializer(serializers.Serializer):
    """Serializer for circuit breaker summary in overview."""

    state = serializers.CharField(
        read_only=True,
        help_text="Current state: closed, open, or half_open",
    )
    healthy = serializers.BooleanField(
        read_only=True,
        help_text="Whether circuit breaker is in healthy state (closed)",
    )
    failure_count = serializers.IntegerField(
        read_only=True,
        help_text="Number of consecutive failures",
    )


class PubsubMetricsSummarySerializer(serializers.Serializer):
    """Serializer for metrics summary in overview."""

    messages_sent = serializers.IntegerField(
        read_only=True,
        help_text="Total messages sent",
    )
    messages_failed = serializers.IntegerField(
        read_only=True,
        help_text="Total messages failed",
    )
    failure_rate = serializers.CharField(
        read_only=True,
        help_text="Failure rate as percentage string",
    )
    avg_latency_ms = serializers.FloatField(
        read_only=True,
        help_text="Average publish latency in milliseconds",
    )


class PubsubOverviewSerializer(serializers.Serializer):
    """Serializer for pubsub system health overview."""

    health_status = serializers.CharField(
        read_only=True,
        help_text="Overall health: healthy, degraded, or critical",
    )
    issues = serializers.ListField(
        child=serializers.CharField(),
        read_only=True,
        help_text="List of current issues affecting health",
    )
    circuit_breaker = PubsubCircuitBreakerSummarySerializer(
        read_only=True,
        help_text="Circuit breaker summary",
    )
    metrics = PubsubMetricsSummarySerializer(
        read_only=True,
        help_text="Publishing metrics summary",
    )
    last_updated = serializers.DateTimeField(
        read_only=True,
        help_text="Timestamp when overview was generated",
    )


class TopQueueSerializer(serializers.Serializer):
    """Serializer for top queue by message count."""

    vhost = serializers.CharField(
        read_only=True,
        help_text="Virtual host name",
    )
    name = serializers.CharField(
        read_only=True,
        help_text="Queue name",
    )
    messages = serializers.IntegerField(
        read_only=True,
        help_text="Number of messages in queue",
    )
    consumers = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Number of consumers attached; null when unknown because RabbitMQ keeps no "
        "statistics (management_agent.disable_metrics_collector, on in the "
        "official rabbitmq image)",
    )


class EventSubscriptionQueuesOverviewSerializer(serializers.Serializer):
    """Serializer for subscription queues overview."""

    total_vhosts = serializers.IntegerField(
        read_only=True,
        help_text="Total number of vhosts with subscription queues",
    )
    total_queues = serializers.IntegerField(
        read_only=True,
        help_text="Total number of subscription queues",
    )
    total_messages = serializers.IntegerField(
        read_only=True,
        help_text="Total messages across all subscription queues",
    )
    top_queues_by_messages = TopQueueSerializer(
        many=True,
        read_only=True,
        help_text="Top 10 queues by message count",
    )


class DLQQueueSerializer(serializers.Serializer):
    """Serializer for dead letter queue info."""

    vhost = serializers.CharField(
        read_only=True,
        help_text="Virtual host name",
    )
    queue_name = serializers.CharField(
        read_only=True,
        help_text="DLQ queue name",
    )
    messages = serializers.IntegerField(
        read_only=True,
        help_text="Total messages in DLQ",
    )
    messages_ready = serializers.IntegerField(
        read_only=True,
        help_text="Messages ready for delivery",
    )
    consumers = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Number of consumers attached; null when unknown because RabbitMQ keeps no "
        "statistics (management_agent.disable_metrics_collector, on in the "
        "official rabbitmq image)",
    )


class DeadLetterQueueSerializer(serializers.Serializer):
    """Serializer for dead letter queue statistics."""

    total_dlq_messages = serializers.IntegerField(
        read_only=True,
        help_text="Total messages across all DLQs",
    )
    dlq_count = serializers.IntegerField(
        read_only=True,
        help_text="Number of DLQ queues found",
    )
    dlq_queues = DLQQueueSerializer(
        many=True,
        read_only=True,
        help_text="List of DLQ queues with their statistics",
    )
    note = serializers.CharField(
        read_only=True,
        help_text="Informational note about DLQs",
    )


# Event-consumer bindings accept one scope type beyond the shared
# BINDABLE_TYPE_MAP: a self-referential "user" binding for a user's own identity
# events (user_profile, user_ssh_key, user_lifecycle, user_role). Deliberately
# kept OUT of that map — it also validates Personal Access Token scopes and
# invitation targets, neither of which should accept users. The site scope is
# not bindable either: roles are granted on it, but nothing is bound to it.
EVENT_CONSUMER_TYPE_MAP = {**BINDABLE_TYPE_MAP, "user": ("core", "user")}


class EventConsumerScopeInputSerializer(AllowedScopeInputSerializer):
    def validate_type(self, value):
        if value not in EVENT_CONSUMER_TYPE_MAP:
            raise serializers.ValidationError(
                f"Unknown scope type '{value}'. Expected one of: "
                f"{sorted(EVENT_CONSUMER_TYPE_MAP)}."
            )
        return value


class EventConsumerRegistrationSerializer(serializers.Serializer):
    """Input for registering an event-consumer queue."""

    object_types = serializers.ListField(
        child=serializers.ChoiceField(
            choices=enums.ObservableObjectType.choices,
        ),
        required=False,
        # Deliberately NO default: an OMITTED field must mean "leave the
        # consumer's current filter alone", while an explicit [] means "all
        # types". Defaulting to [] would make a re-registration that simply
        # doesn't send the field silently widen a narrowed consumer to the full
        # firehose — for a global consumer, the all-user PII stream.
        help_text=(
            "Observable object types to receive. An explicit empty list means "
            "all types; omitting the field leaves an existing consumer's "
            "filter unchanged."
        ),
    )
    scopes = EventConsumerScopeInputSerializer(
        many=True,
        required=False,
        default=list,
        help_text=(
            "Entity bindings this consumer receives events for — e.g. "
            "several projects, a customer, an offering, or your own user "
            "(type 'user', your own UUID) for identity events. You may only "
            "bind to an entity you hold a role on, or to yourself. AN EMPTY "
            "LIST MEANS GLOBAL (every event, including all-user PII) and is "
            "staff/support only."
        ),
    )
    ephemeral = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Set by short-lived clients such as a browser tab. An ephemeral "
            "consumer and its queue are deleted once the queue has had no "
            "reader for EVENT_CONSUMER_EPHEMERAL_IDLE_HOURS, or once its owner "
            "has no active token. Re-registering an existing consumer without "
            "the flag makes it permanent. Re-registering a permanent consumer "
            "with it makes it ephemeral only for a browser-style registration "
            "(DRF token or session, previously too, bound to your own user); "
            "otherwise it stays permanent. Integrations should leave it unset."
        ),
    )

    def validate_scopes(self, value):
        """Resolve {type, uuid} bindings and enforce the privilege-escalation
        guard: you may only subscribe to what you already have access to."""
        user = self.context["request"].user
        resolved = []
        errors = []
        for entry in value:
            type_key = entry["type"]
            uuid_value = entry["uuid"]
            app_label, model_name = EVENT_CONSUMER_TYPE_MAP[type_key]
            try:
                content_type = ContentType.objects.get_by_natural_key(
                    app_label, model_name
                )
            except ContentType.DoesNotExist:
                errors.append(f"Unknown scope type '{type_key}'.")
                continue
            model = cast("type[Model]", content_type.model_class())
            instance = model.objects.filter(uuid=uuid_value).first()
            if instance is None:
                errors.append(f"{type_key} with uuid {uuid_value} does not exist.")
                continue
            if not event_dispatch.holds_role_on_event_chain(user, instance):
                errors.append(
                    f"You do not hold a role on {type_key} {uuid_value}, so you "
                    f"may not subscribe to its events."
                )
                continue
            # A ServiceProvider never appears in an event's scope-key chain --
            # get_scope_ancestors walks offering -> customer, not the provider row
            # -- so binding to one would be accepted and then match nothing, for
            # ever, with no error to explain the silence. The operator's intent is
            # unambiguous, so bind to the provider's customer instead: that is
            # exactly the key every offering of that provider yields.
            #
            # Matched on the natural key rather than by importing the model, since
            # this module is deliberately free of marketplace imports -- the same
            # reason EventConsumerScope binds through a GenericForeignKey.
            if (app_label, model_name) == ("marketplace", "serviceprovider"):
                # ServiceProvider has a customer FK, but is resolved dynamically via ContentType.
                instance = instance.customer  # ty: ignore[missing-attribute]
                content_type = ContentType.objects.get_by_natural_key(
                    "structure", "customer"
                )
            resolved.append(
                {"content_type_id": content_type.id, "object_id": instance.pk}
            )
        if errors:
            raise serializers.ValidationError(errors)
        return resolved


class EventConsumerRegistrationResponseSerializer(serializers.Serializer):
    rmq_username = serializers.CharField(
        help_text="RabbitMQ username (UUID hex) for STOMP authentication",
    )
    queue_name = serializers.CharField(
        help_text="RabbitMQ queue name (consumer_{consumer_uuid})",
    )
    vhost = serializers.CharField(help_text="RabbitMQ virtual host (user UUID)")
    observable_object_types = serializers.ListField(
        child=serializers.CharField(),
        help_text="Object types routed to this queue",
    )


class EventConsumerScopeOutputSerializer(serializers.Serializer):
    type = serializers.SerializerMethodField()
    uuid = serializers.SerializerMethodField()

    def get_type(self, scope) -> str | None:
        key = (scope.content_type.app_label, scope.content_type.model)
        for type_key, natural_key in EVENT_CONSUMER_TYPE_MAP.items():
            if natural_key == key:
                return type_key
        return scope.content_type.model

    def get_uuid(self, scope) -> str | None:
        target = scope.scope
        return getattr(target, "uuid", None) and target.uuid.hex


@extend_schema_field(serializers.ListField(child=serializers.CharField()))
class ObjectTypesField(serializers.JSONField):
    """A JSONField holding a list of object types, typed as such in the schema."""


def webhook_destination(url: str) -> str | None:
    """Scheme, host and port of a webhook URL — never its path, query or userinfo."""
    if not url:
        return None
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    try:
        port = f":{parsed.port}" if parsed.port else ""
    except ValueError:
        # Out-of-range or non-numeric port on a row stored before validation
        # checked it; listing consumers must not fail over it.
        port = ""
    return f"{parsed.scheme}://{host}{port}/…"


@extend_schema_field(
    {
        "type": "object",
        "additionalProperties": {
            "type": "array",
            "items": {
                "oneOf": [{"type": "string"}, {"type": "number"}, {"type": "boolean"}]
            },
        },
    }
)
class PayloadFiltersField(serializers.JSONField):
    """``{field: [allowed values]}``, typed as such in the schema."""


class EventConsumerSerializer(serializers.ModelSerializer):
    scopes = EventConsumerScopeOutputSerializer(many=True, read_only=True)
    is_global = serializers.BooleanField(read_only=True)
    object_types = ObjectTypesField(read_only=True)
    user_uuid = serializers.UUIDField(read_only=True, source="user.uuid")
    user_username = serializers.ReadOnlyField(source="user.username")
    user_full_name = serializers.ReadOnlyField(source="user.full_name")
    user_is_staff = serializers.ReadOnlyField(source="user.is_staff")
    # Declared rather than derived from the model field: ModelSerializer drops
    # allow_blank on a read-only field, and the resulting SDK enum would then
    # reject the empty string that rows predating the attribution hold.
    auth_kind = serializers.ChoiceField(
        choices=auth_utils.auth_method_choices(include_blank=True), read_only=True
    )
    authorized_via = serializers.ChoiceField(
        choices=enums.CONSUMER_AUTHORIZATION_CHOICES_WITH_BLANK, read_only=True
    )
    delivery_blocked_reason = serializers.SerializerMethodField()
    payload_filters = PayloadFiltersField(read_only=True)
    webhook_destination = serializers.SerializerMethodField(
        help_text="Scheme and host of the webhook URL. The full URL is a "
        "credential and is never returned."
    )

    def get_webhook_destination(self, consumer) -> str | None:
        return webhook_destination(consumer.webhook_url)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_delivery_blocked_reason(self, consumer) -> str | None:
        # None (not "") means events are being delivered — the frontend shows a
        # warning only for a non-null value.
        #
        # Costs a few queries per row: the viewset prefetches the bindings but
        # not their ancestor chains, which event_scope_keys walks, plus one role
        # query per consumer (staff/support rows short-circuit before either).
        # Bounded by page size. Not batched because the role check is per-owner
        # — one query over every owner and every binding on the page would match
        # one owner's role against another's binding.
        return event_dispatch.delivery_blocked_reason(consumer)

    class Meta:
        model = models.EventConsumer
        fields = (
            "uuid",
            "object_types",
            "scopes",
            "is_global",
            "rmq_username",
            "queue_created",
            "user_uuid",
            "user_username",
            "user_full_name",
            "user_is_staff",
            "auth_kind",
            "auth_token_prefix",
            "auth_token_name",
            "authorized_via",
            "delivery_blocked_reason",
            "delivery",
            "webhook_destination",
            "payload_filters",
            "last_delivered_at",
            "last_error",
            "last_error_at",
            "ephemeral",
            "unread_since",
            "created",
            "modified",
        )
        read_only_fields = fields


class WebhookConsumerFieldsMixin(serializers.Serializer):
    """Webhook destination and payload filters, shared by create and update."""

    webhook_url = serializers.CharField(
        write_only=True,
        help_text="HTTP(S) URL the messages are POSTed to as JSON. May carry "
        "its credential in the query string; it is stored as a secret and "
        "never returned.",
    )
    payload_filters = PayloadFiltersField(
        required=False,
        help_text='Allow-list over message fields, e.g. {"role_name": '
        '["CUSTOMER.OWNER"], "scope_type": ["customer"]}. A message is '
        "delivered only if every listed field holds one of its values.",
    )

    def validate_webhook_url(self, value):
        parsed = urlsplit(value)
        # The feed carries all-user PII and the URL often carries a credential:
        # neither may travel in clear text.
        if parsed.scheme != "https":
            raise serializers.ValidationError(_("Webhook URL must use https."))
        # Userinfo would become HTTP basic auth and, unlike a query-string
        # token, would sit in the netloc that every display of the host shows.
        try:
            parsed.port
        except ValueError:
            raise serializers.ValidationError(_("Webhook URL has an invalid port."))
        if parsed.username is not None or parsed.password is not None:
            raise serializers.ValidationError(
                _(
                    "Webhook URL must not contain user:password@. Put the "
                    "credential in the query string instead."
                )
            )
        try:
            validate_outbound_url(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages)
        return value

    def validate_payload_filters(self, value):
        try:
            models.validate_payload_filters(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages)
        return value


class EventConsumerWebhookSerializer(
    WebhookConsumerFieldsMixin, EventConsumerRegistrationSerializer
):
    """Input for creating a webhook event consumer (staff only)."""

    # A webhook has no queue for a reader to leave idle, so it is never
    # ephemeral; drop the inherited field from the input and the schema.
    ephemeral = None


class EventConsumerWebhookUpdateSerializer(WebhookConsumerFieldsMixin):
    """Partial update of a webhook consumer's destination and filters."""

    object_types = serializers.ListField(
        child=serializers.ChoiceField(
            choices=enums.ObservableObjectType.choices,
        ),
        required=False,
        help_text="Observable object types to receive; an empty list means all.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["webhook_url"].required = False


class EventConsumerResyncResponseSerializer(serializers.Serializer):
    object_types = serializers.ListField(
        child=serializers.CharField(),
        help_text="Object types whose current state is being replayed.",
    )


class EmailConfigSerializer(serializers.Serializer):
    """Effective outgoing mail settings. The password is never exposed."""

    backend = serializers.CharField(
        read_only=True, help_text="EMAIL_BACKEND class path"
    )
    host = serializers.CharField(read_only=True, help_text="EMAIL_HOST")
    port = serializers.IntegerField(
        read_only=True, allow_null=True, help_text="EMAIL_PORT"
    )
    host_user = serializers.CharField(
        read_only=True, allow_blank=True, help_text="EMAIL_HOST_USER"
    )
    has_password = serializers.BooleanField(
        read_only=True, help_text="Whether EMAIL_HOST_PASSWORD is set"
    )
    use_tls = serializers.BooleanField(read_only=True, help_text="EMAIL_USE_TLS")
    use_ssl = serializers.BooleanField(read_only=True, help_text="EMAIL_USE_SSL")
    timeout = serializers.IntegerField(
        read_only=True, allow_null=True, help_text="EMAIL_TIMEOUT in seconds"
    )
    default_from_email = serializers.CharField(
        read_only=True, allow_blank=True, help_text="DEFAULT_FROM_EMAIL"
    )
    default_reply_to_email = serializers.CharField(
        read_only=True, allow_blank=True, help_text="DEFAULT_REPLY_TO_EMAIL"
    )
    subject_prefix = serializers.CharField(
        read_only=True, allow_blank=True, help_text="EMAIL_SUBJECT_PREFIX"
    )


class EmailFindingSerializer(serializers.Serializer):
    """A single outcome of the mail configuration audit."""

    level = serializers.CharField(read_only=True, help_text="OK, WARNING or ERROR")
    code = serializers.CharField(read_only=True, help_text="Stable machine-readable id")
    title = serializers.CharField(read_only=True, help_text="Short summary")
    detail = serializers.CharField(
        read_only=True, allow_blank=True, help_text="What was observed"
    )
    remediation = serializers.CharField(
        read_only=True, allow_blank=True, help_text="How to fix it"
    )


class EmailDiagnosticsSerializer(serializers.Serializer):
    """Outcome of the outgoing mail sanity check."""

    status = serializers.CharField(
        read_only=True, help_text="Worst finding level: OK, WARNING or ERROR"
    )
    config = EmailConfigSerializer(read_only=True)
    findings = EmailFindingSerializer(many=True, read_only=True)
    enabled_notification_count = serializers.IntegerField(read_only=True)
    total_notification_count = serializers.IntegerField(read_only=True)
    emails_sent_last_week = serializers.IntegerField(read_only=True)
    last_email_sent_at = serializers.DateTimeField(read_only=True, allow_null=True)


class EmailProbeSerializer(serializers.Serializer):
    """Outcome of an SMTP connection attempt."""

    success = serializers.BooleanField(read_only=True)
    latency_ms = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Time to open the connection, in milliseconds",
    )
    error = serializers.CharField(
        read_only=True, allow_blank=True, help_text="Failure reason, empty on success"
    )


class EmailTestSendRequestSerializer(serializers.Serializer):
    email = serializers.EmailField(
        required=False,
        help_text="Recipient of the test message. Defaults to the current user's own address.",
    )


class EmailTestSendResultSerializer(serializers.Serializer):
    """Outcome of sending a test message."""

    success = serializers.BooleanField(read_only=True)
    email = serializers.EmailField(
        read_only=True, help_text="Address the test was sent to"
    )
    error = serializers.CharField(
        read_only=True, allow_blank=True, help_text="Failure reason, empty on success"
    )
