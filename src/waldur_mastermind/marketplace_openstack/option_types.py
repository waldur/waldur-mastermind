"""The OpenStack resource pickers of the order form.

Each names existing OpenStack resources of the ordering organization by their
backend IDs; ``references_offering_type`` says which resources, so that, for
one, a support ticket can name them (marketplace_support). Declared here as
the OpenStack plugin owns those offering types; ``option_types.autodiscover()``
imports this module.
"""

from rest_framework import serializers

from waldur_mastermind.common.serializers import StringListSerializer
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
)
from waldur_mastermind.marketplace.option_registry import OptionType


class SelectOpenStackTenant(OptionType, name="select_openstack_tenant"):
    value_field = serializers.CharField
    references_offering_type = OPENSTACK_TENANT_OFFERING


class SelectMultipleOpenStackTenants(
    SelectOpenStackTenant, name="select_multiple_openstack_tenants"
):
    value_field = StringListSerializer


class SelectOpenStackInstance(OptionType, name="select_openstack_instance"):
    value_field = serializers.CharField
    references_offering_type = OPENSTACK_INSTANCE_OFFERING


class SelectMultipleOpenStackInstances(
    SelectOpenStackInstance, name="select_multiple_openstack_instances"
):
    value_field = StringListSerializer
