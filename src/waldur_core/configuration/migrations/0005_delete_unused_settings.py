"""Delete the stored values of settings that nothing read (#1876)."""

from django.db import migrations

REMOVED_KEYS = [
    "ANONYMOUS_USER_CAN_VIEW_PLANS",
    "ARROW_BILLING_CHECK_INTERVAL_HOURS",
    "ARROW_CONSUMPTION_SYNC_INTERVAL_HOURS",
    "ARROW_SYNC_INTERVAL_HOURS",
    "COI_COAUTHORSHIP_LOOKBACK_YEARS",
    "COI_COAUTHORSHIP_THRESHOLD_PAPERS",
    "COI_INSTITUTIONAL_LOOKBACK_YEARS",
    "DOCKER_SCRIPT_DIR",
    "DOCKER_VOLUME_NAME",
    "MAINTENANCE_ANNOUNCEMENT_NOTIFY_SYSTEM",
    "OIDC_AUTH_URL",
    "SITE_ADDRESS",
]


def delete_removed_settings(apps, schema_editor):
    Setting = apps.get_model("configuration", "Setting")
    Setting.objects.filter(key__in=REMOVED_KEYS).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("configuration", "0004_drop_removed_reporting_screens"),
    ]

    operations = [
        migrations.RunPython(delete_removed_settings, migrations.RunPython.noop),
    ]
