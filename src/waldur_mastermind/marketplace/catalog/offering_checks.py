"""Rules an ``Offering`` and the plans and components inside it must keep.

``catalog.services`` calls these inside its lock and transaction; a serializer
or a view's ``*_validators`` may call them too, for an early refusal, but never
as the only guard. A function here checks (``check_*``, raises
``ValidationError``) or cleans (``clean_*``, returns the normalised value); it
never saves a row, calls a state transition, publishes an event or registers an
``on_commit`` callback. Rules of one term of the glossary keep their own module
(``limits``, ``spending_periods``, ``releases``), which these call.
"""

import re
from typing import Any
from urllib.parse import urlparse

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions

from waldur_core.core import yaml_utils
from waldur_core.core.permissions import has_staff_access
from waldur_core.core.validators import (
    BackendURLValidator,
    is_potentially_dangerous_regex,
)
from waldur_core.permissions import models as permission_models
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import (
    attribute_types,
    billing_mode,
    dependents,
    plugins,
)
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.enums import (
    SWAPPABLE_OFFERING_TYPES,
    OfferingStates,
    normalize_offering_type,
)


def check_offering_editable(offering):
    if offering.state == OfferingStates.ARCHIVED:
        raise rf_exceptions.ValidationError(
            _("It is not possible to update archived offering.")
        )


def check_offering_has_plans(offering):
    if not catalog_models.offering_has_plans(offering):
        raise rf_exceptions.ValidationError(
            _("Offering does not have any billing plans.")
        )


def check_offering_owns_components(offering):
    # The API and ordering resolve a child offering's components from its
    # parent, so one written onto the child would never be shown or used.
    if not catalog_utils.offering_owns_pricing(offering):
        raise rf_exceptions.ValidationError(
            _(
                "This offering is a child offering, so its components belong "
                "to the parent."
            )
        )


def check_plan_pricing_is_owned(plan):
    check_offering_owns_plans(plan.offering)


def check_offering_owns_plans(offering):
    if not catalog_utils.offering_owns_pricing(offering):
        raise rf_exceptions.ValidationError(
            _(
                "This offering is a child offering, so its pricing belongs to the parent."
            )
        )


def check_offering_type_swap(offering) -> None:
    """Refuse to change the type of an offering whose type is not swappable.

    Basic and site-agent offerings share one data shape, so either can become
    the other; any other type keeps its own.
    """
    if normalize_offering_type(offering.type) not in SWAPPABLE_OFFERING_TYPES:
        raise rf_exceptions.ValidationError(
            _(
                "Offering type can only be changed when the current type is one of: %(types)s."
            )
            % {"types": ", ".join(sorted(SWAPPABLE_OFFERING_TYPES))}
        )


def check_plan_billing_mode(offering, mode, plan=None) -> None:
    """A plan mode other than inherit needs builtin components to act on,
    and it is frozen while resources use the plan."""
    error = billing_mode.plan_billing_mode_problem(offering, mode, plan)
    if error:
        raise rf_exceptions.ValidationError({"billing_mode": _(error)})


def check_plan_unit_in_use(plan, changes, user=None) -> None:
    """Refuse a new unit for a plan that resources use.

    Resources on the plan are billed by its unit, so it stays as it is while
    they exist; check_plan_billing_mode holds the billing mode the same way.
    Name, description, article code and max amount do not touch billing. A unit
    sent with its current value, as the edit dialog does, is no change, and a
    unit the offering type does not let anyone edit is ignored anyway.
    """
    if "unit" in plugins.manager.get_plan_fields_that_cannot_be_edited(
        plan.offering.type
    ):
        return
    if "unit" not in changes or changes["unit"] == plan.unit:
        return
    refusing = dependents.refusals(dependents.Changes.PLAN_UNIT_CHANGED, plan, user)
    if refusing:
        raise rf_exceptions.ValidationError({"unit": [dependents.summary(refusing)]})


# How long a prepaid component may be bought or renewed for. A component sold
# upfront sets two terms, each a minimum, a maximum and a step in months: one
# for the order that buys it (*_prepaid_duration) and one for a renewal
# (*_renewal_duration). The rule is the same for both; only the fields it reads
# and the wording of the refusal differ.
_PREPAID_REFUSALS = {
    "below": _(
        "The selected duration of {d} months is less than the minimum "
        "required duration of {min} months for component '{name}'."
    ),
    "above": _(
        "The selected duration of {d} months exceeds the maximum "
        "allowed duration of {max} months for component '{name}'."
    ),
    "off_step": _(
        "The selected duration of {d} months is not valid for component '{name}'. "
        "Valid durations start at {base} months with a step of {step} months "
        "(e.g. {base}, {next}, ...)."
    ),
}

_RENEWAL_REFUSALS = {
    "below": _(
        "The renewal duration of {d} months is less than the minimum "
        "allowed renewal duration of {min} months for component '{name}'."
    ),
    "above": _(
        "The renewal duration of {d} months exceeds the maximum "
        "allowed renewal duration of {max} months for component '{name}'."
    ),
    "off_step": _(
        "The renewal duration of {d} months is not valid for component '{name}'. "
        "Valid durations start at {base} months with a step of {step} months "
        "(e.g. {base}, {next}, ...)."
    ),
}


def check_prepaid_duration(
    duration_in_months: int, component: Any, field_name: str
) -> None:
    """Raise unless an order may buy ``component`` for ``duration_in_months``."""
    _check_term(
        duration_in_months,
        component.min_prepaid_duration,
        component.max_prepaid_duration,
        component.prepaid_duration_step,
        component.name,
        field_name,
        _PREPAID_REFUSALS,
    )


def check_renewal_duration(
    duration_in_months: int, component: Any, field_name: str
) -> None:
    """Raise unless a resource may renew ``component`` for ``duration_in_months``."""
    _check_term(
        duration_in_months,
        component.min_renewal_duration,
        component.max_renewal_duration,
        component.renewal_duration_step,
        component.name,
        field_name,
        _RENEWAL_REFUSALS,
    )


def _check_term(
    duration_in_months: int,
    minimum: int | None,
    maximum: int | None,
    step: int | None,
    component_name: str,
    field_name: str,
    refusals: dict,
) -> None:
    """The duration is at least ``minimum``, at most ``maximum``, and a whole
    number of ``step`` months from the minimum (from zero without one)."""
    step = step or 1
    if minimum is not None and duration_in_months < minimum:
        message = refusals["below"].format(
            d=duration_in_months, min=minimum, name=component_name
        )
        raise rf_exceptions.ValidationError({field_name: message})

    if maximum is not None and duration_in_months > maximum:
        message = refusals["above"].format(
            d=duration_in_months, max=maximum, name=component_name
        )
        raise rf_exceptions.ValidationError({field_name: message})

    if step > 1:
        base = minimum or 0
        if (duration_in_months - base) % step != 0:
            message = refusals["off_step"].format(
                d=duration_in_months,
                name=component_name,
                base=base,
                step=step,
                next=base + step,
            )
            raise rf_exceptions.ValidationError({field_name: message})


# Plugin options only staff may set or change. check_staff_only_plugin_options
# checks each of them, and an import over an offering keeps the stored value of
# any it leaves out, rather than clearing it.
STAFF_ONLY_PLUGIN_OPTIONS = (
    "disabled_resource_actions",
    "auto_approve_for_roles",
    "disable_grace_period",
    "grace_period_days",
    "resource_expiration_reminders",
    "include_purchase_orders_in_operator_report",
    "limit_decrease_policy",
)


def check_staff_only_plugin_options(request, instance, plugin_options, replace=False):
    """Every plugin option only staff may set or change, checked together so
    that offering create, update_integration and import cannot drift apart.
    ``replace`` is for an import, whose plugin_options replace the stored ones."""
    check_disabled_resource_actions_is_staff_only(request, instance, plugin_options)
    check_auto_approve_for_roles_is_staff_only(request, instance, plugin_options)
    check_disable_grace_period_is_staff_only(
        request, instance, plugin_options, replace=replace
    )
    check_expiration_reminders_is_staff_only(request, instance, plugin_options)
    check_include_purchase_orders_in_operator_report_is_staff_only(
        request, instance, plugin_options
    )
    check_limit_decrease_policy_is_staff_only(request, instance, plugin_options)


def check_disabled_resource_actions_is_staff_only(request, instance, plugin_options):
    """Reject a request not acting as staff setting or changing
    disabled_resource_actions. Which resource actions an offering withholds from
    its users is a staff-controlled policy, so it is locked at both creation and
    update. Unset and empty both mean no action is disabled."""
    key = "disabled_resource_actions"
    if has_staff_access(request) or key not in plugin_options:
        return
    old_value = instance.plugin_options.get(key) if instance else None
    if (old_value or []) != (plugin_options[key] or []):
        raise rf_exceptions.ValidationError(
            {"plugin_options": _("Only staff can change list of disabled actions.")}
        )


def check_auto_approve_for_roles_is_staff_only(request, instance, plugin_options):
    """Reject a request not acting as staff setting or changing
    auto_approve_for_roles. The consumer-approval skip it grants is a
    staff-controlled policy, so it is locked at both creation and update,
    regardless of who edits the offering."""
    if has_staff_access(request) or "auto_approve_for_roles" not in plugin_options:
        return
    old_value = (
        instance.plugin_options.get("auto_approve_for_roles", []) if instance else []
    )
    if old_value != plugin_options["auto_approve_for_roles"]:
        raise rf_exceptions.ValidationError(
            {"plugin_options": _("Only staff can change the auto-approval roles.")}
        )


def check_disable_grace_period_is_staff_only(
    request, instance, plugin_options, replace=False
):
    """Reject a request not acting as staff setting or changing the grace period.

    ``grace_period_days`` and the legacy ``disable_grace_period`` override the
    organization and project grace period. That is a staff-controlled policy,
    locked at both creation and update, regardless of who edits the offering.

    The length the offering resolves is compared, not the raw keys: writing
    ``grace_period_days`` also removes the legacy flag, so a null that matches
    an absent key can still turn the setting off. ``replace`` is for an import,
    which stores the sent options as they are.
    """
    if has_staff_access(request):
        return
    if (
        "disable_grace_period" not in plugin_options
        and "grace_period_days" not in plugin_options
    ):
        return
    stored = (instance.plugin_options or {}) if instance else {}
    if replace:
        after = dict(plugin_options)
    else:
        after = {**stored, **plugin_options}
        if "grace_period_days" in plugin_options:
            after.pop("disable_grace_period", None)
    before_days = catalog_models.Offering.grace_period_days_from(stored)
    if catalog_models.Offering.grace_period_days_from(after) != before_days:
        raise rf_exceptions.ValidationError(
            {"plugin_options": _("Only staff can change the grace-period setting.")}
        )


def check_expiration_reminders_is_staff_only(request, instance, plugin_options):
    """Reject a request not acting as staff setting or changing
    resource_expiration_reminders. The schedule decides how often the offering's
    users get mail, so only staff may set it. Unset and empty both mean the
    default schedule."""
    key = "resource_expiration_reminders"
    if has_staff_access(request) or key not in plugin_options:
        return
    old_value = instance.plugin_options.get(key) if instance else None
    if (old_value or []) != (plugin_options[key] or []):
        raise rf_exceptions.ValidationError(
            {"plugin_options": _("Only staff can change the expiration reminders.")}
        )


def check_include_purchase_orders_in_operator_report_is_staff_only(
    request, instance, plugin_options
):
    """The operator report mails purchase orders to the addresses staff set, so
    only staff decide which offerings' purchase orders go there."""
    key = "include_purchase_orders_in_operator_report"
    if has_staff_access(request) or key not in plugin_options:
        return
    old_value = instance.plugin_options.get(key, False) if instance else False
    if old_value != plugin_options[key]:
        raise rf_exceptions.ValidationError(
            {
                "plugin_options": _(
                    "Only staff can change whether purchase orders go to the "
                    "operator report."
                )
            }
        )


def check_limit_decrease_policy_is_staff_only(request, instance, plugin_options):
    """Reject a request not acting as staff setting or changing
    limit_decrease_policy. Whether a lowered prepaid limit is credited or moves
    the end date decides what the provider refunds, so only staff may set it."""
    key = "limit_decrease_policy"
    if has_staff_access(request) or key not in plugin_options:
        return
    old_value = instance.plugin_options.get(key) if instance else None
    if (old_value or None) != (plugin_options[key] or None):
        raise rf_exceptions.ValidationError(
            {
                "plugin_options": _(
                    "Only staff can change what a lowered prepaid limit does."
                )
            }
        )


def check_uses_robot_accounts(instance, plugin_options):
    """Robot-account mode and automatic offering users are alternative models.

    ``uses_robot_accounts`` tells an integrator to provision per-resource robot
    accounts instead of offering users. It does not gate ``RobotAccount``
    creation: an offering that uses offering users can still have robot accounts
    (for example a Lexis/HEAppE link) without this flag.
    """
    if not plugin_options:
        return
    merged = dict((instance.plugin_options or {}) if instance else {})
    merged.update(plugin_options)
    if merged.get("uses_robot_accounts") and merged.get(
        "service_provider_can_create_offering_user"
    ):
        raise rf_exceptions.ValidationError(
            {
                "plugin_options": _(
                    "uses_robot_accounts cannot be combined with "
                    "service_provider_can_create_offering_user."
                )
            }
        )


# Options that only mean something with enable_api_key_provisioning, with the
# value an offering that does not set them has.
API_KEY_MANAGEMENT_OPTIONS = {
    "api_key_limits": True,
    "api_key_daily_usage": False,
}


def check_api_key_options(instance, plugin_options):
    """Per-key limits and per-key daily usage are part of key management.

    Turning either on needs ``enable_api_key_provisioning``. One already on is
    left as it is, so key management can be switched off on its own and back on
    with the same settings: nothing reads them while it is off.
    """
    if not plugin_options:
        return
    stored = dict((instance.plugin_options or {}) if instance else {})
    if {**stored, **plugin_options}.get("enable_api_key_provisioning"):
        return
    turned_on = [
        name
        for name, default in API_KEY_MANAGEMENT_OPTIONS.items()
        if plugin_options.get(name) is True and stored.get(name, default) is not True
    ]
    if turned_on:
        raise rf_exceptions.ValidationError(
            {
                "plugin_options": _("%s needs enable_api_key_provisioning.")
                % ", ".join(turned_on)
            }
        )


def check_release_options(instance, plugin_options, offering_type=None):
    """Releases can be turned on only where the offering's integration supports
    them (``PluginSpec.supports_releases``). An offering that has them on
    already is not checked again, so its other options stay editable."""
    if not plugin_options or not plugin_options.get("releases_enabled"):
        return
    if instance is not None and (instance.plugin_options or {}).get("releases_enabled"):
        return
    offering = instance or catalog_models.Offering(type=offering_type or "")
    reason = plugins.manager.get_release_refusal(offering)
    if reason:
        raise rf_exceptions.ValidationError(
            {"plugin_options": {"releases_enabled": [reason]}}
        )


def clean_role_names(value, scope_models, scopes_label):
    """Reject any name that is not an active role scoped to one of scope_models.

    A role name is only meaningful where the option resolves it, so each option
    passes the models it resolves names on and a label naming them in the error.
    """
    if not value:
        return value
    content_types = [ContentType.objects.get_for_model(model) for model in scope_models]
    existing = set(
        permission_models.Role.objects.filter(
            name__in=value,
            is_active=True,
            content_type__in=content_types,
        ).values_list("name", flat=True)
    )
    invalid = [name for name in value if name not in existing]
    if invalid:
        raise rf_exceptions.ValidationError(
            _("The following are not valid %(scopes)s roles: %(names)s")
            % {"scopes": scopes_label, "names": ", ".join(invalid)}
        )
    return value


def clean_project_or_customer_role_names(value):
    """Shared by the restricted_to_roles / auto_approve_for_roles options."""
    return clean_role_names(
        value,
        [structure_models.Project, structure_models.Customer],
        _("project or organization"),
    )


def clean_provider_role_names(value):
    """Used by the order_notification_roles option, whose names are resolved on
    the provider organization and on the offering itself."""
    return clean_role_names(
        value,
        [structure_models.Customer, catalog_models.Offering],
        _("organization or offering"),
    )


def clean_attributes(attributes, category):
    """Check ``attributes`` against the attributes ``category`` defines.

    A required one must be present and each value must fit its type; one left
    out takes its default, in place. Returns ``attributes``.
    """
    category_attributes = catalog_models.Attribute.objects.filter(
        section__category=category
    )

    required_attributes = category_attributes.filter(required=True).values_list(
        "key", flat=True
    )

    missing_attributes = set(required_attributes) - set(attributes.keys())
    if missing_attributes:
        raise rf_exceptions.ValidationError(
            {
                "attributes": _(
                    "These attributes are required: %s"
                    % ", ".join(sorted(missing_attributes))
                )
            }
        )

    for attribute in category_attributes:
        value = attributes.get(attribute.key)
        if value is None:
            # Use default attribute value if it is defined
            if attribute.default is not None:
                attributes[attribute.key] = attribute.default
            continue

        validator = attribute_types.get_attribute_type(attribute.type)
        if not validator:
            continue

        try:
            validator.validate(
                value, list(attribute.options.values_list("key", flat=True))
            )
        except ValidationError as e:
            raise rf_exceptions.ValidationError({attribute.key: e.message})

    return attributes


VALID_UNIQUENESS_SCOPES = {
    "offering",
    "offering_group",
    "service_provider",
    "service_provider_category",
}


def check_backend_id_rules(rules):
    """Validate the JSON structure of backend_id_rules. Raises rest_framework ValidationError."""
    if not isinstance(rules, dict):
        raise rf_exceptions.ValidationError(
            {"backend_id_rules": "Must be a JSON object."}
        )

    allowed_keys = {"format", "uniqueness"}
    unknown_keys = set(rules.keys()) - allowed_keys
    if unknown_keys:
        raise rf_exceptions.ValidationError(
            {"backend_id_rules": f"Unknown keys: {', '.join(sorted(unknown_keys))}"}
        )

    if "format" in rules:
        fmt = rules["format"]
        if not isinstance(fmt, dict):
            raise rf_exceptions.ValidationError(
                {"backend_id_rules": "format must be a JSON object."}
            )
        fmt_allowed = {"regex", "description"}
        fmt_unknown = set(fmt.keys()) - fmt_allowed
        if fmt_unknown:
            raise rf_exceptions.ValidationError(
                {
                    "backend_id_rules": f"Unknown keys in format: {', '.join(sorted(fmt_unknown))}"
                }
            )
        regex = fmt.get("regex")
        if regex is not None:
            if not isinstance(regex, str):
                raise rf_exceptions.ValidationError(
                    {"backend_id_rules": "format.regex must be a string."}
                )
            if is_potentially_dangerous_regex(regex):
                raise rf_exceptions.ValidationError(
                    {
                        "backend_id_rules": "format.regex is potentially dangerous (too long or contains nested/adjacent quantifiers)."
                    }
                )
            try:
                re.compile(regex)
            except re.error as e:
                raise rf_exceptions.ValidationError(
                    {
                        "backend_id_rules": f"format.regex is not a valid regular expression: {e}"
                    }
                )

    if "uniqueness" in rules:
        uniq = rules["uniqueness"]
        if not isinstance(uniq, dict):
            raise rf_exceptions.ValidationError(
                {"backend_id_rules": "uniqueness must be a JSON object."}
            )
        uniq_allowed = {"scope", "include_terminated"}
        uniq_unknown = set(uniq.keys()) - uniq_allowed
        if uniq_unknown:
            raise rf_exceptions.ValidationError(
                {
                    "backend_id_rules": f"Unknown keys in uniqueness: {', '.join(sorted(uniq_unknown))}"
                }
            )
        scope = uniq.get("scope")
        if scope is not None and scope not in VALID_UNIQUENESS_SCOPES:
            raise rf_exceptions.ValidationError(
                {
                    "backend_id_rules": f"uniqueness.scope must be one of: {', '.join(sorted(VALID_UNIQUENESS_SCOPES))}"
                }
            )
        include_terminated = uniq.get("include_terminated")
        if include_terminated is not None and not isinstance(include_terminated, bool):
            raise rf_exceptions.ValidationError(
                {"backend_id_rules": "uniqueness.include_terminated must be a boolean."}
            )


def check_endpoint_url(offering: catalog_models.Offering, url: str) -> None:
    """Refuse an endpoint URL that is not a valid backend URL, or that lies
    outside the service provider's allowed domains.

    Applies to an offering's endpoints and to a resource's alike: HomePort sends
    a revealed API key to a resource's endpoint, so it is held to the same list.
    The URL check runs here too, not only in the serializers, because a script
    offering's creation script returns endpoints that no serializer sees, and
    HomePort renders each one as a link.
    """
    try:
        BackendURLValidator()(url)
    except ValidationError as error:
        raise rf_exceptions.ValidationError(error.messages)

    # Read fresh rather than through the cached Offering.service_provider: a
    # provider registered after the offering was loaded must still be enforced.
    service_provider = catalog_models.ServiceProvider.objects.filter(
        customer=offering.customer
    ).first()
    if service_provider is None:
        return

    allowed_domains = service_provider.allowed_domains
    if not allowed_domains:
        return

    hostname = (urlparse(url).hostname or "").lower()
    for domain in allowed_domains:
        if hostname == domain.lower() or hostname.endswith("." + domain.lower()):
            return

    raise rf_exceptions.ValidationError(
        _(
            "Endpoint URL domain '%(hostname)s' is not in the list of allowed domains "
            "for this service provider. Allowed domains: %(domains)s."
        )
        % {
            "hostname": hostname,
            "domains": ", ".join(allowed_domains),
        }
    )


# What an import may hold besides the content of its screenshots and files,
# which an export embeds and an import writes to media storage, not to JSON
# columns. An export is tens of kilobytes without them.
OFFERING_IMPORT_MAX_BYTES = 1024 * 1024


# The base64 content of each item of these sections.
IMPORT_ATTACHMENT_FIELDS = {"screenshots": "image_content", "files": "file_content"}


def check_import_size(import_data):
    measured = dict(import_data)
    for section, field in IMPORT_ATTACHMENT_FIELDS.items():
        items = measured.get(section)
        if isinstance(items, list):
            measured[section] = [
                {key: value for key, value in item.items() if key != field}
                if isinstance(item, dict)
                else item
                for item in items
            ]
    if yaml_utils.json_size(measured) > OFFERING_IMPORT_MAX_BYTES:
        raise rf_exceptions.ValidationError(
            yaml_utils.too_large_message(
                "offering document, without the content of its screenshots and files,",
                OFFERING_IMPORT_MAX_BYTES,
            )
        )
