"""Shared parts of the order dry runs: prepare_order, prepare_plan_change and
prepare_termination.

Each dry run builds the order the REST action would place, through the
action's own permission checks, validators and order-building code, and stops
before saving it. Everything runs in a transaction that is always rolled
back, so a check that writes on its way, such as the plugin quota check of
the create path, leaves nothing behind.

Who must approve comes from ``order_rules``, the rule lists the engine routes
real orders by, so the preview cannot say something the engine does not do.
"""

from contextlib import contextmanager
from decimal import Decimal

from django.core import exceptions as django_exceptions
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.urls import reverse
from rest_framework import exceptions as rf_exceptions
from rest_framework.settings import api_settings

from waldur_core.core.middleware import skip_side_effects
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import Role
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.helpers import (
    consumer_resources,
    decimal_or_none,
    invalid_uuid_message,
    validate_uuid,
)
from waldur_mastermind.chat.tools.base import MAX_LIST_RESULTS
from waldur_mastermind.chat.tools.output_schemas import (
    BOOLEAN,
    INTEGER,
    STRING,
    array,
    nullable,
    obj,
)
from waldur_mastermind.chat.tools.tool_sets import prices_shown
from waldur_mastermind.marketplace import permissions as marketplace_permissions
from waldur_mastermind.marketplace.enums import OrderStates, ResourceStates
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import order_approval, order_rules
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resources import models as resources_models

CHECK = obj({"check": STRING, "passed": BOOLEAN, "message": STRING})

PRICE = obj(
    {
        "unit": STRING,
        "current": nullable(STRING),
        "new": nullable(STRING),
        "difference": nullable(STRING),
        # Charged once on top of the periodic price: the plan's setup fee on
        # a new resource, its switch price on a plan change.
        "one_time_cost": nullable(STRING),
    }
)

# Checks the order runs that the preview leaves out, in words.
NOT_CHECKED = {"not_checked": array(STRING)}

REVIEW = obj(
    {
        "required": nullable(BOOLEAN),
        "reasons": array(STRING),
        "approver_roles": array(STRING),
    }
)

APPROVAL = obj(
    {
        "consumer": obj(
            {
                "required": BOOLEAN,
                "reasons": array(STRING),
                "approver_roles": array(STRING),
                "you_can_approve": BOOLEAN,
            }
        ),
        "provider": REVIEW,
    }
)

DEPENDENT = obj(
    {
        "uuid": STRING,
        "name": STRING,
        "state": STRING,
        "offering_name": STRING,
        "relation": STRING,
    }
)

DEPENDENTS = {
    "dependents": array(DEPENDENT),
    "dependents_truncated": BOOLEAN,
    "dependents_total": INTEGER,
}

# Where the roles that approve orders are held, per side.
_CONSUMER_SCOPES = ("customer", "project")
_PROVIDER_SCOPES = ("customer", "offering", "serviceprovider")

NOT_PLACED = "Nothing was ordered. The user places the order themselves in the portal."


class Refused(Exception):
    """The caller may not place this order, or can't see what it is about."""


@contextmanager
def nothing_saved():
    """Run the block in a transaction that is rolled back whatever happens,
    with side effects off.

    The rollback undoes rows; it can't undo what leaves the process at once.
    An event, for one, is written to the application log before its row is
    created, so a rolled-back preview would still log "creation has been
    scheduled" or "accepted Terms of Service". skip_side_effects() is what
    workflow dry runs use to keep events, hooks and messages from firing.
    """
    with transaction.atomic(), skip_side_effects():
        yield
        transaction.set_rollback(True)


def action_view(
    viewset_class, access: AccessContext, action: str, data=None, uuid=None
):
    """A viewset instance set up as for a POST to ``action`` by the caller, so
    that its own permission checks, validators and serializers can be run."""
    request = access.as_request("post", data or {})
    view = viewset_class()
    view.request = request
    view.args = ()
    view.kwargs = {"uuid": uuid} if uuid else {}
    view.format_kwarg = None
    view.action = action
    view.headers = {}
    return view


def authorize_resource_action(view, resource, verb: str):
    """The resource as the action looks it up, once the action's permission
    checks have passed, with the failed check REST would answer 400 for.

    Raises Refused where REST answers 403 or 404.
    """
    try:
        view.check_permissions(view.request)
        # Runs the action's object permissions, then refuses an offering
        # that is unavailable.
        return view.get_object(), []
    except (rf_exceptions.PermissionDenied, rf_exceptions.NotAuthenticated):
        raise Refused(f"You may not {verb} this resource.")
    except (Http404, rf_exceptions.NotFound):
        raise Refused("Resource not found or not visible to you.")
    except rf_exceptions.ValidationError as exc:
        return resource, [
            {"check": "offering", "passed": False, "message": error_text(exc.detail)}
        ]


def reverse_public_plan(plan) -> str:
    return reverse(
        "marketplace-public-offering-plan-detail",
        kwargs={"uuid": plan.offering.uuid.hex, "plan_uuid": plan.uuid.hex},
    )


def error_text(detail, field: str = "") -> str:
    """The messages of a DRF error detail, each after its field's dotted path."""
    if isinstance(detail, dict):
        return " ".join(
            error_text(value, _field_path(field, key)) for key, value in detail.items()
        )
    if isinstance(detail, list):
        return " ".join(error_text(item, field) for item in detail)
    return f"{field}: {detail}" if field else str(detail)


def _field_path(parent: str, key) -> str:
    if key == api_settings.NON_FIELD_ERRORS_KEY:
        return parent
    return f"{parent}.{key}" if parent else str(key)


def exception_text(exc: Exception) -> str:
    if isinstance(exc, rf_exceptions.APIException):
        return error_text(exc.detail)
    if isinstance(exc, django_exceptions.ValidationError):
        return " ".join(exc.messages)
    return str(exc)


# What a check refuses an order with: what REST answers 400, 403 or 409 with.
CHECK_ERRORS = (
    rf_exceptions.APIException,
    django_exceptions.ValidationError,
    django_exceptions.PermissionDenied,
)


def run_check(checks: list, name: str, check, passed_message: str = ""):
    """Run ``check``, record the outcome under ``name``, return its value.

    Returns ``(True, value)``, or ``(False, None)`` when the check refused.
    """
    try:
        value = check()
    except CHECK_ERRORS as exc:
        checks.append({"check": name, "passed": False, "message": exception_text(exc)})
        return False, None
    checks.append({"check": name, "passed": True, "message": passed_message})
    return True, value


def ref(instance) -> dict | None:
    if instance is None:
        return None
    return {"uuid": str(instance.uuid), "name": instance.name}


def resolve_resource(access: AccessContext, arguments: dict):
    """The resource named by ``resource_uuid`` or ``resource_name``, among
    those the caller sees as a consumer.

    Returns ``(resource, error_result)``.
    """
    resource_uuid = arguments.get("resource_uuid") or ""
    resource_name = arguments.get("resource_name") or ""
    if not resource_uuid and not resource_name:
        return None, {
            "type": "validation_error",
            "summary": "Pass resource_uuid or resource_name.",
        }
    resources = consumer_resources(access).exclude(state=ResourceStates.TERMINATED)
    if resource_uuid:
        if not validate_uuid(resource_uuid):
            return None, {
                "type": "validation_error",
                "summary": invalid_uuid_message("resource_uuid", resource_uuid),
            }
        matches = list(resources.filter(uuid=resource_uuid)[:1])
    else:
        matches = list(resources.filter(name__iexact=resource_name)[:6])
    if not matches:
        return None, {
            "type": "error",
            "summary": "Resource not found or not visible to you.",
        }
    if len(matches) > 1:
        listed = ", ".join(f"{r.name} ({r.uuid.hex})" for r in matches[:5])
        return None, {
            "type": "validation_error",
            "summary": (
                f"Several resources are named '{resource_name}': {listed}. "
                "Pass resource_uuid."
            ),
        }
    return matches[0], None


def _estimate(plan, limits) -> Decimal | None:
    if plan is None:
        return None
    return Decimal(str(plan.get_estimate(limits or {})))


def one_time_cost(order: orders_models.Order | None) -> Decimal | None:
    """What ``order`` charges once, on top of its plan's periodic estimate.

    Taken from the order's own pricing (``Order.init_cost``, which adds the
    plan's setup or switch price to the estimate) less the estimate it starts
    from, so it follows whatever the order adds.
    """
    if order is None or order.plan is None or order.cost is None:
        return None
    full = order.cost
    # The estimate alone, as Order.init_cost computes it before adding to it.
    super(orders_models.Order, order).init_cost()
    estimate = order.cost
    order.cost = full
    if estimate is None:
        return None
    return Decimal(str(full)) - Decimal(str(estimate))


def price(
    current_plan, current_limits, new_plan, new_limits, one_time=None
) -> dict | None:
    """Cost per billing period before and after the order, by
    ``Plan.get_estimate`` as real orders are priced, and what the order
    charges once. None where the portal conceals prices, or where neither
    side has a plan."""
    plan = new_plan or current_plan
    if plan is None or not prices_shown():
        return None
    current = _estimate(current_plan, current_limits) if current_plan else Decimal("0")
    new = _estimate(new_plan, new_limits) if new_plan else Decimal("0")
    difference = None
    if current is not None and new is not None:
        difference = new - current
    return {
        "unit": plan.unit,
        "current": decimal_or_none(current),
        "new": decimal_or_none(new),
        "difference": decimal_or_none(difference),
        "one_time_cost": decimal_or_none(one_time),
    }


def _approver_roles(scope_models) -> list[str]:
    return list(
        Role.objects.filter(
            is_active=True,
            content_type__model__in=scope_models,
            permissions__permission=PermissionEnum.APPROVE_ORDER.value,
        )
        .order_by("name")
        .values_list("name", flat=True)
        .distinct()
    )


class _ProviderFactsApproverUnknown(orders_utils.ProviderReviewFacts):
    """Provider review facts while the consumer approver is not known yet:
    the facts about the approver depend on who approves."""

    approver_owns_provider = None
    approver_manages_offering = None


def approval(access: AccessContext, order: orders_models.Order) -> dict:
    """Who reviews ``order`` and why, as the engine would route it."""
    consumer_skips, rule = order_rules.decide(
        order_rules.CONSUMER_RULES, marketplace_permissions.ConsumerReviewFacts(order)
    )
    reasons = [rule.text]
    if not consumer_skips:
        # The project's auto-approval rule, or its organization's, clears an
        # order waiting for the consumer; it reads the order as it would be
        # saved.
        order.state = OrderStates.PENDING_CONSUMER
        auto_approval_rule = order_approval.evaluate_auto_approval(order)
        if auto_approval_rule is not None:
            consumer_skips = True
            whose = (
                "organization"
                if isinstance(
                    auto_approval_rule, orders_models.CustomerOrderAutoApproval
                )
                else "project"
            )
            reasons.append(
                f"The {whose} approves orders automatically up to a monthly "
                "cost limit, and this order is within it."
            )

    if consumer_skips:
        # The caller's order is approved on the consumer side by the caller.
        facts = orders_utils.ProviderReviewFacts(order.offering, access.user)
    else:
        facts = _ProviderFactsApproverUnknown(order.offering, access.user)
    simulation = order_rules.simulate(order_rules.PROVIDER_RULES, facts)
    provider_required = {"skipped": False, "required": True}.get(simulation.verdict)

    return {
        "consumer": {
            "required": not consumer_skips,
            "reasons": reasons,
            "approver_roles": _approver_roles(_CONSUMER_SCOPES),
            "you_can_approve": bool(
                marketplace_permissions.user_can_approve_order_as_consumer(
                    access.request, order
                )
            ),
        },
        "provider": {
            "required": provider_required,
            "reasons": [outcome.rule.text for outcome in simulation.deciding],
            "approver_roles": _approver_roles(_PROVIDER_SCOPES),
        },
    }


def dependents(access: AccessContext, resource: resources_models.Resource) -> dict:
    """Resources the caller sees that depend on ``resource``: its children,
    and the resources of offerings built on its backend object, such as the
    instances and volumes of a tenant."""
    depends = Q(parent=resource)
    if resource.content_type_id and resource.object_id is not None:
        depends |= Q(
            offering__content_type_id=resource.content_type_id,
            offering__object_id=resource.object_id,
        )
    queryset = (
        consumer_resources(access)
        .filter(depends)
        .exclude(pk=resource.pk)
        .exclude(state=ResourceStates.TERMINATED)
        .select_related("offering")
        .order_by("name", "pk")
    )
    total = queryset.count()
    states = dict(ResourceStates.CHOICES)
    rows = [
        {
            "uuid": str(item.uuid),
            "name": item.name,
            "state": str(states.get(item.state, item.state)),
            "offering_name": item.offering.name,
            "relation": "child" if item.parent_id == resource.pk else "runs_on",
        }
        for item in queryset[:MAX_LIST_RESULTS]
    ]
    return {
        "dependents": rows,
        "dependents_truncated": total > len(rows),
        "dependents_total": total,
    }


def summary_lines(data: dict) -> list[str]:
    """The parts of a preview every summary repeats: checks, price, review.

    Fixed sentences only: names and validator messages, which can carry
    text users chose, stay in the structured fields.
    """
    lines = []
    failed = [c["check"] for c in data["checks"] if not c["passed"]]
    if failed:
        lines.append(
            "Refused by the check(s): "
            + ", ".join(failed)
            + "; their messages are in checks."
        )
    if data.get("not_checked"):
        lines.append(
            f"{len(data['not_checked'])} check(s) the order runs were not run "
            "in the preview; see not_checked."
        )
    price_data = data.get("price")
    if price_data and price_data["difference"] is not None:
        lines.append(
            f"Cost per {price_data['unit']}: {price_data['current']} → "
            f"{price_data['new']} (difference {price_data['difference']})."
        )
    one_time = price_data and price_data["one_time_cost"]
    if one_time and Decimal(one_time) != 0:
        lines.append(f"One-time charge: {one_time}.")
    approval_data = data.get("approval")
    if approval_data:
        consumer = approval_data["consumer"]
        provider = approval_data["provider"]
        lines.append(
            "Consumer approval: "
            + ("required." if consumer["required"] else "not required.")
            + " Provider approval: "
            + {
                True: "required.",
                False: "not required.",
                None: "depends on who approves.",
            }[provider["required"]]
        )
    lines.append(NOT_PLACED)
    return lines
