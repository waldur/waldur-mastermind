from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import exceptions, permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from waldur_core.core import access
from waldur_core.core.permissions import IsOwnSignIn
from waldur_core.os_notifications import vapid
from waldur_core.os_notifications.models import WebPushSubscription
from waldur_core.os_notifications.serializers import (
    OsNotificationConfigSerializer,
    WebPushSubscribeSerializer,
    WebPushSubscriptionSerializer,
    WebPushUnsubscribeSerializer,
)
from waldur_core.os_notifications.settings_groups import OsNotificationSettings

MAX_SUBSCRIPTIONS_PER_USER = 20

# Staff impersonating Bob must not be able to point his pushes at their browser.
OWN_SIGN_IN = [permissions.IsAuthenticated, IsOwnSignIn]


class OsNotificationConfigView(APIView):
    """Whether OS notifications are on, and the key a browser subscribes with."""

    permission_classes = OWN_SIGN_IN

    @extend_schema(
        summary="Get OS notification configuration",
        responses={200: OsNotificationConfigSerializer},
        description="Whether OS notifications are enabled and, when they are, the "
        "VAPID public key to pass to PushManager.subscribe as applicationServerKey.",
    )
    def get(self, request):
        enabled = OsNotificationSettings.load().enabled
        # Off, nothing is generated: a deployment that never enables them keeps
        # no key.
        public_key = vapid.get_keypair().public_key if enabled else None
        serializer = OsNotificationConfigSerializer(
            {"enabled": enabled, "vapid_public_key": public_key}
        )
        return Response(serializer.data)


class WebPushSubscriptionViewSet(viewsets.GenericViewSet):
    """The caller's browser push subscriptions.

    Keyed by endpoint rather than uuid, since that is what the browser knows.
    """

    queryset = WebPushSubscription.objects.order_by("-last_seen_at", "-pk")
    serializer_class = WebPushSubscriptionSerializer
    permission_classes = OWN_SIGN_IN
    throttle_scope = "os_notification_subscription"
    filter_backends = []

    access_declarations = {
        "create": [
            access.owned(
                "A subscription of the caller's browser. An endpoint another user "
                "holds moves to the caller: one browser, one signed-in user."
            )
        ],
        "unsubscribe": [access.owned("The caller's own subscription.")],
    }

    @access.shows("The caller's own subscriptions.")
    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return WebPushSubscription.objects.none()
        return super().get_queryset().filter(user=self.request.user)

    @extend_schema(
        summary="Subscribe this browser to OS notifications",
        request=WebPushSubscribeSerializer,
        responses={
            200: WebPushSubscriptionSerializer,
            201: WebPushSubscriptionSerializer,
            404: OpenApiResponse(description="OS notifications are not enabled."),
        },
        description="Creates the subscription, or refreshes it when the endpoint "
        "is already known. Browsers post it again on every app load.",
    )
    def create(self, request):
        if not OsNotificationSettings.load().enabled:
            raise exceptions.NotFound(
                _("OS notifications are not enabled on this deployment.")
            )
        serializer = WebPushSubscribeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        defaults = {
            "user": request.user,
            "p256dh": data["keys"]["p256dh"],
            "auth": data["keys"]["auth"],
            "last_seen_at": timezone.now(),
            "user_agent": data.get("user_agent", ""),
            # Failures counted against another user's or the old keys say
            # nothing about these.
            "failures": 0,
        }

        with transaction.atomic():
            # update_or_create locks an existing row, and of two concurrent
            # first posts the loser hits the unique endpoint and updates the
            # winner's row instead of failing.
            subscription, created = WebPushSubscription.objects.update_or_create(
                endpoint=data["endpoint"], defaults=defaults
            )
            # The queryset is most recently seen first, so this is the least.
            beyond_cap = list(
                self.get_queryset().values_list("pk", flat=True)[
                    MAX_SUBSCRIPTIONS_PER_USER:
                ]
            )
            if beyond_cap:
                WebPushSubscription.objects.filter(pk__in=beyond_cap).delete()

        return Response(
            WebPushSubscriptionSerializer(subscription).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    @extend_schema(
        summary="Unsubscribe this browser from OS notifications",
        request=WebPushUnsubscribeSerializer,
        responses={204: None},
        description="Deletes the caller's subscription with this endpoint. Answers "
        "204 whether or not there was one, and works while OS notifications are "
        "off, so a browser can always clean up after itself.",
    )
    @action(detail=False, methods=["post"])
    def unsubscribe(self, request):
        serializer = WebPushUnsubscribeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.get_queryset().filter(
            endpoint=serializer.validated_data["endpoint"]
        ).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
