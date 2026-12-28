"""Which rows of a structure file are objects this Waldur already has under
another uuid: ``import_structure --strict`` points everything that names them at
the existing object, and leaves the object itself as it is."""

from collections import Counter

from waldur_core.core.models import User
from waldur_core.core.utils import is_robot_user
from waldur_core.structure.models import AffiliatedOrganization
from waldur_mastermind.marketplace.catalog.models import Category, CategoryComponent


def _hex(uuid):
    return str(uuid).replace("-", "").lower()


def _email(row):
    return (row.get("email") or "").strip().lower()


def _match_user(row, shared_emails):
    """(the existing user a row is, what says so), or None for a new one. A wrong
    match gives a person someone else's projects, so whatever is ambiguous raises
    ValueError."""
    if row.get("existing_username"):
        name = row["existing_username"]
        user = User.all_objects.filter(username=name).first()
        if user is None:
            raise ValueError(f"existing_username {name!r} does not exist")
        return user, "existing_username"
    username, email = row.get("username"), _email(row)
    user = User.all_objects.filter(username=username).first()
    if user is not None:
        # Another Waldur's robot is this one's. A row with a password is a person.
        if is_robot_user(user) and not row.get("password_hash"):
            return user, "robot"
        # A name alone is no proof of identity, nor is an email its user set.
        if email and email == user.email.lower() and not user.email_set_by_user:
            return user, "username and email"
        raise ValueError(
            "a user of that name exists with another email; name the user in "
            "existing_username if they are the same person"
        )
    if not email or not User.all_objects.filter(email__iexact=email).exists():
        return None
    matches = User.find_by_email(email)
    if len(matches) != 1 or email in shared_emails:
        raise ValueError(
            f"{email} doesn't say which user this is: it is shared, or its user set it "
            "themselves; name the user in existing_username"
        )
    return matches[0], "email"


def _rights(user):
    rights = [
        name
        for name, held in (
            ("staff", user.is_staff),
            ("support", user.is_support),
            ("inactive", not user.is_active),
        )
        if held
    ]
    return f" ({', '.join(rights)})" if rights else ""


def _match_users(rows, matched, problems):
    """Fills ``matched`` with {file uuid: user}; returns a line for each."""
    existing = {_hex(uuid) for uuid in User.all_objects.values_list("uuid", flat=True)}
    emails = Counter(filter(None, map(_email, rows)))
    shared = {email for email, count in emails.items() if count > 1}
    names = Counter(row.get("username") for row in rows)
    problems += [
        f"User {name}: {count} rows have this username"
        for name, count in names.items()
        if name and count > 1
    ]
    # {existing user's uuid: username of the row that is them}
    taken = {
        _hex(row["uuid"]): row.get("username")
        for row in rows
        if row.get("uuid") and _hex(row["uuid"]) in existing
    }
    lines = []
    for row in rows:
        uuid, name = _hex(row.get("uuid") or ""), row.get("username")
        if not uuid or uuid in existing:
            continue
        try:
            match = _match_user(row, shared)
        except ValueError as error:
            problems.append(f"User {name}: {error}")
            continue
        if match is None:
            continue
        user, reason = match
        if _hex(user.uuid) in taken:
            problems.append(
                f"User {name}: {user.username} is already matched to "
                f"{taken[_hex(user.uuid)]}"
            )
            continue
        taken[_hex(user.uuid)] = name
        matched[uuid] = user
        lines.append(
            f"User {name} is existing user {user.username}{_rights(user)}, by {reason}; "
            "their profile, password and token stay"
        )
    return lines


def _match_names(rows, model, field, aliases):
    existing, known = {}, set()
    for uuid, name in model.objects.order_by("-pk").values_list("uuid", field):
        known.add(_hex(uuid))
        # The oldest of several wins.
        existing[name.lower()] = _hex(uuid)
    for row in rows:
        uuid = _hex(row.get("uuid") or "")
        name = (row.get(field) or "").lower()
        if uuid and uuid not in known and name in existing:
            aliases[uuid] = existing[name]


def _match_components(rows, aliases):
    """The components of a category Waldur has: one per type, as in the category."""
    existing = {
        (_hex(category), kind): _hex(uuid)
        for uuid, category, kind in CategoryComponent.objects.values_list(
            "uuid", "category__uuid", "type"
        )
    }
    for row in rows:
        category = aliases.get(_hex(row.get("category_uuid") or ""))
        uuid = existing.get((category, row.get("type")))
        if category and uuid and row.get("uuid"):
            aliases[_hex(row["uuid"])] = uuid


def _replace(node, aliases, people):
    if isinstance(node, dict):
        result = {key: _replace(value, aliases, people) for key, value in node.items()}
        # An event names people beside their uuid.
        for key, value in node.items():
            user = key.endswith("_uuid") and people.get(_hex(value))
            if user:
                prefix = key.removesuffix("_uuid")
                for name in ("username", "full_name"):
                    if f"{prefix}_{name}" in node:
                        result[f"{prefix}_{name}"] = getattr(user, name)
        return result
    if isinstance(node, list):
        return [_replace(item, aliases, people) for item in node]
    if isinstance(node, str) and len(node) in (32, 36):
        return aliases.get(_hex(node), node)
    return node


MATCHED = ("users", "categories", "category_components", "affiliated_organizations")


def match_existing_rows(data):
    """(``data`` without the rows this Waldur already has, and with their uuids
    replaced by the existing ones; a line on each matched user; what could not be
    decided)."""
    people, problems = {}, []
    lines = _match_users(data.get("users") or [], people, problems)
    aliases = {uuid: _hex(user.uuid) for uuid, user in people.items()}
    _match_names(data.get("categories") or [], Category, "title", aliases)
    _match_components(data.get("category_components") or [], aliases)
    _match_names(
        data.get("affiliated_organizations") or [],
        AffiliatedOrganization,
        "name",
        aliases,
    )
    if problems or not aliases:
        return data, lines, problems
    data = {
        section: [row for row in rows if _hex(row.get("uuid") or "") not in aliases]
        if section in MATCHED
        else rows
        for section, rows in data.items()
    }
    # A token would let whoever has the old system's into the existing account.
    data["auth_tokens"] = [
        row
        for row in data.get("auth_tokens") or []
        if _hex(row.get("user_uuid") or "") not in people
    ]
    return _replace(data, aliases, people), lines, problems
