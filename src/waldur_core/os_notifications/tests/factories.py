import factory

from waldur_core.core.tests.types import BaseMetaFactory
from waldur_core.os_notifications.models import WebPushSubscription
from waldur_core.structure.tests import factories as structure_factories


class WebPushSubscriptionFactory(
    factory.django.DjangoModelFactory, metaclass=BaseMetaFactory[WebPushSubscription]
):
    class Meta:
        model = WebPushSubscription

    user = factory.SubFactory(structure_factories.UserFactory)
    endpoint = factory.Sequence(
        lambda n: f"https://fcm.googleapis.com/fcm/send/subscription-{n}"
    )
    p256dh = "BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA_0QTpQtUbVlUls0VJXg7A8u-Ts1XbjhazAkj7I99e8QcYP7DkM"
    auth = "tBHItJI5svbpez7KI4CCXg"
    user_agent = "Mozilla/5.0"
