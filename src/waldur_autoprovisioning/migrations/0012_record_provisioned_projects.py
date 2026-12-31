from collections import defaultdict
from datetime import timedelta

from django.db import migrations

# The role is granted right after the project is created.
MAX_DELAY = timedelta(minutes=1)
REVOKED_BY_RULE = "Auto-provisioning rule "


def resolve_name(template, user):
    full_name = f"{user.first_name} {user.last_name}".strip()
    try:
        name = (template or "{username}").format(
            username=user.username,
            email=user.email,
            full_name=full_name or user.username,
        )
    except (KeyError, ValueError, IndexError, AttributeError):
        name = user.username
    return name[:500]


def record_provisioned_projects(apps, schema_editor):
    """Record the projects that rules have created for one user.

    A role granted by a rule is no proof: the rule may have led the user to a
    project of others by its name.
    """
    Rule = apps.get_model("waldur_autoprovisioning", "Rule")
    ProvisionedProject = apps.get_model("waldur_autoprovisioning", "ProvisionedProject")
    UserRole = apps.get_model("permissions", "UserRole")
    Project = apps.get_model("structure", "Project")

    for rule in Rule.objects.filter(create_project=True):
        template = rule.project_name_template
        if template and "{" not in template and "}" not in template:
            continue
        grants = defaultdict(list)
        for grant in (
            UserRole.objects.filter(
                source=f"rule:{rule.uuid.hex}",
                content_type__app_label="structure",
                content_type__model="project",
            )
            .select_related("user")
            .order_by("created", "id")
        ):
            grants[grant.object_id].append(grant)
        projects = Project._base_manager.in_bulk(list(grants))
        records = []
        for project_id, project_grants in grants.items():
            project = projects.get(project_id)
            # Whoever got the role later joined the project of the first.
            user = project_grants[0].user
            if (
                project is None
                or abs(project_grants[0].created - project.created) > MAX_DELAY
                # Another name may mean another owner, or a shared project.
                or project.name != resolve_name(template, user)
                or any(
                    grant.user_id == user.pk
                    and not grant.is_active
                    and not grant.revoke_reason.startswith(REVOKED_BY_RULE)
                    for grant in project_grants
                )
            ):
                continue
            records.append(
                ProvisionedProject(
                    rule=rule,
                    user=user,
                    project_id=project_id,
                    resolved_name=project.name,
                    project_name=project.name,
                )
            )
        ProvisionedProject.objects.bulk_create(records)


class Migration(migrations.Migration):
    dependencies = [
        ("permissions", "0028_userrole_source"),
        ("waldur_autoprovisioning", "0011_provisionedproject"),
    ]

    operations = [
        migrations.RunPython(
            record_provisioned_projects, migrations.RunPython.noop, elidable=True
        ),
    ]
