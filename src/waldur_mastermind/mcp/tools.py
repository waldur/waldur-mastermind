"""Serves the chat tool registry over MCP, as the caller.

Everything here touches the database or thread-locals, so the server runs it on
the ORM pool through run_orm_async.
"""

import json
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import cast

from django.core.cache import cache
from django.core.serializers.json import DjangoJSONEncoder
from django.db import DatabaseError, connection, transaction
from django.utils import timezone
from mcp import types
from mcp.server.auth.provider import AccessToken

from waldur_core.core import middleware as core_middleware
from waldur_core.core import utils as core_utils
from waldur_core.core.authentication import set_user_context
from waldur_core.core.models import PersonalAccessToken, User
from waldur_core.logging import event_logger
from waldur_core.logging import middleware as logging_middleware
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.arguments import (
    argument_error,
    schema_error,
    shorten,
    without_nulls,
)
from waldur_mastermind.chat.tools.base import ToolDefinition
from waldur_mastermind.chat.tools.executor import INTERNAL_ERROR, ToolExecutor
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.chat.tools.tool_sets import get_tool_set_for_user
from waldur_mastermind.mcp import auth, oauth
from waldur_mastermind.mcp.utils import MCP_PATH

logger = logging.getLogger(__name__)

TOOL_ERROR = "An error occurred while executing the tool."
# The input guards' email pattern is quadratic and holds the GIL, so a long
# argument stalls every client: 0.06 s at this size, 7 s at 50,000 characters.
MAX_ARGUMENT_CHARS = 4000
# The caller sets it, so the audit record keeps only this much of it.
MAX_USER_AGENT_CHARS = 256

# An agent can call one tool hundreds of times for one task. The first call per
# credential, address and tool in this window gets a record, written before it
# runs, as every call used to; the window's later calls are covered by that
# record and counted on it, by outcome. So at most one row per credential,
# address and tool per window is written.
AUDIT_WINDOW = timedelta(minutes=10)


class Outcome:
    SUCCESS = "success"
    # The tool refused the arguments, such as a malformed UUID.
    VALIDATION_ERROR = "validation_error"
    # The tool ran and reported a failure, such as an object it didn't find.
    TOOL_ERROR = "tool_error"
    # The executor didn't run the tool: a permission or an input guard.
    REFUSED = "refused"
    # The tool raised, timed out, or broke its output schema.
    ERROR = "error"

    ALL = (SUCCESS, VALIDATION_ERROR, TOOL_ERROR, REFUSED, ERROR)
    DESCRIPTIONS = {
        SUCCESS: "It succeeded.",
        VALIDATION_ERROR: "The tool reported a validation error.",
        TOOL_ERROR: "The tool reported an error.",
        REFUSED: "It was refused.",
        ERROR: "It failed.",
    }


class InvalidToken(Exception):
    """The caller's token stopped being valid after it was verified."""


@dataclass(frozen=True)
class Caller:
    user: User
    # Named in the audit event: the PAT's name, or the OAuth client's.
    client: str
    pat: PersonalAccessToken | None = None
    oauth_client_id: str | None = None

    def allows(self, definition: ToolDefinition) -> bool:
        if self.pat:
            return definition.pat_allows(self.pat.scopes)
        # OAuth consent grants only read access, so OAuth callers get only
        # read-only tools.
        return definition.read_only


def load_caller(token: AccessToken) -> Caller:
    """Who the token acts for, unless it stopped being valid after it was verified.

    A call can wait for a pool thread, so this repeats the verifier's checks.
    """
    claims = token.claims or {}
    if "pat_uuid" in claims:
        try:
            pat = PersonalAccessToken.objects.select_related("user").get(
                uuid=claims["pat_uuid"],
                is_active=True,
                expires_at__gt=timezone.now(),
                user__is_active=True,
            )
        except PersonalAccessToken.DoesNotExist:
            raise InvalidToken from None
        if not core_utils.can_use_personal_access_tokens(pat.user):
            raise InvalidToken
        return Caller(user=pat.user, client=pat.name, pat=pat)

    oauth_token = auth.load_oauth_token(token.token)
    if oauth_token is None or oauth.missing_elevated_scope(
        oauth_token.user, oauth_token.scope.split()
    ):
        raise InvalidToken
    return Caller(
        user=oauth_token.user,
        client=oauth.get_client_name(oauth_token.application),
        oauth_client_id=oauth_token.application.client_id,
    )


def get_visible_definitions(caller: Caller) -> dict[str, ToolDefinition]:
    """The tools this caller may see and call, by name."""
    # A token is never the user's own sign-in, so it gets no HPC tools.
    permitted = set(get_tool_set_for_user(caller.user, delegated=True))
    return {
        name.value: definition
        for name, definition in tool_registry.definitions.items()
        if definition.mcp_exposed and name in permitted and caller.allows(definition)
    }


def tool_description(definition: ToolDefinition) -> str:
    """The description and usage instructions MCP clients get, as one text.

    The instructions go in the description, not in ``_meta``: every client
    hands the description to its model, most ignore ``_meta``.
    """
    description = definition.mcp_description
    if description is None:
        description = definition.description
    instructions = definition.mcp_usage_instructions
    if instructions is None:
        instructions = definition.usage_instructions
    if not instructions:
        return description
    return f"{description}\n\nUsage:\n{instructions}"


def to_mcp_tool(definition: ToolDefinition) -> types.Tool:
    return types.Tool(
        name=definition.name.value,
        description=tool_description(definition),
        input_schema=definition.inputSchema,
        output_schema=definition.output_schema,
        annotations=types.ToolAnnotations(read_only_hint=definition.read_only),
    )


def text_content(text: str) -> types.TextContent:
    return types.TextContent(type="text", text=text)


def error_result(message: str) -> types.CallToolResult:
    return types.CallToolResult(content=[text_content(message)], is_error=True)


def result_summary(result: dict) -> str:
    """The summary without what only the portal assistant can use."""
    return result.get("mcp_summary", result["summary"])


def to_call_result(result: dict, definition: ToolDefinition) -> types.CallToolResult:
    if result["type"] != "success":
        return error_result(result_summary(result))
    # Python's NaN and Infinity aren't JSON, so clients couldn't read them.
    encoded = json.dumps(result["data"], cls=DjangoJSONEncoder, allow_nan=False)
    data = json.loads(encoded)
    # Clients reject such a result without saying why, so it's caught here.
    # Every tool exposed over MCP declares one.
    output_schema = cast(dict, definition.output_schema)
    if error := schema_error(output_schema, data):
        # Where, not what: the value can be personal data.
        logger.error(
            "MCP tool %s broke its output schema at %s (%s).",
            definition.name.value,
            error.json_path,
            error.validator,
        )
        return error_result("The tool returned data in an unexpected format.")
    return types.CallToolResult(
        # Summaries say what was found, not what it is, and not every client
        # reads structuredContent. The spec asks for the JSON as text too.
        content=[text_content(result_summary(result)), text_content(encoded)],
        structured_content=data,
    )


@contextmanager
def caller_context(
    caller: Caller, client_ip: str | None, user_agent: str | None = None
):
    """Attribute everything done in this block to the caller.

    Both contexts are thread-locals and the pool's threads serve every user, so
    they must not outlive the call.
    """
    client_ip = core_utils.normalize_ip_address(client_ip)
    # As REST requests record them (CaptureEventContextMiddleware): actor
    # details, which only staff and support see on an event.
    request_context = {}
    if client_ip:
        request_context["ip_address"] = client_ip
    if user_agent:
        request_context["user_agent"] = user_agent[:MAX_USER_AGENT_CHARS]
    try:
        # Replaced, not merged: set_current_user adds to what it finds.
        logging_middleware.set_event_context(request_context)
        set_user_context(caller.user, skip_token_check=True)
        if caller.pat:
            logging_middleware.set_current_auth(caller.pat)
        yield
    finally:
        logging_middleware.reset_event_context()
        core_middleware.set_current_user(None)


@dataclass(frozen=True)
class AuditRecord:
    """The record covering a call: written for it (own), or an earlier one."""

    pk: int | None
    own: bool


def audit_key(caller: Caller, tool_name: str, client_ip: str | None) -> str:
    # The credential, not the token: an OAuth client's tokens rotate on refresh.
    # The address too, so that a call from another address is never hidden in
    # the record of the first: a stolen token leaves a record where it is used.
    # Not the User-Agent: the caller sets it at no cost, which would unbound the
    # records.
    if caller.pat:
        credential = f"pat:{caller.pat.pk}"
    else:
        credential = f"oauth:{caller.user.pk}:{caller.oauth_client_id}"
    return f"mcp_audit:{credential}:{client_ip or '-'}:{tool_name}"


def covering_record(key: str) -> int | None:
    """The record of this window, if it exists.

    Only a record that is there covers a call: the key can outlive its record
    when the call that wrote it rolled back, and a cache fault must not let a
    call go unrecorded. Anything else gets a record of its own.
    """
    pk = cache.get(key)
    if pk is None:
        return None
    exists = Event.objects.filter(pk=pk, event_type=EventType.MCP_TOOL_CALLED).exists()
    return pk if exists else None


def emit_tool_called(
    caller: Caller, tool_name: str, client_ip: str | None = None
) -> AuditRecord:
    """Record the call before it runs, unless this window's record covers it."""
    key = audit_key(caller, tool_name, client_ip)
    if (pk := covering_record(key)) is not None:
        return AuditRecord(pk=pk, own=False)
    event_context = {
        "user": caller.user,
        "client": caller.client,
        "tool_name": tool_name,
        "server": MCP_PATH,
    }
    if caller.oauth_client_id:
        event_context["oauth_client_id"] = caller.oauth_client_id
    # Arguments stay out: they can hold personal data, and events are kept.
    event = event_logger.emit(
        "User {user_username} called MCP tool {tool_name} with {client}.",
        event_type=EventType.MCP_TOOL_CALLED,
        event_context=event_context,
        scopes=[caller.user],
    )
    if event is None:
        return AuditRecord(pk=None, own=False)
    cache.set(key, event.pk, timeout=AUDIT_WINDOW.total_seconds())
    return AuditRecord(pk=event.pk, own=True)


LATER_SUCCESS = "Later calls succeeded."

# SQL, so that concurrent calls of one window can't overwrite each other's
# counts, as a read-modify-write of the row could.
SET_OUTCOME_SQL = (
    "UPDATE {table} SET "
    "context = jsonb_set(context, '{{outcome}}', to_jsonb(%s::text)), "
    "message = message || ' ' || %s "
    "WHERE id = %s"
)
# A record whose own call failed says so once later calls of its window read
# data, so that it doesn't read as if nothing was read.
COUNT_CALL_SQL = (
    "UPDATE {table} SET "
    "message = CASE WHEN %s = 'success' "
    "AND context->>'outcome' IS DISTINCT FROM 'success' "
    "AND NOT context ? 'repeated_success' "
    "THEN message || ' ' || %s ELSE message END, "
    "context = jsonb_set("
    "context, %s::text[], to_jsonb(COALESCE((context->>%s)::int, 0) + 1)) "
    "WHERE id = %s"
)


def record_outcome(record: AuditRecord, outcome: str) -> None:
    """Give the call's own record its outcome, or count it on the window's."""
    if record.pk is None:
        return
    table = Event._meta.db_table
    with connection.cursor() as cursor:
        if record.own:
            cursor.execute(
                SET_OUTCOME_SQL.format(table=table),
                [outcome, Outcome.DESCRIPTIONS[outcome], record.pk],
            )
        else:
            field = f"repeated_{outcome}"
            cursor.execute(
                COUNT_CALL_SQL.format(table=table),
                [outcome, LATER_SUCCESS, [field], field, record.pk],
            )


def outcome_of(result: dict, call_result: types.CallToolResult) -> str:
    if result.get("type") == "success":
        # A result that broke its output schema reaches the client as an error.
        return Outcome.ERROR if call_result.is_error else Outcome.SUCCESS
    if result.get("type") == "validation_error":
        return Outcome.VALIDATION_ERROR
    if "error" not in result:
        return Outcome.TOOL_ERROR
    if result["error"] == INTERNAL_ERROR:
        return Outcome.ERROR
    return Outcome.REFUSED


def list_tools(token: AccessToken) -> list[types.Tool]:
    return [
        to_mcp_tool(definition)
        for definition in get_visible_definitions(load_caller(token)).values()
    ]


def call_tool(
    token: AccessToken,
    name: str,
    arguments: dict,
    client_ip: str | None,
    user_agent: str | None = None,
) -> types.CallToolResult:
    caller = load_caller(token)
    # The same answer as for a name that doesn't exist, so that callers can't
    # learn about tools outside their set.
    definition = get_visible_definitions(caller).get(name)
    if definition is None:
        return error_result(f"Unknown tool: {shorten(name)!r}")
    arguments = without_nulls(arguments)
    # Here as well as in the executor, so that refused arguments leave no audit
    # record, and so that the size limit applies.
    if error := argument_error(definition, arguments, MAX_ARGUMENT_CHARS):
        return error_result(error)
    with caller_context(caller, client_ip, user_agent):
        # Before the tool, so that nothing is read without a record of it.
        record = emit_tool_called(
            caller, name, core_utils.normalize_ip_address(client_ip)
        )
        # A savepoint, so a statement timeout undoes the tool but not the audit
        # record. The executor logs and swallows the query's error, so Django
        # finds the savepoint unreleasable, rolls it back and raises.
        try:
            with transaction.atomic():
                access = AccessContext(caller.user, client_ip, caller.pat)
                result = ToolExecutor(access, delegated=True).execute_tool(
                    name, arguments
                )
        except DatabaseError:
            logger.warning("MCP tool %s was rolled back.", name)
            record_outcome(record, Outcome.ERROR)
            return error_result(TOOL_ERROR)
        call_result = to_call_result(result, definition)
        record_outcome(record, outcome_of(result, call_result))
        return call_result
