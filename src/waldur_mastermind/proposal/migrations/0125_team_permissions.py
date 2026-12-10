from django.db import migrations
from modeltranslation.settings import DEFAULT_LANGUAGE
from modeltranslation.utils import build_localized_fieldname

# Mirrors docker/rootfs/etc/waldur/permissions.yaml. A call's panel members and
# reviewers are now told apart by these permissions, not by role name, so the
# holders of a role without them drop off their calls' teams. import_roles
# grants them on the next deploy, but clones copied their template's
# permissions once and never see later additions, and stacks that skip initdb
# never run import_roles.
CALL_ROLES = {
    "CALL.PANEL_MEMBER": "PROPOSAL.EVALUATE",
    "CALL.REVIEWER": "PROPOSAL.REVIEW",
}
ROUND_ROLES = {
    "ROUND.PANEL_MEMBER": ("Round panel member", "PROPOSAL.EVALUATE"),
    "ROUND.REVIEWER": ("Round reviewer", "PROPOSAL.REVIEW"),
}


def grant_team_permissions(apps, schema_editor):
    Role = apps.get_model("permissions", "Role")
    RolePermission = apps.get_model("permissions", "RolePermission")
    ContentType = apps.get_model("contenttypes", "ContentType")
    Round = apps.get_model("proposal", "Round")

    for name, permission in CALL_ROLES.items():
        roles = Role.objects.filter(
            content_type__model="call", is_system_role=True, name=name
        )
        clones = Role.objects.filter(template__name=name, template__is_system_role=True)
        for role in roles.union(clones):
            RolePermission.objects.get_or_create(role=role, permission=permission)

    # Role.description is a modeltranslation field and a historical model has
    # no translation descriptors, so the served column is written explicitly.
    round_ct = ContentType.objects.get_for_model(Round)
    for name, (description, permission) in ROUND_ROLES.items():
        role, _ = Role.objects.get_or_create(
            name=name,
            defaults={
                "description": description,
                build_localized_fieldname("description", DEFAULT_LANGUAGE): description,
                "content_type": round_ct,
                "is_system_role": True,
            },
        )
        for granted in ("PROPOSAL.LIST", permission):
            RolePermission.objects.get_or_create(role=role, permission=granted)


class Migration(migrations.Migration):
    dependencies = [
        ("permissions", "0040_agent_configuration_permission"),
        ("proposal", "0124_reviewer_pool_round"),
    ]

    operations = [
        migrations.RunPython(grant_team_permissions, migrations.RunPython.noop)
    ]
