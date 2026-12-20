"""Offering export: an offering and its parts as the document import reads.

The reverse of ``catalog.services.importing.import_offering_document``. Pure
reads: nothing here writes. ``export_offering_document`` builds the document
the export parameters ask for; ``exported_parts`` names what it holds.
Offering templates build their document from it too
(``offering_templates.views.ProviderOfferingTemplatesMixin``).
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from typing import Any

from rest_framework.request import Request

from waldur_mastermind.marketplace.catalog import (
    agent_configuration as agent_configuration_policy,
)
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import SITE_AGENT_OFFERING


def _decimal(value):
    """A number as the export writes it: a float, or None. Zero is a number."""
    return float(value) if value is not None else None


def export_offering_document(
    offering: catalog_models.Offering,
    params: Mapping[str, Any],
    *,
    request: Request | None,
) -> dict[str, Any]:
    """Build export data based on configuration parameters.

    ``request`` is read only for the plugin options: whether the caller may
    see the agent configuration. Without one, the deployment itself reads.
    """
    # Start with core offering data
    export_data: dict[str, Any] = {
        "offering": {
            "name": offering.name,
            "description": offering.description,
            "full_description": offering.full_description,
            "vendor_details": offering.vendor_details,
            "getting_started": offering.getting_started,
            "integration_guide": offering.integration_guide,
            "type": offering.type,
            "shared": offering.shared,
            "billable": offering.billable,
            "state": offering.get_state_display(),
            "category_name": offering.category.title if offering.category else None,
            "country": offering.country,
            "latitude": _decimal(offering.latitude),
            "longitude": _decimal(offering.longitude),
            "access_url": offering.access_url,
            "paused_reason": offering.paused_reason,
        }
    }

    # Not in an export: imported elsewhere, it would name the same backend
    # as this offering.
    if params.get("include_backend_id", False):
        export_data["offering"]["backend_id"] = offering.backend_id

    # Conditionally add offering fields based on parameters
    if params.get("include_attributes", True):
        export_data["offering"]["attributes"] = offering.attributes

    if params.get("include_options", True):
        export_data["offering"]["options"] = offering.options

    if params.get("include_resource_options", True):
        export_data["resource_options"] = offering.resource_options

    if params.get("include_plugin_options", True):
        export_data["plugin_options"] = offering.plugin_options
        # Without a request the deployment exports its own catalog
        # (``export_offerings``), which carries the configuration as stored,
        # of the one type that has one.
        exported = (
            agent_configuration_policy.get().export(request, offering)
            if request is not None
            else (
                offering.agent_configuration or None
                if offering.type == SITE_AGENT_OFFERING
                else None
            )
        )
        if exported is not None:
            export_data["agent_configuration"] = exported

    if params.get("include_secret_options", False):
        export_data["secret_options"] = offering.secret_options

    # Add related entities based on parameters
    # A deployment's catalog keeps what presets and resources name by uuid.
    include_uuids = params.get("include_part_uuids", False)
    if params.get("include_components", True):
        export_data["components"] = _components(offering, include_uuids)

    if params.get("include_plans", True):
        export_data["plans"] = _plans(offering, include_uuids)

    if params.get("include_screenshots", True):
        export_data["screenshots"] = _screenshots(offering)

    if params.get("include_files", True):
        export_data["files"] = _files(offering)

    if params.get("include_endpoints", True):
        export_data["endpoints"] = _endpoints(offering)

    if params.get("include_organization_groups", True):
        export_data["organization_groups"] = _organization_groups(offering)

    if params.get("include_terms_of_service", True):
        export_data["terms_of_service"] = _terms_of_service(offering)

    return export_data


def exported_parts(
    offering: catalog_models.Offering, params: Mapping[str, Any]
) -> list[str]:
    """Get list of exported component names."""
    exported_components = []

    if params.get("include_components", True):
        exported_components.extend([c.type for c in offering.components.all()])

    if params.get("include_plans", True):
        exported_components.append("plans")

    if params.get("include_screenshots", True):
        exported_components.append("screenshots")

    if params.get("include_files", True):
        exported_components.append("files")

    if params.get("include_endpoints", True):
        exported_components.append("endpoints")

    if params.get("include_organization_groups", True):
        exported_components.append("organization_groups")

    if params.get("include_terms_of_service", True):
        exported_components.append("terms_of_service")

    return exported_components


def _components(
    offering: catalog_models.Offering, include_uuids: bool = False
) -> list[dict[str, Any]]:
    """Export offering components."""
    components = []
    for component in offering.components.all():
        components.append(
            {
                **({"uuid": component.uuid.hex} if include_uuids else {}),
                "type": component.type,
                "name": component.name,
                "description": component.description,
                "billing_type": component.billing_type,
                "measured_unit": component.measured_unit,
                "unit_factor": float(component.unit_factor)
                if component.unit_factor
                else None,
                "limit_period": component.limit_period,
                "limit_amount": _decimal(component.limit_amount),
                "limit_increase_only": component.limit_increase_only,
                "article_code": component.article_code,
                "backend_id": component.backend_id,
                "min_value": _decimal(component.min_value),
                "max_value": _decimal(component.max_value),
                "max_available_limit": _decimal(component.max_available_limit),
                "default_limit": _decimal(component.default_limit),
                "spending_limit_periods": component.spending_limit_periods or {},
            }
        )
    return components


def _plans(
    offering: catalog_models.Offering, include_uuids: bool = False
) -> list[dict[str, Any]]:
    """Export offering plans."""
    plans = []
    for plan in offering.plans.all():
        plan_data = {
            **({"uuid": plan.uuid.hex} if include_uuids else {}),
            "name": plan.name,
            "description": plan.description,
            "unit_price": float(plan.unit_price) if plan.unit_price else 0,
            "unit": plan.unit,
            "archived": plan.archived,
            "max_amount": plan.max_amount,
            "article_code": plan.article_code,
            "backend_id": plan.backend_id,
            "components": [],
        }

        # Add plan components
        for plan_component in plan.components.all():
            plan_data["components"].append(
                {
                    "component_type": plan_component.component.type
                    if plan_component.component
                    else None,
                    "amount": plan_component.amount,
                    "price": float(plan_component.price)
                    if plan_component.price is not None
                    else 0,
                    "future_price": float(plan_component.future_price)
                    if plan_component.future_price is not None
                    else None,
                }
            )

        plans.append(plan_data)
    return plans


def _screenshots(offering: catalog_models.Offering) -> list[dict[str, Any]]:
    """Export offering screenshots."""
    screenshots = []
    for screenshot in offering.screenshots.all():
        screenshot_data = {
            "name": screenshot.name,
            "description": screenshot.description,
        }

        # Include base64 encoded image content
        if screenshot.image:
            try:
                with screenshot.image.open("rb") as image_file:
                    image_content = image_file.read()
                    screenshot_data["image_content"] = base64.b64encode(
                        image_content
                    ).decode("utf-8")
                    screenshot_data["image_filename"] = screenshot.image.name.split(
                        "/"
                    )[-1]
                    # Try to determine content type from file extension
                    if screenshot.image.name.lower().endswith(".png"):
                        screenshot_data["content_type"] = "image/png"
                    elif screenshot.image.name.lower().endswith((".jpg", ".jpeg")):
                        screenshot_data["content_type"] = "image/jpeg"
                    elif screenshot.image.name.lower().endswith(".gif"):
                        screenshot_data["content_type"] = "image/gif"
                    elif screenshot.image.name.lower().endswith(".svg"):
                        screenshot_data["content_type"] = "image/svg+xml"
                    elif screenshot.image.name.lower().endswith(".webp"):
                        screenshot_data["content_type"] = "image/webp"
                    else:
                        screenshot_data["content_type"] = "image/png"  # Default
            except Exception:
                # If file access fails, fall back to URL
                screenshot_data["image_url"] = screenshot.image.url

        screenshots.append(screenshot_data)
    return screenshots


def _files(offering: catalog_models.Offering) -> list[dict[str, Any]]:
    """Export offering files."""
    files = []
    for file_obj in offering.files.all():
        file_data = {
            "name": file_obj.name,
        }

        # Include base64 encoded file content
        if file_obj.file:
            try:
                with file_obj.file.open("rb") as file_content:
                    content = file_content.read()
                    file_data["file_content"] = base64.b64encode(content).decode(
                        "utf-8"
                    )
                    file_data["filename"] = file_obj.file.name.split("/")[-1]
                    # Try to determine content type from file extension
                    filename_lower = file_obj.file.name.lower()
                    if filename_lower.endswith(".pdf"):
                        file_data["content_type"] = "application/pdf"
                    elif filename_lower.endswith((".txt", ".md")):
                        file_data["content_type"] = "text/plain"
                    elif filename_lower.endswith(".json"):
                        file_data["content_type"] = "application/json"
                    elif filename_lower.endswith((".yml", ".yaml")):
                        file_data["content_type"] = "application/x-yaml"
                    else:
                        file_data["content_type"] = (
                            "application/octet-stream"  # Default binary
                        )
            except Exception:
                # If file access fails, fall back to URL
                file_data["file_url"] = file_obj.file.url

        files.append(file_data)
    return files


def _endpoints(offering: catalog_models.Offering) -> list[dict[str, Any]]:
    """Export offering access endpoints."""
    endpoints = []
    for endpoint in offering.endpoints.all():
        endpoints.append(
            {
                "name": endpoint.name,
                "url": endpoint.url,
            }
        )
    return endpoints


def _organization_groups(offering: catalog_models.Offering) -> list[dict[str, Any]]:
    """Export organization groups associations."""
    groups = []
    for group in offering.organization_groups.all():
        groups.append(
            {
                "name": group.name,
                "parent_name": group.parent.name if group.parent else None,
            }
        )
    return groups


def _terms_of_service(offering: catalog_models.Offering) -> list[dict[str, Any]]:
    """Export terms of service configurations."""
    terms_configs = []
    for terms_config in offering.terms_of_service_configs.all():
        terms_configs.append(
            {
                "terms_of_service": terms_config.terms_of_service,
                "terms_of_service_link": terms_config.terms_of_service_link,
                "version": terms_config.version,
                "is_active": terms_config.is_active,
                "requires_reconsent": terms_config.requires_reconsent,
                "grace_period_days": terms_config.grace_period_days,
            }
        )
    return terms_configs
