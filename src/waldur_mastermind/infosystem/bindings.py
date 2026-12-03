"""Keep a component's bindings in step with the resources it selects.

A component with a resource selector is bound to every matching resource of
its infosystem's organisation (or project). Bindings start when a resource
starts matching and end, with the reason, when it stops: it is terminated,
renamed, moved away, or its plan or offering no longer fits. The component
keeps its identity throughout, so a recreated VM is a new binding of the same
component. Manual bindings are left alone except when their resource is
terminated or leaves the infosystem.

A resource is bound to at most one component at a time; a second component
that selects it is told which one holds it instead. Another infosystem of the
organisation may use that component through a reference, which binds
nothing: its resources are the owner's (``effective_live_bindings``).
"""

from __future__ import annotations

import dataclasses
import uuid as uuid_lib
from fnmatch import fnmatchcase

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy

from waldur_core.logging.enums import EventType
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import models as resources_models

from . import enums, filters, log, models

UNBOUND_STATES = (ResourceStates.CREATING, ResourceStates.TERMINATED)

TERMINATED = "resource terminated"
LEFT_INFOSYSTEM = "resource left the infosystem's organisation or project"
NO_LONGER_MATCHES = "resource no longer matches the selector"
SELECTOR_REMOVED = "component no longer selects resources"
UNBOUND_BY_USER = "unbound by user"
NOT_BOUND_KIND = "component is no longer backed by resources"
INFOSYSTEM_RETIRED = "infosystem retired"

# The reasons above are stored on the binding as they are written; these are
# what the portal shows for them, in its language.
REASON_TEXT = {
    TERMINATED: gettext_lazy("resource terminated"),
    LEFT_INFOSYSTEM: gettext_lazy(
        "resource left the infosystem's organization or project"
    ),
    NO_LONGER_MATCHES: gettext_lazy("resource no longer matches the selector"),
    SELECTOR_REMOVED: gettext_lazy("component no longer selects resources"),
    UNBOUND_BY_USER: gettext_lazy("unbound by user"),
    NOT_BOUND_KIND: gettext_lazy("component is no longer backed by resources"),
    INFOSYSTEM_RETIRED: gettext_lazy("infosystem retired"),
}


def reason_text(reason: str) -> str:
    """The stored unbind ``reason`` in the active language; a reason this
    module did not write is returned as it is."""
    return str(REASON_TEXT.get(reason, reason))


@dataclasses.dataclass
class SyncResult:
    bound: list = dataclasses.field(default_factory=list)
    ended: list = dataclasses.field(default_factory=list)


def _hex(value) -> str:
    try:
        return uuid_lib.UUID(str(value)).hex
    except (TypeError, ValueError):
        return ""


def uses_selector(component: models.Component) -> bool:
    return (
        component.kind == enums.ComponentKinds.BOUND
        and component.environment.state != enums.InfosystemStates.RETIRED
        and (component.selector or {}).get("type") == enums.SelectorTypes.RESOURCE
    )


def in_scope(environment: models.InfosystemEnvironment, resource) -> bool:
    """Whether the resource belongs to the infosystem's organisation, and to
    its project when it is limited to one."""
    if resource.project.customer_id != environment.customer_id:
        return False
    return (
        environment.project_id is None or resource.project_id == environment.project_id
    )


def matches(component: models.Component, resource) -> bool:
    if not uses_selector(component) or resource.state in UNBOUND_STATES:
        return False
    if not in_scope(component.environment, resource):
        return False
    selector = component.selector
    checks = (
        ("offering_uuid", lambda: resource.offering.uuid.hex),
        ("plan_uuid", lambda: resource.plan.uuid.hex if resource.plan else ""),
        ("project_uuid", lambda: resource.project.uuid.hex),
    )
    for key, actual in checks:
        if selector.get(key) and _hex(selector[key]) != actual():
            return False
    if selector.get("offering_type") and selector["offering_type"] != (
        resource.offering.type
    ):
        return False
    glob = selector.get("name_glob")
    return not glob or fnmatchcase(resource.name, glob)


def scope_resources(environment: models.InfosystemEnvironment):
    """The resources of the infosystem's organisation (or project) that a
    selector may bind."""
    queryset = (
        resources_models.Resource.objects.filter(
            project__customer_id=environment.customer_id
        )
        .exclude(state__in=UNBOUND_STATES)
        .select_related("offering", "plan", "project")
    )
    if environment.project_id:
        queryset = queryset.filter(project_id=environment.project_id)
    return queryset


def candidates(component: models.Component, resources=None):
    """Resources the selector picks: filtered in the database as far as it
    can be, then by name. Given the infosystem's scope_resources, it filters
    those instead, so many components cost one query."""
    if not uses_selector(component):
        return []
    if resources is not None:
        return [resource for resource in resources if matches(component, resource)]
    queryset = scope_resources(component.environment)
    selector = component.selector
    for key, field in (
        ("offering_uuid", "offering__uuid"),
        ("plan_uuid", "plan__uuid"),
        ("project_uuid", "project__uuid"),
    ):
        if selector.get(key):
            queryset = queryset.filter(**{field: _hex(selector[key]) or None})
    if selector.get("offering_type"):
        queryset = queryset.filter(offering__type=selector["offering_type"])
    return [resource for resource in queryset if matches(component, resource)]


def visible_environment_ids(environment_ids, user) -> set:
    """Those of the infosystems the user may see: all of them without a
    user, otherwise as the infosystem list shows them."""
    if user is None:
        return set(environment_ids)
    return set(
        filters.visible_to(
            models.InfosystemEnvironment.objects.filter(pk__in=environment_ids), user
        ).values_list("pk", flat=True)
    )


def resource_owner(component: models.Component):
    """The component whose bindings stand behind this one: itself, or for a
    reference the component it refers to (None when that was deleted). A
    reference never binds resources of its own."""
    if component.kind == enums.ComponentKinds.REFERENCE:
        return component.referenced
    return component


def effective_live_bindings(component: models.Component) -> list:
    """The live bindings behind the component: its own, or for a reference
    the owner's; none for a broken reference. Uses ``live_bindings`` when
    prefetched on the component that owns them."""
    owner = resource_owner(component)
    if owner is None:
        return []
    live = getattr(owner, "live_bindings", None)
    if live is not None:
        return list(live)
    return list(_live(owner.bindings.all()))


def holder(resource, scope_kind="", scope_name=""):
    """The live binding that holds the resource (or the object in it)."""
    return (
        models.Binding.objects.filter(
            resource=resource,
            scope_kind=scope_kind,
            scope_name=scope_name,
            unbound_at__isnull=True,
        )
        .select_related("component", "component__environment")
        .first()
    )


def bind(component, resource, origin, scope_kind="", scope_name=""):
    """Bind the resource; returns the new binding, or None when another
    binding already holds it."""
    try:
        with transaction.atomic():
            binding = models.Binding.objects.create(
                component=component,
                resource=resource,
                resource_uuid=resource.uuid.hex,
                resource_name=resource.name,
                scope_kind=scope_kind,
                scope_name=scope_name,
                origin=origin,
            )
    except IntegrityError:
        return None
    log.emit(
        component.environment,
        EventType.INFOSYSTEM_RESOURCE_BOUND,
        "Resource {resource_name} has been bound to component {component_name} "
        "of infosystem {infosystem_name}.",
        **log.binding_context(binding),
    )
    return binding


def end(binding: models.Binding, reason: str, now=None):
    binding.unbound_at = now or timezone.now()
    binding.unbind_reason = reason
    if binding.resource is not None:
        binding.resource_name = binding.resource.name
    binding.save(update_fields=["unbound_at", "unbind_reason", "resource_name"])
    log.emit(
        binding.component.environment,
        EventType.INFOSYSTEM_RESOURCE_UNBOUND,
        "Resource {resource_name} has been unbound from component "
        "{component_name} of infosystem {infosystem_name}.",
        unbind_reason=reason,
        **log.binding_context(binding),
    )


def _end_reason(binding: models.Binding):
    """Why a live binding should end now, or None if it stands."""
    resource = binding.resource
    if resource is None or resource.state == ResourceStates.TERMINATED:
        return TERMINATED
    component = binding.component
    if component.environment.state == enums.InfosystemStates.RETIRED:
        return INFOSYSTEM_RETIRED
    if component.kind != enums.ComponentKinds.BOUND:
        return NOT_BOUND_KIND
    if not in_scope(component.environment, resource):
        return LEFT_INFOSYSTEM
    if binding.origin == enums.BindingOrigins.SELECTOR:
        if not uses_selector(component):
            return SELECTOR_REMOVED
        if not matches(component, resource):
            return NO_LONGER_MATCHES
    return None


def _live(queryset):
    return queryset.filter(unbound_at__isnull=True).select_related(
        "resource",
        "resource__project",
        "resource__offering",
        "resource__plan",
        "component",
        "component__environment",
    )


def sync_component(component: models.Component) -> SyncResult:
    result = SyncResult()
    now = timezone.now()
    for binding in _live(component.bindings.all()):
        reason = _end_reason(binding)
        if reason:
            end(binding, reason, now)
            result.ended.append(binding)
    for resource in candidates(component):
        if holder(resource) is None:
            binding = bind(component, resource, enums.BindingOrigins.SELECTOR)
            if binding:
                result.bound.append(binding)
    return result


def sync_environment(environment: models.InfosystemEnvironment) -> SyncResult:
    result = SyncResult()
    for component in environment.components.select_related("environment").order_by(
        "pk"
    ):
        partial = sync_component(component)
        result.bound += partial.bound
        result.ended += partial.ended
    return result


def sync_resource(resource) -> SyncResult:
    """Bring the bindings of one resource up to date after it changed."""
    result = SyncResult()
    now = timezone.now()
    for binding in _live(models.Binding.objects.filter(resource=resource)):
        reason = _end_reason(binding)
        if reason:
            end(binding, reason, now)
            result.ended.append(binding)
    if resource.state in UNBOUND_STATES or holder(resource) is not None:
        return result
    components = (
        models.Component.objects.filter(
            kind=enums.ComponentKinds.BOUND,
            selector__type=enums.SelectorTypes.RESOURCE,
            environment__customer_id=resource.project.customer_id,
        )
        .exclude(environment__state=enums.InfosystemStates.RETIRED)
        .select_related("environment")
    )
    for component in components.order_by("pk"):
        if matches(component, resource):
            binding = bind(component, resource, enums.BindingOrigins.SELECTOR)
            if binding:
                result.bound.append(binding)
            break
    return result


def sync_project_resources(project) -> SyncResult:
    """Bring the bindings of every resource of the project up to date, as
    after the project moved to another organisation."""
    result = SyncResult()
    resources = resources_models.Resource.objects.filter(
        project=project
    ).select_related("project", "offering", "plan")
    for resource in resources:
        partial = sync_resource(resource)
        result.bound += partial.bound
        result.ended += partial.ended
    return result


def end_bindings_of_deleted_resource(resource):
    """End the live bindings of a resource whose row is being deleted: the
    foreign key is cleared, so nothing would end them otherwise."""
    models.Binding.objects.filter(resource=resource, unbound_at__isnull=True).update(
        unbound_at=timezone.now(),
        unbind_reason=TERMINATED,
        resource_name=resource.name,
    )


def _preview_row(resource) -> dict:
    return {
        "uuid": resource.uuid.hex,
        "name": resource.name,
        "state": resource.get_state_display(),
        "project_name": resource.project.name,
        "offering_name": resource.offering.name,
        "plan_name": resource.plan.name if resource.plan else "",
    }


def preview(environment, selector, component=None, user=None) -> dict:
    """What saving the selector would do, without saving it: the resources it
    would bind, those already bound to the component that it keeps, the
    component's selected resources it would unbind, and the resources it
    selects that another component holds. A user with a role only in some of
    the organisation's projects is told about their projects' resources only,
    and a holder is named only when the user may see its infosystem."""
    draft = models.Component(
        environment=environment,
        kind=enums.ComponentKinds.BOUND,
        selector=selector or {},
    )
    projects = filters.resource_project_ids(user, environment.customer_id)

    def shown(resource) -> bool:
        return projects is None or resource.project_id in projects

    selected = sorted(
        (resource for resource in candidates(draft) if shown(resource)),
        key=lambda resource: (resource.name, resource.pk),
    )
    held = {
        binding.resource_id: binding
        for binding in models.Binding.objects.filter(
            resource__in=selected,
            scope_kind="",
            scope_name="",
            unbound_at__isnull=True,
        ).select_related("component", "component__environment")
    }
    visible = visible_environment_ids(
        {binding.component.environment_id for binding in held.values()}, user
    )
    would_bind, kept, held_elsewhere = [], [], []
    for resource in selected:
        binding = held.get(resource.pk)
        if binding is None:
            would_bind.append(_preview_row(resource))
        elif component is not None and binding.component_id == component.pk:
            kept.append(_preview_row(resource))
        else:
            other = binding.component
            seen = other.environment_id in visible
            held_elsewhere.append(
                {
                    **_preview_row(resource),
                    "component_uuid": other.uuid.hex if seen else None,
                    "component_name": other.name if seen else None,
                    "environment_uuid": other.environment.uuid.hex if seen else None,
                    "environment_name": other.environment.name if seen else None,
                }
            )

    would_unbind = []
    if component is not None:
        # Only what the selector picked ends with it; manual bindings stay.
        reason = NO_LONGER_MATCHES if uses_selector(draft) else SELECTOR_REMOVED
        live = _live(
            component.bindings.filter(origin=enums.BindingOrigins.SELECTOR)
        ).order_by("resource_name", "pk")
        for binding in live:
            resource = binding.resource
            if resource is None or not shown(resource) or matches(draft, resource):
                continue
            would_unbind.append(
                {**_preview_row(resource), "reason": reason_text(reason)}
            )
    return {
        "would_bind": would_bind,
        "kept": kept,
        "would_unbind": would_unbind,
        "held_elsewhere": held_elsewhere,
    }
