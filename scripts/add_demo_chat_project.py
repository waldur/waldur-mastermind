#!/usr/bin/env python3
"""Give the accounts of a demo preset that are in no project a project to chat in.

A preset load creates a chat room for every project, so an account without one,
such as a call reviewer, has no chat. A role on one of the preset's own projects
would show them its resources, so they get a project of their own, without any.

Usage:
    python scripts/add_demo_chat_project.py <preset>.json [...]

Running it again changes nothing. Scripts that generate a preset call
add_chat_project() themselves, so that generating it again keeps the project.
"""

import hashlib
import json
import sys
from pathlib import Path

PRESETS_DIR = (
    Path(__file__).resolve().parent.parent
    / "src/waldur_mastermind/demo_presets/presets"
)


def _uuid(prefix: str, *parts: str) -> str:
    """Differs between presets, as a load keeps the room of a project whose
    UUID it finds again."""
    return prefix + hashlib.sha256("/".join(parts).encode()).hexdigest()[:28]


def _accounts_without_project(data: dict) -> list[dict]:
    projects = data.get("projects") or []
    project_uuids = {p["uuid"] for p in projects}
    customer_uuids = {p["customer_uuid"] for p in projects}
    covered = {
        role["user_uuid"]
        for role in data.get("user_roles") or []
        if role.get("is_active", True)
        and (
            role["scope_uuid"] in project_uuids
            # Owners are in the rooms of all their organization's projects.
            or role["role_name"] == "CUSTOMER.OWNER"
            and role["scope_uuid"] in customer_uuids
        )
    }
    return [
        user
        for user in data.get("users") or []
        if user.get("password")
        and user.get("is_active", True)
        and not (user.get("is_staff") or user.get("is_support"))
        and user["uuid"] not in covered
    ]


def chat_project_rows(data: dict, preset: str) -> tuple[dict | None, list[dict]]:
    """The project and the user roles to add; (None, []) when none are needed."""
    users = _accounts_without_project(data)
    if not users:
        return None, []
    project = {
        "uuid": _uuid("c3c4", preset),
        "name": "Demo chat",
        "description": "Project chat for demo accounts that belong to no other project",
        "customer_uuid": data["customers"][0]["uuid"],
    }
    roles = [
        {
            "uuid": _uuid("83c4", preset, user["username"]),
            "user_uuid": user["uuid"],
            "user_username": user["username"],
            "role_name": "PROJECT.MEMBER",
            "scope_type": "structure.project",
            "scope_uuid": project["uuid"],
            "is_active": True,
        }
        for user in users
    ]
    return project, roles


def add_chat_project(data: dict, preset: str) -> None:
    project, roles = chat_project_rows(data, preset)
    if project:
        data["projects"] = [*(data.get("projects") or []), project]
        data["user_roles"] = [*(data.get("user_roles") or []), *roles]


def _append_rows(text: str, collection: str, rows: list[dict]) -> str:
    """Append to a collection of a hand-formatted file, leaving the rest as is."""
    start = text.index(f'\n  "{collection}": [\n')
    end = text.index("\n  ]", start)
    items = json.dumps(rows, indent=2, ensure_ascii=False)[2:-2]
    indented = "\n".join(f"  {line}" for line in items.splitlines())
    return f"{text[:end]},\n{indented}{text[end:]}"


def update_file(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    project, roles = chat_project_rows(data, path.stem)
    if not project:
        print(f"{path.stem}: every account has a project")
        return
    if data.get("projects") and data.get("user_roles"):
        text = _append_rows(text, "projects", [project])
        text = _append_rows(text, "user_roles", roles)
    else:
        add_chat_project(data, path.stem)
        text = json.dumps(data, indent=2, ensure_ascii=text.isascii()) + "\n"
    expected = json.loads(json.dumps(data))
    add_chat_project(expected, path.stem)
    if json.loads(text) != expected:
        raise SystemExit(f"{path.stem}: unexpected layout, not changed")
    path.write_text(text, encoding="utf-8")
    print(f"{path.stem}: " + ", ".join(role["user_username"] for role in roles))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    for name in sys.argv[1:]:
        update_file(PRESETS_DIR / Path(name).name)
