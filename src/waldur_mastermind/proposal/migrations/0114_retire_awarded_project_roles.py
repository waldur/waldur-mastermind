from django.db import migrations

# Retired awarded-project role -> the original project role it duplicates.
ROLE_REPLACEMENTS = {
    "PROJECT.PRINCIPAL_INVESTIGATOR": "PROJECT.MANAGER",
    "PROJECT.CO_INVESTIGATOR": "PROJECT.ADMIN",
    "PROJECT.COLLABORATOR": "PROJECT.MEMBER",
}


def move_to_original_roles(apps, schema_editor):
    """Move call mappings, invitations and grants off the retired roles.

    Runs without signals on purpose: the holders keep their place on the
    team, only the role changes, so nobody is notified of a grant or a
    revocation.
    """
    Role = apps.get_model("permissions", "Role")
    UserRole = apps.get_model("permissions", "UserRole")
    Invitation = apps.get_model("users", "Invitation")
    GroupInvitation = apps.get_model("users", "GroupInvitation")
    ProposalProjectRoleMapping = apps.get_model(
        "proposal", "ProposalProjectRoleMapping"
    )

    for retired_name, original_name in ROLE_REPLACEMENTS.items():
        retired = Role.objects.filter(name=retired_name).first()
        original = Role.objects.filter(name=original_name).first()
        if retired is None or original is None:
            continue

        ProposalProjectRoleMapping.objects.filter(project_role=retired).update(
            project_role=original
        )
        Invitation.objects.filter(role=retired).update(role=original)
        GroupInvitation.objects.filter(role=retired).update(role=original)
        GroupInvitation.objects.filter(project_role=retired).update(
            project_role=original
        )

        # A user who already holds the original role on the same project keeps
        # that grant; a second active one would break update_user/delete_user.
        for grant in UserRole.objects.filter(role=retired, is_active=True):
            if UserRole.objects.filter(
                user_id=grant.user_id,
                role=original,
                content_type_id=grant.content_type_id,
                object_id=grant.object_id,
                is_active=True,
            ).exists():
                grant.is_active = False
                grant.save(update_fields=["is_active"])
            else:
                grant.role = original
                grant.save(update_fields=["role"])
        # Revoked grants too, so the retired roles can be deleted later
        # without taking the team's history with them.
        UserRole.objects.filter(role=retired).update(role=original)


class Migration(migrations.Migration):
    dependencies = [
        ("proposal", "0113_review_unrated_score_null"),
        ("permissions", "0040_agent_configuration_permission"),
        ("users", "0030_micro_app_setting_config_visibility"),
    ]

    operations = [
        migrations.RunPython(move_to_original_roles, migrations.RunPython.noop),
    ]
