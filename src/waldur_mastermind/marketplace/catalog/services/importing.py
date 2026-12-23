"""Offering import: an exported offering document, or a filled-in offering
template, written as an offering with its components, plans and the rest.

``import_offering_document`` is the command; ``catalog.offering_checks.check_import_size`` bounds a
document before it is imported. Each section has its importer, and the
offering itself is imported in steps: its target organization, category and
row, its options and their checks, then the save. Values are converted to
the type of their model field and refused with the path of the value in the
document, so a bad file is a 400 that names the field, not a database error.
"""

from __future__ import annotations

import base64
import dataclasses
import datetime
import os
import re
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils.text import get_valid_filename
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions

from waldur_core.core import events as domain_events
from waldur_core.core import validators as core_validators
from waldur_core.core.permissions import has_staff_access
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import has_permission_on_any_source
from waldur_core.structure import models as structure_models
from waldur_core.structure import permissions as structure_permissions
from waldur_core.structure import utils as structure_utils
from waldur_mastermind.common.utils import prices_are_equal
from waldur_mastermind.marketplace import dependents, plugins
from waldur_mastermind.marketplace import option_registry as option_types
from waldur_mastermind.marketplace.catalog import (
    agent_configuration as agent_configuration_policy,
)
from waldur_mastermind.marketplace.catalog import events as catalog_events
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import (
    offering_checks,
    offering_resources,
    spending_periods,
)
from waldur_mastermind.marketplace.catalog import permissions as catalog_permissions
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.catalog.options import (
    display_limits,
    option_order,
)
from waldur_mastermind.marketplace.catalog.services._common import OfferingActor
from waldur_mastermind.marketplace.catalog.services._import_values import (
    _clean_html_values,
    _import_error,
    _import_fields,
    _import_list,
    _import_lookup,
    _import_mapping,
    _import_value,
    _pinned_uuid,
)
from waldur_mastermind.marketplace.catalog.services.components import (
    update_offering_component,
)
from waldur_mastermind.marketplace.catalog.services.configuration import (
    _check_options_stay_paired,
    _paired,
)
from waldur_mastermind.marketplace.enums import (
    SWAPPABLE_OFFERING_TYPES,
    BillingTypes,
    normalize_offering_type,
)
from waldur_mastermind.marketplace.import_fields import (
    COMPONENT_IMPORT_FIELDS,
    ENDPOINT_IMPORT_FIELDS,
    OFFERING_IMPORT_FIELDS,
    PLAN_COMPONENT_IMPORT_FIELDS,
    PLAN_IMPORT_FIELDS,
    TERMS_OF_SERVICE_IMPORT_FIELDS,
)

#: The fields the API cleans as HTML when it stores them.
_OFFERING_HTML_FIELDS = ("description", "full_description", "vendor_details")
_PLAN_HTML_FIELDS = ("description",)

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise


@dataclasses.dataclass(frozen=True)
class _PartGate:
    """The permissions an import needs for the parts of an offering it writes.

    Creating an offering takes CREATE_OFFERING, whatever comes with it. On an
    existing offering each part has its own permission in the API, held on the
    same objects here, and asked for only when the import changes that part: an
    unchanged export imports back without them. A system actor has no caller to
    check.
    """

    offering: catalog_models.Offering
    created: bool
    actor: OfferingActor

    @property
    def is_open(self) -> bool:
        return self.created or self.actor.is_system

    def require(
        self,
        permission: PermissionEnum,
        sources: list[str] = catalog_permissions.OFFERING_ADMIN_SOURCES,
        binding_on_path: bool = False,
    ) -> None:
        if self.is_open or has_permission_on_any_source(
            self.actor.request,
            permission,
            self.offering,
            sources,
            binding_on_path=binding_on_path,
        ):
            return
        raise rf_exceptions.PermissionDenied(
            _("This import changes what takes the %s permission on the offering.")
            % permission.value
        )

    def require_owner(self) -> None:
        """Files and organization groups: an owner of the organization."""
        if self.is_open:
            return
        try:
            structure_permissions.is_owner(self.actor.request, None, self.offering)
        except rf_exceptions.PermissionDenied:
            raise rf_exceptions.PermissionDenied(
                _(
                    "This import changes files or organization groups, which "
                    "takes an owner of the organization."
                )
            ) from None

    def components(self) -> None:
        """Before a component changes."""
        offering_checks.check_offering_owns_components(self.offering)
        self.require(PermissionEnum.UPDATE_OFFERING_COMPONENTS, binding_on_path=True)

    def plans(self, permission: PermissionEnum) -> None:
        """Before a plan or a price of it changes."""
        offering_checks.check_offering_owns_plans(self.offering)
        self.require(permission, ["customer"])


def _import_plugin_options(offering, import_data, params, actor, warnings):
    plugin_options = import_data.get("plugin_options")
    agent_configuration = import_data.get("agent_configuration")
    # Checked before anything reads them: the legacy settings move below
    # treats both as mappings.
    for section, value in (
        ("plugin_options", plugin_options),
        ("agent_configuration", agent_configuration),
    ):
        if value is not None and not isinstance(value, dict):
            raise rf_exceptions.ValidationError({section: _("Expected a mapping.")})
    policy = agent_configuration_policy.get()
    # What the caller may see of the configuration: taking a right guess of a
    # hidden one for an unchanged export would confirm it.
    visible = (
        offering.agent_configuration or {}
        if actor.is_system
        else policy.export(actor.request, offering)
    )

    def unchanged():
        return plugin_options in (
            None,
            offering.plugin_options,
        ) and agent_configuration in (None, visible)

    same = bool(offering.pk) and unchanged()
    if offering.pk and not same:
        _check_integration_import(offering, plugin_options or {}, actor)
    plugin_options, agent_configuration = policy.import_prepare(
        offering, agent_configuration, plugin_options, warnings
    )
    if same:
        if unchanged():
            return
        # Legacy settings among the stored plugin options were moved.
        _check_integration_import(offering, plugin_options or {}, actor)

    if plugin_options is not None:
        plugin_options = _validated_import_options(
            catalog_serializers.MergedPluginOptionsSerializer,
            plugin_options,
            "plugin_options",
            warnings,
        )
        existing = offering if offering.pk else None
        # A deployment loading its own catalog sets what staff may set.
        if not actor.is_system:
            # As in update_integration: a staff user's token without the staff
            # scope acts without staff (#980).
            if existing and not has_staff_access(actor.request):
                # An import replaces plugin_options as a whole, so leaving a
                # staff-only option out would clear it; keep the current value.
                for key in offering_checks.STAFF_ONLY_PLUGIN_OPTIONS:
                    if key in existing.plugin_options and key not in plugin_options:
                        plugin_options[key] = existing.plugin_options[key]
            offering_checks.check_staff_only_plugin_options(
                actor.request, existing, plugin_options, replace=True
            )
        stored_scope = existing and existing.plugin_options.get("account_scope")
        if stored_scope and "account_scope" not in plugin_options:
            # Left out, it would be cleared, which switches it: refused when
            # the document asks for it (_check_integration_import).
            plugin_options["account_scope"] = stored_scope
            warnings.append(
                _(
                    "The document has no account_scope, so the offering keeps "
                    "its own: change it with update_integration."
                )
            )
        offering_checks.check_uses_robot_accounts(existing, plugin_options)
        offering_checks.check_api_key_options(existing, plugin_options)
        offering.plugin_options = plugin_options

    if agent_configuration is not None:
        # The file's components count only when they are imported with it;
        # otherwise the configuration could name a component never created.
        imported_components = (
            import_data.get("components") or []
            if params.get("import_components", True)
            else []
        )
        # A component without a type names nothing the configuration could.
        component_types = {
            component["type"]
            for component in imported_components
            if isinstance(component, dict) and isinstance(component.get("type"), str)
        }
        if offering.pk:
            component_types.update(offering.components.values_list("type", flat=True))
        offering.agent_configuration = agent_configuration_policy.get().import_validate(
            offering, agent_configuration, component_types
        )


def _import_local_plugin_options(offering, plugin_options, actor, warnings):
    """Of plugin options that another Waldur sets, write the ones this Waldur
    sets itself; the others stay, with a warning when they differ."""
    plugin_options = _import_mapping(plugin_options, "plugin_options")
    local = plugins.manager.get_local_plugin_options(offering.type)
    stored = offering.plugin_options or {}
    changes = {
        key: value
        for key, value in plugin_options.items()
        if key not in stored or stored[key] != value
    }
    if changes.keys() - local:
        _warn_synced(["plugin_options"], warnings)
    changes = {key: value for key, value in changes.items() if key in local}
    if not changes:
        return
    _check_integration_import(offering, {}, actor)
    changes = _validated_import_options(
        catalog_serializers.MergedPluginOptionsSerializer,
        changes,
        "plugin_options",
        warnings,
        instance=offering,
    )
    offering.plugin_options = {**stored, **changes}


def _check_integration_import(offering, plugin_options, actor):
    """Hold an overwriting import to what update_integration allows.

    Creating an offering only needs CREATE_OFFERING, but replacing the
    options of an existing one is an integration change.
    """
    if not actor.is_system and not catalog_permissions.can_see_secret_options(
        actor.request, offering
    ):
        raise rf_exceptions.PermissionDenied(
            _(
                "You do not have permission to change the integration "
                "settings of this offering."
            )
        )
    if "account_scope" in plugin_options and plugin_options[
        "account_scope"
    ] != offering.plugin_options.get("account_scope", ""):
        # Switching account scope may have to back existing accounts with
        # the provider's; update_integration does that, an import does not.
        raise rf_exceptions.ValidationError(
            {
                "plugin_options": _(
                    "Change account_scope with update_integration, not by "
                    "importing over the offering."
                )
            }
        )


def _validated_import_options(
    serializer_class, options, section, warnings, instance=None
):
    """Validate one imported options section, keeping only the keys it names.

    A key no serializer declares is dropped, as an update through the API
    would drop it, and reported as a warning. ``instance`` is the offering
    for the checks that look at it.
    """
    if not isinstance(options, dict):
        raise rf_exceptions.ValidationError({section: _("Expected a mapping.")})
    serializer = serializer_class(instance, data=options)
    if not serializer.is_valid():
        raise rf_exceptions.ValidationError({section: serializer.errors})
    dropped = sorted(set(options) - set(serializer.fields))
    if dropped:
        warnings.append(
            _("Unknown %(section)s were not imported: %(keys)s")
            % {"section": section.replace("_", " "), "keys": ", ".join(dropped)}
        )
    validated = {}
    for key, value in serializer.validated_data.items():
        # Unnamed keys would arrive as the serializer's defaults.
        if key not in options:
            continue
        if isinstance(value, datetime.date | datetime.datetime):
            value = value.isoformat()
        validated[key] = value
    return validated


def _import_offering_components(
    offering, components_data, gate: _PartGate, pin_uuids: bool = False
):
    """Import offering components. A component the offering has already is
    changed through ``update_offering_component``, so what is built on it
    refuses the change as it refuses it through the API. One the offering
    has not is created, with the document's uuid when ``pin_uuids``."""
    warnings: list[StrOrPromise] = []
    shown = display_limits.display_limit_options(offering.resource_options)

    for index, component_data in enumerate(components_data):
        path = f"components[{index}]"
        component_type = _import_lookup(
            catalog_models.OfferingComponent, component_data, "type", path
        )
        values = _import_fields(
            catalog_models.OfferingComponent,
            component_data,
            COMPONENT_IMPORT_FIELDS,
            path,
        )
        component = offering.components.filter(type=component_type).first()
        created = component is None
        if created:
            component = catalog_models.OfferingComponent.objects.create(
                offering=offering,
                type=component_type,
                **values,
                **_pinned_uuid(
                    catalog_models.OfferingComponent, component_data, path, pin_uuids
                ),
            )
        if created:
            gate.components()

        option = shown.get(component_type)
        billing_type = values.get("billing_type", component.billing_type)
        if "spending_limit_periods" in component_data:
            # Checked as the component API checks it: periods suit only a
            # usage-billed component, and not one a resource option
            # already shows the limit of.
            try:
                periods = spending_periods.validate_component_periods(
                    component_data["spending_limit_periods"], billing_type
                )
            except rf_exceptions.ValidationError as error:
                raise rf_exceptions.ValidationError(
                    {f"{path}.spending_limit_periods": error.detail}
                )
            if periods and option:
                raise _import_error(
                    f"{path}.spending_limit_periods",
                    _(
                        "Resource option %s is shown as the limit of this "
                        "component, so it cannot take spending limits."
                    )
                    % option,
                )
            values["spending_limit_periods"] = periods
            if created:
                component.spending_limit_periods = periods
                component.save(update_fields=["spending_limit_periods"])
        if option and billing_type != BillingTypes.USAGE:
            raise _import_error(
                f"{path}.billing_type",
                _(
                    "Component %(component)s is used by resource option "
                    "%(option)s; change or remove that option first."
                )
                % {"component": component_type, "option": option},
            )
        # The import does not carry is_prepaid, so the only way it makes a
        # component prepaid without one-time billing is by moving a prepaid
        # component to another type; see _validate_prepaid_billing_type.
        if (
            not created
            and component.is_prepaid
            and billing_type != component.billing_type
            and billing_type != BillingTypes.ONE_TIME
        ):
            raise _import_error(
                f"{path}.billing_type",
                _("Only one-time components can be prepaid."),
            )

        if not created:
            changes = {
                name: value
                for name, value in values.items()
                if getattr(component, name) != value
            }
            if changes:
                gate.components()
                update_offering_component(
                    component=component, changes=changes, user=gate.actor.user
                )

    return warnings


def _plan_changes(plan, values, user, warnings):
    """The changes ``values`` make to an existing plan, checked as the plan
    API checks them: a new unit while resources use the plan passes
    ``PLAN_UNIT_CHANGED``, and archiving it passes ``PLAN_ARCHIVED``. An
    archived plan stays archived, as no plan command brings one back."""
    changes = {
        name: value for name, value in values.items() if getattr(plan, name) != value
    }
    offering_checks.check_plan_unit_in_use(plan, changes, user)
    if changes.get("archived"):
        dependents.guard(dependents.Changes.PLAN_ARCHIVED, plan, user)
    elif "archived" in changes:
        del changes["archived"]
        warnings.append(_("Plan '%s' is archived, and stays so.") % plan.name)
    return changes


def _next_price(plan_component):
    """What the row costs from the next billing period on."""
    if plan_component.future_price is None:
        return plan_component.price
    return plan_component.future_price


def _plan_component_changes(plan_component, values, plan_in_use, warnings):
    """The changes ``values`` make to a plan's price row.

    While resources use the plan its ``price``, which they are billed now, is
    left alone, as ``update_plan_prices`` leaves it. The document's future
    price, or else its price, applies from the next billing period. A future
    price outlives the period it took effect in, so the document is compared
    with what the row costs next, not with each column.
    """
    changes = {
        name: value
        for name, value in values.items()
        if getattr(plan_component, name) != value
    }
    if not plan_in_use:
        if "price" in changes and values.get("future_price") is None:
            # One left from an earlier change would replace the new price.
            changes["future_price"] = None
        return changes
    changes.pop("price", None)
    changes.pop("future_price", None)
    new_price = values.get("future_price")
    if new_price is None:
        new_price = values.get("price")
    if new_price is None or prices_are_equal(_next_price(plan_component), new_price):
        return changes
    changes["future_price"] = new_price
    if not prices_are_equal(plan_component.price, new_price):
        warnings.append(
            _(
                "Plan '%(plan)s' is in use, so the new price of %(component)s "
                "applies from the next billing period."
            )
            % {
                "plan": plan_component.plan.name,
                "component": plan_component.component.type,
            }
        )
    return changes


def _import_offering_plans(
    offering, plans_data, gate: _PartGate, pin_uuids: bool = False
):
    """Import offering plans, matched by name. One the offering has not is
    created, with the document's uuid when ``pin_uuids``."""
    warnings: list[StrOrPromise] = []

    for index, plan_data in enumerate(plans_data):
        path = f"plans[{index}]"
        plan_name = _import_lookup(catalog_models.Plan, plan_data, "name", path)
        values = _import_fields(
            catalog_models.Plan, plan_data, PLAN_IMPORT_FIELDS, path
        )
        # A name is not unique among an offering's plans.
        named = list(offering.plans.filter(name=plan_name)[:2])
        if len(named) > 1:
            raise _import_error(
                f"{path}.name", _("The offering has several plans of this name.")
            )
        plan = named[0] if named else None
        created = plan is None
        _clean_html_values(
            catalog_models.Plan, values, _PLAN_HTML_FIELDS, path, stored=plan
        )
        if plan is None:
            plan = catalog_models.Plan.objects.create(
                offering=offering,
                name=plan_name,
                **values,
                **_pinned_uuid(catalog_models.Plan, plan_data, path, pin_uuids),
            )
        plan_in_use = not created and offering_resources.get().plan_has_resources(plan)

        if created:
            gate.plans(PermissionEnum.CREATE_OFFERING_PLAN)
        else:
            changes = _plan_changes(plan, values, gate.actor.user, warnings)
            if "archived" in changes:
                gate.plans(PermissionEnum.ARCHIVE_OFFERING_PLAN)
            if changes.keys() - {"archived"}:
                gate.plans(PermissionEnum.UPDATE_OFFERING_PLAN)
            if changes:
                for name, value in changes.items():
                    setattr(plan, name, value)
                plan.save(update_fields=list(changes))

        # Import plan components
        components_path = f"{path}.components"
        plan_components_data = _import_list(plan_data, "components", components_path)
        for component_index, component_data in enumerate(plan_components_data):
            component_path = f"{components_path}[{component_index}]"
            component_type = component_data.get("component_type")
            if component_type is None or component_type == "":
                continue
            component_type = _import_value(
                catalog_models.OfferingComponent._meta.get_field("type"),
                component_type,
                f"{component_path}.component_type",
            )
            component_values = _import_fields(
                catalog_models.PlanComponent,
                component_data,
                PLAN_COMPONENT_IMPORT_FIELDS,
                component_path,
            )
            try:
                component = offering.components.get(type=component_type)
            except catalog_models.OfferingComponent.DoesNotExist:
                warnings.append(
                    f"Component type '{component_type}' not found for plan '{plan.name}'"
                )
                continue

            plan_component, created = (
                catalog_models.PlanComponent.objects.get_or_create(
                    plan=plan,
                    component=component,
                    # A plan in use gets a new price row at zero, as
                    # update_plan_prices adds one: its price comes next period.
                    defaults={} if plan_in_use else component_values,
                )
            )
            if created:
                gate.plans(PermissionEnum.UPDATE_OFFERING_PLAN)

            if plan_in_use or not created:
                changes = _plan_component_changes(
                    plan_component, component_values, plan_in_use, warnings
                )
                if changes:
                    gate.plans(PermissionEnum.UPDATE_OFFERING_PLAN)
                    for name, value in changes.items():
                        setattr(plan_component, name, value)
                    plan_component.save(update_fields=list(changes))

    return warnings


def _holds_content(stored, content) -> bool:
    """Whether the file field ``stored`` holds this base64 content already."""
    if not stored:
        return False
    try:
        # Decoded and measured first: a stored file is read only for a
        # document that carries as much, not once per entry of a few bytes.
        decoded = base64.b64decode(content)
        if stored.size != len(decoded):
            return False
        with stored.open("rb") as stored_file:
            return stored_file.read() == decoded
    except (OSError, TypeError, ValueError):
        # Unreadable on either side: let the import write it, or warn.
        return False


def _is_stored_as(stored, filename) -> bool:
    """Whether ``stored`` may be what storing a file as ``filename`` gave: the
    storage tidies the name, and adds a suffix to one that is taken."""
    if not isinstance(filename, str):
        return False
    stem, extension = os.path.splitext(get_valid_filename(os.path.basename(filename)))
    return bool(
        re.fullmatch(
            rf"{re.escape(stem)}(_[a-zA-Z0-9]{{7}})?{re.escape(extension)}",
            os.path.basename(stored.name),
        )
    )


def _import_offering_screenshots(offering, screenshots_data, gate: _PartGate):
    """Import offering screenshots."""
    warnings: list[StrOrPromise] = []

    for index, screenshot_data in enumerate(screenshots_data):
        path = f"screenshots[{index}]"
        # The name identifies the screenshot within the offering.
        screenshot_name = _import_lookup(
            catalog_models.Screenshot, screenshot_data, "name", path
        )
        values = _import_fields(
            catalog_models.Screenshot, screenshot_data, ("description",), path
        )
        description = values.get("description", "")
        existing = offering.screenshots.filter(name=screenshot_name).first()
        image_content = screenshot_data.get("image_content")
        if existing is None:
            gate.require(PermissionEnum.CREATE_OFFERING_SCREENSHOT, ["customer"])
        else:
            # The image's file is named after the screenshot, whatever name
            # the document gives it.
            if image_content and _holds_content(existing.image, image_content):
                image_content = None
            if (
                image_content
                or values.get("description", existing.description)
                != existing.description
            ):
                gate.require(PermissionEnum.UPDATE_OFFERING_SCREENSHOT, ["customer"])

        # Check if we have base64 content to import
        if image_content:
            try:
                # Decode base64 content
                image = base64.b64decode(image_content)
                filename = (
                    screenshot_data.get("image_filename") or f"{screenshot_name}.png"
                )

                # Create screenshot with content
                screenshot, created = catalog_models.Screenshot.objects.get_or_create(
                    offering=offering,
                    name=screenshot_name,
                    defaults={"description": description},
                )

                # Save the image content
                screenshot.image.save(filename, ContentFile(image), save=True)

                if not created and "description" in values:
                    screenshot.description = description
                    screenshot.save()

            except Exception as e:
                warnings.append(
                    f"Failed to import screenshot '{screenshot_name}': {str(e)}"
                )
        else:
            # No base64 content, just create metadata entry
            screenshot, created = catalog_models.Screenshot.objects.get_or_create(
                offering=offering,
                name=screenshot_name,
                defaults={"description": description},
            )
            if not created and "description" in values:
                screenshot.description = description
                screenshot.save()

            if "image_url" in screenshot_data:
                warnings.append(
                    f"Screenshot '{screenshot_name}' imported without content (URL reference only)"
                )

    return warnings


def _import_offering_files(offering, files_data, gate: _PartGate):
    """Import offering files."""
    warnings: list[StrOrPromise] = []

    for index, file_data in enumerate(files_data):
        # The name identifies the file within the offering.
        file_name = _import_lookup(
            catalog_models.OfferingFile, file_data, "name", f"files[{index}]"
        )
        existing = offering.files.filter(name=file_name).first()
        content = file_data.get("file_content")
        if (
            existing
            and content
            and (
                not file_data.get("filename")
                or _is_stored_as(existing.file, file_data["filename"])
            )
            and _holds_content(existing.file, content)
        ):
            continue
        if content or existing is None:
            gate.require_owner()

        # Check if we have base64 content to import
        if content:
            try:
                # Decode base64 content
                decoded = base64.b64decode(content)
                filename = file_data.get("filename") or file_name

                # Create or update file with content
                offering_file, created = (
                    catalog_models.OfferingFile.objects.get_or_create(
                        offering=offering, name=file_name, defaults={}
                    )
                )

                # Save the file content
                offering_file.file.save(filename, ContentFile(decoded), save=True)

            except Exception as e:
                warnings.append(f"Failed to import file '{file_name}': {str(e)}")
        else:
            # No base64 content, just create metadata entry
            offering_file, created = catalog_models.OfferingFile.objects.get_or_create(
                offering=offering, name=file_name, defaults={}
            )

            if "file_url" in file_data:
                warnings.append(
                    f"File '{file_name}' imported without content (URL reference only)"
                )

    return warnings


def _import_offering_endpoints(offering, endpoints_data, gate: _PartGate):
    """Import offering access endpoints."""
    warnings: list[StrOrPromise] = []

    for index, endpoint_data in enumerate(endpoints_data):
        path = f"endpoints[{index}]"
        endpoint_name = _import_lookup(
            catalog_models.OfferingAccessEndpoint, endpoint_data, "name", path
        )
        values = _import_fields(
            catalog_models.OfferingAccessEndpoint,
            endpoint_data,
            ENDPOINT_IMPORT_FIELDS,
            path,
        )
        if "url" in values:
            # Held to the provider's allowed domains like an endpoint added
            # through the API; the field validators check only the URL.
            try:
                offering_checks.check_endpoint_url(offering, values["url"])
            except rf_exceptions.ValidationError as error:
                detail = error.detail
                message = detail[0] if isinstance(detail, list) else str(detail)
                raise _import_error(f"{path}.url", message) from None
        endpoint, created = catalog_models.OfferingAccessEndpoint.objects.get_or_create(
            offering=offering,
            name=endpoint_name,
            defaults=values,
        )

        if created:
            gate.require(PermissionEnum.ADD_OFFERING_ENDPOINT)
        elif values.get("url", endpoint.url) != endpoint.url:
            gate.require(PermissionEnum.UPDATE_OFFERING_ENDPOINT)
            endpoint.url = values["url"]
            endpoint.save()

    return warnings


def _import_organization_groups(offering, groups_data, gate: _PartGate):
    """Import organization groups associations."""
    warnings: list[StrOrPromise] = []

    for index, group_data in enumerate(groups_data):
        # A group is referenced by name, so an entry without one is unusable.
        group_name = _import_lookup(
            structure_models.OrganizationGroup,
            group_data,
            "name",
            f"organization_groups[{index}]",
        )
        try:
            group = structure_models.OrganizationGroup.objects.get(name=group_name)
        except structure_models.OrganizationGroup.DoesNotExist:
            warnings.append(f"Organization group with name '{group_name}' not found")
            continue
        if not offering.organization_groups.filter(pk=group.pk).exists():
            gate.require_owner()
            offering.organization_groups.add(group)

    return warnings


def _existing_terms(offering, values, written):
    """The terms of ``offering`` that ``values`` describe again, if any.

    Terms are known by their version, and those without one by their text:
    users accepted that text, so a new one is new terms beside the old.
    ``written`` are the rows this import wrote already; two entries never
    share a row, or the second would replace what the first says.
    """

    def same_text(terms):
        return all(
            getattr(terms, name) == values.get(name, "")
            for name in ("terms_of_service", "terms_of_service_link")
        )

    version = values.get("version", "")
    candidates = list(
        offering.terms_of_service_configs.filter(version=version).exclude(
            pk__in=written
        )
    )
    matching = [terms for terms in candidates if same_text(terms)]
    if matching or not version:
        candidates = matching
    active = values.get("is_active", False)
    candidates.sort(key=lambda terms: terms.is_active != active)
    return candidates[0] if candidates else None


def _import_terms_of_service(offering, terms_data, gate: _PartGate):
    """Import terms of service configurations. They take UPDATE_OFFERING, which
    overwriting the offering took already."""
    warnings: list[StrOrPromise] = []
    written: list[int] = []

    for index, terms_config_data in enumerate(terms_data):
        values = _import_fields(
            catalog_models.OfferingTermsOfService,
            terms_config_data,
            TERMS_OF_SERVICE_IMPORT_FIELDS,
            f"terms_of_service[{index}]",
        )
        existing = _existing_terms(offering, values, written)
        # Deactivate existing active terms if we're importing a new active one
        if values.get("is_active", False):
            offering.terms_of_service_configs.filter(is_active=True).exclude(
                pk=existing.pk if existing else None
            ).update(is_active=False)

        if existing is None:
            created = catalog_models.OfferingTermsOfService.objects.create(
                offering=offering, **values
            )
            written.append(created.pk)
            continue
        written.append(existing.pk)
        changes = {
            name: value
            for name, value in values.items()
            if getattr(existing, name) != value
        }
        # Fixed once the terms exist, as in the terms API: asking again for
        # terms accepted long ago would revoke the consents at once.
        if "requires_reconsent" in changes:
            del changes["requires_reconsent"]
            warnings.append(
                _(
                    "Whether terms of service ask for consent again is not "
                    "changed on existing terms: give them a new version."
                )
            )
        if changes:
            for name, value in changes.items():
                setattr(existing, name, value)
            existing.save()

    return warnings


def _import_offering_data(import_data, params, actor: OfferingActor):
    """Import the offering itself; returns the gate for its parts, which holds
    the offering as saved and whether it was created, and the warnings."""
    offering_data = _import_mapping(import_data.get("offering"), "offering")
    offering_values = _import_fields(
        catalog_models.Offering, offering_data, OFFERING_IMPORT_FIELDS, "offering"
    )
    # An export from an earlier release may carry a legacy type name.
    if "type" in offering_values:
        offering_values["type"] = normalize_offering_type(offering_values["type"])
    # The name identifies the offering, both for the user and for the
    # lookup of the offering an overwriting import updates.
    offering_values["name"] = _import_lookup(
        catalog_models.Offering, offering_data, "name", "offering"
    )
    warnings: list[StrOrPromise] = []
    customer = _target_customer(params, actor.user)
    structure_utils.check_customer_blocked_or_archived(customer)
    category = _target_category(params, offering_data, warnings)
    offering, created = _target_offering(
        offering_values, customer, category, params, actor, warnings
    )

    gate = _PartGate(offering, created, actor)
    synced = _synced_fields(offering, created)

    if not created and offering_values.get("type", offering.type) != offering.type:
        _check_type_change(offering, offering_values["type"])
    if any(
        offering_values.get(name, getattr(offering, name)) != getattr(offering, name)
        for name in ("latitude", "longitude")
    ):
        gate.require(PermissionEnum.UPDATE_OFFERING_LOCATION)

    # Update offering fields
    for name, value in offering_values.items():
        setattr(offering, name, value)

    # Imported offerings are set to DRAFT state for security: users must use
    # proper state transition actions (activate, pause, etc.) after import.
    # A deployment reloading its catalog keeps the state of an offering it
    # has (``keep_state``); it moves the state through the state commands.
    if created or not params.get("keep_state", False):
        if not created and offering.state != catalog_models.Offering.States.DRAFT:
            # As the draft action: it withdraws the offering.
            dependents.guard(
                dependents.Changes.OFFERING_WITHDRAWN, offering, actor.user
            )
        offering.state = catalog_models.Offering.States.DRAFT

    # Set optional project
    project = params.get("project")
    if project and project != offering.project:
        # The offering can be ordered in its project, so another
        # organization's project would open it to that organization.
        if project.customer_id != customer.id:
            raise rf_exceptions.ValidationError(
                {"project": [_("The project belongs to another organization.")]}
            )
        if gate.is_open:
            offering.project = project
        else:
            # As ``billable`` and ``shared``: the API sets it only when it
            # creates an offering, and it opens the offering to the project.
            warnings.append(
                _(
                    "The project was not imported: an import does not change "
                    "the project of an existing offering."
                )
            )

    # Update JSON fields based on import parameters
    # Note: plugin_options, secret_options, and resource_options are exported
    # at the import_data level (sibling to "offering"), not inside offering_data
    # A null JSON section keeps the current value: the columns are not nullable.
    # Imported options go through the same serializers as create and
    # update_integration, so an import cannot store what the API refuses.
    if params.get("import_plugin_options", True):
        if "plugin_options" in synced:
            _import_local_plugin_options(
                offering, import_data.get("plugin_options"), actor, warnings
            )
        else:
            _import_plugin_options(offering, import_data, params, actor, warnings)
    if (
        params.get("import_secret_options", False)
        and import_data.get("secret_options") is not None
    ):
        _import_secret_options(offering, import_data, actor, warnings)
    forms_changed = _import_option_forms(
        offering, offering_data, import_data, gate, synced, warnings
    )
    _save_imported_offering(offering, actor)
    if forms_changed and not created:
        # As the option commands: resources get the values of the options
        # they lack.
        domain_events.publish(
            catalog_events.OfferingResourceOptionsChanged(offering=offering)
        )
    return gate, warnings


def _synced_fields(offering, created) -> frozenset[str]:
    """The fields of an existing offering that its source elsewhere writes."""
    if created:
        return frozenset()
    return plugins.manager.get_synced_offering_fields(offering.type)


def _check_type_change(offering, offering_type):
    """As ``change_offering_type``: only basic and site-agent offerings
    change type, and only into each other."""
    if offering_type not in SWAPPABLE_OFFERING_TYPES:
        raise rf_exceptions.ValidationError(
            {"type": [_("Offering type %s cannot be swapped to.") % offering_type]}
        )
    offering_checks.check_offering_type_swap(offering)


def _target_customer(params, user):
    """The organization named in ``params``, or else the user's first."""
    customer = params.get("customer")
    if not customer:
        try:
            customer = user.customer_permissions.first().customer
        except (AttributeError, IndexError):
            raise rf_exceptions.ValidationError("No target customer specified or found")
    return customer


def _target_category(params, offering_data, warnings):
    """The category named in ``params``, else the export's, else the first."""
    # Determine target category - prioritize explicit parameter over export data
    category = params.get("category")  # This gets the explicitly provided category

    if not category:
        # If no explicit category provided, try to use category from export data
        category_name = offering_data.get("category_name")
        if category_name:
            try:
                category = catalog_models.Category.objects.get(title=category_name)
            except catalog_models.Category.DoesNotExist:
                warnings.append(
                    f"Category with name '{category_name}' not found, using first available category"
                )
                category = catalog_models.Category.objects.first()
            except catalog_models.Category.MultipleObjectsReturned:
                raise rf_exceptions.ValidationError(
                    f"Multiple categories match title '{category_name}'. Resolve "
                    "the duplicate category titles, or specify the target category "
                    "explicitly via the 'category' parameter."
                )

    # If we still don't have a category, try to get the first available one
    if not category:
        category = catalog_models.Category.objects.first()
        if category:
            warnings.append(
                "No category specified or found in export data, using first available category"
            )

    if not category:
        raise rf_exceptions.ValidationError("No target category specified or found")
    return category


def _target_offering(offering_values, customer, category, params, actor, warnings):
    """The offering the import writes: the organization's offering of that
    name, locked, when it may be overwritten, or a new one; and whether it is
    new. An existing offering keeps its backend ID."""
    # Check if offering exists
    offering_name = offering_values["name"]
    # ``offering_uuid`` pins the offering: the one with that UUID is updated,
    # whatever its name now, or it is created with that UUID. Otherwise the
    # organization's offering of that name is updated.
    offering_uuid = params.get("offering_uuid")
    lookup = (
        {"uuid": offering_uuid}
        if offering_uuid
        else {"name": offering_name, "customer": customer}
    )
    # Locked for the rest of the import, which runs in one transaction and
    # saves the whole row: what it keeps of the offering must be what is
    # stored now, or it would undo a change made meanwhile.
    existing_offering = (
        catalog_models.Offering.objects.select_for_update(of=("self",))
        .filter(**lookup)
        .first()
    )

    _clean_html_values(
        catalog_models.Offering,
        offering_values,
        _OFFERING_HTML_FIELDS,
        "offering",
        stored=existing_offering,
    )
    if existing_offering:
        if not params.get("overwrite_existing", False):
            raise rf_exceptions.ValidationError(
                f"Offering '{offering_name}' already exists. Set overwrite_existing=True to update it."
            )
        # As the offering API: an archived offering is not edited.
        offering_checks.check_offering_editable(existing_offering)
        if existing_offering.customer_id != customer.id:
            # Moving an offering carries its resources' billing along; that
            # is move_offering's, not an import's.
            raise rf_exceptions.ValidationError(
                {
                    "customer": [
                        _(
                            "Offering %(uuid)s belongs to another organization; "
                            "move it with move_offering."
                        )
                        % {"uuid": existing_offering.uuid.hex}
                    ]
                }
            )
        # Overwriting changes the offering, so it takes what update_overview
        # takes, not only CREATE_OFFERING.
        if not actor.is_system:
            catalog_permissions.can_update_offering(
                actor.request, None, existing_offering
            )
        _keep_stored_values(existing_offering, offering_values, actor, warnings)
        return existing_offering, False
    # As the offering create API: only a service provider offers.
    if not catalog_models.ServiceProvider.objects.filter(customer=customer).exists():
        raise rf_exceptions.ValidationError(
            {"customer": [_("Customer should be a service provider.")]}
        )
    offering = catalog_models.Offering(customer=customer, category=category)
    if offering_uuid:
        offering.uuid = UUID(str(offering_uuid))
    return offering, True


def _keep_stored_values(offering, offering_values, actor, warnings):
    """Take out of ``offering_values`` what an import leaves alone on an
    existing offering, with a warning for each value that differs."""
    # The backend ID ties the offering to its backend, which may be using it
    # already: change it with update_overview. Only a new offering takes it
    # from an import, as one created from an offering template does.
    backend_id = offering_values.pop("backend_id", None)
    if backend_id is not None and backend_id != offering.backend_id:
        warnings.append(
            _(
                "The backend ID was not imported: an import does not "
                "change the backend ID of an existing offering."
            )
        )
    # The API sets these when it creates an offering and never again: whether
    # it is invoiced, and whether every organization may order it. The catalog
    # file of a deployment does change them.
    if not actor.is_system:
        kept = [
            name
            for name in ("billable", "shared")
            if offering_values.pop(name, getattr(offering, name))
            != getattr(offering, name)
        ]
        if kept:
            warnings.append(
                _(
                    "Not imported: %s. An import does not change whether an "
                    "existing offering is billable or shared."
                )
                % ", ".join(kept)
            )
    synced = _synced_fields(offering, created=False)
    kept = [
        name
        for name in sorted(synced & offering_values.keys())
        if offering_values.pop(name) != getattr(offering, name)
    ]
    _warn_synced(kept, warnings)


def _warn_synced(kept, warnings):
    if kept:
        warnings.append(
            _(
                "Not imported: %s. The offering is synchronized from another "
                "Waldur, which sets them."
            )
            % ", ".join(kept)
        )


def _import_secret_options(offering, import_data, actor, warnings):
    if offering.pk:
        _check_integration_import(offering, {}, actor)
    secret_options = _validated_import_options(
        catalog_serializers.MergedSecretOptionsSerializer,
        import_data["secret_options"],
        "secret_options",
        warnings,
    )
    certificate = secret_options.get("openstack_api_tls_certificate")
    if certificate:
        try:
            core_validators.validate_x509_certificate(certificate)
        except DjangoValidationError as e:
            raise rf_exceptions.ValidationError(
                {"secret_options": {"openstack_api_tls_certificate": e.messages}}
            )
    offering.secret_options = secret_options


def _import_option_form(form, path):
    """An imported option form, in order; a 400 when it is not a mapping of
    option mappings."""
    form = _import_mapping(form, path)
    for name, option in _import_mapping(form.get("options"), f"{path}.options").items():
        if not isinstance(option, dict):
            raise _import_error(f"{path}.options.{name}", "Expected a mapping.")
    return option_order.normalize_options_order(form)


def _set_option_forms(offering, forms, gate) -> bool:
    """Set the order and resource option ``forms`` that the document changes,
    as ``update_offering_options`` and ``update_offering_resource_options``
    do: paired with each other, and with no pairing ended that a resource
    depends on. Returns whether they change anything."""
    if "options" in forms:
        gate.require(PermissionEnum.UPDATE_OFFERING_OPTIONS)
    options = forms.get("options", offering.options)
    order_options = (options or {}).get("options")
    resource_options = forms.get("resource_options", offering.resource_options)
    if (resource_options or {}).get("options"):
        try:
            resource_options = _paired(resource_options, order_options)
        except rf_exceptions.ValidationError:
            # A change all the same: the permission for it is asked first.
            gate.require(PermissionEnum.UPDATE_OFFERING_OPTIONS)
            raise
    if "options" not in forms and (
        option_order.normalize_options_order(resource_options)
        == option_order.normalize_options_order(offering.resource_options)
    ):
        # The document only lacked what the pairing adds.
        return False
    gate.require(PermissionEnum.UPDATE_OFFERING_OPTIONS)
    if not gate.created:
        _check_options_stay_paired(
            offering, resource_options, order_options, gate.actor.user
        )
    offering.options = options
    offering.resource_options = resource_options
    return True


def _import_option_forms(
    offering, offering_data, import_data, gate, synced, warnings
) -> bool:
    """Set the attributes and the order and resource option forms, in order
    and with the provider's own sites and references. Returns whether a form
    changed."""
    attributes = offering_data.get("attributes")
    if attributes is not None and attributes != offering.attributes:
        gate.require(PermissionEnum.UPDATE_OFFERING_ATTRIBUTES)
        offering.attributes = attributes

    forms = {}
    for key, section in (
        ("options", offering_data),
        ("resource_options", import_data),
    ):
        if section.get(key) in (None, getattr(offering, key)):
            continue
        form = _import_option_form(section[key], key)
        if form == option_order.normalize_options_order(getattr(offering, key)):
            continue
        if key in synced:
            _warn_synced([key], warnings)
            continue
        forms[key] = form
    changed = bool(forms) and _set_option_forms(offering, forms, gate)

    # Imported options skip OfferingOptionsSerializer; their order still
    # has to name every option once, or forms leave some out.
    for key in ("options", "resource_options"):
        setattr(
            offering,
            key,
            option_order.normalize_options_order(getattr(offering, key)),
        )

    # Imported options are stored as given; at least what an option names of
    # the provider's (a Kubernetes option's sites, a reference's offerings)
    # must be its own, as when they are saved directly.
    for key in ("options", "resource_options"):
        try:
            option_types.run_offering_checks(
                getattr(offering, key),
                offering.customer,
                resource_options=key == "resource_options",
            )
        except rf_exceptions.ValidationError as e:
            raise rf_exceptions.ValidationError({key: e.detail})
    return changed


def _save_imported_offering(offering, actor: OfferingActor):
    """Save the offering, its agent configuration authorized for the actor
    and recorded when it changed."""
    # The row is locked since it was read above, so this is what is stored
    # now; the import's own changes are on the instance.
    stored = (
        catalog_models.Offering.objects.filter(pk=offering.pk)
        .values_list("agent_configuration", flat=True)
        .first()
        if offering.pk
        else None
    )
    policy = agent_configuration_policy.get()
    # Who may change where an agent connects is a check on the caller; a
    # deployment's own catalog is trusted as the deployment is.
    if not actor.is_system:
        policy.authorize(
            actor.request,
            offering if offering.pk else None,
            offering.customer,
            stored or {},
            offering.agent_configuration,
        )
    offering.save()
    if (offering.agent_configuration or {}) != (stored or {}):
        policy.record_change(offering, actor.user)


@dataclasses.dataclass(frozen=True)
class OfferingImport:
    """What ``import_offering_document`` wrote."""

    offering: catalog_models.Offering
    created: bool
    #: The component types imported, then the other sections imported.
    sections: list[str]
    warnings: list[StrOrPromise]


# The sections an import writes after the offering, its components and its
# plans, in order: the parameter that turns each off, and its importer.
_SECTIONS = (
    ("screenshots", "import_screenshots", _import_offering_screenshots),
    ("files", "import_files", _import_offering_files),
    ("endpoints", "import_endpoints", _import_offering_endpoints),
    (
        "organization_groups",
        "import_organization_groups",
        _import_organization_groups,
    ),
    ("terms_of_service", "import_terms_of_service", _import_terms_of_service),
)


_SYNCED_SECTION = _(
    "The %(section)s were not imported: the offering's type does not let them "
    "be changed here."
)


def _differs(stored, model, data, field_names, path) -> bool:
    """Whether an entry of the document sets a field to something else than
    the ``stored`` object has. Only for a warning, so a value that cannot be
    read is merely another one."""
    try:
        values = _import_fields(model, data, field_names, path)
    except rf_exceptions.ValidationError:
        return True
    return any(getattr(stored, name) != value for name, value in values.items())


def _components_differ(offering, components_data) -> bool:
    stored = {component.type: component for component in offering.components.all()}
    for index, data in enumerate(components_data):
        component = stored.get(str(data.get("type")))
        if component is None or _differs(
            component,
            catalog_models.OfferingComponent,
            data,
            COMPONENT_IMPORT_FIELDS,
            f"components[{index}]",
        ):
            return True
        if "spending_limit_periods" in data and (
            data["spending_limit_periods"] or {}
        ) != (component.spending_limit_periods or {}):
            return True
    return False


def _plans_differ(offering, plans_data) -> bool:
    # A plan replaced at its source leaves an archived one of the same name.
    stored: dict[str, list] = {}
    for plan in offering.plans.prefetch_related("components__component"):
        stored.setdefault(plan.name, []).append(plan)
    return any(
        all(
            _plan_differs(plan, data, f"plans[{index}]")
            for plan in stored.get(str(data.get("name")), [])
        )
        for index, data in enumerate(plans_data)
    )


def _plan_differs(plan, data, path) -> bool:
    if _differs(plan, catalog_models.Plan, data, PLAN_IMPORT_FIELDS, path):
        return True
    prices = {row.component.type: row for row in plan.components.all()}
    path = f"{path}.components"
    try:
        rows = _import_list(data, "components", path)
    except rf_exceptions.ValidationError:
        return True
    for index, row in enumerate(rows):
        price = prices.get(str(row.get("component_type")))
        if price is None or _differs(
            price,
            catalog_models.PlanComponent,
            row,
            PLAN_COMPONENT_IMPORT_FIELDS,
            f"{path}[{index}]",
        ):
            return True
    return False


def import_offering_document(
    *, import_data: dict[str, Any], params: dict[str, Any], actor: OfferingActor
) -> OfferingImport:
    """Import a loaded offering document: an export, or a filled-in template.

    ``params`` are ``OfferingImportParametersSerializer``'s: the target
    ``customer``, ``category`` and ``project``, ``overwrite_existing``, and an
    ``import_<section>`` switch per section. The offering is left in draft,
    unless ``keep_state`` keeps the state of an existing one;
    ``offering_uuid`` pins the offering by UUID instead of by name, and gives
    a component or plan the import creates the UUID the document gives it.
    Both are
    for a deployment loading its catalog (``load_offering_catalogue``),
    which runs as a system actor: the checks on the caller's rights are left
    out, the checks on the data are not. Overwriting an existing offering, and
    changing its integration settings, its agent configuration or another part
    of it (``_PartGate``), are checked against ``actor``'s request, as the API
    checks them. All of it is imported in one transaction: a
    validation error anywhere rolls back everything imported so far.
    """
    # Only the catalog, which pins the offering, keeps the uuids its document
    # gives components and plans.
    pin_uuids = bool(params.get("offering_uuid"))
    with transaction.atomic():
        gate, warnings = _import_offering_data(import_data, params, actor)
        offering = gate.offering
        sections: list[str] = []
        if params.get("import_components", True) and "components" in import_data:
            components_data = _import_list(import_data, "components")
            if gate.created or plugins.manager.can_manage_offering_components(
                offering.type
            ):
                warnings.extend(
                    _import_offering_components(
                        offering, components_data, gate, pin_uuids
                    )
                )
                sections.extend(str(c["type"]) for c in components_data)
            elif _components_differ(offering, components_data):
                warnings.append(_SYNCED_SECTION % {"section": _("components")})
        if params.get("import_plans", True) and "plans" in import_data:
            plans_data = _import_list(import_data, "plans")
            if gate.created or plugins.manager.can_manage_plans(offering.type):
                warnings.extend(
                    _import_offering_plans(offering, plans_data, gate, pin_uuids)
                )
                sections.append("plans")
            elif _plans_differ(offering, plans_data):
                warnings.append(_SYNCED_SECTION % {"section": _("plans")})
        for section, switch, importer in _SECTIONS:
            if params.get(switch, True) and section in import_data:
                warnings.extend(
                    importer(offering, _import_list(import_data, section), gate)
                )
                sections.append(section)
    return OfferingImport(offering, gate.created, sections, warnings)
