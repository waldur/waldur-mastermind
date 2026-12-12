"""Offering option types: one declaration per type.

An offering's ``options`` and ``resource_options`` name a type per option
(``"type": "string"``). Everything Waldur does with an option because of its
type is declared on a subclass of ``OptionType``: the field that checks the
customer's value, what the provider may configure for it, and whether it
takes a pattern, a transform, a visibility rule and so on::

    class Cidr(OptionType, name="cidr"):
        value_field = CidrField
        stores_cleaned = True
        policy_keys = CIDR_POLICY_KEYS
        Policy = CidrOptionPolicySerializer

        def validate_policy(self, configs):
            return validate_cidr_policy(configs)

Defining a subclass with ``name=`` validates and registers it;
``abstract=True`` shares behaviour without declaring a type. The built-in
types are declared in ``waldur_mastermind.common.builtin_option_types``; an
app declares its own in its ``option_types`` module. ``autodiscover()``, run
from ``MarketplaceConfig.ready()``, imports both, in that order and then in
``INSTALLED_APPS`` order, and freezes the registry: that order is the order of
the type enum in the API, after the names ``pin_order`` lists. Reading the
registry before then is an error, so no module can capture an incomplete list
at import time.

The hooks (``check_definition``, ``check_value``, ``check_offering``,
``check_order_options``, ``check_in_project``, ``project_checked_options``, and
the resource-option pairing of ``PairedResourceOption``) let catalog and orders
run a type's rules without naming the module that holds them: they call the
runners at the bottom of this module. A hook receives all of an offering's
options and picks its own type's, as the functions it calls always have.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from importlib import import_module
from typing import Any, ClassVar

from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import autodiscover_modules
from rest_framework import serializers

BUILTIN_MODULE = "waldur_mastermind.common.builtin_option_types"

_registry: dict[str, OptionType] = {}
_discovered = False
_frozen = False
# The names listed first in the type enum, whichever module declares them.
_pinned_order: tuple[str, ...] = ()
# The order of Policy serializers merged into default_configs in the API schema.
_pinned_policy_order: tuple[str, ...] = ()


class OptionType:
    """What Waldur does with an option because of its type.

    The class attributes are the type's capabilities; the methods build the
    field for the customer's value and check what the provider configures.
    """

    name: ClassVar[str]
    # Checks the customer's value. A type no one declared falls back to it too.
    value_field: ClassVar[type[serializers.Field]] = serializers.CharField
    # Offered to providers as an option type; False keeps a legacy type working
    # for the offerings that still have it without offering it for new ones.
    declarable: ClassVar[bool] = True
    # False for a type the customer never fills in: its value is dropped.
    takes_input: ClassVar[bool] = True
    # False for a type whose value is not stored with the order's other
    # values, so a "not empty" visibility rule cannot read it.
    stored_with_values: ClassVar[bool] = True
    # The value is stored as the field cleaned it, not as it was submitted.
    stores_cleaned: ClassVar[bool] = False
    accepts_pattern: ClassVar[bool] = False
    accepts_transform: ClassVar[bool] = False
    can_be_unique: ClassVar[bool] = False
    # Its value can decide, by a rule on given values, whether another option
    # is shown.
    controls_visibility: ClassVar[bool] = False
    # Keys inside its (object) value that a visibility rule may name.
    visible_if_keys: ClassVar[tuple[str, ...]] = ()
    # The offering type of the resources whose backend IDs the value names,
    # for a picker of existing resources; None for any other type.
    references_offering_type: ClassVar[str | None] = None
    # The keys of default_configs this type validates itself; see
    # validate_policy. A type without its own keys keeps the keys no other
    # type claims.
    policy_keys: ClassVar[tuple[str, ...]] = ()
    # The serializer of what a provider configures for this type, merged into
    # the default_configs object of an option definition in the API.
    Policy: ClassVar[type[serializers.Serializer] | None] = None
    # Top-level config key on OptionFieldSerializer exclusive to this type;
    # stripped from definitions of any other type by check_option_definition.
    exclusive_config_key: ClassVar[str | None] = None

    def __init_subclass__(
        cls, *, name: str | None = None, abstract: bool = False, **kwargs
    ):
        super().__init_subclass__(**kwargs)
        if abstract:
            return
        if name is None:
            raise ImproperlyConfigured(
                f"{cls.__qualname__}: declare the option type with name= or "
                "mark it abstract=True."
            )
        if _frozen:
            raise ImproperlyConfigured(
                f"{cls.__qualname__}: option types are declared in an app's "
                "option_types module, which autodiscover() imports; a test "
                "declares one inside option_types.temporary()."
            )
        if name in _registry:
            raise ImproperlyConfigured(f"Option type {name!r} is declared twice.")
        if not (
            isinstance(cls.value_field, type)
            and issubclass(cls.value_field, serializers.Field)
        ):
            raise ImproperlyConfigured(
                f"{cls.__qualname__}.value_field must be a serializer field class."
            )
        cls.name = name
        _registry[name] = cls()

    def __repr__(self) -> str:
        return f"<OptionType {self.name}>"

    def field_kwargs(
        self, name: str, option: dict, *, stored: dict, trust_provider_end: bool
    ) -> dict:
        """What the value field is built with besides default and required.

        ``stored`` holds the values already stored for the order or resource
        being changed, by option name; empty for a new one.
        """
        return {}

    def build_field(
        self,
        name: str,
        option: dict,
        *,
        optional: bool,
        stored: dict,
        trust_provider_end: bool,
    ) -> serializers.Field | None:
        """The field that checks the customer's value for option ``name``;
        None when the customer gives none."""
        if not self.takes_input:
            return None
        params: dict[str, Any] = {}
        default_value = option.get("default")
        if default_value:
            params["default"] = default_value
        else:
            params["required"] = option.get("required", False)
        if optional:
            params["required"] = False
        params.update(
            self.field_kwargs(
                name, option, stored=stored, trust_provider_end=trust_provider_end
            )
        )
        return self.value_field(**params)

    def validate_policy(self, configs: dict) -> dict:
        """Check the default_configs keys in ``policy_keys``; return them cleaned."""
        return configs

    # -- Hooks: no-ops by default, so a runner calls every type ---------------

    def check_definition(self, attrs: dict) -> dict:
        """The provider's definition of one option of this type, checked;
        called by the option serializer once the generic checks passed."""
        return attrs

    def check_value(self, value, option: dict) -> None:
        """Check an accepted value against what its field cannot see (the
        database); raise serializers.ValidationError with a message."""

    def check_values(self, options: dict, validated_data: dict, stored: dict) -> None:
        """Check accepted values against other options in the same form
        (``options`` are the visible option definitions by name; ``stored``
        holds stored values for options not submitted)."""

    def check_option_references(
        self,
        options: dict,
        order_options: dict | None = None,
        *,
        field: str = "options",
    ) -> None:
        """Check references from this type's options to other options of the
        offering (for resource options, ``order_options`` are also in scope)."""

    def can_seed_from(self, resource_option: dict, order_option: dict) -> bool:
        """Whether a new resource's option of this type may take its initial
        value from the order attribute of the same name."""
        return True

    def check_offering(self, options, customer, *, resource_options: bool) -> None:
        """Check an offering's options (or resource_options) against its
        provider ``customer``; raise with errors keyed as the option serializer
        keys them."""

    def check_order_options(self, options: dict) -> None:
        """Check an offering's order options (by name) as this type sees them."""

    def check_in_project(
        self,
        options: dict,
        attributes,
        project,
        *,
        enforce_limits: bool,
        provider=None,
        user=None,
        stored=None,
    ):
        """``attributes`` with this type's values checked against the
        ordering ``project``; others are left as they are."""
        return attributes

    def check_without_project(self, options: dict, values: dict) -> None:
        """Refuse options of this type that cannot be requested before an
        ordering project exists (for example through a call or proposal)."""

    def project_checked_options(self, options: dict) -> list[str]:
        """Names of this type's options that check_in_project checks, so that
        are neither resource options nor requested without a project."""
        return []


class PairedResourceOption(OptionType, abstract=True):
    """A resource option whose value is taken from an order option."""

    def pair(self, resource_options, order_options: dict):
        """``resource_options`` with this type's options paired to the order
        options they follow; raise when one cannot be paired."""
        return resource_options

    def ordered_values(self, resource_options: dict, attributes) -> dict:
        """The values of this type's resource options for a new resource
        ordered with ``attributes``."""
        return {}

    def backfill(self, offering) -> Callable[[dict], dict] | None:
        """How a resource of ``offering`` that lacks a value for one of this
        type's options gets one, as ``values_for(attributes)``; None when the
        offering has no such option."""
        return None


class _Undeclared(OptionType, abstract=True):
    """A type no one declared, as stored in an old offering: a string."""

    name = ""


_UNDECLARED = _Undeclared()


def autodiscover() -> None:
    """Declare the built-in types, then every app's, and freeze the registry."""
    global _discovered, _frozen
    if _discovered:
        return
    import_module(BUILTIN_MODULE)
    autodiscover_modules("option_types")
    _discovered = _frozen = True


def _types() -> dict[str, OptionType]:
    if not _discovered:
        raise ImproperlyConfigured(
            "The option types are read before option_types.autodiscover() ran: "
            "read them when a request or a check runs, not at import time."
        )
    return _registry


def get(name) -> OptionType | None:
    """The declared type, or None for a name no one declared."""
    return _types().get(name) if isinstance(name, str) else None


def by_name(name) -> OptionType:
    """The declared type; a name no one declared is checked as a string."""
    found = get(name)
    return found if found is not None else _UNDECLARED


def of(option) -> OptionType:
    """The type of an option (a dict with a ``type``)."""
    return by_name(option.get("type") if isinstance(option, dict) else None)


def all_types() -> tuple[OptionType, ...]:
    return tuple(_types().values())


def names(where: Callable[[OptionType], bool] = lambda t: True) -> tuple[str, ...]:
    """The names of the declared types for which ``where`` holds, in order."""
    return tuple(name for name, t in _types().items() if where(t))


def pin_policy_order(type_names) -> None:
    """List these types' ``Policy`` serializers first in ``policy_serializers()``,
    so the API's ``default_configs`` schema keeps its field order when policies
    move between modules."""
    global _pinned_policy_order
    _pinned_policy_order = tuple(type_names)


def policy_serializers() -> tuple[type[serializers.Serializer], ...]:
    """The ``Policy`` serializers of the declared types, in API schema order."""
    types_by_name = _types()
    ordered = [
        types_by_name[name] for name in _pinned_policy_order if name in types_by_name
    ]
    ordered.extend(
        t for name, t in types_by_name.items() if name not in _pinned_policy_order
    )
    found: list[type[serializers.Serializer]] = []
    for option_type in ordered:
        if option_type.Policy is not None and option_type.Policy not in found:
            found.append(option_type.Policy)
    return tuple(found)


def pin_order(type_names) -> None:
    """List ``type_names`` first in the type enum, in this order, whichever
    module declares them; the others follow in the order they were declared.
    The enum keeps its order when a type moves to another module."""
    global _pinned_order
    _pinned_order = tuple(type_names)


def declarable_names() -> tuple[str, ...]:
    """The types a provider may give an option: the API's type enum."""
    declared = names(lambda t: t.declarable)
    pinned = [name for name in _pinned_order if name in declared]
    return (*pinned, *(name for name in declared if name not in pinned))


@contextmanager
def temporary() -> Iterator[None]:
    """Let a test declare option types; they are gone when the block ends."""
    global _frozen
    _types()
    before, was_frozen = dict(_registry), _frozen
    _frozen = False
    try:
        yield
    finally:
        _registry.clear()
        _registry.update(before)
        _frozen = was_frozen


# -- Runners: what catalog and orders call ------------------------------------


def _paired_types() -> list[PairedResourceOption]:
    return [t for t in all_types() if isinstance(t, PairedResourceOption)]


def check_option_definition(attrs: dict) -> dict:
    """Drop other types' exclusive config keys, then run this type's check_definition."""
    option_type = by_name(attrs.get("type"))
    for other in all_types():
        if other is not option_type and other.exclusive_config_key:
            attrs.pop(other.exclusive_config_key, None)
    return option_type.check_definition(attrs)


def run_value_checks(options: dict, validated_data: dict) -> None:
    """Each accepted value checked by its type, errors under its option name."""
    for name, value in validated_data.items():
        option = options.get(name) or {}
        try:
            of(option).check_value(value, option)
        except serializers.ValidationError as e:
            raise serializers.ValidationError({name: e.detail})


def run_cross_value_checks(options: dict, validated_data: dict, stored: dict) -> None:
    """Each type's cross-option checks on accepted values."""
    for option_type in all_types():
        option_type.check_values(options, validated_data, stored)


def run_option_reference_checks(
    options, order_options=None, *, field: str = "options"
) -> None:
    """Each type's cross-option reference checks on offering option definitions."""
    if not options:
        return
    for option_type in all_types():
        option_type.check_option_references(options, order_options, field=field)


def can_seed_resource_option(resource_option: dict, order_option: dict | None) -> bool:
    """Whether a new resource's option may take the ordered attribute value."""
    return of(resource_option).can_seed_from(resource_option, order_option or {})


def run_offering_checks(options, customer, *, resource_options: bool = False) -> None:
    for option_type in all_types():
        option_type.check_offering(options, customer, resource_options=resource_options)


def run_order_option_checks(options: dict) -> None:
    for option_type in all_types():
        option_type.check_order_options(options)


def run_project_checks(
    options,
    attributes,
    project,
    *,
    enforce_limits: bool = True,
    provider=None,
    user=None,
    stored=None,
):
    for option_type in all_types():
        attributes = option_type.check_in_project(
            options,
            attributes,
            project,
            enforce_limits=enforce_limits,
            provider=provider,
            user=user,
            stored=stored,
        )
    return attributes


def run_without_project_checks(options: dict, values: dict) -> None:
    """Refuse options that cannot be requested before a project exists."""
    for option_type in all_types():
        option_type.check_without_project(options or {}, values or {})


def project_checked_options(options) -> list[str]:
    return [
        name
        for option_type in all_types()
        for name in option_type.project_checked_options(options or {})
    ]


def pair_resource_options(resource_options, order_options):
    for option_type in _paired_types():
        resource_options = option_type.pair(resource_options, order_options)
    return resource_options


def is_paired_resource_option(option) -> bool:
    return isinstance(of(option), PairedResourceOption)


def ordered_resource_values(resource_options, attributes) -> dict:
    values: dict = {}
    for option_type in _paired_types():
        values.update(option_type.ordered_values(resource_options, attributes))
    return values


def resource_backfill(offering) -> Callable[[dict], dict] | None:
    """How a resource of ``offering`` gets the values of its paired resource
    options it lacks, as ``values_for(attributes)``; None when it has none."""
    found = [
        values_for
        for option_type in _paired_types()
        if (values_for := option_type.backfill(offering)) is not None
    ]
    if not found:
        return None
    return lambda attributes: {
        key: value
        for values_for in found
        for key, value in values_for(attributes).items()
    }
