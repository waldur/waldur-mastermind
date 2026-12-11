from django.db import migrations, models


def copy_flag_to_visibility(apps, schema_editor):
    """An organization that hid billing info in projects hides it from
    everyone in them; one that showed it keeps showing it to everyone."""
    Customer = apps.get_model("structure", "Customer")
    Customer.objects.filter(display_billing_info_in_projects=False).update(
        project_billing_visibility="none"
    )


def copy_visibility_to_flag(apps, schema_editor):
    Customer = apps.get_model("structure", "Customer")
    Customer.objects.filter(project_billing_visibility="none").update(
        display_billing_info_in_projects=False
    )


class Migration(migrations.Migration):
    dependencies = [
        ("structure", "0092_customer_allow_project_invitations_before_start"),
    ]

    operations = [
        migrations.AddField(
            model_name="customer",
            name="project_billing_visibility",
            field=models.CharField(
                choices=[
                    ("none", "Nobody in the project"),
                    ("managers", "Project managers and administrators"),
                    ("all", "Everyone in the project"),
                ],
                default="all",
                help_text="Who among a project's own users sees its costs and credit. "
                "Organization roles are not affected.",
                max_length=16,
            ),
        ),
        migrations.RunPython(copy_flag_to_visibility, copy_visibility_to_flag),
        migrations.RemoveField(
            model_name="customer",
            name="display_billing_info_in_projects",
        ),
    ]
