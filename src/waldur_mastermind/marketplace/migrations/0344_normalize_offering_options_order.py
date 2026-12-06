from django.db import migrations

# Frozen rather than imported: a migration must not change when app code does.
# Only cleans each order: duplicate keys and keys naming no option go. An
# option missing from order stays hidden, as it was: adding it here could put
# a new required input in front of customers. The serializer adds it the next
# time the provider saves the options.
OPTION_LISTS = ("options", "resource_options")


def clean_options_order(options):
    """``options`` with each key of ``order`` once and naming an option; None if unchanged."""
    if not isinstance(options, dict):
        return None
    fields = options.get("options")
    order = options.get("order")
    if not isinstance(fields, dict) or not isinstance(order, list):
        return None
    cleaned = []
    for key in order:
        if isinstance(key, str) and key in fields and key not in cleaned:
            cleaned.append(key)
    if cleaned == order:
        return None
    return {**options, "order": cleaned}


def forwards(apps, schema_editor):
    Offering = apps.get_model("marketplace", "Offering")
    for offering in Offering.objects.only(*OPTION_LISTS).iterator():
        changed = []
        for field in OPTION_LISTS:
            new = clean_options_order(getattr(offering, field))
            if new is not None:
                setattr(offering, field, new)
                changed.append(field)
        if changed:
            # `modified` is left as it was, as in 0338: what customers see
            # does not change.
            offering.save(update_fields=changed)


class Migration(migrations.Migration):
    dependencies = [
        ("marketplace", "0343_customer_order_auto_approval"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
