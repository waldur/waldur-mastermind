from django.db import migrations


def carry_over_membership_reviews(apps, schema_editor):
    # Reviews used to be one switch for the whole portal. Where it was on,
    # every organization keeps them, now through its own switch.
    Feature = apps.get_model("core", "Feature")
    Customer = apps.get_model("structure", "Customer")
    ProjectPermissionReview = apps.get_model("structure", "ProjectPermissionReview")
    # Older releases showed the project pop-up by the organization switch and
    # the tab by the project one, so either counts.
    if Feature.objects.filter(
        key__in=["customer.show_permission_reviews", "project.show_permission_reviews"],
        value=True,
    ).exists():
        Customer.objects.update(membership_review_enabled=True)
    # The nightly task opened reviews even where they were hidden, so many
    # are months old. They start again rather than all showing as overdue.
    ProjectPermissionReview.objects.filter(is_pending=True).delete()
    # Each organization's own switch decides whether these emails go out, and
    # it is off by default, so the portal-wide one starts on.
    Notification = apps.get_model("core", "Notification")
    for key in (
        "structure.membership_review_due",
        "structure.membership_review_overdue",
    ):
        Notification.objects.get_or_create(key=key, defaults={"enabled": True})


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0066_backfill_email_changed_at"),
        ("structure", "0100_projectpermissionreview_members"),
    ]

    operations = [
        migrations.RunPython(carry_over_membership_reviews, migrations.RunPython.noop),
    ]
