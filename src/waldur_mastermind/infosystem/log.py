"""The infosystem audit log: events filed on the infosystem's feed (and its
organization's), so that ``/api/events/?scope=<infosystem url>`` lists them.

Contexts carry names, uuids and the names of changed fields, never values
of credentials: a store's keys appear at most as a changed field name.
"""

from django.core.exceptions import FieldDoesNotExist
from django.db import models as django_models

from waldur_core.logging import event_logger

from . import models


def emit(environment, event_type, message: str, **context):
    """File an event on the infosystem's feed and its organization's. The
    organization's feed is read by its owners only, who see everything of
    the infosystem."""
    event_logger.emit(
        message,
        event_type=event_type,
        event_context={
            "infosystem": environment.infosystem,
            "environment": environment,
            "customer": environment.customer,
            **context,
        },
        scopes=[environment, environment.customer],
    )


def emit_for_customer(
    customer, event_type, message: str, environments=(), owners_only=(), **context
):
    """An event about an organization's DR store or profile: on its feed, and
    on the feeds of the infosystems whose policies use it. The keys of
    ``context`` in ``owners_only`` stay on the organization's feed: an
    infosystem's feed is read by its team, who may not see the setting
    itself, so the infosystems get their own event without them."""
    hidden = set(owners_only) & set(context)
    if not hidden:
        event_logger.emit(
            message,
            event_type=event_type,
            event_context={"customer": customer, **context},
            scopes=[customer, *environments],
        )
        return
    event_logger.emit(
        message,
        event_type=event_type,
        event_context={"customer": customer, **context},
        scopes=[customer],
    )
    if environments:
        event_logger.emit(
            message,
            event_type=event_type,
            event_context={
                "customer": customer,
                **{key: value for key, value in context.items() if key not in hidden},
            },
            scopes=list(environments),
        )


def emit_for_offering(offering, event_type, message: str, **context):
    """An event about an offering's promise: on the offering's feed and its
    provider's."""
    event_logger.emit(
        message,
        event_type=event_type,
        event_context={"offering": offering, "customer": offering.customer, **context},
        scopes=[offering, offering.customer],
    )


def _value(instance, name):
    try:
        field = instance._meta.get_field(name)
    except FieldDoesNotExist:
        return getattr(instance, name, None)
    if isinstance(field, django_models.ManyToManyField):
        if not instance.pk:
            return []
        return sorted(getattr(instance, name).values_list("pk", flat=True))
    if isinstance(field, django_models.ForeignKey):
        return getattr(instance, field.attname)
    return getattr(instance, field.attname, None)


def snapshot(instance, names) -> dict:
    """The values of ``names`` (model field names, or serializer sources)
    on ``instance``, for ``changes`` to compare after a save."""
    if instance is None:
        return {}
    return {name: _value(instance, name) for name in names}


def changes(instance, before: dict) -> list[str]:
    """The names of the fields whose values differ from ``before``: names
    only, so that a changed key or token never reaches the log."""
    return sorted(name for name, old in before.items() if _value(instance, name) != old)


def component_context(component) -> dict:
    return {
        "component_uuid": component.uuid.hex,
        "component_name": component.name,
        "component_kind": component.kind,
        "component_role": component.role,
    }


def binding_context(binding: models.Binding) -> dict:
    resource = binding.resource
    project_uuid = ""
    if resource is not None and resource.project_id:
        project_uuid = resource.project.uuid.hex
    return {
        **component_context(binding.component),
        "binding_uuid": binding.uuid.hex,
        "resource_uuid": binding.resource_uuid,
        "resource_name": binding.resource_name,
        "resource_project_uuid": project_uuid,
        "binding_origin": binding.origin,
        "scope_kind": binding.scope_kind,
        "scope_name": binding.scope_name,
    }


def dependency_context(dependency: models.Dependency) -> dict:
    return {
        "dependency_uuid": dependency.uuid.hex,
        "from_component_uuid": dependency.from_component.uuid.hex,
        "from_component_name": dependency.from_component.name,
        "to_component_uuid": dependency.to_component.uuid.hex,
        "to_component_name": dependency.to_component.name,
        "dependency_type": dependency.type,
        "criticality": dependency.criticality,
        "port": dependency.port,
        "protocol": dependency.protocol or "",
        "origin": dependency.origin,
    }


def operation_context(operation: models.DROperation) -> dict:
    return {
        "operation_uuid": operation.uuid.hex,
        "operation_kind": operation.operation,
    }


def gate_context(gate: models.DRGate) -> dict:
    return {
        "gate_uuid": gate.uuid.hex,
        "gate_title": gate.title,
        "gate_kind": gate.kind,
        "gate_position": gate.position,
    }


# What a store's events tell its organization's owners only: where packages
# go, and whether it has keys.
STORE_OWNERS_ONLY = ("endpoint", "bucket", "access_key")


def store_context(store: models.DRStore) -> dict:
    # The endpoint and bucket say where packages go; the keys are secrets.
    return {
        "store_uuid": store.uuid.hex,
        "store_name": store.name,
        "endpoint": store.endpoint,
        "bucket": store.bucket,
        "access_key": "set" if store.access_key else "",
    }


def profile_context(profile: models.DRProfile) -> dict:
    return {"profile_uuid": profile.uuid.hex, "profile_name": profile.name}


def environments_using_store(store) -> list:
    return list(
        models.InfosystemEnvironment.objects.filter(
            dr_policy__store=store
        ).select_related("customer")
    )


def environments_using_profile(profile) -> list:
    return list(
        models.InfosystemEnvironment.objects.filter(dr_policy__profiles=profile)
        .select_related("customer")
        .distinct()
    )


def promise_context(promise: models.OfferingPromise, deleted=False) -> dict:
    return {
        "promise_uuid": promise.uuid.hex,
        "availability": "" if deleted else str(promise.availability),
        "promise_source": "" if deleted else promise.source,
    }
