from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from waldur_core.core.models import User
from waldur_core.os_notifications import tasks
from waldur_core.os_notifications.models import WebPushSubscription
from waldur_core.os_notifications.tests.factories import WebPushSubscriptionFactory
from waldur_core.structure.tests import factories as structure_factories


class ExpireSubscriptionsTest(TestCase):
    def test_deletes_unseen_for_60_days_and_keeps_recent(self):
        now = timezone.now()
        stale = WebPushSubscriptionFactory(last_seen_at=now - timedelta(days=61))
        recent = WebPushSubscriptionFactory(last_seen_at=now - timedelta(days=59))

        tasks.expire_subscriptions()

        self.assertFalse(WebPushSubscription.objects.filter(pk=stale.pk).exists())
        self.assertTrue(WebPushSubscription.objects.filter(pk=recent.pk).exists())

    def test_recent_success_does_not_keep_an_unseen_subscription(self):
        now = timezone.now()
        stale = WebPushSubscriptionFactory(
            last_seen_at=now - timedelta(days=61), last_success_at=now
        )

        tasks.expire_subscriptions()

        self.assertFalse(WebPushSubscription.objects.filter(pk=stale.pk).exists())


class UserLifecycleTest(TestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory()
        self.subscription = WebPushSubscriptionFactory(user=self.user)
        self.other = WebPushSubscriptionFactory()

    def test_deactivating_deletes_the_users_subscriptions(self):
        self.user.is_active = False
        self.user.save()

        self.assertFalse(WebPushSubscription.objects.filter(user=self.user).exists())
        self.assertTrue(WebPushSubscription.objects.filter(pk=self.other.pk).exists())

    def test_saving_an_active_user_keeps_subscriptions(self):
        self.user.first_name = "Renamed"
        self.user.save()

        self.assertTrue(
            WebPushSubscription.objects.filter(pk=self.subscription.pk).exists()
        )

    def test_reactivating_recreates_nothing(self):
        self.user.is_active = False
        self.user.save()

        self.user.is_active = True
        self.user.save()

        self.assertFalse(WebPushSubscription.objects.filter(user=self.user).exists())

    def test_saving_an_already_inactive_user_keeps_subscriptions(self):
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        user = User.all_objects.get(pk=self.user.pk)

        user.first_name = "Renamed"
        user.save()

        self.assertTrue(
            WebPushSubscription.objects.filter(pk=self.subscription.pk).exists()
        )

    def test_queryset_deactivation_is_left_to_expiry(self):
        # A queryset update sends no post_save, so these subscriptions stay until
        # expire_subscriptions finds them unseen; that is accepted, not caught.
        User.objects.filter(pk=self.user.pk).update(is_active=False)

        self.assertTrue(
            WebPushSubscription.objects.filter(pk=self.subscription.pk).exists()
        )

    def test_deleting_a_user_cascades(self):
        self.user.delete()

        self.assertFalse(
            WebPushSubscription.objects.filter(pk=self.subscription.pk).exists()
        )
        self.assertTrue(WebPushSubscription.objects.filter(pk=self.other.pk).exists())
