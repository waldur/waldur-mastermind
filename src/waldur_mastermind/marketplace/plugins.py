from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol

from django.core.exceptions import ImproperlyConfigured
from django.db import utils as db_utils
from django.utils.translation import gettext_lazy as _

from waldur_mastermind.marketplace.enums import normalize_offering_type
from waldur_mastermind.marketplace.settings_groups import OfferingAccessSettings

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from django_stubs_ext import StrOrPromise
    from rest_framework import serializers as drf_serializers
    from rest_framework.request import Request

    from waldur_core.core.executors import BaseExecutor
    from waldur_core.structure.models import Project

    # tach-ignore(type-only: PluginSpec's signatures name the offering; nothing is imported at runtime)
    from waldur_mastermind.marketplace.catalog.models import (
        Offering,
        OfferingComponent,
        Plan,
    )

    # tach-ignore(type-only: PluginSpec's signatures name the processors; nothing is imported at runtime)
    from waldur_mastermind.marketplace.orders.processors import BaseOrderProcessor

    # tach-ignore(type-only: PluginSpec's signatures name the resource; nothing is imported at runtime)
    from waldur_mastermind.marketplace.resources.models import Resource


@dataclass
class Component:
    type: str
    name: str
    measured_unit: str
    billing_type: str
    factor: int = 1
    description: str = ""
    limit_period: str = ""
    limit_amount: int | None = None

    def _asdict(self):
        # Note that factor is not serialized to dict because it is not stored in the database.
        # Currently, it is used only for cost estimation when order is created.
        return {
            "type": self.type,
            "name": self.name,
            "measured_unit": self.measured_unit,
            "billing_type": self.billing_type,
            "limit_period": self.limit_period,
            "limit_amount": self.limit_amount,
        }


ProcessorType = Literal[
    "create_resource_processor",
    "update_resource_processor",
    "delete_resource_processor",
]


class ResourceImporter(Protocol):
    def __call__(
        self,
        *,
        offering: Offering,
        plan: Plan | None,
        project: Project,
        backend_id: str,
        additional_details: dict[str, Any],
        request: Request,
    ) -> Resource: ...


@dataclass(frozen=True, kw_only=True)
class PluginSpec:
    """What an offering type tells the marketplace about itself.

    A provider app builds one in ``AppConfig.ready()`` and passes it to
    ``manager.register``. Every capability is a typed field with the default
    the marketplace assumes for a type that does not declare it, so an
    unregistered type behaves exactly like ``PluginSpec(offering_type=...)``.
    """

    # Application name and model name, for example ``Support.OfferingTemplate``.
    offering_type: str

    # -- Order processing --------------------------------------------------
    # Processor classes that receive an order of each type.
    create_resource_processor: type[BaseOrderProcessor] | None = None
    update_resource_processor: type[BaseOrderProcessor] | None = None
    delete_resource_processor: type[BaseOrderProcessor] | None = None
    # Whether a pending order can be terminated.
    can_terminate_order: bool = False
    # Whether an erred order can be retried.
    supports_order_retry: bool = False
    # Whether an executing order can be interrupted.
    is_interruptible: bool = False

    # -- Components and limits ---------------------------------------------
    # Service type the offering's scope is created with.
    service_type: str | None = None
    # Built-in plan components, for example
    # ``Component(type="storage", name="Storage", measured_unit="GB")``.
    components: Sequence[Component] = ()
    # Narrows the offering components shown for an offering.
    components_filter: (
        Callable[[Offering, QuerySet[OfferingComponent]], QuerySet[OfferingComponent]]
        | None
    ) = None
    # Component types that accept user-defined limits.
    available_limits: Sequence[str] = ()
    # Whether a user may set limits on a resource.
    can_update_limits: bool = False
    # Validates the limits of a resource as a whole.
    limits_validator: Callable[[dict[str, Any]], None] | None = None
    # Raises ValidationError when the limits cannot be billed by a limit plan.
    # Runs only when a resource switches to a plan that bills by limit.
    limit_plan_validator: Callable[[dict[str, Any]], None] | None = None
    # Cap on how many decimal places a provider may allow on component limits.
    # Declare 0 for a backend that maps a limit onto an integer quota, so a
    # fractional limit is rejected at the API instead of being silently
    # truncated at the backend boundary. Leave it None where Waldur cannot
    # know -- the operator then owns the decision.
    max_limit_decimal_places: int | None = None
    # A sentence to show a provider raising component limit precision on
    # this offering, or None. For a plugin whose offerings do not all share
    # one backend -- the site agent covers roughly fifteen -- the answer is
    # not a property of the offering type and no static cap can express it.
    limit_precision_advisory: Callable[[Offering], str | None] | None = None

    # -- Ordering ------------------------------------------------------------
    # Why an offering of this type cannot be ordered at all, or None. Checked
    # before the rest of order validation, so the user is told what to order
    # instead of being asked for a plan the offering can never take.
    order_refusal: Callable[[Offering], str | None] | None = None
    # Whether offerings of this type may publish releases and take orders that
    # name one. Only an integration that leaves a release to the provider, or
    # carries it out, may: one that forwards orders would hand the release to a
    # backend that knows none.
    supports_releases: bool = False
    # Why an offering of a type that supports releases cannot move a resource
    # to another one now, or None. Only the change is refused: an integration
    # that completes update orders on its own would mark it done without making
    # it.
    release_change_refusal: Callable[[Offering], StrOrPromise | None] | None = None
    # What to tell the provider of an offering whose integration leaves the
    # delivery of releases to them, or None. It advises and refuses nothing.
    release_advisory: Callable[[Offering], str | None] | None = None

    # -- Catalog management ------------------------------------------------
    # Whether offering components may be created or deleted over the API.
    can_manage_offering_components: bool = True
    # Whether plans and plan components may be created or deleted over the API.
    can_manage_plans: bool = True
    # Plan fields that cannot be edited over the API.
    plan_fields_that_cannot_be_edited: Sequence[str] = ()
    # Offering fields kept in step with a source outside this Waldur, which
    # would overwrite a local change: an import leaves them alone, and the
    # overview and options update serializers mark them read-only.
    synced_offering_fields: Sequence[str] = ()
    # The plugin_options keys this Waldur sets itself although plugin_options
    # is synced: an import writes them as the API does.
    local_plugin_options: Sequence[str] = ()
    # Resource attribute keys holding secrets, for example a VPC password.
    # A callable is evaluated on every lookup, so it may depend on settings.
    secret_attributes: Sequence[str] | Callable[[], Sequence[str]] = ()
    # Changes how offering attributes are displayed; the stored ones stay.
    change_attributes_for_view: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    # Serializer declaring this plugin's offering plugin_options keys.
    # Merged into catalog's MergedPluginOptionsSerializer at runtime so
    # catalog never imports integration apps.
    plugin_options_serializer: type[drf_serializers.Serializer] | None = None
    # Serializer declaring this plugin's offering secret_options keys.
    # Merged into catalog's MergedSecretOptionsSerializer at runtime.
    secret_options_serializer: type[drf_serializers.Serializer] | None = None

    # -- Import and pull ---------------------------------------------------
    # Name of the backend method listing resources that can be imported.
    get_importable_resources_backend_method: str | None = None
    # Imports a backend resource into the marketplace.
    resource_importer: ResourceImporter | None = None
    # Executor that pulls a resource from its backend.
    pull_resource_executor: type[BaseExecutor] | None = None

    # -- Features ----------------------------------------------------------
    # Whether usage notifications are sent to the customer.
    enable_usage_notifications: bool = False
    # Whether the offering can be imported into a remote Waldur.
    enable_remote_support: bool = False
    # Extra actions offered on a resource. Asked of every registered plugin,
    # whatever the resource's own offering type.
    get_available_resource_actions: Callable[[Resource], Sequence[str]] | None = None


class _AliasedBackends(dict[str, PluginSpec]):
    """Plugin registry that resolves legacy offering type names on lookup.

    Rows written before a type was renamed (or by raw SQL and ``bulk_create``,
    which skip input normalization) still reach the right processors.
    Iteration only yields the canonical names.
    """

    def __getitem__(self, key):
        return super().__getitem__(normalize_offering_type(key))

    def __contains__(self, key):
        return super().__contains__(normalize_offering_type(key))

    def get(self, key, default: Any = None) -> Any:
        return super().get(normalize_offering_type(key), default)


class PluginManager:
    def __init__(self):
        self.backends = {}
        self._extra_plugin_options_serializers: list[
            type[drf_serializers.Serializer]
        ] = []
        self._extra_secret_options_serializers: list[
            type[drf_serializers.Serializer]
        ] = []

    @property
    def backends(self) -> _AliasedBackends:
        return self._backends

    @backends.setter
    def backends(self, value: dict[str, PluginSpec]):
        # Tests swap the registry for a plain dict copy; keep the aliases.
        self._backends = _AliasedBackends(value)

    @staticmethod
    def _check_options_serializer(serializer_cls: Any, label: str) -> None:
        from rest_framework import serializers as drf_serializers

        if not (
            isinstance(serializer_cls, type)
            and issubclass(serializer_cls, drf_serializers.Serializer)
        ):
            raise TypeError(
                f"{label} must be a DRF Serializer subclass, not {serializer_cls!r}."
            )

    def register(self, spec: PluginSpec) -> None:
        """Register an offering type, replacing any earlier registration."""
        if not isinstance(spec, PluginSpec):
            raise TypeError(
                f"manager.register() takes a PluginSpec, not {type(spec).__name__}."
            )
        if spec.plugin_options_serializer is not None:
            self._check_options_serializer(
                spec.plugin_options_serializer, "plugin_options_serializer"
            )
        if spec.secret_options_serializer is not None:
            self._check_options_serializer(
                spec.secret_options_serializer, "secret_options_serializer"
            )
        self.backends[spec.offering_type] = spec

    def register_plugin_options(
        self, serializer_cls: type[drf_serializers.Serializer]
    ) -> None:
        """Register a plugin_options serializer not tied to a single offering type.

        Used by integrations and marketplace sub-contexts (such as FirecREST or
        POSIX/GLAuth) that add plugin_options keys to offerings of other types.
        """
        self._check_options_serializer(serializer_cls, "plugin_options_serializer")
        if serializer_cls not in self._extra_plugin_options_serializers:
            self._extra_plugin_options_serializers.append(serializer_cls)

    def register_secret_options(
        self, serializer_cls: type[drf_serializers.Serializer]
    ) -> None:
        """Register a secret_options serializer not tied to a single offering type."""
        self._check_options_serializer(serializer_cls, "secret_options_serializer")
        if serializer_cls not in self._extra_secret_options_serializers:
            self._extra_secret_options_serializers.append(serializer_cls)

    def get_plugin_options_serializers(
        self,
    ) -> tuple[type[drf_serializers.Serializer], ...]:
        """All registered plugin_options serializers, deduplicated in registration order."""
        seen: list[type[drf_serializers.Serializer]] = []
        for spec in self.backends.values():
            cls = spec.plugin_options_serializer
            if cls is not None and cls not in seen:
                seen.append(cls)
        for cls in self._extra_plugin_options_serializers:
            if cls not in seen:
                seen.append(cls)
        return tuple(seen)

    def get_secret_options_serializers(
        self,
    ) -> tuple[type[drf_serializers.Serializer], ...]:
        """All registered secret_options serializers, deduplicated in registration order."""
        seen: list[type[drf_serializers.Serializer]] = []
        for spec in self.backends.values():
            cls = spec.secret_options_serializer
            if cls is not None and cls not in seen:
                seen.append(cls)
        for cls in self._extra_secret_options_serializers:
            if cls not in seen:
                seen.append(cls)
        return tuple(seen)

    def get_spec(self, offering_type: str) -> PluginSpec:
        """The registered spec, or the defaults for an unregistered type."""
        spec = self.backends.get(offering_type)
        if spec is None:
            return PluginSpec(offering_type=normalize_offering_type(offering_type))
        return spec

    def get_offering_types(self) -> list[str]:
        """
        Return list of offering types filtered by configuration.
        If DISABLED_OFFERING_TYPES is set, these types are excluded.
        """

        all_types = list(self.backends.keys())
        try:
            # Settings are read from the DB; during schema generation or other non-DB contexts
            # (e.g., Spectacular OpenAPI), accessing it may raise ImproperlyConfigured or DB errors.
            disabled = set(OfferingAccessSettings.load().disabled_offering_types)
        except (ImproperlyConfigured, db_utils.Error):
            disabled = set(OfferingAccessSettings().disabled_offering_types)
        if not disabled:
            return all_types
        disabled = {normalize_offering_type(t) for t in disabled}
        return [t for t in all_types if t not in disabled]

    def get_service_type(self, offering_type: str) -> str | None:
        return self.get_spec(offering_type).service_type

    def get_components(self, offering_type: str) -> list[Component]:
        return list(self.get_spec(offering_type).components)

    def get_component_types(self, offering_type: str) -> set[str]:
        return {component.type for component in self.get_components(offering_type)}

    def can_cancel_order(self, offering_type: str) -> bool:
        return self.get_spec(offering_type).can_terminate_order

    def get_secret_attributes(self, offering_type: str) -> list[str]:
        secret_attributes = self.get_spec(offering_type).secret_attributes
        if not isinstance(secret_attributes, Sequence):
            secret_attributes = secret_attributes()
        return list(secret_attributes or [])

    def get_available_limits(self, offering_type: str) -> list[str]:
        return list(self.get_spec(offering_type).available_limits)

    def can_update_limits(self, offering_type: str) -> bool:
        return self.get_spec(offering_type).can_update_limits

    def get_limits_validator(
        self, offering_type: str
    ) -> Callable[[dict[str, Any]], None] | None:
        return self.get_spec(offering_type).limits_validator

    def get_limit_plan_validator(
        self, offering_type: str
    ) -> Callable[[dict[str, Any]], None] | None:
        return self.get_spec(offering_type).limit_plan_validator

    def get_max_limit_decimal_places(self, offering_type: str) -> int | None:
        return self.get_spec(offering_type).max_limit_decimal_places

    def get_limit_precision_advisory(self, offering) -> str | None:
        """Advice for the provider raising this offering's limit precision.

        Unlike the cap above this is per offering, not per type, because the
        plugin that needs it -- the site agent -- fronts many backends that
        disagree about whether a limit can hold a fraction. Returns None when
        the plugin declares no advisory or has nothing to say.
        """
        advisory = self.get_spec(offering.type).limit_precision_advisory
        if advisory is None:
            return None
        return advisory(offering)

    def get_order_refusal(self, offering) -> str | None:
        """Why this offering cannot be ordered, or None when it can."""
        refusal = self.get_spec(offering.type).order_refusal
        if refusal is None:
            return None
        return refusal(offering)

    def get_release_refusal(self, offering) -> StrOrPromise | None:
        """Why this offering cannot publish releases or take orders that name
        one, or None when it can."""
        if self.get_spec(offering.type).supports_releases:
            return None
        return _("This offering's integration does not support releases.")

    def get_release_change_refusal(self, offering) -> StrOrPromise | None:
        """Why this offering's resources cannot move to another release, or
        None when they can."""
        unsupported = self.get_release_refusal(offering)
        if unsupported:
            return unsupported
        refusal = self.get_spec(offering.type).release_change_refusal
        if refusal is None:
            return None
        return refusal(offering)

    def get_release_advisory(self, offering) -> str | None:
        """What the provider has to do for releases that this offering's
        integration will not, or None."""
        advisory = self.get_spec(offering.type).release_advisory
        if advisory is None:
            return None
        return advisory(offering)

    def get_resource_model(self, offering_type: str):
        """
        Returns Django model class which corresponds to resource.
        """
        processor = self.get_processor(offering_type, "create_resource_processor")
        get_resource_model = getattr(processor, "get_resource_model", None)
        if get_resource_model is None:
            return None
        return get_resource_model()

    def get_importable_offering_types(self) -> set[str]:
        return {
            offering_type
            for offering_type in self.get_offering_types()
            if self.get_importable_resources_backend_method(offering_type)
        }

    def get_importable_resources_backend_method(self, offering_type: str) -> str | None:
        return self.get_spec(offering_type).get_importable_resources_backend_method

    def can_import_resource(self, offering_type: str) -> bool:
        return self.get_spec(offering_type).resource_importer is not None

    def import_resource(
        self, offering, plan, project, backend_id, additional_details=None, *, request
    ):
        """
        Imports a backend resource of the offering and returns the marketplace resource.

        ``request`` asked for the import: an importer checks its access to what
        ``additional_details`` names.
        """
        importer = self.get_spec(offering.type).resource_importer
        if not importer:
            raise ValueError(
                f"Offering type {offering.type!r} does not support resource import."
            )
        return importer(
            offering=offering,
            plan=plan,
            project=project,
            backend_id=backend_id,
            additional_details=additional_details or {},
            request=request,
        )

    def get_pull_resource_executor(
        self, offering_type: str
    ) -> type[BaseExecutor] | None:
        return self.get_spec(offering_type).pull_resource_executor

    def get_processor(
        self, offering_type: str, processor_type: ProcessorType
    ) -> type[BaseOrderProcessor] | None:
        """
        Return a processor class for given offering type and order type.
        """
        return getattr(self.get_spec(offering_type), processor_type)

    def get_change_attributes_for_view(
        self, offering_type: str
    ) -> Callable[[dict[str, Any]], dict[str, Any]] | None:
        return self.get_spec(offering_type).change_attributes_for_view

    def get_components_filter(self, offering_type: str):
        """
        Return a function for filtering offering components.
        This function is expected to receive offering and components queryset.
        It should return filtered components queryset as a result.
        """
        return self.get_spec(offering_type).components_filter

    def enable_usage_notifications(self, offering_type: str) -> bool:
        return self.get_spec(offering_type).enable_usage_notifications

    def enable_remote_support(self, offering_type: str) -> bool:
        return self.get_spec(offering_type).enable_remote_support

    def can_manage_offering_components(self, offering_type: str) -> bool:
        return self.get_spec(offering_type).can_manage_offering_components

    def get_plan_fields_that_cannot_be_edited(self, offering_type: str) -> list[str]:
        return list(self.get_spec(offering_type).plan_fields_that_cannot_be_edited)

    def get_synced_offering_fields(self, offering_type: str) -> frozenset[str]:
        return frozenset(self.get_spec(offering_type).synced_offering_fields)

    def get_local_plugin_options(self, offering_type: str) -> frozenset[str]:
        return frozenset(self.get_spec(offering_type).local_plugin_options)

    def can_manage_plans(self, offering_type: str) -> bool:
        return self.get_spec(offering_type).can_manage_plans

    def get_available_resource_actions(self, resource) -> list[str]:
        """
        Returns list of strings identifying available resource actions
        """
        actions = []
        for spec in self.backends.values():
            if spec.get_available_resource_actions:
                actions.extend(spec.get_available_resource_actions(resource))
        return actions

    def supports_order_retry(self, offering_type: str) -> bool:
        return self.get_spec(offering_type).supports_order_retry

    def list_interruptible_offerings(self) -> list[str]:
        return [
            offering_type
            for offering_type, spec in self.backends.items()
            if spec.is_interruptible
        ]


manager = PluginManager()
