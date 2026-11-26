from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("infosystem", "0005_dr_policy_drop_criticality"),
    ]

    operations = [
        migrations.RemoveField(model_name="drpolicy", name="executor"),
        migrations.RemoveField(model_name="droperation", name="executor"),
        migrations.RemoveField(model_name="drstore", name="transfer_endpoint"),
        migrations.RemoveField(model_name="drstore", name="transfer_network"),
        migrations.RemoveField(model_name="drstore", name="transfer_image"),
        migrations.RemoveField(model_name="drstore", name="transfer_flavor"),
    ]
