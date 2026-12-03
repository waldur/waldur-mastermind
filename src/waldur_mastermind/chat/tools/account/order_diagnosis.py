"""What explain_order_failure and diagnose_resource share: the step an order
is at, who has to act on it, how long it has waited, and how the rest of its
offering is doing.

Who sees what follows REST. ``error_traceback`` goes to staff and support
only, as ``OrderDetailsSerializer`` and ``ResourceSerializer`` drop it for
everyone else. Approver names go to staff, support and those REST lets list
the approving organization's team; others get the role names and a count.
Other orders on the offering are counted for everyone, but listed only from
the orders the caller may list; when fewer than MIN_UNRELATED_ORGANIZATIONS
organizations unknown to the caller order from the offering, the counts that
include other organizations' orders go only to staff, support and the
offering's admins.
"""

from __future__ import annotations

import datetime

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.utils import timezone

from waldur_core.core.models import User
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import Role, UserRole
from waldur_core.permissions.utils import (
    get_users_with_permission,
    has_permission_on_any_source,
)
from waldur_core.permissions.views import _user_can_view_scope_team
from waldur_core.structure.models import Customer, Project
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.helpers import (
    accessible_orders,
    iso_or_none,
)
from waldur_mastermind.chat.tools.output_schemas import (
    BOOLEAN,
    INTEGER,
    REF,
    STRING,
    array,
    nullable,
    obj,
)
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog.permissions import OFFERING_ADMIN_SOURCES
from waldur_mastermind.marketplace.enums import OfferingStates, OrderStates
from waldur_mastermind.marketplace.orders import models as orders_models

# How far back the offering's other orders are looked at.
HEALTH_WINDOW_DAYS = 7
# An order executing longer than this counts as stuck. The same hour after
# which reset_stuck_updating_resources gives up on an updating resource.
STUCK_AFTER = datetime.timedelta(hours=1)
MAX_SAMPLES = 5
# Below this many organizations with orders on the offering in the window,
# besides the order's own and those the caller holds a role in, a count of
# other organizations' orders can point at one of them.
MIN_UNRELATED_ORGANIZATIONS = 2
# Tracebacks go into the model's context: their tail, where the exception is.
MAX_TRACEBACK_CHARS = 2000
MAX_APPROVER_NAMES = 10

ORDER_STATE_NAMES = dict(OrderStates.CHOICES)
OFFERING_STATE_NAMES = dict(OfferingStates.CHOICES)

DIAGNOSES = [
    "awaiting_consumer_approval",
    "awaiting_provider_approval",
    "awaiting_date",
    "in_progress",
    "provider_side_likely",
    "isolated_failure",
    # Too few organizations use the offering to compare without pointing at
    # one of them, and the offering itself is active.
    "undetermined",
    "not_failed",
]

# The counts that include other organizations' orders.
CROSS_ORGANIZATION_COUNTS = (
    "other_organization_failures",
    "other_orders",
    "erred",
    "stuck_executing",
    "same_error",
    "other_organizations_affected",
)

PERSON = obj({"uuid": STRING, "full_name": STRING})

WAITING_SCHEMA = obj(
    {
        "since": nullable(STRING),
        "since_field": STRING,
        "seconds": nullable(INTEGER),
        "stuck": BOOLEAN,
    }
)

WAITING_ON_SCHEMA = nullable(
    obj(
        {
            "party": {"type": "string", "enum": ["consumer", "provider", "date"]},
            "organization": nullable(REF),
            "roles": array(STRING),
            # Holders on the organization's own scopes. Holders of a
            # platform-wide grant are never named, and counted only for staff
            # and support: no REST endpoint tells others how many there are.
            "approver_count": INTEGER,
            "platform_approver_count": nullable(INTEGER),
            "approvers": nullable(array(PERSON)),
            "date": nullable(STRING),
        }
    )
)

OFFERING_HEALTH_SCHEMA = obj(
    {
        "window_days": INTEGER,
        "other_orders": nullable(INTEGER),
        "erred": nullable(INTEGER),
        "stuck_executing": nullable(INTEGER),
        "same_error": nullable(INTEGER),
        "other_organization_failures": nullable(INTEGER),
        "other_organizations_affected": nullable(INTEGER),
        # Why the counts above are null, when they are.
        "counts_withheld_reason": nullable(STRING),
        "own_organization_failures": INTEGER,
        "samples": array(
            obj(
                {
                    "uuid": STRING,
                    "state": STRING,
                    "error_message": STRING,
                    "created": nullable(STRING),
                }
            )
        ),
    }
)

OFFERING_SCHEMA = obj({"uuid": STRING, "name": STRING, "state": STRING})


def sees_tracebacks(access: AccessContext) -> bool:
    """Whether REST shows ``error_traceback`` to the caller."""
    user = access.user
    return bool(
        user is not None
        and user.is_authenticated
        and (user.is_staff or getattr(user, "is_support", False))
    )


def traceback_for(access: AccessContext, instance) -> tuple[str | None, bool]:
    """The instance's traceback and whether it was cut, or None when REST
    hides it from the caller.

    Only the last MAX_TRACEBACK_CHARS: a Python traceback ends with the
    exception and the frame that raised it, which is what explains a failure,
    while its head is the caller chain. A whole one can run to tens of
    kilobytes in the model's context.
    """
    if not sees_tracebacks(access):
        return None, False
    traceback = instance.error_traceback or ""
    if len(traceback) <= MAX_TRACEBACK_CHARS:
        return traceback, False
    return traceback[-MAX_TRACEBACK_CHARS:], True


def offering_ref(offering) -> dict:
    return {
        "uuid": str(offering.uuid),
        "name": offering.name,
        "state": OFFERING_STATE_NAMES.get(offering.state, str(offering.state)),
    }


def _step_start(order) -> tuple[datetime.datetime | None, str]:
    """When the order entered its current state, and the field that says so.

    Orders keep no state history, so this reads the latest timestamp the step
    must come after.
    """
    state = order.state
    candidates: list[str]
    if state == OrderStates.PENDING_CONSUMER:
        candidates = ["created"]
    elif state in (OrderStates.PENDING_PROVIDER, OrderStates.PENDING_PROJECT):
        candidates = ["consumer_reviewed_at", "created"]
    elif state == OrderStates.PENDING_START_DATE:
        candidates = ["provider_reviewed_at", "consumer_reviewed_at", "created"]
    elif state == OrderStates.EXECUTING:
        # An order can reach executing long after its last review: on its
        # start date, or on a retry. The last change to it is the latest
        # point it can have started executing, so the wait is not overstated.
        candidates = ["modified", "created"]
    elif state == OrderStates.ERRED:
        candidates = ["error_updated_at", "modified"]
    else:
        candidates = ["completed_at", "modified"]
    for name in candidates:
        value = getattr(order, name)
        if value:
            return value, name
    return None, candidates[-1]


def waiting(order, now=None) -> dict:
    """How long the order has been in its current state."""
    now = now or timezone.now()
    since, field = _step_start(order)
    seconds = int((now - since).total_seconds()) if since else None
    stuck = bool(
        order.state == OrderStates.EXECUTING
        and seconds is not None
        and seconds > STUCK_AFTER.total_seconds()
    )
    return {
        "since": iso_or_none(since),
        "since_field": field,
        "seconds": seconds,
        "stuck": stuck,
    }


def humanize_seconds(seconds: int | None) -> str:
    if seconds is None:
        return "an unknown time"
    if seconds < 3600:
        return f"{max(seconds // 60, 1)} min"
    if seconds < 2 * 86400:
        return f"{seconds // 3600} h"
    return f"{seconds // 86400} days"


def _role_names(scopes, permission) -> list[str]:
    """Names of the active roles on the scopes' models that carry
    ``permission``."""
    content_types = {ContentType.objects.get_for_model(scope) for scope in scopes}
    return sorted(
        set(
            Role.objects.filter(
                is_active=True,
                content_type__in=content_types,
                permissions__permission=permission,
            ).values_list("name", flat=True)
        )
    )


def _scope_q(scopes) -> Q:
    q = Q(pk__in=[])
    for scope in scopes:
        q |= Q(
            content_type=ContentType.objects.get_for_model(scope),
            object_id=scope.pk,
        )
    return q


def _sees_team(access: AccessContext, organization) -> bool:
    """Whether REST lets the caller list the organization's team.

    ``list_users`` looks the organization up first, which hides one that
    limits portal access to networks the caller is outside of, then checks
    the team permission.
    """
    if sees_tracebacks(access):
        return True
    if not access.scope(Customer.objects.filter(pk=organization.pk)).exists():
        return False
    return _user_can_view_scope_team(access.user, organization)


def _approvers_block(access, party, organization, scopes) -> dict:
    """Who may approve: holders of the approval permission on the
    organization's own scopes, named only to those REST shows the
    organization's team, and, for staff and support, a count of those holding
    it platform-wide."""
    scoped_ids = (
        UserRole.objects.filter(
            _scope_q(scopes),
            is_active=True,
            role__permissions__permission=PermissionEnum.APPROVE_ORDER.value,
        )
        .values_list("user_id", flat=True)
        .distinct()
    )
    scoped = User.objects.filter(id__in=scoped_ids, is_active=True).order_by(
        "first_name", "last_name", "id"
    )
    everyone = User.objects.none()
    for scope in scopes:
        everyone |= get_users_with_permission(scope, PermissionEnum.APPROVE_ORDER)
    platform = (
        everyone.filter(is_active=True).exclude(id__in=scoped_ids).distinct().count()
        if sees_tracebacks(access)
        else None
    )
    named = organization is not None and _sees_team(access, organization)
    return {
        "party": party,
        "organization": (
            {"uuid": str(organization.uuid), "name": organization.name}
            if organization is not None
            else None
        ),
        "roles": _role_names(scopes, PermissionEnum.APPROVE_ORDER),
        "approver_count": scoped.count(),
        "platform_approver_count": platform,
        "approvers": (
            [
                {"uuid": str(u.uuid), "full_name": u.full_name}
                for u in scoped[:MAX_APPROVER_NAMES]
            ]
            if named
            else None
        ),
        "date": None,
    }


def waiting_on(access: AccessContext, order) -> dict | None:
    """Who or what the order is waiting for, or None when nobody."""
    state = order.state
    if state == OrderStates.PENDING_CONSUMER:
        customer = order.project.customer
        return _approvers_block(access, "consumer", customer, [customer, order.project])
    if state == OrderStates.PENDING_PROVIDER:
        provider = order.offering.customer
        scopes = [order.offering]
        if provider is not None:
            scopes.insert(0, provider)
            service_provider = catalog_models.ServiceProvider.objects.filter(
                customer=provider
            ).first()
            if service_provider:
                scopes.append(service_provider)
        return _approvers_block(access, "provider", provider, scopes)
    if state == OrderStates.PENDING_PROJECT:
        return _date_block(order.project.start_date)
    if state == OrderStates.PENDING_START_DATE:
        return _date_block(order.start_date)
    return None


def _date_block(date) -> dict:
    return {
        "party": "date",
        "organization": None,
        "roles": [],
        "approver_count": 0,
        "platform_approver_count": 0,
        "approvers": None,
        "date": iso_or_none(date),
    }


def sees_offering_counts(access: AccessContext, offering) -> bool:
    """Whether REST shows the caller the offering's order counts: staff,
    support and the offering's admins, who read them in its order flow
    description."""
    if sees_tracebacks(access):
        return True
    return has_permission_on_any_source(
        access.request,
        PermissionEnum.UPDATE_OFFERING_INTEGRATION,
        offering,
        OFFERING_ADMIN_SOURCES,
    )


def _caller_customer_ids(access: AccessContext) -> set:
    """Organizations the caller holds a role in, or in one of whose
    projects."""
    user = access.user
    roles = UserRole.objects.filter(user=user, is_active=True)
    customers = set(
        roles.filter(
            content_type=ContentType.objects.get_for_model(Customer)
        ).values_list("object_id", flat=True)
    )
    project_ids = roles.filter(
        content_type=ContentType.objects.get_for_model(Project)
    ).values_list("object_id", flat=True)
    customers |= set(
        Project.objects.filter(id__in=project_ids).values_list("customer_id", flat=True)
    )
    return customers


def offering_health(access: AccessContext, order) -> dict:
    """How the offering's other recent orders are doing.

    Counted over every order, so that a consumer can tell a provider-side
    problem from their own, but listed only from the orders the caller may
    list. A count carries no identity unless it covers too few organizations
    the caller doesn't already know: when fewer than
    MIN_UNRELATED_ORGANIZATIONS organizations besides the order's own and
    those the caller holds a role in ordered from the offering, only the
    offering's admins, staff and support get the counts that include other
    organizations' orders.
    """
    now = timezone.now()
    since = now - datetime.timedelta(days=HEALTH_WINDOW_DAYS)
    window = orders_models.Order.objects.filter(
        offering_id=order.offering_id, created__gte=since
    )
    others = window.exclude(pk=order.pk)
    # Executing orders are judged by their last change, as in waiting().
    stuck_q = Q(state=OrderStates.EXECUTING, modified__lt=now - STUCK_AFTER)
    failing = others.filter(Q(state=OrderStates.ERRED) | stuck_q)
    customer_id = order.project.customer_id
    same_error = 0
    if order.error_message:
        same_error = others.filter(
            state=OrderStates.ERRED, error_message=order.error_message
        ).count()
    withheld = None
    if not sees_offering_counts(access, order.offering):
        known = _caller_customer_ids(access) | {customer_id}
        unrelated = (
            window.exclude(project__customer_id__in=known)
            .values("project__customer_id")
            .distinct()
            .count()
        )
        if unrelated < MIN_UNRELATED_ORGANIZATIONS:
            withheld = (
                f"Fewer than {MIN_UNRELATED_ORGANIZATIONS} organizations other "
                "than yours ordered from this offering in the last "
                f"{HEALTH_WINDOW_DAYS} days, so counts of their orders would "
                "point at one of them."
            )
    visible = accessible_orders(access)
    samples = visible.filter(pk__in=failing.values("pk")).order_by("-created")[
        :MAX_SAMPLES
    ]
    other_failing = failing.exclude(project__customer_id=customer_id)
    health = {
        "window_days": HEALTH_WINDOW_DAYS,
        "other_orders": others.count(),
        "erred": others.filter(state=OrderStates.ERRED).count(),
        "stuck_executing": others.filter(stuck_q).count(),
        "same_error": same_error,
        "other_organization_failures": other_failing.count(),
        "other_organizations_affected": other_failing.values("project__customer_id")
        .distinct()
        .count(),
        # Only what the caller may list: a project member doesn't learn about
        # the organization's other projects.
        "own_organization_failures": visible.filter(
            pk__in=failing.filter(project__customer_id=customer_id).values("pk")
        ).count(),
        "samples": [
            {
                "uuid": str(o.uuid),
                "state": ORDER_STATE_NAMES.get(o.state, str(o.state)),
                "error_message": o.error_message or "",
                "created": iso_or_none(o.created),
            }
            for o in samples
        ],
        "counts_withheld_reason": withheld,
    }
    if withheld:
        health.update(dict.fromkeys(CROSS_ORGANIZATION_COUNTS))
    return health


def diagnose_order(order, wait: dict, health: dict) -> tuple[str, list[str]]:
    """A verdict on the order and the facts that led to it."""
    state = order.state
    hints: list[str] = []
    offering_state = order.offering.state
    if offering_state != OfferingStates.ACTIVE:
        hints.append(
            f"The offering is {OFFERING_STATE_NAMES.get(offering_state, offering_state)}, "
            "not Active."
        )
    if state == OrderStates.PENDING_CONSUMER:
        hints.append(
            "The order waits for someone in the ordering organization or project "
            "with the order approval permission."
        )
        return "awaiting_consumer_approval", hints
    if state == OrderStates.PENDING_PROVIDER:
        hints.append("The order waits for the service provider to approve it.")
        return "awaiting_provider_approval", hints
    if state == OrderStates.PENDING_PROJECT:
        hints.append("The order is processed when the project starts.")
        return "awaiting_date", hints
    if state == OrderStates.PENDING_START_DATE:
        hints.append("The order is processed on its requested start date.")
        return "awaiting_date", hints
    if state == OrderStates.REJECTED:
        hints.append("The order was rejected; see the rejection comments.")
        return "not_failed", hints
    if state in (OrderStates.DONE, OrderStates.CANCELED):
        return "not_failed", hints
    if state == OrderStates.EXECUTING and not wait["stuck"]:
        hints.append("The order is being processed by the provider's backend.")
        return "in_progress", hints

    if health["counts_withheld_reason"]:
        # Whether others fail would tell the caller about another
        # organization, so only the offering's own state decides.
        if offering_state != OfferingStates.ACTIVE:
            hints.append(
                "The problem is likely on the provider side: contact the "
                "provider or support rather than retrying."
            )
            return "provider_side_likely", hints
        hints.append(
            "Too few organizations use this offering to tell a provider-side "
            "problem from one specific to this order; ask support or the "
            "provider to check."
        )
        return "undetermined", hints
    if health["other_organizations_affected"]:
        hints.append(
            f"{health['other_organization_failures']} orders of "
            f"{health['other_organizations_affected']} other organization(s) "
            "on this offering failed or are stuck in the last "
            f"{health['window_days']} days."
        )
    if health["same_error"]:
        hints.append(
            f"{health['same_error']} other orders on this offering failed "
            "with the same error message."
        )
    if (
        offering_state != OfferingStates.ACTIVE
        or health["other_organizations_affected"]
    ):
        hints.append(
            "The problem is likely on the provider side: contact the provider or "
            "support rather than retrying."
        )
        return "provider_side_likely", hints
    hints.append(
        "No other organization's orders on this offering failed recently, so the "
        "cause is likely specific to this order: check its attributes, limits and "
        "the project's quotas."
    )
    return "isolated_failure", hints
