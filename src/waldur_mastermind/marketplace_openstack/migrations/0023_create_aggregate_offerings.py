from django.db import migrations

from waldur_core.core.models import generate_slug

# As utils.sync_aggregate_offerings keeps them, frozen at the time of writing.
TENANT_OFFERING_TYPE = "OpenStack.Tenant"
DRAFT = 1  # OfferingStates.DRAFT
NAME_LENGTH = 150  # waldur_core.core.models.NAME_LENGTH
AGGREGATES = {
    "OpenStack.Instance": (
        "default_vm_category",
        "Virtual machines",
        "Virtual machine in %s",
        "Create a virtual machine in one of your project's private clouds in %s.",
    ),
    "OpenStack.Volume": (
        "default_volume_category",
        "Volumes",
        "Volume in %s",
        "Create a volume in one of your project's private clouds in %s.",
    ),
}
COPIED_FIELDS = (
    "attributes",
    "thumbnail",
    "vendor_details",
    "getting_started",
    "integration_guide",
    "latitude",
    "longitude",
)


def create_aggregate_offerings(apps, schema_editor):
    """Give every existing OpenStack tenant offering its VM and volume entries."""
    Offering = apps.get_model("marketplace", "Offering")
    Category = apps.get_model("marketplace", "Category")

    parents = list(
        Offering.objects.filter(type=TENANT_OFFERING_TYPE).exclude(state=DRAFT)
    )
    if not parents:
        return

    categories = {}
    for offering_type, (flag, title, _name, _description) in AGGREGATES.items():
        category = Category.objects.filter(**{flag: True}).first()
        if category is None:
            category = Category.objects.create(title=title, **{flag: True})
        categories[offering_type] = category

    for parent in parents:
        group_ids = list(parent.organization_groups.values_list("id", flat=True))
        for offering_type, (_flag, _title, name, description) in AGGREGATES.items():
            if Offering.objects.filter(
                parent=parent, type=offering_type, object_id__isnull=True
            ).exists():
                continue
            offering_name = (name % parent.name)[:NAME_LENGTH]
            offering = Offering.objects.create(
                type=offering_type,
                parent=parent,
                name=offering_name,
                slug=generate_slug(offering_name, Offering),
                description=description % parent.name,
                category=categories[offering_type],
                customer_id=parent.customer_id,
                state=parent.state,
                shared=parent.shared,
                billable=False,
                **{field: getattr(parent, field) for field in COPIED_FIELDS},
            )
            if group_ids:
                offering.organization_groups.set(group_ids)


def delete_aggregate_offerings(apps, schema_editor):
    """Without the code that refuses their orders, they must not stay listed."""
    Offering = apps.get_model("marketplace", "Offering")
    Offering.objects.filter(
        type__in=AGGREGATES,
        parent__type=TENANT_OFFERING_TYPE,
        object_id__isnull=True,
    ).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("marketplace_openstack", "0022_tenant_server_snapshot"),
        ("marketplace", "0342_service_account_email_blank"),
    ]

    operations = [
        migrations.RunPython(create_aggregate_offerings, delete_aggregate_offerings),
    ]
