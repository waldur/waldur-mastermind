"""AI Assistant tool: everything one user can reach and has done.

The permission evaluation and the findings are computed in ``user_footprint``;
this module turns them into the tool's sections and records every call.
"""

from django.utils import timezone

from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account import user_footprint as fp
from waldur_mastermind.chat.tools.account.helpers import (
    iso_or_none,
    text_arguments,
    unknown_arguments,
)
from waldur_mastermind.chat.tools.base import BaseTool, ToolDefinition
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.output_schemas import (
    BOOLEAN,
    INTEGER,
    REF,
    STRING,
    TRUNCATION,
    array,
    nullable,
    obj,
)
from waldur_mastermind.chat.tools.registry import tool_registry

COUNTS = {"type": "object", "additionalProperties": INTEGER}
USER_REF = obj({"uuid": STRING, "full_name": STRING})

ROLE = obj(
    {
        "uuid": STRING,
        "role": STRING,
        "kind": {"type": "string", "enum": ["direct", "inherited"]},
        "scope_type": STRING,
        "scope": REF,
        "organization": nullable(REF),
        "inherited_from": nullable(
            obj({"scope_type": STRING, "scope": REF, "role": STRING})
        ),
        "granted_by": nullable(USER_REF),
        "granted_at": nullable(STRING),
        "expires_at": nullable(STRING),
        "source": STRING,
    }
)

SENSITIVE_RESOURCE = obj(
    {
        "uuid": STRING,
        "name": STRING,
        "project": REF,
        "offering": REF,
        "state": STRING,
        "reasons": array(STRING),
    }
)

PROJECT = obj(
    {
        "uuid": STRING,
        "name": STRING,
        "organization": REF,
        "access": {"type": "string", "enum": ["direct", "inherited", "both"]},
        "roles": array(STRING),
        "inherited_via": array(STRING),
        "resource_count": INTEGER,
        "resources_by_category": COUNTS,
        "sensitive_resource_count": INTEGER,
    }
)

FINDING = obj(
    {
        "rule_id": STRING,
        "severity": {"type": "string", "enum": [fp.HIGH, fp.MEDIUM, fp.LOW]},
        # Low when the rule could only judge what the caller sees.
        "confidence": {"type": "string", "enum": [fp.HIGH, fp.LOW]},
        "title": STRING,
        "detail": STRING,
        "subject": nullable(obj({"type": STRING, "uuid": STRING, "name": STRING})),
    }
)

ORDER = obj(
    {
        "uuid": STRING,
        "type": STRING,
        "state": STRING,
        "offering": REF,
        "project": REF,
        "created": nullable(STRING),
    }
)

CREATED_RESOURCE = obj(
    {
        "uuid": STRING,
        "name": STRING,
        "state": STRING,
        "project": REF,
        "created": nullable(STRING),
    }
)

STEP = obj(
    {
        "order": INTEGER,
        "action": STRING,
        "object_type": STRING,
        "object": REF,
        "note": STRING,
    }
)


OUTPUT_SCHEMA = obj(
    {
        "identity": obj(
            {
                "uuid": STRING,
                "username": STRING,
                "full_name": STRING,
                "email": STRING,
                "registration_method": STRING,
                "identity_provider": STRING,
                "date_joined": nullable(STRING),
                "is_service_account": BOOLEAN,
                "is_active": nullable(BOOLEAN),
                "is_staff": nullable(BOOLEAN),
                "is_support": nullable(BOOLEAN),
                "last_login": nullable(STRING),
                "passkey_count": INTEGER,
                "mfa_status_known": BOOLEAN,
            }
        ),
        "roles": obj(
            {
                "items": array(ROLE),
                "total": INTEGER,
                "direct_total": INTEGER,
                "inherited_total": INTEGER,
                **TRUNCATION,
            }
        ),
        "reach": obj(
            {
                "projects": array(PROJECT),
                "total_projects": INTEGER,
                "total_resources": INTEGER,
                "resources_by_category": COUNTS,
                "sensitive_resources": array(SENSITIVE_RESOURCE),
                "total_sensitive_resources": INTEGER,
                "reaches_all_projects": BOOLEAN,
                "sensitive_resources_truncated": BOOLEAN,
                **TRUNCATION,
            }
        ),
        "activity": nullable(
            obj(
                {
                    "orders_placed": obj(
                        {
                            "total": INTEGER,
                            "by_state": COUNTS,
                            "recent": array(ORDER),
                            **TRUNCATION,
                        }
                    ),
                    "resources_created": obj(
                        {
                            "total": INTEGER,
                            "recent": array(CREATED_RESOURCE),
                            **TRUNCATION,
                        }
                    ),
                }
            )
        ),
        "backend_identities": obj(
            {
                "offering_users": obj(
                    {
                        "items": array(
                            obj(
                                {
                                    "uuid": STRING,
                                    "offering": REF,
                                    "username": nullable(STRING),
                                    "state": STRING,
                                    "created": nullable(STRING),
                                }
                            )
                        ),
                        "total": INTEGER,
                        **TRUNCATION,
                    }
                ),
                "ssh_keys": obj(
                    {
                        "items": array(
                            obj(
                                {
                                    "uuid": STRING,
                                    "name": STRING,
                                    "fingerprint_sha256": STRING,
                                    "is_shared": BOOLEAN,
                                    "created": nullable(STRING),
                                    "age_days": nullable(INTEGER),
                                }
                            )
                        ),
                        "total": INTEGER,
                        **TRUNCATION,
                    }
                ),
                # Null when the caller may not see them.
                "personal_access_tokens": nullable(
                    obj(
                        {
                            "items": array(
                                obj(
                                    {
                                        "uuid": STRING,
                                        "name": STRING,
                                        "prefix": STRING,
                                        "is_active": BOOLEAN,
                                        "created": nullable(STRING),
                                        "expires_at": nullable(STRING),
                                        "last_used_at": nullable(STRING),
                                    }
                                )
                            ),
                            "total": INTEGER,
                            **TRUNCATION,
                        }
                    )
                ),
                "api_token": nullable(
                    obj(
                        {
                            "exists": BOOLEAN,
                            "created": nullable(STRING),
                            "expires_at": nullable(STRING),
                        }
                    )
                ),
            }
        ),
        "findings": obj({"items": array(FINDING), "total": INTEGER, **TRUNCATION}),
        "offboarding_checklist": nullable(
            obj(
                {
                    "preview_only": BOOLEAN,
                    "steps": array(STEP),
                    "total": INTEGER,
                    **TRUNCATION,
                }
            )
        ),
    }
)


def _cut(items: list, cap: int) -> dict:
    return {
        "items": items[:cap],
        "total": len(items),
        "_truncated": len(items) > cap,
        "_total_count": len(items),
    }


_DESCRIPTION = (
    "Audit one user's footprint: identity, roles (direct and inherited, "
    "with grantor and expiry), projects and resources they reach with "
    "sensitive resources flagged, backend accounts, SSH keys and tokens, "
    "and rule-based findings. Read-only; limited to what the caller may see."
)

_USAGE = (
    "Use for 'what does this person have access to?', 'is it safe to "
    "offboard them?' and 'audit this account'. Pass `user` as a UUID, "
    "username or email. Set `include_offboarding_checklist` only when the "
    "user asks about offboarding or removing access.\n"
    "Report the findings by their `rule_id` exactly as returned and never "
    "add findings of your own: the access evaluation is done by the server, "
    "and an invented access claim is worse than none. An empty section "
    "means nothing the caller may see, not that nothing exists. "
    "Findings cover only what the caller can see, so an offering account "
    "flagged as orphaned may still be in use through another organization; "
    "such a finding carries `confidence: low`. "
    "`reaches_all_projects` true means a site-wide role reaches every "
    "project; those projects are not listed one by one. "
    "`mfa_status_known` is always false: the portal stores no MFA status, "
    "and passkeys are not MFA, so say MFA is unknown. The offboarding "
    "checklist is a preview: nothing has been removed, and each step needs "
    "a person to approve it."
)


class ListUserFootprintTool(BaseTool):
    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=ToolName.LIST_USER_FOOTPRINT,
            category=ToolCategory.ACCOUNT,
            description=_DESCRIPTION,
            inputSchema={
                "type": "object",
                "properties": {
                    "user": {
                        "type": "string",
                        "description": "The user's UUID, username or email.",
                    },
                    "include_inherited": {
                        "type": "boolean",
                        "description": (
                            "Include project access inherited from "
                            "organization roles. Default true."
                        ),
                    },
                    "include_activity": {
                        "type": "boolean",
                        "description": (
                            "Include orders placed and resources created. Default true."
                        ),
                    },
                    "include_offboarding_checklist": {
                        "type": "boolean",
                        "description": (
                            "Add a preview of the removals offboarding would "
                            "take. Nothing is removed. Default false."
                        ),
                    },
                },
                "required": ["user"],
            },
            mcp_exposed=True,
            read_only=True,
            output_schema=OUTPUT_SCHEMA,
            usage_instructions=_USAGE,
        )

    def execute(self, access: AccessContext, arguments: dict) -> dict:
        if error := unknown_arguments(arguments, self.definition):
            return {"type": "validation_error", "summary": error}
        values, error = text_arguments(arguments, "user")
        if error:
            return {"type": "validation_error", "summary": error}
        reference = values["user"]
        if not reference:
            return {"type": "validation_error", "summary": "user is required."}
        flags = {}
        for name, default in (
            ("include_inherited", True),
            ("include_activity", True),
            ("include_offboarding_checklist", False),
        ):
            value = arguments.get(name, default)
            if not isinstance(value, bool):
                return {
                    "type": "validation_error",
                    "summary": f"{name} must be a boolean.",
                }
            flags[name] = value

        caller = access.user
        if caller is None or not caller.is_authenticated:
            return {"type": "error", "summary": "User not found."}

        base = fp.viewpoint_for(access)
        try:
            candidates = fp.find_candidates(base, reference)
        except fp.AmbiguousUser:
            candidates = None
        found = []
        for candidate in candidates or []:
            view = fp.for_target(base, candidate)
            roles = fp.target_roles(view, candidate)
            # Someone the caller shares no visible scope with reads as unknown,
            # so the answer says nothing about roles elsewhere.
            if view.unrestricted or roles.grants:
                found.append((candidate, view, roles))
        if candidates is None or len(found) > 1:
            _record_call(caller, None, ambiguous=True)
            return {
                "type": "validation_error",
                "summary": "More than one user matches. Pass the UUID or username.",
            }
        if not found:
            _record_call(caller, None)
            return {"type": "error", "summary": "User not found."}

        target, view, roles = found[0]
        _record_call(caller, target)
        data = build_footprint(view, target, roles, flags)
        return {"type": "success", "data": data, "summary": _summary(target, data)}


def build_footprint(view, target, target_roles, flags) -> dict:
    now = timezone.now()
    include_inherited = flags["include_inherited"]
    grants = target_roles.grants
    reach = fp.reached_projects(view, target_roles, include_inherited)
    counts, flagged = fp.resource_summary(view, list(reach))

    roles = fp.role_entries(grants, reach, include_inherited)
    direct_total = sum(1 for role in roles if role["kind"] == "direct")

    projects = []
    totals: dict[str, int] = {}
    for project_id, item in reach.items():
        by_category = counts.get(project_id, {})
        for category, count in by_category.items():
            totals[category] = totals.get(category, 0) + count
        access_kind = (
            "both"
            if item.direct and item.inherited
            else ("direct" if item.direct else "inherited")
        )
        projects.append(
            {
                "uuid": item.project.uuid.hex,
                "name": item.project.name,
                "organization": {
                    "uuid": item.project.customer.uuid.hex,
                    "name": item.project.customer.name,
                },
                "access": access_kind,
                "roles": sorted({g.row.role.name for g in item.direct}),
                "inherited_via": sorted({g.row.role.name for g in item.inherited}),
                "resource_count": sum(by_category.values()),
                "resources_by_category": by_category,
                "sensitive_resource_count": len(flagged.get(project_id, [])),
            }
        )
    sensitive = [r for project_id in reach for r in flagged.get(project_id, [])]

    accounts = fp.offering_users(view, target)
    keys = fp.ssh_keys(view, target)
    tokens = fp.personal_access_tokens(view, target)
    api = fp.api_token(view, target)

    findings = [
        *fp.rule_role_no_expiry_sensitive_project(view, target_roles, reach, flagged),
        *fp.rule_no_recent_login_with_roles(view, target, grants, now),
        *fp.rule_generic_account(target),
        *fp.rule_self_granted_role(view, target, target_roles),
        *fp.rule_orphaned_offering_user(view, accounts, reach),
        *fp.rule_stale_ssh_key(keys, now),
    ]

    checklist = None
    if flags["include_offboarding_checklist"]:
        steps = fp.offboarding_checklist(
            view, target, grants, accounts, keys, tokens, api
        )
        cut = _cut(steps, fp.MAX_CHECKLIST_STEPS)
        checklist = {
            "preview_only": True,
            "steps": cut["items"],
            "total": cut["total"],
            "_truncated": cut["_truncated"],
            "_total_count": cut["_total_count"],
        }

    return {
        "identity": fp.identity(view, target),
        "roles": {
            **_cut(roles, fp.MAX_ROLES),
            "direct_total": direct_total,
            "inherited_total": len(roles) - direct_total,
        },
        "reach": {
            "projects": projects[: fp.MAX_PROJECTS],
            "total_projects": len(projects),
            "total_resources": sum(totals.values()),
            "resources_by_category": totals,
            "sensitive_resources": sensitive[: fp.MAX_SENSITIVE_RESOURCES],
            "total_sensitive_resources": len(sensitive),
            # A site-wide role reaches every project; they aren't listed.
            "reaches_all_projects": fp.reaches_all_projects(view, target_roles),
            "sensitive_resources_truncated": len(sensitive)
            > fp.MAX_SENSITIVE_RESOURCES,
            # Of the projects list.
            "_truncated": len(projects) > fp.MAX_PROJECTS,
            "_total_count": len(projects),
        },
        "activity": fp.activity(view, target) if flags["include_activity"] else None,
        "backend_identities": {
            "offering_users": _cut(
                [
                    {
                        "uuid": a.uuid.hex,
                        "offering": {
                            "uuid": a.offering.uuid.hex,
                            "name": a.offering.name,
                        },
                        "username": a.username,
                        "state": fp.offering_user_state(a.state),
                        "created": iso_or_none(a.created),
                    }
                    for a in accounts
                ],
                fp.MAX_OFFERING_USERS,
            ),
            "ssh_keys": _cut(
                [
                    {
                        "uuid": key.uuid.hex,
                        "name": key.name,
                        "fingerprint_sha256": key.fingerprint_sha256 or "",
                        "is_shared": key.is_shared,
                        "created": iso_or_none(key.created),
                        "age_days": (now - key.created).days if key.created else None,
                    }
                    for key in keys
                ],
                fp.MAX_SSH_KEYS,
            ),
            "personal_access_tokens": (
                None
                if tokens is None
                else _cut(
                    [
                        {
                            "uuid": token.uuid.hex,
                            "name": token.name,
                            "prefix": token.token_prefix,
                            "is_active": token.is_active and token.expires_at > now,
                            "created": iso_or_none(token.created),
                            "expires_at": iso_or_none(token.expires_at),
                            "last_used_at": iso_or_none(token.last_used_at),
                        }
                        for token in tokens
                    ],
                    fp.MAX_TOKENS,
                )
            ),
            "api_token": api,
        },
        "findings": _cut(findings, fp.MAX_FINDINGS),
        "offboarding_checklist": checklist,
    }


def _summary(target, data) -> str:
    findings = data["findings"]["items"]
    rules = sorted({f["rule_id"] for f in findings})
    parts = [
        f"Footprint of {target.username}: {data['roles']['total']} role(s), "
        f"{data['reach']['total_projects']} project(s), "
        f"{data['reach']['total_resources']} resource(s), "
        f"{data['reach']['total_sensitive_resources']} sensitive.",
        f"{data['findings']['total']} finding(s)"
        + (f": {', '.join(rules)}." if rules else "."),
        "Limited to what you may see.",
    ]
    if data["offboarding_checklist"] is not None:
        parts.append(
            f"Offboarding preview: {data['offboarding_checklist']['total']} "
            "step(s); nothing was removed."
        )
    return " ".join(parts)


def _record_call(caller, target, ambiguous: bool = False) -> None:
    """Record the lookup, as a security-relevant query. The arguments stay out:
    they are free text.

    Filed on the caller's feed alone. Staff and support read every event, and
    the caller reads their own feed, but the looked-up user must not learn of
    the lookup: it can be part of an investigation of them. So the target is
    named under keys of its own, never ``user_uuid`` or ``affected_user_uuid``,
    which would put the event on the target's related-user listing."""
    if target is None:
        outcome = (
            "a reference matching more than one user"
            if ambiguous
            else "a user who was not found"
        )
        event_logger.emit(
            "User {accessor_username} looked up the access footprint of "
            + outcome
            + ".",
            event_type=EventType.CHAT_USER_FOOTPRINT_VIEWED,
            event_context={
                "accessor_username": caller.username,
                "accessor_uuid": caller.uuid.hex,
            },
            scopes=[caller],
        )
        return
    event_logger.emit(
        "User {accessor_username} viewed the access footprint of {target_username}.",
        event_type=EventType.CHAT_USER_FOOTPRINT_VIEWED,
        event_context={
            "accessor_username": caller.username,
            "accessor_uuid": caller.uuid.hex,
            "target_username": target.username,
            "target_uuid": target.uuid.hex,
        },
        scopes=[caller],
    )


tool_registry.register(ListUserFootprintTool())
