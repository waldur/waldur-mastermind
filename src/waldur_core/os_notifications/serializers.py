from typing import cast

from django.db.models import Field
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_core.os_notifications import endpoints
from waldur_core.os_notifications.models import WebPushSubscription

USER_AGENT_MAX_LENGTH = cast(
    "Field", WebPushSubscription._meta.get_field("user_agent")
).max_length


class OsNotificationConfigSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()
    vapid_public_key = serializers.CharField(allow_null=True)


class WebPushKeysSerializer(serializers.Serializer):
    p256dh = serializers.CharField(max_length=255)
    auth = serializers.CharField(max_length=255)


class WebPushSubscribeSerializer(serializers.Serializer):
    """What ``PushSubscription.toJSON()`` gives, plus the browser's user agent."""

    endpoint = serializers.URLField(max_length=2048)
    keys = WebPushKeysSerializer()
    user_agent = serializers.CharField(required=False, allow_blank=True)

    def validate_endpoint(self, value):
        if not endpoints.is_allowed(value):
            raise serializers.ValidationError(
                _("This is not a push service Waldur sends notifications through.")
            )
        return value

    def validate_user_agent(self, value):
        # Only shown to tell browsers apart; a long one must not refuse the subscription.
        return value[:USER_AGENT_MAX_LENGTH]


class WebPushUnsubscribeSerializer(serializers.Serializer):
    # Not checked against the allowlist: a row on a host dropped from it since
    # must stay removable.
    endpoint = serializers.CharField(max_length=2048)


class WebPushSubscriptionSerializer(serializers.ModelSerializer):
    class Meta:
        model = WebPushSubscription
        fields = ("uuid", "endpoint", "created", "last_seen_at")
        read_only_fields = fields
