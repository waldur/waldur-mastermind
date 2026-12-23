"""Who may read a cost policy's figures in the event log.

The policy API keeps a project's cost policies from its own roles as far as the
organization hides the project's costs (``project_billing_visibility``), and an
organization's policies from everyone without a role on it. Events tell what a
policy did to more people than that: they keep the event, without the figures.
"""

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q

from waldur_core.core.utils import is_uuid_like
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Feed
from waldur_core.structure.managers import (
    get_connected_customers,
    get_projects_with_visible_billing,
)
from waldur_core.structure.models import Customer, Project
from waldur_mastermind.marketplace.resources import services as resources_services

# Keys of a policy action event's context that tell a cost, a limit or a credit.
FIGURE_KEYS = frozenset(
    {
        "limit_cost",
        "evaluated_cost",
        "credit_deduction",
        "credit_value_compared",
        "credit_balance",
        "project_credit_balance",
    }
)
RESOURCE_ATTRIBUTES = "resource_attributes"


def _has_policy_figures(context: dict) -> bool:
    return "policy_uuid" in context and not FIGURE_KEYS.isdisjoint(context)


def _has_attributed_limits(context: dict) -> bool:
    return any(
        resources_services.without_attributed_limits(value) is not value
        for value in context.values()
    )


def _events_with_readable_figures(user, event_ids) -> set[int]:
    """Of the policy events, those on the feed of an organization ``user`` has a
    role on, or of a project whose costs ``user`` sees.

    An organization policy's event is on no project's feed, so a project role
    that finds it on the feed of a resource reads no figures there.
    """
    if user is None or not event_ids:
        return set()
    return set(
        Feed.objects.filter(
            Q(
                content_type=ContentType.objects.get_for_model(Customer),
                object_id__in=get_connected_customers(user),
            )
            | Q(
                content_type=ContentType.objects.get_for_model(Project),
                object_id__in=get_projects_with_visible_billing(user),
            ),
            event_id__in=event_ids,
        ).values_list("event_id", flat=True)
    )


def _project_of(context: dict) -> str | None:
    project_uuid = context.get("project_uuid")
    return project_uuid if is_uuid_like(project_uuid) else None


def _readable_classes_by_project(user, contexts) -> dict[str, set[str]]:
    """The policy classes whose limit ``user`` reads in the attribution of a
    resource, by the uuid of the resource's project.

    Told by the project the event names and not by its feeds: some events about
    a resource are on its own feed alone.
    """
    uuids = {uuid for uuid in map(_project_of, contexts) if uuid}
    if user is None or not uuids:
        return {}
    projects = Project.objects.filter(uuid__in=uuids).order_by()
    readable = {
        uuid.hex: {resources_services.PROJECT_COST_POLICY}
        for uuid in projects.filter(
            id__in=get_projects_with_visible_billing(user)
        ).values_list("uuid", flat=True)
    }
    for uuid in projects.filter(customer__in=get_connected_customers(user)).values_list(
        "uuid", flat=True
    ):
        readable[uuid.hex] = {
            resources_services.PROJECT_COST_POLICY,
            resources_services.CUSTOMER_COST_POLICY,
        }
    return readable


def _without_attributed_limits(context: dict, readable) -> dict:
    """``context`` without the limits in a resource's attribution, wherever an
    event puts the resource: as its scope, say, when a role on it is granted.

    ``readable`` goes for the event's resource, which is in the project the
    event names. An order has no attribution of its own; orders restoring a
    resource used to copy it.
    """
    return {
        key: resources_services.without_attributed_limits(
            value, readable if key == RESOURCE_ATTRIBUTES else frozenset()
        )
        for key, value in context.items()
    }


def withhold_policy_figures(user, contexts: dict[int, dict]) -> dict[int, dict]:
    """The context rule for policy figures (``logging.context_rules``)."""
    changed = {}
    policy_events = [pk for pk, ctx in contexts.items() if _has_policy_figures(ctx)]
    readable_events = _events_with_readable_figures(user, policy_events)
    for pk in policy_events:
        if pk not in readable_events:
            changed[pk] = {
                key: value
                for key, value in contexts[pk].items()
                if key not in FIGURE_KEYS
            }
    attributed = [pk for pk, ctx in contexts.items() if _has_attributed_limits(ctx)]
    classes = _readable_classes_by_project(user, [contexts[pk] for pk in attributed])
    for pk in attributed:
        context = changed.get(pk, contexts[pk])
        changed[pk] = _without_attributed_limits(
            context, classes.get(_project_of(context) or "", frozenset())
        )
    return changed


def project_event_rows(user, project) -> Q | None:
    """The row filter of a project's feed: that a policy was created, changed or
    deleted is left out for users the policy API does not show the policy to,
    as the message tells its limits. These events are on no other feed.

    A filter of the one feed being read, not an event type guard: the projects
    a user may not see the costs of can hold most events there are, and a guard
    would look through them all.
    """
    if user.is_staff or user.is_support:
        return None
    if project.customer_id in get_connected_customers(user):
        return None
    if project.pk in get_projects_with_visible_billing(user):
        return None
    return ~Q(
        event_type__in=[
            EventType.POLICY_CREATED,
            EventType.POLICY_UPDATED,
            EventType.POLICY_DELETED,
        ]
    )
