from django.db import migrations

# Mirrors docker/rootfs/etc/waldur/permissions.yaml. A site agent pushes its
# offering's software catalog with SOFTWARE_CATALOG.PUSH, held on the offering,
# its organization or its service provider. import_roles fixes the system roles
# on the next deploy, but clones (CUSTOMER.<slug>.OWNER) copied their
# template's permissions once and never see later additions, and stacks that
# skip initdb never run import_roles at all. Without this, the managers and
# owners the guide says may push would get 403.
#
# Clones are those of the system roles below whose template is that system
# role, as in 0039. A clone gets it only if it still holds OFFERING.UPDATE: a
# push links the catalog to the offering, so an owner clone tailored to leave
# offering management out stays without it.
PERMISSION = "SOFTWARE_CATALOG.PUSH"
OFFERING_UPDATE = "OFFERING.UPDATE"
TEMPLATES = {
    ("structure", "customer"): ("CUSTOMER.OWNER",),
    ("marketplace", "serviceprovider"): ("CUSTOMER.MANAGER",),
    ("marketplace", "offering"): ("OFFERING.MANAGER",),
}


def grant_software_catalog_push(apps, schema_editor):
    Role = apps.get_model("permissions", "Role")
    RolePermission = apps.get_model("permissions", "RolePermission")
    for (app_label, model), names in TEMPLATES.items():
        roles = Role.objects.filter(
            content_type__app_label=app_label,
            content_type__model=model,
            is_system_role=True,
            name__in=names,
        )
        clones = Role.objects.filter(
            content_type__app_label=app_label,
            content_type__model=model,
            is_system_role=False,
            template__name__in=names,
            template__is_system_role=True,
        )
        clones = clones.filter(permissions__permission=OFFERING_UPDATE)
        for role in roles.union(clones):
            RolePermission.objects.get_or_create(role=role, permission=PERMISSION)


class Migration(migrations.Migration):
    dependencies = [
        ("permissions", "0041_userrole_grant_reason"),
    ]

    operations = [
        migrations.RunPython(grant_software_catalog_push, migrations.RunPython.noop)
    ]
