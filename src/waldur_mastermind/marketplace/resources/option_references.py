"""Values of resource_reference options checked against the database.

An option names the provider's offerings whose resources it accepts, where
they must be (the order's project, or its organization) and which states
count. The value field (common.serializers.ResourceReferenceField) checks
the shape and the count; here each referenced resource is looked up within
those limits and the value stored with the names Waldur knows, never the
ones sent.
"""

import copy
import uuid

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.common.enums import ResourceReferenceScopes
from waldur_mastermind.common.serializers import (
    RESOURCE_REFERENCE_FIELD_TYPE,
    read_resource_reference_config,
)
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import models as resources_models

STATE_VALUES = {label: value for value, label in ResourceStates.choices}


def is_resource_reference_option(option):
    return (
        isinstance(option, dict) and option.get("type") == RESOURCE_REFERENCE_FIELD_TYPE
    )


def get_resource_reference_options(options):
    """Names of an offering's resource_reference options."""
    return [
        name
        for name, option in (options or {}).items()
        if is_resource_reference_option(option)
    ]


def _hex(value):
    try:
        return uuid.UUID(str(value)).hex
    except (TypeError, ValueError, AttributeError):
        return None


def _config(option):
    config = read_resource_reference_config(option)
    config["states"] = [STATE_VALUES[label] for label in config["allowed_states"]]
    return config


def _referenced_uuids(value):
    if value in (None, "", []):
        return []
    items = value if isinstance(value, list) else [value]
    uuids = []
    for item in items:
        raw = item.get("uuid") if isinstance(item, dict) else item
        normalized = _hex(raw)
        if normalized is None:
            raise serializers.ValidationError(
                _("Each resource must be given by its UUID.")
            )
        uuids.append(normalized)
    return uuids


def accepted_resources(option, project, provider=None, user=None):
    """The resources ``option`` accepts for an order in ``project``.

    ``provider`` limits them to the ordered offering's service provider's
    offerings, whatever the stored settings say; ``user`` to the resources
    that user can see, so an organization-wide input names no resource of a
    project the user has no role in.
    """
    config = _config(option)
    queryset = resources_models.Resource.objects.filter(
        offering__uuid__in=config["offering_uuids"], state__in=config["states"]
    )
    if provider is not None:
        queryset = queryset.filter(offering__customer=provider)
    if config["scope"] == ResourceReferenceScopes.ORGANIZATION:
        queryset = queryset.filter(project__customer_id=project.customer_id)
    else:
        queryset = queryset.filter(project=project)
    if user is not None:
        queryset = queryset.filter_for_user(user)
    return queryset


def _describe(resource):
    return {
        "uuid": resource.uuid.hex,
        "name": resource.name,
        "offering_uuid": resource.offering.uuid.hex,
        "offering_name": resource.offering.name,
        "project_uuid": resource.project.uuid.hex,
        "project_name": resource.project.name,
    }


def resolve_references(option, value, project, provider=None, user=None):
    """``value`` with each referenced resource looked up and described.

    Raises a validation error, the same whether the resource does not exist
    or is someone else's, when one is not among those the option accepts.
    """
    config = _config(option)
    uuids = _referenced_uuids(value)
    if len(set(uuids)) < len(uuids):
        raise serializers.ValidationError(_("A resource is listed more than once."))
    maximum = config["max_count"]
    if len(uuids) > maximum:
        raise serializers.ValidationError(
            _("Select only one resource.")
            if maximum == 1
            else _("Select at most %s resources.") % maximum
        )
    minimum = config["min_count"]
    if uuids and minimum and len(uuids) < minimum:
        raise serializers.ValidationError(_("Select at least %s resources.") % minimum)
    found = {
        resource.uuid.hex: resource
        for resource in accepted_resources(option, project, provider, user)
        .filter(uuid__in=uuids)
        .select_related("offering", "project")
    }
    for value_uuid in uuids:
        if value_uuid not in found:
            raise serializers.ValidationError(
                _(
                    "Resource %(uuid)s is not one this input accepts: it must be "
                    "a resource of the listed offerings, in an allowed state, in "
                    "the order's %(scope)s."
                )
                % {
                    "uuid": value_uuid,
                    "scope": _("organization")
                    if config["scope"] == ResourceReferenceScopes.ORGANIZATION
                    else _("project"),
                }
            )
    return [_describe(found[value_uuid]) for value_uuid in uuids]


def _same_resources(value, stored):
    try:
        return sorted(_referenced_uuids(value)) == sorted(_referenced_uuids(stored))
    except serializers.ValidationError:
        return False


def check_resource_references(
    options,
    attributes,
    project,
    provider=None,
    user=None,
    stored=None,
):
    """``attributes`` with each resource_reference value checked against
    ``project`` and stored described. Other values are left as they are.

    A value naming the same resources as in ``stored`` keeps the stored one:
    changing another option does not hold a resource to states its references
    have since left.
    """
    if not project or not isinstance(attributes, dict):
        return attributes
    result = attributes
    for name in get_resource_reference_options(options):
        option = options[name]
        value = attributes.get(name)
        empty = value in (None, "", [])
        if empty:
            continue
        if stored and name in stored and _same_resources(value, stored[name]):
            described = stored[name]
        else:
            try:
                described = resolve_references(option, value, project, provider, user)
            except serializers.ValidationError as e:
                raise serializers.ValidationError({name: e.detail})
        if described != value:
            if result is attributes:
                result = copy.copy(attributes)
            result[name] = described
    return result


def format_resource_reference_option(label, value):
    """A reference to existing resources, one line each, with the names
    Waldur stored when it checked them."""
    entries = []
    for item in value if isinstance(value, list) else [value]:
        if not isinstance(item, dict):
            entries.append(str(item))
            continue
        context = ", ".join(
            part
            for part in (
                item.get("offering_name"),
                item.get("project_name") and f"project {item['project_name']}",
            )
            if part
        )
        # One line per resource, whatever its name holds.
        name = " ".join(str(item.get("name") or item.get("uuid")).split())
        entries.append(
            f"{name} ({context}) {item.get('uuid')}" if context else str(name)
        )
    return f"{label}:\n" + "\n".join(f"- {entry}" for entry in entries)
