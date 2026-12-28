import yaml
from django.contrib.contenttypes.models import ContentType

from waldur_core.permissions.enums import (
    GLOBAL_DENIED_PERMISSIONS,
    TEAM_VIEW_PERMISSIONS,
    TYPE_MAP,
)
from waldur_core.permissions.management.role_command import RoleCommand
from waldur_core.permissions.models import Role, RolePermission


class Command(RoleCommand):
    help = "Import roles configuration in YAML format"

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument(
            "roles_file",
            help="Specifies location of roles configuration file.",
        )
        parser.add_argument(
            "--defaults",
            help=(
                "Roles file the deployment ships (permissions.yaml). A role in "
                "roles_file that leaves out a permission this file grants the "
                "same role is reported, since importing roles_file removes it."
            ),
        )
        parser.add_argument(
            "--override",
            help=(
                "permissions-override.yaml applied after this import. Permissions "
                "its add_permissions restore, or its drop_permissions remove on "
                "purpose, are not reported as left out."
            ),
        )

    def load_role_rows(self, path, label):
        """Rows of a roles YAML file keyed by role name; {} if it cannot be used.

        Only feeds the warnings, so a bad file is reported and never stops the
        import (initdb runs under set -e).
        """
        if not path:
            return {}
        try:
            with open(path) as role_file:
                rows = yaml.safe_load(role_file) or []
        except (OSError, yaml.YAMLError) as e:
            self.stdout.write(self.style.WARNING(f"Cannot read {label} {path}: {e}"))
            return {}
        if not isinstance(rows, list):
            self.stdout.write(
                self.style.WARNING(f"Ignoring {label} {path}: not a list of roles")
            )
            return {}
        return {
            row["role"]: row
            for row in rows
            if isinstance(row, dict) and isinstance(row.get("role"), str)
        }

    @staticmethod
    def permission_set(row, key):
        value = row.get(key) or []
        if isinstance(value, str):
            return {value}
        return {p for p in value if isinstance(p, str)}

    def change_roles(self, *args, **options):
        defaults = {
            name: self.permission_set(row, "permissions")
            for name, row in self.load_role_rows(
                options.get("defaults"), "default roles"
            ).items()
        }
        overrides = self.load_role_rows(options.get("override"), "role overrides")
        with open(options["roles_file"]) as auth_file:
            data = yaml.safe_load(auth_file)
            if data is None:
                return
            for row in data:
                try:
                    role = Role.objects.get(name=row["role"])
                except Role.DoesNotExist:
                    if "scope" not in row or row["scope"] not in TYPE_MAP:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Role {row['role']} has invalid scope field, skipping"
                            )
                        )
                        continue
                    content_type = ContentType.objects.get_by_natural_key(
                        *TYPE_MAP[row["scope"]]
                    )
                    role = Role.objects.create(
                        name=row["role"], content_type=content_type, is_system_role=True
                    )

                if not role.is_system_role:
                    role.is_system_role = True
                    role.save(update_fields=["is_system_role"])

                # A system role may act as another one (see ROLE_TEMPLATES).
                template = None
                if row.get("template"):
                    template = Role.objects.filter(
                        name=row["template"], content_type=role.content_type
                    ).first()
                    if template is None:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Role {row['role']} names template {row['template']}, "
                                "which is not a role of the same scope; ignoring it."
                            )
                        )
                if role.template_id != (template.id if template else None):
                    role.template = template
                    role.save(update_fields=["template"])

                current_permissions = set(
                    RolePermission.objects.filter(role=role).values_list(
                        "permission", flat=True
                    )
                )
                if "permissions" not in row:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Role {row['role']} is missing permissions block, skipping"
                        )
                    )
                    continue
                new_permissions = set(row["permissions"])
                if role.content_type.natural_key() == tuple(TYPE_MAP["global"]):
                    denied = new_permissions & GLOBAL_DENIED_PERMISSIONS
                    if denied:
                        self.stdout.write(
                            self.style.WARNING(
                                f"Role {row['role']} is site-wide, so it cannot "
                                f"manage an organization's team; dropping "
                                f"{', '.join(sorted(denied))}"
                            )
                        )
                        new_permissions -= denied

                override = overrides.get(row["role"], {})
                dropped_defaults = (
                    defaults.get(row["role"], set())
                    - new_permissions
                    - self.permission_set(override, "add_permissions")
                    - self.permission_set(override, "drop_permissions")
                )
                if dropped_defaults:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Role {row['role']} replaces the permissions "
                            f"{options['defaults']} grants it and leaves out "
                            f"{', '.join(sorted(dropped_defaults))}, so every "
                            "deployment removes them. To keep them, list them "
                            "for the role or under add_permissions in "
                            "permissions-override.yaml (helm: "
                            "waldur.customRolePermissions); to drop them on "
                            "purpose, list them under drop_permissions there. "
                            "Either silences this warning."
                        )
                    )

                RolePermission.objects.filter(
                    role=role, permission__in=current_permissions - new_permissions
                ).delete()

                for permission in new_permissions - current_permissions:
                    RolePermission.objects.create(role=role, permission=permission)

                team_permission = TEAM_VIEW_PERMISSIONS.get(
                    (role.content_type.app_label, role.content_type.model)
                )
                if team_permission and team_permission not in new_permissions:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Role {row['role']} does not grant {team_permission}: "
                            "its holders cannot list the team. Add it to the role, "
                            "or to add_permissions in permissions-override.yaml, "
                            "if they should."
                        )
                    )

                description = row.get("description")
                if description and role.description != description:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Updating description of role {row['role']} from {role.description} to {description}."
                        )
                    )
                    role.description = description
                    role.save()

                is_active = row.get("is_active")
                if is_active is not None and role.is_active != is_active:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Updating is_active status of role {row['role']} from {role.is_active} to {is_active}."
                        )
                    )
                    role.is_active = is_active
                    role.save(update_fields=["is_active"])
