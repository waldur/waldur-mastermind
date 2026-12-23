from django.db import migrations
from django.utils import timezone


def deactivate_orphaned_roles(apps, schema_editor):
    """End the roles held on a call, round or proposal that no longer exists.

    Deleting one used to leave its roles active. They are now revoked with it
    (``handlers.revoke_roles_on_scope_deletion``); this ends those left behind.

    An ``update`` rather than ``UserRole.revoke``: the signal's receivers read
    the scope, which is gone.
    """
    ContentType = apps.get_model("contenttypes", "ContentType")
    UserRole = apps.get_model("permissions", "UserRole")
    for model in ("call", "round", "proposal"):
        content_type = ContentType.objects.filter(
            app_label="proposal", model=model
        ).first()
        if content_type is None:
            continue
        UserRole.objects.filter(content_type=content_type, is_active=True).exclude(
            object_id__in=apps.get_model("proposal", model).objects.values("pk")
        ).update(
            is_active=False,
            expiration_time=timezone.now(),
            revoke_reason=f"{model.capitalize()} deletion",
        )


class Migration(migrations.Migration):
    dependencies = [
        ("proposal", "0170_review_submitted_version"),
        ("permissions", "0042_software_catalog_push_permission"),
        ("contenttypes", "0002_remove_content_type_name"),
    ]

    operations = [
        migrations.RunPython(deactivate_orphaned_roles, migrations.RunPython.noop),
    ]
