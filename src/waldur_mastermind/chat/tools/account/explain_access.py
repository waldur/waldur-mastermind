"""AI Assistant tool: why a user can or cannot act on an object.

The answer is computed here, never by the model: the verdict comes from the
checks the REST endpoint runs (see ``access_explanation``), and the grant
paths, the missing role, its granters and the blockers are the rows and states
those checks read. The model only puts them into words.

What the caller learns is what REST would show them. The queried user must be
one the caller sees in the user list, the target one they see in its list --
otherwise the answer is "not found", never "denied" -- and a grant is shown
only on a scope whose team the caller may list. Where a grant could lie out of
the caller's sight, the verdict is "undetermined" rather than a guess.

Every call is recorded as a ``chat_access_explained`` event, from the portal
assistant and from MCP alike: it is a security-relevant query.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from django.core.exceptions import PermissionDenied
from django.db.models import Q

from waldur_core.core.models import User
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.structure.filters import UserFilterBackend, filter_visible_users
from waldur_core.structure.models import Project
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account import access_explanation as rules
from waldur_mastermind.chat.tools.account.helpers import (
    accessible_customers,
    accessible_orders,
    consumer_resources,
    invalid_uuid_message,
    text_arguments,
    unknown_arguments,
    validate_uuid,
)
from waldur_mastermind.chat.tools.base import BaseTool, ToolDefinition
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.marketplace.helpers import offerings_queryset_for
from waldur_mastermind.chat.tools.output_schemas import (
    BOOLEAN,
    INTEGER,
    REF,
    STRING,
    array,
    nullable,
    obj,
)
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.marketplace.catalog.models import Offering

logger = logging.getLogger(__name__)

MODE_USER = "user"
MODE_EVERYONE = "everyone"
MAX_HOLDERS = 50
MAX_GRANTERS = 10
MAX_MATCHES = 5

PATH_SCHEMA = obj(
    {
        "kind": {"type": "string", "enum": [kind.value for kind in rules.PathKind]},
        "description": STRING,
        "role": nullable(STRING),
        "scope_type": nullable(STRING),
        "scope": nullable(REF),
        "inherited": BOOLEAN,
        "granted_by": nullable(REF),
        "granted_at": nullable(STRING),
        "expires_at": nullable(STRING),
        "expired": BOOLEAN,
    }
)
PERSON = obj({"uuid": STRING, "name": STRING, "username": STRING})

OUTPUT_SCHEMA = obj(
    {
        "mode": {"type": "string", "enum": [MODE_USER, MODE_EVERYONE]},
        "target": obj({"type": STRING, "uuid": STRING, "name": STRING}),
        "action": STRING,
        "endpoint": STRING,
        "permission": nullable(STRING),
        # The project an offering would be ordered into.
        "checked_on": nullable(REF),
        "user": nullable(PERSON),
        "verdict": nullable(
            {"type": "string", "enum": [verdict.value for verdict in rules.Verdict]}
        ),
        "paths": array(PATH_SCHEMA),
        "blockers": array(
            obj(
                {
                    "code": {
                        "type": "string",
                        "enum": [code.value for code in rules.Blocker],
                    },
                    "message": STRING,
                    "objects": array(REF),
                }
            )
        ),
        "missing_role": nullable(
            obj(
                {
                    "role": STRING,
                    "scope_type": STRING,
                    "scope": REF,
                    "granters": array(
                        obj(
                            {
                                "user": PERSON,
                                "role": STRING,
                                "scope_type": STRING,
                                "scope": REF,
                            }
                        )
                    ),
                    "staff_can_grant": BOOLEAN,
                }
            )
        ),
        # Where a grant could lie that the caller may not see.
        "hidden": array(STRING),
        # Network rules that can hide the target from the user, whatever
        # their roles; the verdict is by roles.
        "caveats": array(STRING),
        # Set with the denied_by_visible_roles verdict; the same for everyone.
        "note": nullable(STRING),
        "holders": array(obj({"user": PERSON, "paths": array(PATH_SCHEMA)})),
        "platform_operators": nullable(STRING),
    },
    optional={"_truncated": BOOLEAN, "_total_count": INTEGER},
)

TARGET_ARGS = {
    rules.TargetType.ORGANIZATION: "organization",
    rules.TargetType.PROJECT: "project",
    rules.TargetType.RESOURCE: "resource",
    rules.TargetType.ORDER: "order",
    rules.TargetType.OFFERING: "offering",
}


def _vocabulary() -> str:
    lines = []
    for target in rules.TargetType:
        lines.append(f"{target.value}: {', '.join(rules.actions_for(target))}")
    return "; ".join(lines)


DESCRIPTION = (
    "Explain why a user can or cannot act on an organization, project, "
    "resource, order or offering: the verdict, every role that grants it, "
    "and what is missing or blocking. Also lists everyone who can reach a "
    "target."
)

USAGE = (
    "Use for 'why can't I see project X?', 'why can this person terminate "
    "that VM?', 'who could approve this order?', 'who has access to project "
    "Y?'. The verdict and paths are computed by the portal's own permission "
    "checks: report them as given, never infer access from anything else. "
    f"Actions per target: {_vocabulary()}. "
    "Pass `user` (UUID, username or email) to ask about someone else; omit "
    "it to ask about the caller. Pass mode='everyone' to list who can reach "
    "the target. For offering.order pass project_uuid, the project ordered "
    "into. List every path, including redundant ones: they are what people "
    "forget to remove. 'not found' means the caller cannot see the target or "
    "user, not that access is denied. 'undetermined' means part of the answer "
    "lies outside what the caller may see: say so, and do not guess. "
    "'denied_by_visible_roles' means none of the roles the caller can see "
    "grant this, and platform staff, support and site-wide roles were not "
    "considered: say exactly that, never a plain 'denied'. "
    "The verdict is by roles; report any caveats, which name network rules "
    "that can still hide the target from the user."
)


def _person(user) -> dict:
    return {
        "uuid": user.uuid.hex,
        "name": user.full_name or user.username,
        "username": user.username,
    }


def _ref(item) -> dict:
    return {"uuid": item.uuid.hex, "name": str(getattr(item, "name", item))}


@dataclass
class Audit:
    """What the call's event names."""

    target_type: str = ""
    action: str = ""
    mode: str = MODE_USER
    target_uuid: str = ""
    target_name: str = ""
    queried_user: User | None = None
    verdict: str = ""
    extra: dict = field(default_factory=dict)


class ExplainAccessTool(BaseTool):
    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=ToolName.EXPLAIN_ACCESS,
            category=ToolCategory.ACCOUNT,
            description=DESCRIPTION,
            inputSchema={
                "type": "object",
                "properties": {
                    "target_type": {
                        "type": "string",
                        "enum": [target.value for target in rules.TargetType],
                        "description": "What the question is about.",
                    },
                    "target_uuid": {
                        "type": "string",
                        "format": "uuid",
                        "description": "The target's UUID.",
                    },
                    "target_name": {
                        "type": "string",
                        "description": "The target's name, when no UUID is known.",
                    },
                    "action": {
                        "type": "string",
                        "enum": rules.ALL_ACTIONS,
                        "description": (
                            "What the user wants to do; defaults to view "
                            "(manage for an offering)."
                        ),
                    },
                    "user": {
                        "type": "string",
                        "description": (
                            "UUID, username or email of the user asked about. "
                            "Omit for the caller."
                        ),
                    },
                    "mode": {
                        "type": "string",
                        "enum": [MODE_USER, MODE_EVERYONE],
                        "description": (
                            "'user' (default) explains one user's access; "
                            "'everyone' lists all who have it."
                        ),
                    },
                    "project_uuid": {
                        "type": "string",
                        "format": "uuid",
                        "description": (
                            "For offering.order: the project the offering "
                            "would be ordered into."
                        ),
                    },
                },
                "required": ["target_type"],
            },
            mcp_exposed=True,
            read_only=True,
            output_schema=OUTPUT_SCHEMA,
            usage_instructions=USAGE,
        )

    def execute(self, access: AccessContext, arguments: dict) -> dict:
        caller = access.user
        if not isinstance(caller, User) or not caller.is_authenticated:
            raise PermissionDenied
        audit = Audit()
        result = {"type": "error", "summary": "The tool failed."}
        try:
            result = self._run(access, caller, arguments, audit)
        finally:
            # Recorded even when the evaluation raised: the question was asked.
            self._emit(caller, audit, result)
        return result

    # Resolution

    def _targets(self, access: AccessContext, target_type: rules.TargetType):
        caller = access.user
        if target_type == rules.TargetType.ORGANIZATION:
            return accessible_customers(access), ("name", "abbreviation")
        if target_type == rules.TargetType.PROJECT:
            return access.scope(Project.objects.all()), ("name",)
        if target_type == rules.TargetType.RESOURCE:
            return consumer_resources(access), ("name",)
        if target_type == rules.TargetType.ORDER:
            return accessible_orders(access), ()
        catalog = offerings_queryset_for(caller).values("id")
        managed = Offering.objects.get_queryset().filter_for_user(caller).values("id")
        return (
            Offering.objects.filter(Q(id__in=catalog) | Q(id__in=managed)),
            ("name",),
        )

    def _find_target(self, access, target_type, target_uuid, target_name):
        """The target, or an error result."""
        queryset, name_fields = self._targets(access, target_type)
        label = target_type.value
        if target_uuid:
            found = queryset.filter(uuid=target_uuid).first()
            if found is None:
                return None, self._not_found(label)
            return found, None
        if not name_fields:
            return None, {
                "type": "validation_error",
                "summary": f"Pass target_uuid for an {label}.",
            }
        query = Q()
        for name_field in name_fields:
            query |= Q(**{f"{name_field}__iexact": target_name})
        matches = list(queryset.filter(query).distinct()[: MAX_MATCHES + 1])
        if not matches:
            query = Q()
            for name_field in name_fields:
                query |= Q(**{f"{name_field}__icontains": target_name})
            matches = list(queryset.filter(query).distinct()[: MAX_MATCHES + 1])
        if not matches:
            return None, self._not_found(label)
        if len(matches) > 1:
            listed = ", ".join(
                f"'{item.name}' ({item.uuid.hex})" for item in matches[:MAX_MATCHES]
            )
            return None, {
                "type": "validation_error",
                "summary": (
                    f"Several {label}s match '{target_name[:64]}': {listed}. "
                    "Pass target_uuid."
                ),
            }
        return matches[0], None

    @staticmethod
    def _not_found(label: str) -> dict:
        return {
            "type": "error",
            "summary": (
                f"No {label} matching that is visible to you: it does not "
                "exist, or you hold no role that reaches it."
            ),
        }

    def _find_user(self, caller: User, value: str) -> tuple[User | None, dict | None]:
        if not value:
            return caller, None
        # What UserFilterBackend shows the caller in the REST user list.
        visible = filter_visible_users(
            User.all_objects.all(), caller, UserFilterBackend.get_extra_q(caller)
        )
        if validate_uuid(value):
            matches = visible.filter(uuid=value)
        elif "@" in value:
            matches = visible.filter(email__iexact=value)
        else:
            matches = visible.filter(username=value)
        found = list(matches[:2])
        if len(found) > 1:
            return None, {
                "type": "validation_error",
                "summary": (
                    "Several users you can see have that email address. "
                    "Pass the user's UUID or username."
                ),
            }
        found = found[0] if found else None
        if found is None:
            return None, {
                "type": "error",
                "summary": (
                    "No user matching that is visible to you: they do not "
                    "exist, or they share no organization or project with you."
                ),
            }
        return found, None

    # The call

    def _run(
        self, access: AccessContext, caller: User, arguments: dict, audit: Audit
    ) -> dict:
        if error := unknown_arguments(arguments, self.definition):
            return {"type": "validation_error", "summary": error}
        values, error = text_arguments(
            arguments,
            "target_type",
            "target_uuid",
            "target_name",
            "action",
            "user",
            "mode",
            "project_uuid",
        )
        if error:
            return {"type": "validation_error", "summary": error}
        try:
            target_type = rules.TargetType(values["target_type"])
        except ValueError:
            return {
                "type": "validation_error",
                "summary": "target_type must be one of: "
                + ", ".join(t.value for t in rules.TargetType),
            }
        audit.target_type = target_type.value
        action = values["action"] or rules.DEFAULT_ACTIONS[target_type]
        if action not in rules.actions_for(target_type):
            return {
                "type": "validation_error",
                "summary": (
                    f"For an {target_type.value} the action is one of: "
                    + ", ".join(rules.actions_for(target_type))
                ),
            }
        audit.action = action
        mode = values["mode"] or MODE_USER
        if mode not in (MODE_USER, MODE_EVERYONE):
            return {"type": "validation_error", "summary": "mode is user or everyone."}
        audit.mode = mode
        if mode == MODE_EVERYONE and values["user"]:
            return {
                "type": "validation_error",
                "summary": "mode='everyone' lists every user: leave out user.",
            }
        for name in ("target_uuid", "project_uuid"):
            if values[name] and not validate_uuid(values[name]):
                return {
                    "type": "validation_error",
                    "summary": invalid_uuid_message(name, values[name]),
                }
        if not values["target_uuid"] and not values["target_name"]:
            return {
                "type": "validation_error",
                "summary": "Pass target_uuid or target_name.",
            }

        user = None
        if mode == MODE_USER:
            user, error = self._find_user(caller, values["user"])
            if error or user is None:
                return error or self._not_found("user")
            audit.queried_user = user

        target, error = self._find_target(
            access, target_type, values["target_uuid"], values["target_name"]
        )
        if error or target is None:
            return error or self._not_found(target_type.value)
        audit.target_uuid = target.uuid.hex
        audit.target_name = str(getattr(target, "name", target))

        rule = rules.find_rule(target_type, action, target)
        if rule is None:
            return {"type": "validation_error", "summary": "Unknown action."}
        checked_on = target
        if rule.on == "project":
            if not values["project_uuid"]:
                return {
                    "type": "validation_error",
                    "summary": (
                        "Pass project_uuid: ordering is checked on the "
                        "project the offering is ordered into."
                    ),
                }
            checked_on = (
                access.scope(Project.objects.all())
                .filter(uuid=values["project_uuid"])
                .first()
            )
            if checked_on is None:
                return self._not_found("project")

        sight = rules.Sight(access, caller, user)
        if mode == MODE_EVERYONE:
            return self._everyone(rule, target, checked_on, sight)
        result = self._one_user(rule, target, checked_on, user, sight)
        audit.verdict = result["data"]["verdict"]
        return result

    def _base_data(self, rule, target, checked_on, mode) -> dict:
        return {
            "mode": mode,
            "target": {
                "type": rule.target.value,
                "uuid": target.uuid.hex,
                "name": str(getattr(target, "name", target)),
            },
            "action": rule.action,
            "endpoint": rule.endpoint,
            "permission": rule.permission.value if rule.permission else None,
            "checked_on": _ref(checked_on) if checked_on is not target else None,
            "user": None,
            "verdict": None,
            "paths": [],
            "blockers": [],
            "missing_role": None,
            "hidden": [],
            "caveats": rules.network_caveats(rule, target, checked_on),
            "note": None,
            "holders": [],
            "platform_operators": None,
        }

    def _one_user(self, rule, target, checked_on, user, sight) -> dict:
        scopes = rules.rule_scopes(rule, checked_on)
        real = rules.real_verdict(rule, user, checked_on)
        paths = rules.grant_paths(rule, user, checked_on, scopes)
        report = rules.blockers(rule, user, target, checked_on, sight)
        hidden = (
            sight.hidden_scopes(
                rule, scopes, self._team_check(rule, checked_on, scopes, sight)
            )
            + report.unknown
        )
        visible = [path for path in paths if sight.path(path)]
        if real != bool(paths) and paths:
            # The paths explain the check; a difference is a bug here.
            logger.warning(
                "explain_access paths disagree with the check for %s.", rule.key
            )
        other = rules.GrantPath(
            rules.PathKind.OTHER,
            "A visibility rule that is not a role, such as a read-only grant.",
        )

        # Whatever the caller may not see must not change the answer: past
        # the blockers, a non-staff caller asking about someone else gets a
        # verdict from visible grants alone, and "undetermined" where a grant
        # could lie out of their sight.
        if report.found:
            verdict = rules.Verdict.DENIED
        elif sight.is_staff or sight.is_self:
            verdict = rules.Verdict.ALLOWED if real else rules.Verdict.DENIED
            if real and not paths:
                visible = [other]
        elif report.unknown:
            verdict = rules.Verdict.UNDETERMINED
        elif visible:
            verdict = rules.Verdict.ALLOWED if real else rules.Verdict.DENIED
        elif any(item not in rules.PLATFORM_HIDDEN for item in hidden):
            # A team or scope of this target the caller may not see.
            verdict = rules.Verdict.UNDETERMINED
        elif hidden:
            # Every role the caller may see is read, and none grants it; only
            # the platform flags and site-wide roles, hidden alike for every
            # user, are left.
            verdict = rules.Verdict.DENIED_BY_VISIBLE_ROLES
        else:
            verdict = rules.Verdict.DENIED

        data = self._base_data(rule, target, checked_on, MODE_USER)
        data["user"] = _person(user)
        data["verdict"] = verdict.value
        data["paths"] = [path.as_dict() for path in visible]
        data["hidden"] = [] if verdict == rules.Verdict.ALLOWED else hidden
        if verdict == rules.Verdict.DENIED_BY_VISIBLE_ROLES:
            data["note"] = rules.VISIBLE_ROLES_NOTE

        found = list(report.found)
        if verdict != rules.Verdict.ALLOWED:
            for row, project in rules.other_project_paths(rule, user, target, sight):
                found.append(
                    rules.Found(
                        rules.Blocker.RESOURCE_IN_OTHER_PROJECT,
                        f"The user holds {row.role.name} on project "
                        f"'{project}', but the resource is in project "
                        f"'{target.project}'.",
                        [_ref(project), _ref(target.project)],
                    )
                )
            data["missing_role"] = self._missing_role(rule, checked_on, sight)
        data["blockers"] = [item.as_dict() for item in found]
        return {"type": "success", "data": data, "summary": self._summary(data)}

    def _missing_role(self, rule, checked_on, sight) -> dict | None:
        nearest = rules.nearest_missing_role(rule, checked_on)
        if nearest is None:
            return None
        role, scope = nearest
        return {
            "role": role.name,
            "scope_type": rules.scope_label(scope),
            "scope": _ref(scope),
            # Other people's grants: only on teams the caller may list, also
            # when the caller asks about themselves.
            "granters": [
                {
                    "user": _person(row.user),
                    "role": row.role.name,
                    "scope_type": rules.scope_label(granted_on),
                    "scope": _ref(granted_on),
                }
                for row, granted_on in rules.granters(scope, sight, MAX_GRANTERS)
            ],
            "staff_can_grant": True,
        }

    @staticmethod
    def _team_check(rule, checked_on, scopes, sight):
        if rule.key == "organization.view":
            projects = [
                scope for source, scope in scopes.extra if source == "contained"
            ]
            return sight.project_teams(checked_on, projects)
        return sight.team

    def _everyone(self, rule, target, checked_on, sight) -> dict:
        scopes = rules.rule_scopes(rule, checked_on)
        found, total = rules.holders(
            rule,
            checked_on,
            scopes,
            visible=self._team_check(rule, checked_on, scopes, sight),
            include_site=sight.is_staff,
            limit=MAX_HOLDERS,
        )
        entries = [
            {"user": _person(person), "paths": [p.as_dict() for p in paths]}
            for person, paths in found
        ]
        operators_note = (
            "Staff pass every check"
            + (" and so does support" if rule.passes_support else "")
            + "."
        )
        if sight.is_staff:
            # The staff and support flags are shown to staff only.
            operators = User.objects.filter(is_active=True, is_staff=True)
            if rule.passes_support:
                operators = User.objects.filter(is_active=True).filter(
                    Q(is_staff=True) | Q(is_support=True)
                )
            listed = {entry["user"]["uuid"] for entry in entries}
            for person in operators.order_by("username")[:MAX_HOLDERS]:
                path = rules.GrantPath(
                    rules.PathKind.STAFF if person.is_staff else rules.PathKind.SUPPORT,
                    "Staff: passes every check."
                    if person.is_staff
                    else "Support: passes this check without a role.",
                )
                if person.uuid.hex in listed:
                    for entry in entries:
                        if entry["user"]["uuid"] == person.uuid.hex:
                            entry["paths"].insert(0, path.as_dict())
                else:
                    entries.append({"user": _person(person), "paths": [path.as_dict()]})
                    total += 1
            entries.sort(key=lambda entry: entry["user"]["username"])

        data = self._base_data(rule, target, checked_on, MODE_EVERYONE)
        data["holders"] = entries[:MAX_HOLDERS]
        if total > MAX_HOLDERS:
            data["_truncated"] = True
            data["_total_count"] = total
        data["hidden"] = sight.hidden_scopes(
            rule, scopes, self._team_check(rule, checked_on, scopes, sight)
        )
        data["platform_operators"] = operators_note
        report = rules.blockers(rule, None, target, checked_on, sight)
        data["blockers"] = [item.as_dict() for item in report.found]
        return {"type": "success", "data": data, "summary": self._summary(data)}

    # Text

    @staticmethod
    def _summary(data: dict) -> str:
        target = data["target"]
        subject = f"{target['type']} '{target['name']}'"
        parts = []
        if data["mode"] == MODE_EVERYONE:
            parts.append(
                f"{len(data['holders'])} people can {data['action']} {subject}"
                + (
                    f" (of {data['_total_count']}; list capped)"
                    if data.get("_truncated")
                    else ""
                )
                + f". {data['platform_operators']}"
            )
        else:
            who = data["user"]["name"]
            verdict = data["verdict"]
            if verdict == rules.Verdict.DENIED_BY_VISIBLE_ROLES.value:
                parts.append(
                    f"None of the roles you can see let {who} {data['action']} "
                    f"{subject}. {rules.VISIBLE_ROLES_NOTE}"
                )
            elif verdict == rules.Verdict.UNDETERMINED.value:
                parts.append(
                    f"Whether {who} can {data['action']} {subject} cannot be "
                    "determined from what you may see."
                )
            else:
                parts.append(
                    f"{who} {'can' if verdict == 'allowed' else 'cannot'} "
                    f"{data['action']} {subject}."
                )
            if data["paths"]:
                parts.append(
                    f"{len(data['paths'])} grant path(s): "
                    + "; ".join(path["description"] for path in data["paths"])
                    + "."
                )
            if data["missing_role"]:
                missing = data["missing_role"]
                parts.append(
                    f"Nearest missing role: {missing['role']} on "
                    f"{missing['scope_type']} '{missing['scope']['name']}'."
                )
        if data["blockers"]:
            parts.append(
                "Blockers: " + " ".join(item["message"] for item in data["blockers"])
            )
        if data["hidden"]:
            parts.append("Not visible to you: " + ", ".join(data["hidden"]) + ".")
        parts.extend(data["caveats"])
        return " ".join(parts)

    # Audit

    @staticmethod
    def _emit(caller: User, audit: Audit, result: dict) -> None:
        context = {
            "user": caller,
            "target_type": audit.target_type or "-",
            "target_uuid": audit.target_uuid,
            "target_name": audit.target_name,
            "access_action": audit.action or "-",
            "mode": audit.mode,
            "verdict": audit.verdict or result.get("type", ""),
        }
        if audit.queried_user is not None:
            context["affected_user"] = audit.queried_user
        if audit.mode == MODE_EVERYONE:
            template = (
                "User {user_username} asked who can {access_action} "
                "{target_type} {target_name}."
            )
        elif audit.queried_user is not None:
            template = (
                "User {user_username} asked whether {affected_user_username} "
                "can {access_action} {target_type} {target_name}: {verdict}."
            )
        else:
            template = (
                "User {user_username} asked about access to {target_type} "
                "{target_name}: {verdict}."
            )
        event_logger.emit(
            template,
            event_type=EventType.CHAT_ACCESS_EXPLAINED,
            event_context=context,
            scopes=[caller],
        )


tool_registry.register(ExplainAccessTool())
