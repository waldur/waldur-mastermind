"""Prepare the removal of the AWS and DigitalOcean plugins' data.

The next migration drops their tables. This one stops first if that would forget
machines which may still be running, then clears what points at the plugins'
records and the cloud credentials nothing can use any more.
"""

import os

from django.core.management.base import CommandError
from django.db import migrations

APPS = ("waldur_aws", "waldur_digitalocean")
SERVICE_TYPES = ("Amazon", "DigitalOcean")
CONFIRMATION = "WALDUR_FORGET_AWS_DIGITALOCEAN_RESOURCES"
RESOURCE_TABLES = (
    ("waldur_aws_instance", "AWS instances"),
    ("waldur_aws_volume", "AWS volumes"),
    ("waldur_digitalocean_droplet", "DigitalOcean droplets"),
)
# Frozen copy of CoreStates.ERRED.
ERRED = 4
EVENT_TYPES = frozenset({"droplet_resize_scheduled", "droplet_resize_succeeded"})

# Records with a life of their own, which only lose their link.
UNLINKED = (
    ("billing", "PriceEstimate"),
    ("invoices", "CreditTransaction"),
    ("logging", "NotificationDelivery"),
    ("marketplace", "CategoryComponentUsage"),
    ("marketplace", "Offering"),
    ("marketplace", "OfferingComponent"),
    ("marketplace", "Plan"),
    ("marketplace", "Resource"),
    ("quotas", "QuotaLimit"),
    ("quotas", "QuotaUsage"),
    ("structure", "ServiceSettings"),
    ("waldur_pid", "DataciteReferral"),
    ("waldur_rancher", "Catalog"),
)

# Records that say something only about the removed one. A role or an invitation
# is among them: without its scope it could be read as a wider grant.
DELETED = (
    ("analytics", "DailyQuotaHistory", "content_type"),
    ("checklist", "ChecklistCompletion", "scope_content_type"),
    ("logging", "EventConsumerScope", "content_type"),
    ("logging", "Feed", "content_type"),
    ("marketplace", "OfferingRoleGroup", "content_type"),
    ("marketplace", "PosixIdentity", "content_type"),
    ("matrix_chat", "MatrixRoom", "content_type"),
    ("matrix_chat", "ParkedMatrixRoom", "content_type"),
    ("permissions", "CustomerRoleConcealment", "content_type"),
    ("permissions", "RoleAvailability", "content_type"),
    ("permissions", "UserRole", "content_type"),
    ("reversion", "Version", "content_type"),
    ("user_actions", "UserAction", "content_type"),
    ("users", "GroupInvitation", "content_type"),
    ("users", "Invitation", "content_type"),
)

# Tables of apps removed earlier, which long-lived databases still have. Django
# does not know them, so it would not see their rows when it deletes the content
# types, and the database would refuse.
LEFTOVER_TABLES = {
    "taggit_taggeditem": (
        "DELETE FROM taggit_taggeditem WHERE content_type_id = ANY(%s)"
    ),
    "waldur_jira_issue": (
        "UPDATE waldur_jira_issue "
        "SET resource_content_type_id = NULL, resource_object_id = NULL "
        "WHERE resource_content_type_id = ANY(%s)"
    ),
}


def _count_resources(connection, condition):
    counts = []
    with connection.cursor() as cursor:
        existing = set(connection.introspection.table_names(cursor))
        for table, title in RESOURCE_TABLES:
            if table not in existing:
                continue
            cursor.execute(
                f"SELECT count(*) FROM {table} WHERE {condition}",  # noqa: S608 (constants)
                [ERRED],
            )
            count = cursor.fetchone()[0]
            if count:
                counts.append(f"{title}: {count}")
    return ", ".join(counts)


def check_resources(connection):
    """Stop while the plugins still list machines, unless the operator agrees.

    Erred ones do not count: most of them were never created, or are gone.
    """
    counts = _count_resources(connection, "state <> %s")
    if not counts or os.environ.get(CONFIRMATION, "").strip().lower() in (
        "1",
        "true",
        "yes",
    ):
        return
    raise CommandError(
        "The AWS and DigitalOcean plugins have been removed, and this database "
        f"still has resources of theirs ({counts}). Upgrading deletes these "
        "records, but not the machines: they keep running, and the cloud provider "
        "keeps charging for them. Go back to the previous release and delete them "
        "there, or note them down to manage them at the provider. Then set the "
        f"environment variable {CONFIRMATION}=true and run the migrations again."
    )


def refuse_to_forget_resources(apps, schema_editor):
    """Repeat the check that runs before the first migration, and say what goes."""
    connection = schema_editor.connection
    check_resources(connection)
    counts = _count_resources(connection, "state <> %s")
    if counts:
        print(f"Removing the records of {counts}.")
    erred = _count_resources(connection, "state = %s AND backend_id <> ''")
    if erred:
        print(
            f"Removing the records of erred {erred}. Check at the cloud provider "
            "whether these still exist."
        )


def clear_references(apps, schema_editor):
    ContentType = apps.get_model("contenttypes", "ContentType")
    content_types = list(ContentType.objects.filter(app_label__in=APPS))
    if not content_types:
        return

    for app_label, name in UNLINKED:
        apps.get_model(app_label, name)._base_manager.filter(
            content_type__in=content_types
        ).update(content_type=None, object_id=None)
    apps.get_model("support", "Issue")._base_manager.filter(
        resource_content_type__in=content_types
    ).update(resource_content_type=None, resource_object_id=None)
    apps.get_model("admin", "LogEntry")._base_manager.filter(
        content_type__in=content_types
    ).update(content_type=None)

    for app_label, name, field in DELETED:
        apps.get_model(app_label, name)._base_manager.filter(
            **{f"{field}__in": content_types}
        ).delete()

    connection = schema_editor.connection
    with connection.cursor() as cursor:
        existing = set(connection.introspection.table_names(cursor))
        for table, statement in LEFTOVER_TABLES.items():
            if table in existing:
                cursor.execute(statement, [[item.pk for item in content_types]])


def clear_credentials(apps, schema_editor):
    """Keep the settings, which an offering may refer to, without their secrets."""
    settings = apps.get_model("structure", "ServiceSettings")._base_manager
    retired = settings.filter(type__in=SERVICE_TYPES)
    certificates = set(retired.values_list("certificate", flat=True)) - {None, ""}
    retired.update(
        username=None,
        password=None,
        token=None,
        certificate=None,
        options={},
        is_active=False,
    )
    # The files are kept in the database, where nothing would point at them.
    used = settings.filter(certificate__in=certificates).values_list(
        "certificate", flat=True
    )
    apps.get_model("media", "File")._base_manager.filter(
        name__in=certificates - set(used)
    ).delete()


def drop_event_types(apps, schema_editor):
    """A hook naming an unknown event type could not be saved again."""
    for name in ("BaseHook", "SystemNotification"):
        for hook in apps.get_model("logging", name)._base_manager.iterator():
            kept = [item for item in hook.event_types if item not in EVENT_TYPES]
            if len(kept) != len(hook.event_types):
                hook.event_types = kept
                hook.save(update_fields=["event_types"])


class Migration(migrations.Migration):
    dependencies = [
        ("marketplace", "0355_attribute_grace_and_usage_limit_flags"),
        ("admin", "0003_logentry_add_action_flag_choices"),
        ("analytics", "0001_squashed_0003"),
        ("billing", "0002_drop_limit_and_threshold"),
        ("checklist", "0034_completion_left_blank"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("invoices", "0039_invoice_notification_sent_at"),
        ("logging", "0041_alter_eventconsumer_authorized_via"),
        ("media", "0006_non_blank_hash"),
        ("matrix_chat", "0016_parked_matrix_links"),
        ("permissions", "0042_software_catalog_push_permission"),
        ("quotas", "0005_drop_zero_usage"),
        ("reversion", "0002_add_index_on_version_for_content_type_and_db"),
        ("structure", "0101_carry_over_membership_reviews"),
        ("support", "0028_attachment_forwarding"),
        ("user_actions", "0001_squashed_0007"),
        ("users", "0033_rename_call_forms_micro_app"),
        ("waldur_pid", "0002_alter_datacitereferral_options"),
        ("waldur_rancher", "0001_squashed_0058"),
    ]

    operations = [
        migrations.RunPython(refuse_to_forget_resources, migrations.RunPython.noop),
        migrations.RunPython(clear_references, migrations.RunPython.noop),
        migrations.RunPython(clear_credentials, migrations.RunPython.noop),
        migrations.RunPython(drop_event_types, migrations.RunPython.noop),
    ]
