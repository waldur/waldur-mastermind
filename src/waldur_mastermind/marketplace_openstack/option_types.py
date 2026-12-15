"""The OpenStack resource pickers of the order form.

Each names existing OpenStack resources of the ordering organization by their
backend IDs; ``references_offering_type`` says which resources, and a picker
names them itself in the provider's ticket (marketplace_support). Declared here
as the OpenStack plugin owns those offering types;
``option_types.autodiscover()`` imports this module.
"""

from rest_framework import serializers

from waldur_mastermind.common.serializers import StringListSerializer
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
)
from waldur_mastermind.marketplace.option_registry import OptionType
from waldur_mastermind.marketplace.resources import models as resources_models


class _ResourcePicker(OptionType, abstract=True):
    """Existing resources of the ordering organization, by backend ID.

    Providers often act on the ticket from a machine without copy-paste, so
    the ticket names each resource rather than leaving them to retype and
    cross-check IDs.
    """

    def _names(self, order, backend_ids):
        # Scoped to the ordering customer, as the picker is, so a colliding or
        # crafted ID cannot put another organization's resource name in the
        # ticket.
        return dict(
            resources_models.Resource.objects.filter(
                project__customer_id=order.project.customer_id,
                offering__type=self.references_offering_type,
                backend_id__in=[backend_id for backend_id in backend_ids if backend_id],
            ).values_list("backend_id", "name")
        )

    def value_for_provider(self, option, value, order):
        backend_ids = value if isinstance(value, list) else [value]
        names = self._names(order, backend_ids)
        entries = [
            {"backend_id": backend_id, "name": names.get(backend_id)}
            for backend_id in backend_ids
        ]
        return entries if isinstance(value, list) else entries[0]

    def provider_text(self, label, option, value, order):
        backend_ids = value if isinstance(value, list) else [value]
        names = self._names(order, backend_ids)
        entries = [
            f"{backend_id} ({names[backend_id]})" if backend_id in names else backend_id
            for backend_id in backend_ids
        ]
        if isinstance(value, list):
            return f"{label}:\n" + "\n".join(f"- {entry}" for entry in entries)
        return f"{label}: '{entries[0]}'"


class SelectOpenStackTenant(_ResourcePicker, name="select_openstack_tenant"):
    value_field = serializers.CharField
    references_offering_type = OPENSTACK_TENANT_OFFERING


class SelectMultipleOpenStackTenants(
    SelectOpenStackTenant, name="select_multiple_openstack_tenants"
):
    value_field = StringListSerializer


class SelectOpenStackInstance(_ResourcePicker, name="select_openstack_instance"):
    value_field = serializers.CharField
    references_offering_type = OPENSTACK_INSTANCE_OFFERING


class SelectMultipleOpenStackInstances(
    SelectOpenStackInstance, name="select_multiple_openstack_instances"
):
    value_field = StringListSerializer
