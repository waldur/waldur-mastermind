"""Record what changed in role definitions, whoever or whatever changed them.

A role definition is read as plain data before and after a change, and the
difference is what reaches the audit log. Comparing two states, rather than
recording each write, is what lets a deployment report its net effect:
``import_roles`` resets system roles to the shipped definition and
``override_roles`` re-applies the deployment's own changes, so recording each
step would report the same permissions as removed and added on every deploy.
"""

import contextlib
from collections import defaultdict
from collections.abc import Generator, Iterable
from typing import Any
from uuid import UUID

from django.contrib.contenttypes.models import ContentType
from django.db import connection, transaction

from waldur_core.core.serializers import get_localized_field_names
from waldur_core.logging.enums import EventType
from waldur_core.permissions import handlers
from waldur_core.permissions.models import Role, RolePermission

# Role UUID (hex) -> its definition. Holds JSON types only, so that a snapshot
# can be kept in a file while a deployment migrates the database.
Snapshot = dict[str, dict[str, Any]]


def snapshot_roles(role_ids: Iterable[int] | None = None) -> Snapshot:
    """The definitions of the given roles, or of every role.

    Reads the tables directly, and only the columns that exist: a deployment
    takes its first snapshot with this release's models against the schema the
    previous release left, or against an empty database.
    """
    role_table = Role._meta.db_table
    permission_table = RolePermission._meta.db_table
    quote = connection.ops.quote_name
    ids = None if role_ids is None else list(role_ids)

    description_fields = ["description", *get_localized_field_names("description")]
    has_template = True
    with connection.cursor() as cursor:
        if ids is None:
            # Not for given roles: whoever names them has just used the tables.
            tables = connection.introspection.table_names(cursor)
            if role_table not in tables or permission_table not in tables:
                return {}
            existing = {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor, role_table
                )
            }
            description_fields = [f for f in description_fields if f in existing]
            has_template = "template_id" in existing
        columns = [
            "id",
            "uuid",
            "name",
            "is_active",
            "is_system_role",
            "content_type_id",
            *(["template_id"] if has_template else []),
            *description_fields,
        ]
        where, params = ("", []) if ids is None else (" WHERE id = ANY(%s)", [ids])
        cursor.execute(
            f"SELECT {', '.join(map(quote, columns))} "  # noqa: S608
            f"FROM {quote(role_table)}{where}",
            params,
        )
        roles = [dict(zip(columns, row)) for row in cursor.fetchall()]

        where = "" if ids is None else " WHERE role_id = ANY(%s)"
        cursor.execute(
            f"SELECT role_id, permission FROM {quote(permission_table)}{where}",  # noqa: S608
            params,
        )
        permissions = defaultdict(set)
        for role_id, permission in cursor.fetchall():
            permissions[role_id].add(permission)

        templates = {}
        if has_template:
            cursor.execute(
                f"SELECT id, uuid, name FROM {quote(role_table)} "  # noqa: S608
                "WHERE id = ANY(%s)",
                [[role["template_id"] for role in roles if role["template_id"]]],
            )
            for template_id, uuid, name in cursor.fetchall():
                templates[template_id] = {"uuid": uuid.hex, "name": name}

    scopes = dict(
        ContentType.objects.filter(
            id__in={role["content_type_id"] for role in roles}
        ).values_list("id", "model")
    )
    return {
        role["uuid"].hex: {
            "name": role["name"],
            "is_active": role["is_active"],
            "is_system_role": role["is_system_role"],
            "content_type": scopes.get(role["content_type_id"], ""),
            "descriptions": {field: role[field] for field in description_fields},
            "permissions": sorted(permissions[role["id"]]),
            **(
                {"template": templates.get(role["template_id"])} if has_template else {}
            ),
        }
        for role in roles
    }


def _descriptions_differ(before: dict, after: dict) -> bool:
    # A language added by an upgrade is a new, empty column, not a change.
    return any(
        (before.get(field) or "") != (after.get(field) or "")
        for field in before.keys() | after.keys()
    )


def _templates_differ(before: dict, after: dict) -> bool:
    # By UUID, for a renamed template is still the same one. A schema without
    # the column says nothing about the template, so it is not a change either.
    if "template" not in before or "template" not in after:
        return False
    old, new = before["template"], after["template"]
    return (old and old["uuid"]) != (new and new["uuid"])


def log_role_activation(role: Role, is_active: bool, source: str = "") -> None:
    """Record a role becoming (un)available for new grants."""
    if is_active:
        message = "Role {role_name} has been enabled. Initiated by: {initiated_by}."
        event_type = EventType.ROLE_ENABLED
    else:
        message = "Role {role_name} has been disabled. Initiated by: {initiated_by}."
        event_type = EventType.ROLE_DISABLED
    handlers.log_role_definition(role, message, event_type=event_type, source=source)


def _log_updated(role: Role, before: dict, after: dict, source: str) -> None:
    """Emit events for whatever actually changed.

    Resubmitting the current definition is not audit-worthy, so the diff
    decides whether anything is recorded. ``is_active`` and the scope are
    writable by the update endpoint as well as through the dedicated actions,
    so they are diffed too -- otherwise a role could be disabled or re-scoped
    through it with nothing in the audit trail.
    """
    if before["is_active"] != after["is_active"]:
        log_role_activation(role, after["is_active"], source)

    added = sorted(set(after["permissions"]) - set(before["permissions"]))
    removed = sorted(set(before["permissions"]) - set(after["permissions"]))

    changes = {}
    if before["name"] != after["name"]:
        changes["old_name"] = before["name"]
    if _descriptions_differ(before["descriptions"], after["descriptions"]):
        changes["old_descriptions"] = before["descriptions"]
        changes["new_descriptions"] = after["descriptions"]
    if before["content_type"] != after["content_type"]:
        changes["old_content_type"] = before["content_type"]
        changes["new_content_type"] = after["content_type"]
    if _templates_differ(before, after):
        # Holders of a role count as holders of its template.
        for key, definition in (("old_template", before), ("new_template", after)):
            template = definition["template"]
            changes[key] = template["name"] if template else ""

    if not added and not removed and not changes:
        return

    handlers.log_role_definition(
        role,
        "Role {role_name} has been updated. Initiated by: {initiated_by}.",
        event_type=EventType.ROLE_DEFINITION_UPDATED,
        source=source,
        added_permissions=added,
        removed_permissions=removed,
        **changes,
    )


@transaction.atomic
def record_changes(
    before: Snapshot, after: Snapshot, source: str = "", customer=None
) -> None:
    """Record every difference between two snapshots of the same roles.

    ``source`` says what made the change when no user did. ``customer`` is the
    organization of a deleted role, whose own link to it is gone by now.

    In one transaction, so that every event is stored before any is published:
    a deployment may run while the message broker is down, and a publishing
    error on the first event must not lose the others.
    """
    changed = [uuid for uuid in after if before.get(uuid) != after[uuid]]
    roles = {
        role.uuid.hex: role
        # Not every column: after a failed migration, some may not exist yet.
        for role in Role.objects.filter(uuid__in=changed)
        .select_related("content_type")
        .only("uuid", "name", "content_type")
    }
    for uuid in changed:
        role = roles.get(uuid)
        if role is None:
            # Deleted since the snapshot was taken.
            continue
        if uuid in before:
            _log_updated(role, before[uuid], after[uuid], source)
        else:
            handlers.log_role_definition(
                role,
                "Role {role_name} has been created. Initiated by: {initiated_by}.",
                event_type=EventType.ROLE_DEFINITION_CREATED,
                source=source,
                permissions=after[uuid]["permissions"],
                is_system_role=after[uuid]["is_system_role"],
            )
    for uuid in before.keys() - after.keys():
        definition = before[uuid]
        handlers.log_role_definition(
            Role(
                uuid=UUID(uuid),
                name=definition["name"],
                content_type=ContentType(model=definition["content_type"]),
            ),
            "Role {role_name} has been deleted. Initiated by: {initiated_by}.",
            event_type=EventType.ROLE_DEFINITION_DELETED,
            source=source,
            customer=customer,
            permissions=definition["permissions"],
        )


@contextlib.contextmanager
def recorded_changes(
    source: str = "", role_ids: Iterable[int] | None = None
) -> Generator[None]:
    """Record what the block changes in the given roles, or in any role.

    Also when it fails halfway: what it changed until then may be committed.
    """
    ids = None if role_ids is None else list(role_ids)
    before = snapshot_roles(ids)
    try:
        yield
    finally:
        record_changes(before, snapshot_roles(ids), source)
