"""AI Assistant tool: everything waiting on the caller, across their roles.

One list in place of the pages a manager otherwise visits in turn. Each kind
of item is read through the rule the portal already applies to it, so the
list never offers what the matching page would not:

- orders to approve as the consumer or the provider -- the pending
  confirmations drawer's ``can_approve_as_consumer`` / ``can_approve_as_provider``
  filters, over the orders the caller sees;
- join requests -- ``get_manageable_permission_requests``, which the approve
  action gates on;
- proposal workflow work -- ``proposal.my_tasks.tasks_of``, the caller's task
  list across calls;
- expiring roles -- roles nearing their end on organizations and projects where
  the caller may change a role, as ``update_user`` checks it;
- overdue invoices -- the dashboard feed's overdue invoice predicate.

Only what waits on the caller through their own roles is listed, for staff and
support too: the drawer's staff bypass of the order rules is not work waiting
for them. A personal access token keeps to its limits for every kind: a kind
whose permissions the token lacks is left out (``_TOKEN_PERMISSIONS``) and named
in ``omitted_kinds``, as is every kind for a token bound to particular objects.
Network rules follow REST: orders are those the REST order list shows the
caller's address, and the other kinds keep to the organizations' portal network
restriction.
"""

import datetime
from typing import cast

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.utils import timezone

from waldur_core.core import features
from waldur_core.core.permissions import has_staff_access
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import get_create_permission, get_valid_models
from waldur_core.structure.managers import (
    get_connected_customers_by_permission,
    get_connected_projects_by_permission,
)
from waldur_core.structure.models import Customer, Project
from waldur_core.users.models import PermissionRequest
from waldur_core.users.utils import get_manageable_permission_requests
from waldur_mastermind.chat.enums import PendingActionKinds, UncheckedReasons
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.helpers import (
    accessible_orders,
    iso_or_none,
    unknown_arguments,
)
from waldur_mastermind.chat.tools.base import (
    MAX_LIST_RESULTS,
    BaseTool,
    ToolDefinition,
)
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.output_schemas import (
    INTEGER,
    STRING,
    TRUNCATION,
    array,
    nullable,
    obj,
)
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.invoices.models import Invoice
from waldur_mastermind.invoices.user_actions import filter_overdue_invoices
from waldur_mastermind.marketplace.enums import OrderTypes
from waldur_mastermind.marketplace.orders.filters import (
    filter_orders_awaiting_consumer_approval,
    filter_orders_awaiting_provider_approval,
)
from waldur_mastermind.proposal import my_tasks
from waldur_mastermind.proposal.models import Call, Proposal

# The drawer leaves out an order section where these are on for the user.
_CONCEALED_BY: dict[str, str] = {
    PendingActionKinds.CONSUMER_ORDER: "marketplace.conceal_pending_consumer_orders",
    PendingActionKinds.PROVIDER_ORDER: "marketplace.conceal_pending_provider_orders",
}

# The permissions a token must carry for each kind, as REST asks them of the
# action the item waits for. A kind with several is checked for those the token
# carries: a join request is reviewed with the create permission of the
# invitation's scope, and an expiring role changed with the update permission of
# its organization or project.
_TOKEN_PERMISSIONS: dict[str, list[PermissionEnum] | None] = {
    PendingActionKinds.CONSUMER_ORDER: [PermissionEnum.APPROVE_ORDER],
    PendingActionKinds.PROVIDER_ORDER: [PermissionEnum.APPROVE_ORDER],
    # Those of the scope types the caller holds roles on (_join_request_permissions).
    PendingActionKinds.JOIN_REQUEST: None,
    PendingActionKinds.PROPOSAL_TASK: [PermissionEnum.LIST_PROPOSALS],
    PendingActionKinds.EXPIRING_ROLE: [
        PermissionEnum.UPDATE_CUSTOMER_PERMISSION,
        PermissionEnum.UPDATE_PROJECT_PERMISSION,
    ],
    PendingActionKinds.OVERDUE_INVOICE: [PermissionEnum.LIST_INVOICES],
}

DEFAULT_EXPIRING_WITHIN_DAYS = 30
MAX_EXPIRING_WITHIN_DAYS = 365

_TYPE_LABELS = dict(OrderTypes.choices)


ITEM_SCHEMA = obj(
    {
        "kind": STRING,
        "uuid": STRING,
        "summary": STRING,
        "organization_name": STRING,
        "organization_uuid": nullable(STRING),
        "project_name": STRING,
        "project_uuid": nullable(STRING),
        "person_name": STRING,
        "role_name": STRING,
        "offering_name": STRING,
        "resource_name": STRING,
        "proposal_name": STRING,
        "proposal_uuid": nullable(STRING),
        "call_name": STRING,
        "detail": STRING,
        "since": nullable(STRING),
        "due": nullable(STRING),
    }
)

OUTPUT_SCHEMA = obj(
    {
        "items": array(ITEM_SCHEMA),
        "counts": obj({kind: INTEGER for kind in PendingActionKinds.values}),
        "omitted_kinds": array(obj({"kind": STRING, "reason": STRING})),
        "total": INTEGER,
        "expiring_within_days": INTEGER,
        **TRUNCATION,
    }
)


def _item(
    kind, uuid, summary, customer=None, project=None, since=None, due=None, **names
) -> dict:
    """One row. ``summary`` is a fixed template; whatever users name
    (people, offerings, proposals) goes in its own field of ``names``."""
    return {
        "kind": kind,
        "uuid": uuid or "",
        "summary": summary,
        "organization_name": customer.name if customer else "",
        "organization_uuid": customer.uuid.hex if customer else None,
        "project_name": project.name if project else "",
        "project_uuid": project.uuid.hex if project else None,
        "person_name": names.get("person_name") or "",
        "role_name": names.get("role_name") or "",
        "offering_name": names.get("offering_name") or "",
        "resource_name": names.get("resource_name") or "",
        "proposal_name": names.get("proposal_name") or "",
        "proposal_uuid": names.get("proposal_uuid"),
        "call_name": names.get("call_name") or "",
        "detail": names.get("detail") or "",
        "since": iso_or_none(since),
        "due": iso_or_none(due),
        # Dropped before the result is returned.
        "_sort": _sort_key(_as_datetime(due), _as_datetime(since)),
    }


def _as_datetime(value):
    """A date as the start of its day, so items sort on one timeline."""
    if value is None or isinstance(value, datetime.datetime):
        return value
    return timezone.make_aware(datetime.datetime.combine(value, datetime.time.min))


def _orders(access: AccessContext, kind: str):
    # The orders REST lists to the caller, network rules included: an order is
    # hidden with its resource (filter_orders_by_resource_visibility).
    base = accessible_orders(access)
    if kind == PendingActionKinds.CONSUMER_ORDER:
        qs = filter_orders_awaiting_consumer_approval(
            base, access.user, staff_sees_all=False
        )
        side = "consumer"
    else:
        qs = filter_orders_awaiting_provider_approval(
            base, access.user, staff_sees_all=False
        )
        side = "provider"
    count = qs.count()
    rows = (
        qs.select_related(
            "offering", "resource", "project", "project__customer", "created_by"
        )
        # The longest waiting first.
        .order_by("created", "id")[:MAX_LIST_RESULTS]
    )
    items = [
        _item(
            kind,
            order.uuid.hex,
            f"Approve a {_TYPE_LABELS.get(order.type, order.type)} order as "
            f"the {side}.",
            customer=order.project.customer,
            project=order.project,
            since=order.created,
            person_name=order.created_by.full_name if order.created_by_id else "",
            offering_name=order.offering.name,
            resource_name=order.resource.name,
        )
        for order in rows
    ]
    return count, items


def _join_requests(access: AccessContext):
    requests = get_manageable_permission_requests(access.request)
    reachable = set(
        access.within_networks(
            PermissionRequest.objects.filter(id__in=[r.id for r in requests])
        ).values_list("id", flat=True)
    )
    requests = [r for r in requests if r.id in reachable]
    requests.sort(key=lambda r: (r.created, r.id))
    items = []
    for permission_request in requests[:MAX_LIST_RESULTS]:
        invitation = permission_request.invitation
        scope = invitation.scope
        if invitation.auto_create_project:
            role = invitation.project_role or invitation.role
            summary = "Review a request to join a new project of the organization."
        elif isinstance(scope, Project):
            role = invitation.role
            summary = "Review a request to join the project."
        else:
            role = invitation.role
            summary = "Review a request to join the organization."
        items.append(
            _item(
                PendingActionKinds.JOIN_REQUEST,
                permission_request.uuid.hex,
                summary,
                customer=invitation.customer,
                project=scope if isinstance(scope, Project) else None,
                since=permission_request.created,
                person_name=permission_request.created_by.full_name,
                role_name=(role.description or role.name) if role else "",
            )
        )
    return len(requests), items


def _proposal_tasks(access: AccessContext):
    tasks = my_tasks.tasks_of(access.user)
    # The task list answers by roles alone; the portal network restriction of
    # the organization managing the call still applies to the caller's
    # address. A task's call is its own or its proposal's. As in
    # filter_queryset_by_user_ip, a row tied to no organization -- a task on no
    # call -- has no restriction to keep to.
    call_of_proposal = dict(
        Proposal.objects.filter(
            id__in={t.proposal.id for t in tasks if t.proposal is not None}
        ).values_list("id", "round__call_id")
    )

    def call_id(task):
        if task.call is not None:
            return task.call.id
        if task.proposal is not None:
            return call_of_proposal.get(task.proposal.id)
        return None

    reachable = set(
        access.within_networks(
            Call.objects.filter(id__in={call_id(t) for t in tasks} - {None})
        ).values_list("id", flat=True)
    )
    tasks = [t for t in tasks if call_id(t) is None or call_id(t) in reachable]
    items = []
    for task in tasks[:MAX_LIST_RESULTS]:
        proposal = task.proposal
        items.append(
            _item(
                PendingActionKinds.PROPOSAL_TASK,
                # The task's own key: one proposal can hold several tasks.
                task.key,
                task.needed_label + ".",
                due=task.due_at,
                proposal_name=proposal.name if proposal is not None else "",
                proposal_uuid=proposal.uuid.hex if proposal is not None else None,
                call_name=task.call.name if task.call is not None else "",
                offering_name=task.offering.name if task.offering is not None else "",
                detail=task.detail,
            )
        )
    return len(tasks), items


def _expiring_roles(access: AccessContext, days: int):
    """Active roles ending within ``days`` on scopes where the caller may
    change a role: an organization with its update permission, a project with
    the project's update permission on the project or its organization.

    A token without one of those permissions gets no roles of that scope, and
    the scopes are those the caller reaches from their address."""
    user = access.user
    now = timezone.now()
    customer_ct = ContentType.objects.get_for_model(Customer)
    project_ct = ContentType.objects.get_for_model(Project)
    customer_ids = Customer.objects.none().values("id")
    if access.holds_token_permission(PermissionEnum.UPDATE_CUSTOMER_PERMISSION):
        customer_ids = access.scope(
            Customer.objects.filter(
                id__in=get_connected_customers_by_permission(
                    user, PermissionEnum.UPDATE_CUSTOMER_PERMISSION
                )
            )
        ).values("id")
    project_ids = Project.objects.none().values("id")
    if access.holds_token_permission(PermissionEnum.UPDATE_PROJECT_PERMISSION):
        project_ids = access.scope(
            Project.available_objects.filter(
                Q(
                    customer__in=get_connected_customers_by_permission(
                        user, PermissionEnum.UPDATE_PROJECT_PERMISSION
                    )
                )
                | Q(
                    id__in=get_connected_projects_by_permission(
                        user, PermissionEnum.UPDATE_PROJECT_PERMISSION
                    )
                )
            )
        ).values("id")
    roles = UserRole.objects.filter(
        Q(content_type=customer_ct, object_id__in=customer_ids)
        | Q(content_type=project_ct, object_id__in=project_ids),
        is_active=True,
        expiration_time__gte=now,
        expiration_time__lte=now + datetime.timedelta(days=days),
    )
    count = roles.count()
    rows = list(
        roles.select_related("user", "role").order_by("expiration_time", "id")[
            :MAX_LIST_RESULTS
        ]
    )
    customers = Customer.objects.in_bulk(
        [r.object_id for r in rows if r.content_type_id == customer_ct.id]
    )
    projects = Project.available_objects.select_related("customer").in_bulk(
        [r.object_id for r in rows if r.content_type_id == project_ct.id]
    )
    items = []
    for role in rows:
        if role.content_type_id == customer_ct.id:
            customer, project = customers.get(role.object_id), None
            summary = "A role in the organization ends on {date}."
        else:
            project = projects.get(role.object_id)
            customer = project.customer if project else None
            summary = "A role in the project ends on {date}."
        items.append(
            _item(
                PendingActionKinds.EXPIRING_ROLE,
                role.uuid.hex,
                summary.format(date=role.expiration_time.date().isoformat()),
                customer=customer,
                project=project,
                due=role.expiration_time,
                person_name=role.user.full_name or role.user.username,
                role_name=role.role.description or role.role.name,
            )
        )
    return count, items


def _overdue_invoices(access: AccessContext):
    qs = filter_overdue_invoices(access.scope(Invoice.objects.all()), access.user)
    count = qs.count()
    items = [
        _item(
            PendingActionKinds.OVERDUE_INVOICE,
            invoice.uuid.hex,
            f"Invoice {invoice.number} for {invoice.year}-{invoice.month:02d} "
            f"is past its due date {invoice.due_date.isoformat()}.",
            customer=invoice.customer,
            since=invoice.invoice_date,
            due=invoice.due_date,
        )
        for invoice in qs[:MAX_LIST_RESULTS]
    ]
    return count, items


_FAR = datetime.datetime.max.replace(tzinfo=datetime.UTC)


def _sort_key(due, since):
    """The soonest due first, then the longest waiting."""
    return (due is None, due or _FAR, since is None, since or _FAR)


def _most_pressing(items: list[dict]) -> list[dict]:
    """The ``MAX_LIST_RESULTS`` most pressing rows, with at least one of each
    kind present: orders and join requests have no deadline, so on the
    timeline alone a list full of dated rows would push them out."""
    items = sorted(items, key=lambda item: item["_sort"])
    first_of_kind = {}
    for index, item in enumerate(items):
        first_of_kind.setdefault(item["kind"], index)
    reserved = set(first_of_kind.values())
    room = MAX_LIST_RESULTS - len(reserved)
    rest = [i for i in range(len(items)) if i not in reserved][: max(room, 0)]
    return [items[i] for i in sorted(reserved | set(rest))]


def _join_request_permissions(user) -> list:
    """The permissions the caller could review a join request with: the
    create permission of each type of scope they hold a role on, as
    ``get_manageable_permission_requests`` asks it of an invitation's scope.
    An organization role also reviews requests for a new project in it, with
    the project create permission."""
    models = {model._meta.model_name: model for model in get_valid_models()}
    held_types = set(
        UserRole.objects.filter(user=user, is_active=True)
        .values_list("content_type__model", flat=True)
        .distinct()
    )
    if "customer" in held_types:
        held_types.add("project")
    permissions = {
        get_create_permission(models[name]) for name in held_types if name in models
    }
    return sorted(permissions - {None}, key=lambda p: p.value)


def _omission(access: AccessContext, kind: str) -> str | None:
    """Why ``kind`` is not checked, or checked only in part; None when it is
    checked in full."""
    if kind in _CONCEALED_BY and features.is_enabled(_CONCEALED_BY[kind], access.user):
        return UncheckedReasons.CONCEALED
    if access.pat is None:
        return None
    # REST narrows a bound token to its bindings object by object. The rules
    # here ask for the caller's scopes all at once, so they cannot keep to a
    # binding, and leave the kinds out rather than reach past it.
    if access.token_is_bound:
        return UncheckedReasons.TOKEN_BOUND
    if kind == PendingActionKinds.JOIN_REQUEST:
        # A staff token reviews any request before a create permission is
        # asked (can_manage_permission_request), as on REST.
        if has_staff_access(access.request):
            return None
        needed = _join_request_permissions(access.user)
        if not needed:
            return None
    else:
        # None only for join requests, handled above.
        needed = cast("list[PermissionEnum]", _TOKEN_PERMISSIONS[kind])
    held = [p for p in needed if access.holds_token_permission(p)]
    if not held:
        return UncheckedReasons.TOKEN_PERMISSION
    if len(held) < len(needed):
        return UncheckedReasons.TOKEN_PERMISSION_PARTIAL
    return None


def _kind_label(kind: str) -> str:
    return kind.replace("_", " ")


class ListMyPendingActionsTool(BaseTool):
    """Return what is waiting on the caller, the soonest due first."""

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=ToolName.LIST_MY_PENDING_ACTIONS,
            category=ToolCategory.ACCOUNT,
            description=(
                "List everything waiting on the current user across their "
                "roles: orders to approve as consumer or provider, join "
                "requests to review, proposal workflow tasks, team roles "
                "about to expire and overdue invoices. Each item has a "
                "one-line summary and the names it concerns in their own "
                "fields; counts per kind are exact."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "kinds": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": list(PendingActionKinds.values),
                        },
                        "description": "Only these kinds of items. Default: all.",
                    },
                    "expiring_within_days": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": MAX_EXPIRING_WITHIN_DAYS,
                        "description": (
                            "How far ahead a role's end counts as expiring. "
                            f"Default {DEFAULT_EXPIRING_WITHIN_DAYS}."
                        ),
                    },
                },
                "required": [],
            },
            mcp_exposed=True,
            read_only=True,
            output_schema=OUTPUT_SCHEMA,
            usage_instructions=(
                "Use for 'what is waiting on me', 'what do I need to approve', "
                "'anything pending for me', 'my inbox'. Pass kinds to narrow "
                "('which orders do I need to approve' -> consumer_order and "
                "provider_order). Report the counts per kind, then the items: "
                "the summary says what to do, and person_name, offering_name, "
                "resource_name, proposal_name and the other name fields say "
                "what it concerns. A proposal_task's uuid is the task's key; "
                "its proposal is proposal_uuid. For one order's details use "
                "get_order. Requests to change a remote project and invoice "
                "payment confirmations are not listed. omitted_kinds names the "
                "kinds that were not checked, or only in part, and why: never "
                "report those as empty. Only when omitted_kinds is empty does a "
                "zero total mean nothing is waiting on the user; say so then, "
                "without inventing reasons."
            ),
        )

    def execute(self, access: AccessContext, arguments: dict) -> dict:
        error = unknown_arguments(arguments, self.definition)
        if error:
            return {"type": "validation_error", "summary": error}

        kinds = arguments.get("kinds")
        if kinds is None:
            kinds = list(PendingActionKinds.values)
        if not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds):
            return {
                "type": "validation_error",
                "summary": "kinds must be a list of strings.",
            }
        unknown = [k for k in kinds if k not in PendingActionKinds.values]
        if unknown:
            return {
                "type": "validation_error",
                "summary": (
                    f"Unknown kind: {', '.join(unknown)}. Valid kinds: "
                    f"{', '.join(PendingActionKinds.values)}."
                ),
            }

        days = arguments.get("expiring_within_days")
        if days is None:
            days = DEFAULT_EXPIRING_WITHIN_DAYS
        if (
            isinstance(days, bool)
            or not isinstance(days, int)
            or not 1 <= days <= MAX_EXPIRING_WITHIN_DAYS
        ):
            return {
                "type": "validation_error",
                "summary": (
                    "expiring_within_days must be a whole number from 1 to "
                    f"{MAX_EXPIRING_WITHIN_DAYS}."
                ),
            }

        counts = dict.fromkeys(PendingActionKinds.values, 0)
        omitted = []
        items = []
        for kind in PendingActionKinds.values:
            if kind not in kinds:
                continue
            reason = _omission(access, kind)
            if reason:
                omitted.append({"kind": kind, "reason": reason})
                if reason != UncheckedReasons.TOKEN_PERMISSION_PARTIAL:
                    continue
            if kind in (
                PendingActionKinds.CONSUMER_ORDER,
                PendingActionKinds.PROVIDER_ORDER,
            ):
                count, kind_items = _orders(access, kind)
            elif kind == PendingActionKinds.JOIN_REQUEST:
                count, kind_items = _join_requests(access)
            elif kind == PendingActionKinds.PROPOSAL_TASK:
                count, kind_items = _proposal_tasks(access)
            elif kind == PendingActionKinds.EXPIRING_ROLE:
                count, kind_items = _expiring_roles(access, days)
            else:
                count, kind_items = _overdue_invoices(access)
            counts[kind] = count
            items.extend(kind_items)

        items = _most_pressing(items)
        for item in items:
            del item["_sort"]

        total = sum(counts.values())
        truncated = total > len(items)
        if total:
            parts = [
                f"{counts[k]} {_kind_label(k)}"
                for k in PendingActionKinds.values
                if counts[k]
            ]
            summary = f"{total} item{'s' if total != 1 else ''} waiting on you: "
            summary += ", ".join(parts) + "."
            if truncated:
                summary += (
                    f" Showing the {len(items)} most pressing, at least one of "
                    "each kind; narrow with kinds to see more of one kind."
                )
        elif omitted:
            summary = "Nothing is waiting on you in the kinds checked."
        else:
            summary = "Nothing is waiting on you."
        if omitted:
            summary += (
                " Not checked in full: "
                + "; ".join(
                    f"{_kind_label(o['kind'])} ({UncheckedReasons(o['reason']).label})"
                    for o in omitted
                )
                + "."
            )

        return {
            "type": "success",
            "data": {
                "items": items,
                "counts": counts,
                "omitted_kinds": omitted,
                "total": total,
                "expiring_within_days": days,
                "_total_count": total,
                "_truncated": truncated,
            },
            "summary": summary,
        }


tool_registry.register(ListMyPendingActionsTool())
