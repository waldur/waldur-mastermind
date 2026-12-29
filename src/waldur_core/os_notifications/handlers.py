from waldur_core.os_notifications.models import WebPushSubscription


def delete_subscriptions_on_deactivation(sender, instance, created=False, **kwargs):
    """Delete a user's push subscriptions when the user is deactivated."""
    # Deactivation through a queryset update sends no signal; those subscriptions
    # are left for expire_subscriptions.
    if created:
        return
    old_values = getattr(instance, "_old_values", None)
    if old_values is None:
        return
    if old_values.get("is_active") and not instance.is_active:
        WebPushSubscription.objects.filter(user=instance).delete()
