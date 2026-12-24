from __future__ import annotations

from typing import TYPE_CHECKING

from waldur_mastermind.marketplace.enums import (
    OPENSTACK_CORES_TYPE,
    OPENSTACK_RAM_TYPE,
    OPENSTACK_STORAGE_TYPE,
    OPENSTACK_TENANT_OFFERING,
)

if TYPE_CHECKING:
    # tach-ignore(type-only: annotation names the details of an invoice item; nothing is imported at runtime)
    from waldur_mastermind.invoices.structures import InvoiceDetailsDict

    # tach-ignore(type-only: annotations name the plan's and the offering's components; nothing is imported at runtime)
    from waldur_mastermind.marketplace.catalog.models import (
        OfferingComponent,
        PlanComponent,
    )

    # tach-ignore(type-only: annotations name the resource; nothing is imported at runtime)
    from waldur_mastermind.marketplace.resources.models import Resource


def get_component_name(plan_component: PlanComponent) -> str:
    """
    Get display name for a plan component.

    Args:
        plan_component: Plan component instance

    Returns:
        Component name for display purposes
    """
    component = plan_component.component
    if component is None:
        return ""
    if component.offering.type == OPENSTACK_TENANT_OFFERING:
        component_type = component.type
        if component_type == OPENSTACK_CORES_TYPE:
            return "CPU"
        elif component_type == OPENSTACK_RAM_TYPE:
            return "RAM"
        elif component_type == OPENSTACK_STORAGE_TYPE:
            return "storage"
        elif component_type.startswith("gigabytes_"):
            return f"{component_type.replace('gigabytes_', '')} storage"
    return component.name


def get_component_details(
    resource: Resource,
    plan_component: PlanComponent | None,
    offering_component: OfferingComponent | None = None,
    plan=None,
) -> InvoiceDetailsDict:
    """
    Generate detailed metadata for invoice items.

    Creates comprehensive details object containing resource, plan, offering,
    and component information for invoice line items. This metadata is used
    for reporting, analytics, and invoice item identification.

    Args:
        resource: Marketplace resource being billed
        plan_component: Plan component being billed (can be None if not found)
        offering_component: Offering component (used when plan_component is None)

    Returns:
        Dictionary containing detailed metadata for the invoice item
    """
    customer = resource.offering.customer
    service_provider = getattr(customer, "serviceprovider", None)
    # The plan the item is priced with: after a plan switch, usage accrued
    # under the previous period is still billed by the previous plan.
    if plan is None:
        plan = plan_component.plan if plan_component else resource.plan

    # Determine component details from plan_component or offering_component
    component_id = plan_component.id if plan_component else None
    component = plan_component.component if plan_component else offering_component
    component_type = component.type if component else ""
    component_name = component.name if component else ""

    return {
        "resource_name": resource.name,
        "resource_uuid": resource.uuid.hex,
        "plan_name": plan.name if plan else "",
        "plan_uuid": plan.uuid.hex if plan else "",
        "offering_type": resource.offering.type,
        "offering_name": resource.offering.name,
        "offering_uuid": resource.offering.uuid.hex,
        "service_provider_name": customer.name if customer else "",
        "service_provider_uuid": ""
        if not service_provider
        else service_provider.uuid.hex,
        "plan_component_id": component_id,
        "offering_component_type": component_type,
        "offering_component_name": component_name,
    }


def get_invoice_item_name(resource: Resource):
    """
    Generate display name for invoice items.

    Creates a descriptive name combining resource name, offering name,
    and plan name (if available) for invoice line items.

    Args:
        resource: Marketplace resource being billed

    Returns:
        String representation for invoice item display
    """
    if resource.plan:
        return f"{resource.name} ({resource.offering.name} / {resource.plan.name})"
    else:
        return f"{resource.name} ({resource.offering.name})"
