"""Signal handlers for SCIM integration."""

from django.db import transaction

from waldur_core.users.settings_groups import ScimPushSettings


def schedule_user_sync(sender, instance, **kwargs):
    push = ScimPushSettings.load()
    if not push.membership_sync_enabled or not push.is_configured:
        return

    from . import tasks

    transaction.on_commit(
        lambda: tasks.sync_user_entitlements.delay(instance.user.uuid.hex)
    )
