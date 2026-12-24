"""Registry of offering option types.

An offering's ``options`` and ``resource_options`` are maps of option name to
a dict whose ``type`` names an ``OptionType`` subclass declared here. Built-in
types are declared in ``waldur_mastermind.marketplace.option_registry.builtins``;
an app declares its own in its ``option_types`` module. ``autodiscover()``, run
from ``MarketplaceConfig.ready()``, imports them and freezes the registry.

One declaration owns a type's value field, what a provider configures for it
(``Policy``), and what it takes part in (patterns, transforms, uniqueness,
visibility). Hooks (``check_definition``, ``check_value``, ``check_values``,
``check_option_references``, ``can_seed_from``, ``check_offering``,
``check_order_options``, ``check_in_project``, ``check_without_project``, and
the resource-option pairing of ``PairedResourceOption``) let catalog and orders
run every type's rules through the runners below without naming the app that
owns the type. A type also answers what a ``visible_if`` rule on its options
may say and what it means (``visible_if_error``, ``visible_if_matches``).
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from importlib import import_module
from typing import TYPE_CHECKING, Any, ClassVar

from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import autodiscover_modules
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.common.serializers import VISIBLE_IF_OPERATOR_NOT_EMPTY

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

    from waldur_core.core.models import User
    from waldur_core.structure import models as structure_models

BUILTIN_MODULE = "waldur_mastermind.marketplace.option_registry.builtins"

_registry: dict[str, OptionType] = {}
_pinned_order: tuple[str, ...] = ()
_pinned_policy_order: tuple[str, ...] = ()
_discovered = False
_frozen = False


class OptionType:
    """One type of offering option (``string``, ``cidr``, ``k8s_cluster_config``, ...).

    Subclass with ``name="..."`` to declare a type, or ``abstract=True`` to
    share behavior between types without declaring one. One instance is kept
    per declared type; hold no per-request state on ``self``.
    """

    name: ClassVar[str]
    value_field: ClassVar[type[serializers.Field]] = serializers.CharField
    # Offered to providers as a type choice; False keeps a legacy type checked
    # without letting new offerings declare it.
    declarable: ClassVar[bool] = True
    # False for a type the customer never fills in (calculated on the server).
    takes_input: ClassVar[bool] = True
    # False when the value is never stored with the order's other values
    # (secrets, calculated totals), so a "not empty" visibility rule cannot
    # read it.
    stored_with_values: ClassVar[bool] = True
    # The value is stored as the field cleaned it, not as it was submitted.
    stores_cleaned: ClassVar[bool] = False
    accepts_pattern: ClassVar[bool] = False
    accepts_transform: ClassVar[bool] = False
    can_be_unique: ClassVar[bool] = False
    # Its values can be compared by size, so a validators rule (gt, gte, lt,
    # lte) may name it.
    comparable: ClassVar[bool] = False
    # Its value is a quantity, so a resource option of it may be shown as the
    # limit of a usage-based component (display_limit_config).
    is_quantity: ClassVar[bool] = False
    # Its value is a credential: never stored with the other values, but
    # taken from the submitted ones and stored encrypted.
    sensitive: ClassVar[bool] = False
    # What an option of this type holds when no value was submitted: None for
    # no answer; False for a switch, whose unticked box is not submitted.
    value_when_missing: ClassVar[Any] = None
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
                "declares one inside option_registry.temporary()."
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
        """The serializer field that checks one submitted value; None for a
        type the customer never fills in."""
        if not self.takes_input:
            return None
        params: dict[str, Any] = {}
        # A default fills in a missing value, so the field is then never
        # required (DRF also refuses a field built with both).
        default = option.get("default")
        if default:
            params["default"] = default
        else:
            params["required"] = bool(option.get("required")) and not optional
        params.update(
            self.field_kwargs(
                name, option, stored=stored, trust_provider_end=trust_provider_end
            )
        )
        return self.value_field(**params)

    def validate_policy(self, configs: dict) -> dict:
        """Check the default_configs keys in ``policy_keys``; return them cleaned."""
        return configs

    def stored_forms(self, value: Any) -> list:
        """The stored forms of ``value`` that count as the same value, for
        uniqueness: values are stored as submitted, so one value may have
        more than one."""
        return [value]

    # -- Hooks: no-ops by default, so a runner calls every type ---------------

    def check_definition(self, attrs: dict) -> dict:
        """The provider's definition of one option of this type, checked;
        called by the option serializer once the generic checks passed."""
        return attrs

    def check_value(self, value: Any, option: dict) -> None:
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

    def check_offering(
        self,
        options: Any,
        customer: structure_models.Customer | None,
        *,
        resource_options: bool,
    ) -> None:
        """Check an offering's options (or resource_options) against its
        provider ``customer``; raise with errors keyed as the option serializer
        keys them."""

    def check_order_options(self, options: dict) -> None:
        """Check an offering's order options (by name) as this type sees them."""

    def check_in_project(
        self,
        options: dict,
        attributes: Any,
        project: structure_models.Project,
        *,
        enforce_limits: bool,
        provider: structure_models.Customer | None = None,
        user: User | None = None,
        stored: dict | None = None,
    ) -> Any:
        """``attributes`` with this type's values checked against the
        ordering ``project``; others are left as they are."""
        return attributes

    def check_without_project(self, options: dict, values: dict) -> None:
        """Refuse options of this type that cannot be requested before an
        ordering project exists (for example through a call or proposal);
        raise serializers.ValidationError keyed by option name."""

    # -- Visibility: how a visible_if rule reads an option of this type -------
    #
    # The offering serializer asks visible_if_error when a provider saves a
    # rule, and get_hidden_options asks visible_if_matches and
    # visible_if_key_matches when a customer's values are checked: what a rule
    # on this type may say, and what it means, are answered in one place.

    def visible_if_error(
        self,
        option: dict,
        operator: str,
        keys: tuple[str, ...],
        values: list,
    ) -> StrOrPromise | None:
        """Why a visible_if rule on ``option`` cannot be kept; None when it can.

        ``operator`` is the rule's, ``keys`` the path it names inside the
        option's value (empty for the value as a whole), and ``values`` its
        values (empty for not_empty). The message may name the rule's
        ``%(field)s``, the shown option's ``%(name)s`` and this type's
        ``%(keys)s``.
        """
        if operator == VISIBLE_IF_OPERATOR_NOT_EMPTY:
            # A rule on whether an option has a value: any input may control
            # it, as a whole, except one whose value is not kept with the
            # others.
            if keys:
                return _(
                    "Option %(name)s can name a key inside %(field)s only to "
                    "check it for given values."
                )
            if not self.stored_with_values:
                return _(
                    "Option %(field)s referenced by option %(name)s cannot "
                    "decide whether it is shown: its value is not kept with "
                    "the order."
                )
            return None
        if keys:
            # A rule on a key inside a structured option: the key must be one
            # a rule may name, and the values all booleans (a flag) or all
            # strings.
            if not self.visible_if_keys:
                return _(
                    "Option %(name)s can name a key inside %(field)s only when "
                    "that option is a Kubernetes cluster option."
                )
            if ".".join(keys) not in self.visible_if_keys:
                return _(
                    "Option %(name)s refers to %(field)s, which is not one of "
                    "the answers a rule can use: %(keys)s."
                )
            if not (
                all(isinstance(value, bool) for value in values)
                or all(isinstance(value, str) for value in values)
            ):
                return _(
                    "Values of the visibility rule of option %(name)s must be "
                    "all booleans or all strings for %(field)s."
                )
            return None
        if not self.controls_visibility:
            return _(
                "Option %(field)s referenced by option %(name)s must be "
                "a boolean, select_string or select_string_multi option."
            )
        if not self.visible_if_values_valid(option, values):
            return _(
                "Values of the visibility rule of option %(name)s "
                "are not valid for option %(field)s."
            )
        return None

    def visible_if_values_valid(self, option: dict, values: list) -> bool:
        """Whether a rule's given values are values ``option`` can hold; asked
        only of a type that controls_visibility."""
        return True

    def visible_if_matches(self, option: dict, value: Any, values: list) -> bool:
        """Whether ``value``, submitted for ``option``, is one of a rule's
        given ``values``."""
        return False

    def visible_if_key_matches(
        self, value: Any, keys: tuple[str, ...], values: list
    ) -> bool:
        """Whether the key at ``keys`` inside ``value`` is one of a rule's
        given ``values``; asked only of a type with visible_if_keys.

        The values say what the key holds: booleans for a flag, whose absence
        means false, as for a checkbox; strings for a choice or a list of them.
        """
        for key in keys:
            if not isinstance(value, dict):
                value = None
                break
            value = value.get(key)
        if values and all(isinstance(item, bool) for item in values):
            if value is None:
                value = False
            # Read as a boolean option's value is, so "true" or 1 sent by an
            # API client counts as ticked.
            try:
                value = serializers.BooleanField().to_internal_value(value)
            except serializers.ValidationError:
                return False
            return any(item is value for item in values)
        if isinstance(value, str):
            return value in values
        if isinstance(value, list):
            return any(isinstance(item, str) and item in values for item in value)
        return False

    # -- How a value reads outside the forms ----------------------------------
    #
    # The proposal PDF asks value_as_text, and a create-order ticket asks
    # value_for_provider (its YAML form) and provider_text (its text form): a
    # type with a rendering of its own keeps it here, with the type, rather
    # than in the app that writes the document.

    def value_as_text(self, value: Any) -> str | None:
        """A scalar value of this type as a person reads it in a document;
        None to show the value as it is."""
        return None

    def value_for_provider(self, option: dict, value: Any, order: Any) -> Any:
        """A value of this type as the provider's ticket gives it for
        ``order``: what the provider needs to act on, such as the names of the
        resources it holds the IDs of."""
        return value

    def provider_text(
        self, label: str, option: dict, value: Any, order: Any
    ) -> str | None:
        """The text ticket's lines for a value of this type under ``label``;
        None for the ticket's own (a nested value as YAML, any other as
        ``label: 'value'``)."""
        return None


class PairedResourceOption(OptionType, abstract=True):
    """A resource option whose value is taken from an order option."""

    def pair(self, resource_options: Any, order_options: dict | None) -> Any:
        """``resource_options`` with this type's options paired to the order
        options they follow; raise when one cannot be paired."""
        return resource_options

    def ordered_values(self, resource_options: dict, attributes: Any) -> dict:
        """The values of this type's resource options for a new resource
        ordered with ``attributes``."""
        return {}

    def backfill(self, offering: Any) -> Callable[[dict], dict] | None:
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
            "The option types are read before option_registry.autodiscover() ran: "
            "read them when a request or a check runs, not at import time."
        )
    return _registry


def get(name: Any) -> OptionType | None:
    """The declared type, or None for a name no one declared."""
    return _types().get(name) if isinstance(name, str) else None


def by_name(name: Any) -> OptionType:
    """The declared type; a name no one declared is checked as a string."""
    found = get(name)
    return found if found is not None else _UNDECLARED


def of(option: Any) -> OptionType:
    """The type of an option (a dict with a ``type``)."""
    return by_name(option.get("type") if isinstance(option, dict) else None)


def all_types() -> tuple[OptionType, ...]:
    return tuple(_types().values())


def names(where: Callable[[OptionType], object] = lambda t: True) -> tuple[str, ...]:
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
def temporary() -> Generator[None]:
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
    options: Any, order_options: dict | None = None, *, field: str = "options"
) -> None:
    """Each type's cross-option reference checks on offering option definitions."""
    if not options:
        return
    for option_type in all_types():
        option_type.check_option_references(options, order_options, field=field)


def can_seed_resource_option(resource_option: dict, order_option: dict | None) -> bool:
    """Whether a new resource's option may take the ordered attribute value."""
    return of(resource_option).can_seed_from(resource_option, order_option or {})


def run_offering_checks(
    options: Any,
    customer: structure_models.Customer | None,
    *,
    resource_options: bool = False,
) -> None:
    for option_type in all_types():
        option_type.check_offering(options, customer, resource_options=resource_options)


def run_order_option_checks(options: dict) -> None:
    for option_type in all_types():
        option_type.check_order_options(options)


def run_project_checks(
    options: dict,
    attributes: Any,
    project: structure_models.Project,
    *,
    enforce_limits: bool = True,
    provider: structure_models.Customer | None = None,
    user: User | None = None,
    stored: dict | None = None,
) -> Any:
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


def pair_resource_options(resource_options: Any, order_options: dict | None) -> Any:
    for option_type in _paired_types():
        resource_options = option_type.pair(resource_options, order_options)
    return resource_options


def is_paired_resource_option(option: Any) -> bool:
    return isinstance(of(option), PairedResourceOption)


def ordered_resource_values(resource_options: dict, attributes: Any) -> dict:
    values: dict = {}
    for option_type in _paired_types():
        values.update(option_type.ordered_values(resource_options, attributes))
    return values


def resource_backfill(offering: Any) -> Callable[[dict], dict] | None:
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
