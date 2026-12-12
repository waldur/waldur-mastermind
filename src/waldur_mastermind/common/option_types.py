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

        def validate_policy(self, configs):
            return validate_cidr_policy(configs)

Defining a subclass with ``name=`` validates and registers it;
``abstract=True`` shares behaviour without declaring a type. The built-in
types are declared in ``waldur_mastermind.common.builtin_option_types``; an
app declares its own in its ``option_types`` module. ``autodiscover()``, run
from ``MarketplaceConfig.ready()``, imports both, in that order and then in
``INSTALLED_APPS`` order, and freezes the registry: that order is the order of
the type enum in the API. Reading the registry before then is an error, so no
module can capture an incomplete list at import time.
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
    # The keys of default_configs this type validates itself; see
    # validate_policy. A type without its own keys keeps the keys no other
    # type claims.
    policy_keys: ClassVar[tuple[str, ...]] = ()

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


def declarable_names() -> tuple[str, ...]:
    """The types a provider may give an option: the API's type enum."""
    return names(lambda t: t.declarable)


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
