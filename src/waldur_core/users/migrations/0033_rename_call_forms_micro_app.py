from django.db import migrations

# Homeport renamed the Call forms micro-app to Call designer: its directory,
# and so its name and path, became call-designer
# (waldur/waldur-homeport#854). An operator's decision on who is offered it
# follows the app.
RENAMED_APPS = {"call-forms": "call-designer"}
KEY_PREFIX = "micro_apps."


def rename(apps, names):
    MicroAppSetting = apps.get_model("users", "MicroAppSetting")
    FeatureRule = apps.get_model("users", "FeatureRule")
    for old, new in names.items():
        # A setting the new name already has is the operator's own: it keeps
        # its audience, and the old app keeps its setting and rules.
        if MicroAppSetting.objects.filter(name=new).exists():
            continue
        MicroAppSetting.objects.filter(name=old).update(name=new)
        FeatureRule.objects.filter(feature_key=KEY_PREFIX + old).update(
            feature_key=KEY_PREFIX + new
        )


def forwards(apps, schema_editor):
    rename(apps, RENAMED_APPS)


def backwards(apps, schema_editor):
    rename(apps, {new: old for old, new in RENAMED_APPS.items()})


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0032_cookieconsent"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
