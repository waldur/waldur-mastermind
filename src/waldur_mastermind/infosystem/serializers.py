from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

from django.db.models import Field
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.validators import UniqueTogetherValidator

from waldur_core.core import access, contributions
from waldur_core.core import serializers as core_serializers
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import has_permission
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import OfferingStates
from waldur_mastermind.marketplace.resources import models as resources_models

from . import availability as availability_module
from . import (
    bindings,
    dependencies,
    enums,
    filters,
    models,
    service_pricing,
    template_library,
    template_quotes,
)
from . import permissions as environment_permissions

# Who InfosystemSerializer.validate lets create an infosystem: the permission
# held on the organisation the request names. Change the two together.
CREATES_INFOSYSTEM = access.permission(PermissionEnum.CREATE_INFOSYSTEM, ["customer"])
# Who ComponentSerializer.validate lets add a component: the permission to
# change the infosystem, held on it or on its organisation. Change the two
# together.
CREATES_COMPONENT = environment_permissions.declared(
    PermissionEnum.UPDATE_INFOSYSTEM, "environment"
)
# Who OfferingPromiseSerializer.validate lets state an offering's promise:
# the permission to change offerings, held on the provider; for a per-tenant
# child offering, the provider of its parent (``models.provider_offering``).
# Change the two together.
STATES_PROMISE = access.permission(PermissionEnum.UPDATE_OFFERING, ["provider"])
# A reference changes the infosystem that owns the referenced component too:
# ComponentSerializer.validate checks the same permission there.
CREATES_REFERENCE = access.custom(
    "A reference also needs the permission to change the infosystem that "
    "owns the referenced component, which must be in the same organization."
)


def plan_available(plan, customer) -> bool:
    """Whether the organisation could order on the plan: an active plan of an
    active offering it may see, as the marketplace offers them."""
    offering = plan.offering
    if plan.archived or offering.state != OfferingStates.ACTIVE:
        return False
    if not offering.shared and offering.customer_id != customer.id:
        return False
    groups = set(customer.organization_groups.values_list("pk", flat=True))
    for restricted in (offering, plan):
        allowed = set(restricted.organization_groups.values_list("pk", flat=True))
        if allowed and not allowed & groups:
            return False
    return True


SELECTOR_KEYS = {
    enums.SelectorTypes.RESOURCE: {
        "type",
        "offering_uuid",
        "offering_type",
        "plan_uuid",
        "project_uuid",
        "name_glob",
    },
    enums.SelectorTypes.MANUAL: {"type"},
}


class InfosystemEnvironmentRefSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()


def _visibility(context) -> filters.InfosystemEnvironmentVisibility:
    """One per request, so that a list asks who sees what once."""
    request = context.get("request")
    return contributions.RenderContext(context).memo(
        "infosystem.visibility",
        lambda: filters.InfosystemEnvironmentVisibility(
            request.user if request else None
        ),
    )


def _referrers(context, environments) -> tuple[list, int]:
    """The infosystems the caller may see, by name, and how many others."""
    visibility = _visibility(context)
    unique = {environment.pk: environment for environment in environments}.values()
    shown = sorted(
        (environment for environment in unique if visibility.shown(environment)),
        key=lambda environment: (environment.name, environment.pk),
    )
    return (
        [{"uuid": i.uuid.hex, "name": i.name} for i in shown],
        len(unique) - len(shown),
    )


def validate_selector(selector):
    if not selector:
        return {}
    if not isinstance(selector, dict):
        raise serializers.ValidationError(_("A selector must be an object."))
    allowed = SELECTOR_KEYS.get(selector.get("type"))
    if allowed is None:
        raise serializers.ValidationError(
            _("Selector type must be one of: %s.")
            % ", ".join(enums.SelectorTypes.CHOICES)
        )
    unknown = set(selector) - allowed
    if unknown:
        raise serializers.ValidationError(
            _("Unknown selector keys: %s.") % ", ".join(sorted(unknown))
        )
    for key, value in selector.items():
        if not isinstance(value, str):
            raise serializers.ValidationError(_("%s must be a string.") % key)
    return selector


class InfosystemEnvironmentSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    if TYPE_CHECKING:
        context: dict[str, Any]

    infosystem = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.Infosystem.objects.all(),
        required=False,
        help_text=_(
            "The infosystem the environment belongs to. Without it, an "
            "infosystem of the environment's name is created in the "
            "organization."
        ),
    )
    infosystem_name = serializers.ReadOnlyField(source="infosystem.name")
    customer = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=structure_models.Customer.objects.all(),
        required=False,
        help_text=_("The organization; taken from the infosystem when it is named."),
    )
    customer_name = serializers.ReadOnlyField(source="customer.name")
    project = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=structure_models.Project.available_objects.all(),
        required=False,
        allow_null=True,
    )
    project_name = serializers.ReadOnlyField(source="project.name", allow_null=True)
    external_ref = serializers.ReadOnlyField(source="infosystem.external_ref")
    components_count = serializers.SerializerMethodField()
    referenced_by = serializers.SerializerMethodField(
        help_text=_(
            "Other infosystems with a reference to any of its components, "
            "which deleting it leaves broken. Only those the caller may see "
            "are named; referenced_by_hidden_count counts the rest."
        )
    )
    referenced_by_hidden_count = serializers.SerializerMethodField()

    class Meta:
        model = models.InfosystemEnvironment
        view_name = "infosystem-environment-detail"
        fields = (
            "url",
            "uuid",
            "name",
            "description",
            "infosystem",
            "infosystem_name",
            "kind",
            "customer",
            "customer_name",
            "project",
            "project_name",
            "external_ref",
            "state",
            "availability_target",
            "components_count",
            "referenced_by",
            "referenced_by_hidden_count",
            "created",
            "modified",
        )
        protected_fields = ("customer", "infosystem")
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "infosystem-environment-detail",
            },
        }
        # The infosystem may be left out on create, so the unique name within
        # it is checked in validate().
        validators = []

    def get_components_count(self, environment) -> int:
        # Annotated by the view's queryset; a created instance has none.
        count = getattr(environment, "components_count", None)
        return environment.components.count() if count is None else count

    def _referrers(self, environment):
        def _compute():
            # Prefetched by the view's queryset; a created instance has none.
            shared = getattr(environment, "shared_components", None)
            if shared is None:
                references = models.Component.objects.filter(
                    referenced__environment=environment
                ).select_related("environment")
            else:
                references = [r for c in shared for r in c.references.all()]
            return _referrers(
                self.context,
                [
                    r.environment
                    for r in references
                    if r.environment_id != environment.pk
                ],
            )

        return contributions.RenderContext(self.context).memo(
            ("infosystem.referrers", environment.pk), _compute
        )

    @extend_schema_field(InfosystemEnvironmentRefSerializer(many=True))
    def get_referenced_by(self, environment):
        return self._referrers(environment)[0]

    def get_referenced_by_hidden_count(self, environment) -> int:
        return self._referrers(environment)[1]

    def validate(self, attrs):
        infosystem = attrs.get("infosystem") or (
            self.instance.infosystem if self.instance else None
        )
        if infosystem is None:
            if not attrs.get("customer"):
                raise serializers.ValidationError(
                    {"infosystem": _("Name the infosystem or the organization.")}
                )
        elif attrs.get("customer") and attrs["customer"] != infosystem.customer:
            raise serializers.ValidationError(
                {
                    "customer": _(
                        "The environment belongs to the infosystem's organization."
                    )
                }
            )
        else:
            attrs["customer"] = infosystem.customer
            # Required of a new row, so without it there is an instance.
            name = (
                attrs.get("name")
                or cast(models.InfosystemEnvironment, self.instance).name
            )
            taken = infosystem.environments.filter(name=name)
            if self.instance:
                taken = taken.exclude(pk=self.instance.pk)
            if taken.exists():
                raise serializers.ValidationError(
                    {
                        "name": _(
                            "The infosystem already has an environment of this name."
                        )
                    }
                )
        customer = attrs["customer"]
        if not self.instance and not has_permission(
            self.context["request"], PermissionEnum.CREATE_INFOSYSTEM, customer
        ):
            raise PermissionDenied()
        project = attrs.get("project")
        if project is not None and project.customer_id != customer.id:
            raise serializers.ValidationError(
                {"project": _("The project must belong to the organization.")}
            )
        if (
            self.instance
            and "project" in attrs
            and project != self.instance.project
            and not environment_permissions.may_reach_project(
                self.context["request"], customer, project
            )
        ):
            raise PermissionDenied(
                _(
                    "Moving an infosystem to a project, or to the whole "
                    "organization, needs permission there."
                )
            )
        return attrs

    def create(self, validated_data):
        if validated_data.get("infosystem") is None:
            # An environment created on its own starts an infosystem of its
            # name, or joins the organization's infosystem of that name.
            validated_data["infosystem"], _created = (
                models.Infosystem.objects.get_or_create(
                    customer=validated_data["customer"],
                    name=validated_data["name"],
                    defaults={"description": validated_data.get("description", "")},
                )
            )
        return super().create(validated_data)


class ComponentSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    if TYPE_CHECKING:
        context: dict[str, Any]

    environment = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.InfosystemEnvironment.objects.all()
    )
    environment_name = serializers.ReadOnlyField(source="environment.name")
    intended_plan = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=catalog_models.Plan.objects.all(),
        required=False,
        allow_null=True,
    )
    category = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=catalog_models.Category.objects.all(),
        required=False,
        allow_null=True,
    )
    category_title = serializers.ReadOnlyField(source="category.title", allow_null=True)
    referenced = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.Component.objects.select_related("environment"),
        required=False,
        allow_null=True,
        help_text=_(
            "For a reference only, and given when it is created: the "
            "component of another infosystem of the organization that it "
            "uses. Null once that component is deleted."
        ),
    )
    referenced_component_name = serializers.SerializerMethodField()
    referenced_environment_uuid = serializers.SerializerMethodField()
    referenced_environment_name = serializers.SerializerMethodField(
        help_text=_(
            "Null when the caller may not see the infosystem that owns the "
            "referenced component, as is its uuid and the component's name."
        )
    )
    broken = serializers.SerializerMethodField(
        help_text=_("A reference whose component was deleted.")
    )
    referenced_by = serializers.SerializerMethodField(
        help_text=_(
            "Other infosystems with a reference to the component, which "
            "deleting it leaves broken. Only those the caller may see are "
            "named; referenced_by_hidden_count counts the rest."
        )
    )
    referenced_by_hidden_count = serializers.SerializerMethodField()
    live_bindings_count = serializers.SerializerMethodField()
    details_hidden = serializers.SerializerMethodField(
        help_text=_(
            "True when the component connects to resources outside the "
            "caller's projects, or its selector can reach other projects. "
            "Only uuid, name, kind, role and the infosystem are given then; "
            "description, selector, expected_min, expected_max, "
            "intended_plan, declared and live_bindings_count are null. "
            "Always false for staff, support and holders of a role on the "
            "organization."
        )
    )

    class Meta:
        model = models.Component
        view_name = "infosystem-component-detail"
        fields = (
            "url",
            "uuid",
            "environment",
            "environment_name",
            "name",
            "description",
            "role",
            "kind",
            "selector",
            "expected_min",
            "expected_max",
            "intended_plan",
            "category",
            "category_title",
            "planned_limits",
            "planned_count",
            "declared",
            "required_count",
            "critical",
            "entry_point",
            "referenced",
            "referenced_component_name",
            "referenced_environment_uuid",
            "referenced_environment_name",
            "broken",
            "referenced_by",
            "referenced_by_hidden_count",
            "live_bindings_count",
            "details_hidden",
            "created",
            "modified",
        )
        protected_fields = ("environment", "referenced")
        # The unique name only: the generated check of the unique reference
        # would make referenced required. That one is checked in validate,
        # with a message of its own.
        validators = [
            UniqueTogetherValidator(
                queryset=models.Component.objects.all(),
                fields=("environment", "name"),
            )
        ]
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "infosystem-component-detail",
            },
            # Null in responses when the details are hidden; null in a
            # request means empty.
            "description": {"allow_null": True},
            "selector": {"allow_null": True},
            "declared": {"allow_null": True},
        }

    # Null when details_hidden is true.
    HIDDEN_FIELDS = (
        "description",
        "selector",
        "expected_min",
        "expected_max",
        "intended_plan",
        "category",
        "category_title",
        "planned_limits",
        "planned_count",
        "declared",
        "referenced",
        "referenced_component_name",
        "referenced_environment_uuid",
        "referenced_environment_name",
        "live_bindings_count",
    )

    def _owner(self, component):
        """The referenced component when the caller may see its infosystem."""
        owner = component.referenced
        if owner is None or not _visibility(self.context).shown(owner.environment):
            return None
        return owner

    def get_referenced_component_name(self, component) -> str | None:
        owner = self._owner(component)
        return owner.name if owner else None

    def get_referenced_environment_uuid(self, component) -> str | None:
        owner = self._owner(component)
        return owner.environment.uuid.hex if owner else None

    def get_referenced_environment_name(self, component) -> str | None:
        owner = self._owner(component)
        return owner.environment.name if owner else None

    def get_broken(self, component) -> bool:
        return component.is_broken

    def _referrers(self, component):
        return contributions.RenderContext(self.context).memo(
            ("infosystem.component_referrers", component.pk),
            lambda: _referrers(
                self.context,
                [reference.environment for reference in component.references.all()],
            ),
        )

    @extend_schema_field(InfosystemEnvironmentRefSerializer(many=True))
    def get_referenced_by(self, component):
        return self._referrers(component)[0]

    def get_referenced_by_hidden_count(self, component) -> int:
        return self._referrers(component)[1]

    def get_live_bindings_count(self, component) -> int | None:
        # Annotated by the view's queryset; a created instance has none.
        count = getattr(component, "live_bindings_count", None)
        if count is None:
            count = component.bindings.filter(models.live_bindings()).count()
        return count

    def get_details_hidden(self, component) -> bool:
        details = contributions.RenderContext(self.context).memo(
            "infosystem.component_details",
            lambda: filters.ComponentDetails(self.context["request"].user),
        )
        # Annotated by the view's queryset; a created instance has none.
        if hasattr(component, "live_binding_project_ids"):
            project_ids = component.live_binding_project_ids or []
        else:
            project_ids = component.bindings.filter(models.live_bindings()).values_list(
                "resource__project_id", flat=True
            )
        return not details.shown(component, project_ids)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if data.get("details_hidden"):
            for name in self.HIDDEN_FIELDS:
                if name in data:
                    data[name] = None
        return data

    def validate_description(self, description):
        return description or ""

    def validate_declared(self, declared):
        return declared or {}

    def validate_selector(self, selector):
        return validate_selector(selector)

    def validate(self, attrs):
        # Required of a new row, so without it there is an instance.
        environment = (
            attrs.get("environment")
            or cast(models.Component, self.instance).environment
        )
        if not self.instance and not environment_permissions.can(
            self.context["request"], PermissionEnum.UPDATE_INFOSYSTEM, environment
        ):
            raise PermissionDenied()

        def value(name):
            if name in attrs:
                return attrs[name]
            return getattr(self.instance, name, None) if self.instance else None

        kind = value("kind") or enums.ComponentKinds.BOUND
        self._validate_reference(attrs, environment, kind, value)
        self._validate_reach(attrs, environment, kind, value)
        if kind == enums.ComponentKinds.PLANNED and not value("intended_plan"):
            raise serializers.ValidationError(
                {"intended_plan": _("A planned component needs a plan.")}
            )
        if kind == enums.ComponentKinds.EXTERNAL and value("selector"):
            raise serializers.ValidationError(
                {"selector": _("An external component has no resources to select.")}
            )
        if kind != enums.ComponentKinds.EXTERNAL and value("declared"):
            raise serializers.ValidationError(
                {"declared": _("Only an external component has declared values.")}
            )
        expected_min, expected_max = value("expected_min"), value("expected_max")
        if (
            expected_min is not None
            and expected_max is not None
            and expected_min > expected_max
        ):
            raise serializers.ValidationError(
                {"expected_max": _("Must not be lower than expected_min.")}
            )
        # A plan archived after it was chosen does not lock the component;
        # it is checked when chosen, and when the component becomes planned.
        plan = value("intended_plan")
        becomes_planned = kind == enums.ComponentKinds.PLANNED and (
            not self.instance or self.instance.kind != enums.ComponentKinds.PLANNED
        )
        if (
            plan is not None
            and ("intended_plan" in attrs or becomes_planned)
            and not plan_available(plan, environment.customer)
        ):
            raise serializers.ValidationError(
                {"intended_plan": _("The plan is not available to the organization.")}
            )
        return attrs

    def _validate_reach(self, attrs, environment, kind, value):
        """A selector binds resources of the infosystem's project, or of the
        whole organization, narrowed to one project if it names one. Choosing
        them needs the same permission as binding one by hand: a role on the
        infosystem alone does not reach into a project."""
        selector = value("selector") or {}
        if (
            kind != enums.ComponentKinds.BOUND
            or selector.get("type") != enums.SelectorTypes.RESOURCE
        ):
            return
        if (
            self.instance
            and "kind" not in attrs
            and selector == (self.instance.selector or {})
        ):
            return
        project = environment.project
        if project is None and selector.get("project_uuid"):
            project = structure_models.Project.available_objects.filter(
                uuid=bindings._hex(selector["project_uuid"]) or None,
                customer=environment.customer,
            ).first()
            if project is None:
                raise serializers.ValidationError(
                    {"selector": _("The project must belong to the organization.")}
                )
        if not environment_permissions.may_reach_project(
            self.context["request"], environment.customer, project
        ):
            raise PermissionDenied(
                _(
                    "Selecting resources of a project, or of the whole "
                    "organization, needs permission there."
                )
            )

    def _validate_reference(self, attrs, environment, kind, value):
        """A reference names its component once, when it is created, and has
        nothing of its own that would select, count or price resources."""
        reference = enums.ComponentKinds.REFERENCE
        if self.instance:
            if "kind" in attrs and (kind == reference) != (
                self.instance.kind == reference
            ):
                raise serializers.ValidationError(
                    {
                        "kind": _(
                            "A component cannot become a reference, or stop "
                            "being one: add a new component instead."
                        )
                    }
                )
            # referenced itself is read-only on update (protected_fields).
            if kind != reference:
                return
        else:
            if kind != reference:
                if attrs.get("referenced") is not None:
                    raise serializers.ValidationError(
                        {
                            "referenced": _(
                                "Only a reference refers to another component."
                            )
                        }
                    )
                return
            self._validate_owner(attrs.get("referenced"), environment)
        for name, message in (
            (
                "selector",
                _(
                    "A reference binds no resources: it uses those of the "
                    "referenced component."
                ),
            ),
            ("expected_min", _("A reference has no expected count of its own.")),
            ("expected_max", _("A reference has no expected count of its own.")),
            (
                "intended_plan",
                _("A reference is not ordered: the referenced component is."),
            ),
            (
                "declared",
                _(
                    "A reference has no declared values: those of the "
                    "referenced component apply."
                ),
            ),
        ):
            current = value(name)
            if current not in (None, {}, ""):
                raise serializers.ValidationError({name: message})

    def _validate_owner(self, owner, environment):
        if owner is None:
            raise serializers.ValidationError(
                {"referenced": _("A reference needs the component it refers to.")}
            )
        request = self.context["request"]
        if not _visibility(self.context).shown(owner.environment):
            # The answer for a component that does not exist.
            raise serializers.ValidationError(
                {
                    "referenced": _("Object with uuid=%s does not exist.")
                    % owner.uuid.hex
                }
            )
        # Creating a reference changes both infosystems: the owner's
        # component gains a user.
        if not environment_permissions.can(
            request, PermissionEnum.UPDATE_INFOSYSTEM, owner.environment
        ):
            raise PermissionDenied(
                _("You may not change the infosystem that owns the component.")
            )
        if owner.environment.customer_id != environment.customer_id:
            raise serializers.ValidationError(
                {
                    "referenced": _(
                        "The component must belong to an infosystem of the "
                        "same organization."
                    )
                }
            )
        if owner.environment_id == environment.pk:
            raise serializers.ValidationError(
                {"referenced": _("The component must belong to another infosystem.")}
            )
        if owner.kind == enums.ComponentKinds.REFERENCE:
            raise serializers.ValidationError(
                {
                    "referenced": _(
                        "A reference cannot refer to another reference: refer "
                        "to the component it refers to."
                    )
                }
            )
        if models.Component.objects.filter(
            environment=environment, referenced=owner
        ).exists():
            raise serializers.ValidationError(
                {"referenced": _("The infosystem already refers to this component.")}
            )


class BindingSerializer(serializers.HyperlinkedModelSerializer):
    component = serializers.SlugRelatedField(slug_field="uuid", read_only=True)
    component_name = serializers.ReadOnlyField(source="component.name")
    environment = serializers.SlugRelatedField(
        slug_field="uuid", source="component.environment", read_only=True
    )
    is_live = serializers.BooleanField(read_only=True)
    unbind_reason = serializers.SerializerMethodField()

    class Meta:
        model = models.Binding
        fields = (
            "url",
            "uuid",
            "component",
            "component_name",
            "environment",
            "resource_uuid",
            "resource_name",
            "scope_kind",
            "scope_name",
            "origin",
            "bound_at",
            "unbound_at",
            "unbind_reason",
            "is_live",
        )
        read_only_fields = fields
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "infosystem-binding-detail"},
        }

    def get_unbind_reason(self, binding) -> str:
        return bindings.reason_text(binding.unbind_reason)


class ReevaluateResultSerializer(serializers.Serializer):
    bound = serializers.IntegerField()
    ended = serializers.IntegerField()


class BindRequestSerializer(serializers.Serializer):
    resource = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=resources_models.Resource.objects.all(),
    )
    scope_kind = serializers.CharField(required=False, allow_blank=True, default="")
    scope_name = serializers.CharField(required=False, allow_blank=True, default="")

    def validate_resource(self, resource):
        # Checked first, so that nothing is said about another organization's
        # resource, its state included.
        if not bindings.in_scope(self.context["component"].environment, resource):
            raise serializers.ValidationError(
                _(
                    "The resource must belong to the infosystem's "
                    "organization, and to its project when it has one."
                )
            )
        environment = self.context["component"].environment
        if not environment_permissions.may_reach_project(
            self.context["request"], environment.customer, resource.project
        ):
            raise PermissionDenied(
                _("Binding a resource needs permission on its project.")
            )
        # The states a selector does not bind: a terminated resource would be
        # unbound again at once, a creating one may never come up.
        if resource.state in bindings.UNBOUND_STATES:
            raise serializers.ValidationError(
                _("A resource that is being created or is terminated cannot be bound.")
            )
        return resource

    def validate(self, attrs):
        component = self.context["component"]
        # A binding of a retired infosystem would be ended at once.
        if component.environment.state == enums.InfosystemStates.RETIRED:
            raise serializers.ValidationError(
                _("A retired infosystem cannot bind resources.")
            )
        if component.kind != enums.ComponentKinds.BOUND:
            raise serializers.ValidationError(
                _("Only a bound component has resources.")
            )
        resource = attrs["resource"]
        if bool(attrs["scope_kind"]) != bool(attrs["scope_name"]):
            raise serializers.ValidationError(
                _("Give both scope_kind and scope_name, or neither.")
            )
        held = bindings.holder(resource, attrs["scope_kind"], attrs["scope_name"])
        if held is not None:
            raise serializers.ValidationError(
                {
                    "resource": _(
                        "Already bound to component %(component)s of infosystem "
                        "%(infosystem)s."
                    )
                    % {
                        "component": held.component.name,
                        "infosystem": str(held.component.environment),
                    }
                }
            )
        return attrs


class UnbindRequestSerializer(serializers.Serializer):
    binding = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.Binding.objects.all()
    )

    def validate_binding(self, binding):
        if binding.component_id != self.context["component"].id:
            raise serializers.ValidationError(_("Not a binding of this component."))
        if binding.origin == enums.BindingOrigins.SELECTOR:
            raise serializers.ValidationError(
                _(
                    "The component's selector picked this resource and would "
                    "bind it again: change the selector instead."
                )
            )
        if binding.unbound_at is not None:
            raise serializers.ValidationError(_("The binding has already ended."))
        return binding


class AnalysisBindingSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    resource_uuid = serializers.CharField()
    resource_name = serializers.CharField()
    scope_kind = serializers.CharField()
    scope_name = serializers.CharField()
    origin = serializers.CharField()


class AnalysisHeldElsewhereSerializer(serializers.Serializer):
    resource_uuid = serializers.CharField()
    resource_name = serializers.CharField()
    # Null when the caller cannot see the infosystem that holds the resource.
    component_name = serializers.CharField(allow_null=True)
    environment_name = serializers.CharField(allow_null=True)


class AnalysisReferencedSerializer(serializers.Serializer):
    component_uuid = serializers.CharField()
    component_name = serializers.CharField()
    environment_uuid = serializers.CharField()
    environment_name = serializers.CharField()


class AnalysisComponentSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()
    role = serializers.CharField()
    kind = serializers.CharField()
    details_hidden = serializers.BooleanField(
        help_text="True when the component connects to resources outside the "
        "caller's projects, or its selector can reach other projects. Every "
        "field below is null then, and the component's resources count "
        "toward none of the infosystem's sites, single points of failure or "
        "missing promises. Always false for staff, support and holders of a "
        "role on the organization."
    )
    live_bindings = AnalysisBindingSerializer(
        many=True,
        allow_null=True,
        help_text="The live bindings of the component. Null when "
        "details_hidden is true.",
    )
    count = serializers.IntegerField(
        allow_null=True,
        help_text="The number of live bindings. Null when details_hidden is true.",
    )
    expected_min = serializers.IntegerField(allow_null=True)
    expected_max = serializers.IntegerField(allow_null=True)
    drift = serializers.ListField(child=serializers.CharField(), allow_null=True)
    single_point_of_failure = serializers.BooleanField(allow_null=True)
    held_elsewhere = AnalysisHeldElsewhereSerializer(
        many=True,
        allow_null=True,
        help_text="Selected resources another component holds. Null when "
        "details_hidden is true.",
    )
    declared = serializers.DictField(
        allow_null=True,
        help_text="For a reference, those of the referenced component.",
    )
    referenced = AnalysisReferencedSerializer(
        allow_null=True,
        help_text="For a reference: the component it refers to, whose "
        "resources, sites and single point of failure the row shows. Null "
        "when broken, when the caller may not see the owner's infosystem, "
        "and for any other kind.",
    )
    broken = serializers.BooleanField(
        allow_null=True,
        help_text="A reference whose component was deleted: it has no "
        "resources. Null when details_hidden is true.",
    )


class AvailabilityResourceSerializer(serializers.Serializer):
    name = serializers.CharField()
    offering = serializers.CharField()
    value = serializers.FloatField(
        allow_null=True,
        help_text="The offering's promise beyond its site's, 0..1: 1 when "
        "the offering defines the site itself. Null when it states none.",
    )


class AvailabilitySiteSerializer(serializers.Serializer):
    site = serializers.CharField()
    site_value = serializers.FloatField(
        allow_null=True,
        help_text="The site's own availability, 0..1: the promise of the "
        "offering that defines it, the parent of a per-tenant offering or else "
        "the resources' own offering. Null when unknown.",
    )
    resources = AvailabilityResourceSerializer(many=True)
    pool_value = serializers.FloatField(
        allow_null=True,
        help_text="The probability that enough of the copies in the site are "
        "up: 1 − Π(1 − a), or k-of-n when more than one copy is required.",
    )
    value = serializers.FloatField(
        allow_null=True, help_text="site_value × pool_value."
    )


class AvailabilityComponentSerializer(serializers.Serializer):
    name = serializers.CharField()
    role = serializers.CharField()
    on_path = serializers.BooleanField()
    value = serializers.FloatField(
        allow_null=True,
        help_text="The component's availability, 0..1. Null when unknown or "
        "its details are hidden.",
    )
    pool_value = serializers.FloatField(
        allow_null=True,
        help_text="The component's availability with every site up: what its "
        "copies give, without the sites' own factors.",
    )
    required_count = serializers.IntegerField()
    sites = AvailabilitySiteSerializer(many=True)
    exclusion_reason = serializers.ChoiceField(
        choices=availability_module.EXCLUSION_REASONS,
        allow_null=True,
        help_text="Why it does not count toward the service figure. Null when it does.",
    )


class AvailabilityExcludedSerializer(serializers.Serializer):
    name = serializers.CharField()
    reason = serializers.ChoiceField(choices=availability_module.EXCLUSION_REASONS)


class AvailabilitySiteFactorSerializer(serializers.Serializer):
    site = serializers.CharField()
    value = serializers.FloatField(help_text="The site's own availability, 0..1.")


class AvailabilityDowntimeSerializer(serializers.Serializer):
    year_minutes = serializers.FloatField()
    month_minutes = serializers.FloatField()


class AvailabilityOperatorAccessSerializer(serializers.Serializer):
    value = serializers.FloatField(allow_null=True)
    components = serializers.ListField(child=serializers.CharField())


class AvailabilityMissingPromiseSerializer(serializers.Serializer):
    offering = serializers.CharField()
    offering_uuid = serializers.CharField(
        help_text="The offering, to link to where its provider states a promise."
    )
    customer_uuid = serializers.CharField(
        help_text="The organization that provides the offering."
    )
    components = serializers.ListField(child=serializers.CharField())


class AnalysisAvailabilitySerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=availability_module.STATUSES)
    value = serializers.FloatField(
        allow_null=True,
        help_text="The service's availability, 0..1, when every component on "
        "the path is known. A site shared by components counts once.",
    )
    at_most = serializers.FloatField(
        allow_null=True,
        help_text="When partial: the product of the known factors, which the "
        "service cannot exceed.",
    )
    target = serializers.FloatField(allow_null=True)
    meets_target = serializers.BooleanField(allow_null=True)
    downtime = AvailabilityDowntimeSerializer(allow_null=True)
    entry_points = serializers.ListField(child=serializers.CharField())
    entry_points_derived = serializers.BooleanField()
    limiting_component = serializers.CharField(
        allow_null=True,
        help_text="The component on the path with the lowest pool_value.",
    )
    limiting_site = serializers.CharField(
        allow_null=True,
        help_text="A site whose own availability is lower than every pool on "
        "the path, when there is one.",
    )
    sites = AvailabilitySiteFactorSerializer(
        many=True,
        help_text="The sites the service figure counts, each once, with their "
        "factors below 1.",
    )
    method = serializers.ChoiceField(
        choices=availability_module.METHODS,
        help_text="exact: every up/down state of the sites enumerated; "
        "approximate: too many sites, the product of the components' values.",
    )
    components = AvailabilityComponentSerializer(many=True)
    path = serializers.ListField(child=serializers.CharField())
    excluded = AvailabilityExcludedSerializer(many=True)
    operator_access = AvailabilityOperatorAccessSerializer(allow_null=True)
    missing_promises = AvailabilityMissingPromiseSerializer(many=True)


class SinglePointOfFailureSerializer(serializers.Serializer):
    name = serializers.CharField()
    reason = serializers.ChoiceField(choices=availability_module.SPOF_REASONS)


class AnalysisSerializer(serializers.Serializer):
    components = AnalysisComponentSerializer(many=True)
    broken_references = serializers.ListField(
        child=serializers.CharField(),
        help_text="Names of the references whose component was deleted.",
    )
    sites = serializers.ListField(child=serializers.CharField())
    components_without_site = serializers.ListField(child=serializers.CharField())
    single_points_of_failure = SinglePointOfFailureSerializer(
        many=True,
        help_text="Components on the service path with fewer copies than "
        "required_count + 1, or with every copy in one site.",
    )
    single_site = serializers.CharField(
        allow_null=True,
        help_text="The site that holds every component on the service path, "
        "when there is one.",
    )
    availability = AnalysisAvailabilitySerializer()


class OfferingPromiseSerializer(serializers.HyperlinkedModelSerializer):
    offering = serializers.SlugRelatedField(
        slug_field="uuid", queryset=catalog_models.Offering.objects.all()
    )
    offering_name = serializers.ReadOnlyField(source="offering.name")
    modified_by_name = serializers.SerializerMethodField()

    class Meta:
        model = models.OfferingPromise
        fields = (
            "url",
            "uuid",
            "offering",
            "offering_name",
            "availability",
            "source",
            "note",
            "modified",
            "modified_by_name",
        )
        read_only_fields = ("uuid", "modified")
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "infosystem-offering-promise-detail",
            },
        }

    def get_modified_by_name(self, promise) -> str | None:
        user = promise.modified_by
        return user.full_name or user.username if user else None

    def validate(self, attrs):
        if self.instance and "offering" in attrs:
            if attrs["offering"] != self.instance.offering:
                raise serializers.ValidationError(
                    {"offering": _("The offering cannot be changed.")}
                )
        if not self.instance:
            offering = attrs["offering"]
            if not has_permission(
                self.context["request"],
                PermissionEnum.UPDATE_OFFERING,
                models.provider_offering(offering).customer,
            ):
                raise PermissionDenied()
            if models.OfferingPromise.objects.filter(offering=offering).exists():
                raise serializers.ValidationError(
                    {"offering": _("The offering already states a promise.")}
                )
        return attrs


class DiscoveredResourceSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()
    state = serializers.CharField()
    project_name = serializers.CharField()
    plan_name = serializers.CharField(allow_blank=True)


class HeldResourceSerializer(DiscoveredResourceSerializer):
    # Null when the caller cannot see the infosystem that holds the resource.
    component_name = serializers.CharField(allow_null=True)
    environment_name = serializers.CharField(allow_null=True)
    environment_uuid = serializers.CharField(allow_null=True)
    component_uuid = serializers.CharField(allow_null=True)
    can_reference = serializers.BooleanField(
        help_text=_(
            "The holding component is in another infosystem of the "
            "organization that the caller may see and change: a reference "
            "to component_uuid can use it here."
        )
    )


class ComponentSuggestionSerializer(serializers.Serializer):
    name = serializers.CharField()
    role = serializers.CharField(
        help_text="A component role, guessed from the offering."
    )
    selector = serializers.DictField()
    expected_min = serializers.IntegerField()
    expected_max = serializers.IntegerField()
    offering_uuid = serializers.CharField()
    offering_name = serializers.CharField()
    resources = DiscoveredResourceSerializer(many=True)


class ContainerResourceSerializer(DiscoveredResourceSerializer):
    offering_uuid = serializers.CharField()
    offering_name = serializers.CharField()
    offering_type = serializers.CharField()


class DiscoverySerializer(serializers.Serializer):
    suggestions = ComponentSuggestionSerializer(many=True)
    held = HeldResourceSerializer(many=True)
    containers = ContainerResourceSerializer(
        many=True,
        help_text=_(
            "Resources that hold components rather than being one, such as "
            "OpenStack tenants and Rancher clusters, which no infosystem "
            "holds. They are not suggested; one can still be bound by hand."
        ),
    )


class DiscoveryRequestSerializer(serializers.Serializer):
    customer = serializers.SlugRelatedField(
        slug_field="uuid", queryset=structure_models.Customer.objects.all()
    )
    project = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=structure_models.Project.available_objects.all(),
        required=False,
        allow_null=True,
    )
    resources = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        allow_null=True,
        help_text=_(
            "Limit the suggestions, and the held resources listed, to these "
            "resources. A suggested name pattern still takes none of the "
            "organization's other resources."
        ),
    )

    def validate(self, attrs):
        if not has_permission(
            self.context["request"],
            PermissionEnum.CREATE_INFOSYSTEM,
            attrs["customer"],
        ):
            raise PermissionDenied()
        project = attrs.get("project")
        if project is not None and project.customer_id != attrs["customer"].id:
            raise serializers.ValidationError(
                {"project": _("The project must belong to the organization.")}
            )
        return attrs


class EstimateChangeSerializer(serializers.Serializer):
    action = serializers.ChoiceField(
        choices=["resize", "switch", "add", "remove"],
    )
    resource = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=resources_models.Resource.objects.all(),
        required=False,
        allow_null=True,
    )
    plan = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=catalog_models.Plan.objects.all(),
        required=False,
        allow_null=True,
    )
    component = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.Component.objects.all(),
        required=False,
        allow_null=True,
    )
    project = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=structure_models.Project.available_objects.all(),
        required=False,
        allow_null=True,
    )
    limits = serializers.DictField(
        child=serializers.IntegerField(min_value=0), required=False
    )
    name = serializers.CharField(required=False, allow_blank=True)


class EstimateRequestSerializer(serializers.Serializer):
    changes = EstimateChangeSerializer(many=True, allow_empty=True)
    month = serializers.DateField(
        required=False,
        allow_null=True,
        help_text=_(
            "First day of the reference month, not before the current one; "
            "defaults to next month."
        ),
    )

    def validate_month(self, month):
        if month is None:
            return month
        if month.day != 1:
            raise serializers.ValidationError(_("Give the first day of a month."))
        if month < timezone.localdate().replace(day=1):
            # Prices are today's: a past month would be priced as it never was.
            raise serializers.ValidationError(_("The month must not be in the past."))
        return month


class EstimateTotalSerializer(serializers.Serializer):
    current = serializers.DecimalField(max_digits=22, decimal_places=2)
    changed = serializers.DecimalField(max_digits=22, decimal_places=2)
    difference = serializers.DecimalField(max_digits=22, decimal_places=2)


class EstimateLineSerializer(serializers.Serializer):
    resource_uuid = serializers.CharField()
    resource_name = serializers.CharField()
    component_type = serializers.CharField()
    billing_type = serializers.CharField()
    unit = serializers.CharField()
    is_discount = serializers.BooleanField()
    current = serializers.DecimalField(max_digits=22, decimal_places=2)
    changed = serializers.DecimalField(max_digits=22, decimal_places=2)
    difference = serializers.DecimalField(max_digits=22, decimal_places=2)


class EstimateOneOffLineSerializer(serializers.Serializer):
    resource_name = serializers.CharField()
    component_type = serializers.CharField()
    billing_type = serializers.CharField()
    price = serializers.DecimalField(max_digits=22, decimal_places=2)


class EstimateNotEstimatedSerializer(serializers.Serializer):
    resource_uuid = serializers.CharField()
    resource_name = serializers.CharField()
    component_type = serializers.CharField()
    unit_price = serializers.DecimalField(max_digits=22, decimal_places=10)
    reason = serializers.CharField()


def _money(**kwargs):
    return serializers.DecimalField(max_digits=22, decimal_places=2, **kwargs)


def _unit_price(**kwargs):
    return serializers.DecimalField(max_digits=22, decimal_places=10, **kwargs)


class EstimateComponentRefSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()


class EstimateUsageComponentSerializer(serializers.Serializer):
    type = serializers.CharField()
    name = serializers.CharField()
    measured_unit = serializers.CharField(allow_blank=True)
    unit_price = _unit_price()


class EstimateResourcePriceSerializer(serializers.Serializer):
    type = serializers.CharField()
    name = serializers.CharField()
    measured_unit = serializers.CharField(allow_blank=True)
    billing_type = serializers.CharField(
        allow_blank=True,
        help_text=_(
            "fixed, usage, limit, one, few, or blank for a cost the plan no "
            "longer lists."
        ),
    )
    unit_price = _unit_price(
        help_text=_(
            "Price per measured unit and plan unit, on the plan the resource "
            "is on after the changes."
        )
    )
    current = _money(help_text=_("Monthly cost of this component now."))
    changed = _money(help_text=_("Monthly cost after the changes."))
    difference = _money()


class EstimateResourceSerializer(serializers.Serializer):
    uuid = serializers.CharField(
        allow_null=True, help_text=_("Null for a resource the changes add.")
    )
    change_index = serializers.IntegerField(
        allow_null=True,
        help_text=_("For an added resource, the position of its change."),
    )
    name = serializers.CharField()
    project_uuid = serializers.CharField(allow_null=True)
    project_name = serializers.CharField(allow_blank=True)
    component_uuid = serializers.CharField(
        allow_null=True,
        help_text=_("The first of the components the resource is bound to."),
    )
    component_name = serializers.CharField(allow_blank=True)
    components = EstimateComponentRefSerializer(
        many=True,
        help_text=_(
            "Every component of the infosystem the resource is bound to, or "
            "the planned component an addition comes from."
        ),
    )
    offering_uuid = serializers.CharField(allow_null=True)
    offering_name = serializers.CharField(allow_blank=True)
    offering_type = serializers.CharField(allow_blank=True)
    plan_uuid = serializers.CharField(allow_null=True)
    plan_name = serializers.CharField(allow_blank=True)
    plan_unit = serializers.CharField(allow_blank=True)
    changed_plan_uuid = serializers.CharField(allow_null=True)
    changed_plan_name = serializers.CharField(allow_blank=True)
    changed_plan_unit = serializers.CharField(allow_blank=True)
    limits = serializers.DictField(child=serializers.FloatField())
    changed_limits = serializers.DictField(child=serializers.FloatField())
    current = _money(help_text=_("Recurring monthly cost now."))
    changed = _money(help_text=_("Recurring monthly cost after the changes."))
    difference = _money()
    status = serializers.CharField(
        help_text=_("One of unchanged, resized, switched, removed, added.")
    )
    unpriced = serializers.BooleanField(
        help_text=_(
            "The plan has no priced recurring component: the resource costs "
            "nothing a month as far as the plan says."
        )
    )
    usage_components = EstimateUsageComponentSerializer(
        many=True,
        help_text=_("Priced usage-based components, which are not estimated."),
    )
    prices = EstimateResourcePriceSerializer(
        many=True,
        help_text=_("Per component of the plan: unit price and monthly cost."),
    )


# A user whose only roles in the organization are on its projects sees the
# costs of those projects alone.
PROJECT_ONLY = _(
    "Null for a user who holds no role in the organization itself, only in "
    "some of its projects: the totals cover the whole organization."
)


class EstimateIncludedSerializer(serializers.Serializer):
    component_uuid = serializers.CharField()
    component_name = serializers.CharField()
    owner_component_uuid = serializers.CharField(
        allow_null=True,
        help_text=_(
            "Null, as are the other owner fields, when the reference is "
            "broken or the caller may not see the owner's infosystem."
        ),
    )
    owner_component_name = serializers.CharField(allow_null=True)
    owner_environment_uuid = serializers.CharField(allow_null=True)
    owner_environment_name = serializers.CharField(allow_null=True)
    broken = serializers.BooleanField(
        help_text=_("The referenced component was deleted.")
    )


class EstimateSharedSerializer(serializers.Serializer):
    component_uuid = serializers.CharField()
    component_name = serializers.CharField()
    used_by_count = serializers.IntegerField(
        help_text=_("How many other infosystems refer to the component.")
    )
    used_by = InfosystemEnvironmentRefSerializer(
        many=True,
        help_text=_("Those of them the caller may see."),
    )


class EstimateSerializer(serializers.Serializer):
    year = serializers.IntegerField()
    month = serializers.IntegerField()
    monthly = EstimateTotalSerializer(
        allow_null=True,
        help_text=_("Recurring cost of the whole organization in the month. ")
        + str(PROJECT_ONLY),
    )
    yearly = EstimateTotalSerializer(
        allow_null=True,
        help_text=_("Recurring cost of the whole organization over a year. ")
        + str(PROJECT_ONLY),
    )
    one_off = serializers.DecimalField(
        max_digits=22,
        decimal_places=2,
        help_text=_("The sum of one_off_lines."),
    )
    environment_current_monthly = serializers.DecimalField(
        max_digits=22,
        decimal_places=2,
        allow_null=True,
        help_text=_(
            "The current monthly cost of the infosystem's bound resources. "
            "Null for a user who holds no role in the organization itself "
            "while some of those resources are in projects they have no role in."
        ),
    )
    environment_monthly = EstimateTotalSerializer(
        allow_null=True,
        help_text=_(
            "Recurring monthly cost of the infosystem's bound resources and "
            "of the resources the changes add, before and after. Null as "
            "environment_current_monthly is."
        ),
    )
    environment_yearly = EstimateTotalSerializer(
        allow_null=True,
        help_text=_(
            "The same resources' recurring cost over a year, scaled as "
            "yearly is. Null as environment_current_monthly is."
        ),
    )
    other_resources_monthly_difference = serializers.DecimalField(
        max_digits=22,
        decimal_places=2,
        allow_null=True,
        help_text=_(
            "How the changes move the monthly cost of the organization's "
            "other resources, through volume discounts they share. "
        )
        + str(PROJECT_ONLY),
    )
    resources = EstimateResourceSerializer(
        many=True,
        help_text=_(
            "One entry per resource bound to the infosystem and per resource "
            "the changes add. For a user who holds no role in the "
            "organization itself, only the resources of their projects, and "
            "none of components whose connections are hidden from them."
        ),
    )
    lines = EstimateLineSerializer(
        many=True,
        help_text=_(
            "Recurring cost per resource and component, before and after. For "
            "a user who holds no role in the organization itself, only the "
            "resources of their projects."
        ),
    )
    one_off_lines = EstimateOneOffLineSerializer(many=True)
    not_estimated = EstimateNotEstimatedSerializer(many=True)
    included = EstimateIncludedSerializer(
        many=True,
        help_text=_(
            "The infosystem's references, which cost nothing here: the "
            "referenced component is priced in the infosystem that owns it."
        ),
    )
    shared = EstimateSharedSerializer(
        many=True,
        help_text=_(
            "The infosystem's components that other infosystems refer to. "
            "Their cost is counted here only."
        ),
    )


DEPENDENCY_TYPE_HELP = _(
    "depends_on: the component does not start or work without the other one; "
    "these give a start order and may not form a cycle. connects_to: traffic "
    "only, for information."
)
DEPENDENCY_CRITICALITY_HELP = _(
    "hard: the component fails when the other one fails. soft: it degrades "
    "but keeps working."
)


def _one_of(value, choices, label):
    allowed = [choice for choice, _label in choices]
    if value not in allowed:
        raise serializers.ValidationError(
            _("%(label)s must be one of: %(allowed)s.")
            % {"label": label, "allowed": ", ".join(allowed)}
        )
    return value


class DetectionDetailField(serializers.JSONField):
    """A dependency's detection detail, its reason in the active language."""

    def to_representation(self, value):
        return super().to_representation(dependencies.detail_text(value))


class DependencySerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    environment = serializers.SlugRelatedField(slug_field="uuid", read_only=True)
    from_component = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.Component.objects.all()
    )
    from_component_name = serializers.ReadOnlyField(source="from_component.name")
    to_component = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.Component.objects.all()
    )
    to_component_name = serializers.ReadOnlyField(source="to_component.name")
    # Plain strings rather than choice fields: their enums would share a name
    # with those of other "type" and "criticality" fields in the schema.
    type = serializers.CharField(
        required=False,
        default=enums.DependencyTypes.DEPENDS_ON,
        help_text=DEPENDENCY_TYPE_HELP,
    )
    criticality = serializers.CharField(
        required=False,
        default=enums.DependencyCriticalities.HARD,
        help_text=DEPENDENCY_CRITICALITY_HELP,
    )
    port = serializers.IntegerField(
        required=False, allow_null=True, min_value=1, max_value=65535
    )
    protocol = serializers.CharField(
        required=False, allow_null=True, allow_blank=True, max_length=16
    )
    origin = serializers.CharField(
        read_only=True,
        help_text=_("detected (from security-group rules) or user."),
    )
    confirmed = serializers.BooleanField(
        required=False,
        help_text=_(
            "A detected dependency is a suggestion until confirmed. One a "
            "user adds is confirmed unless they say otherwise."
        ),
    )
    detail = DetectionDetailField(read_only=True)
    unbacked_since = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text=_(
            "When the security-group rules stopped admitting this dependency, "
            "though they once did; null while they admit it, or for one no "
            "rule ever backed."
        ),
    )

    class Meta:
        model = models.Dependency
        view_name = "infosystem-dependency-detail"
        fields = (
            "url",
            "uuid",
            "environment",
            "from_component",
            "from_component_name",
            "to_component",
            "to_component_name",
            "type",
            "criticality",
            "port",
            "protocol",
            "origin",
            "confirmed",
            "dismissed",
            "detail",
            "unbacked_since",
            "created",
            "modified",
        )
        protected_fields = ("from_component", "to_component")
        # Uniqueness is checked in validate, with a message of its own.
        validators = []
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "infosystem-dependency-detail",
            },
        }

    def validate_type(self, value):
        return _one_of(value, enums.DependencyTypes.CHOICES, "type")

    def validate_criticality(self, value):
        return _one_of(value, enums.DependencyCriticalities.CHOICES, "criticality")

    def validate_protocol(self, value):
        return value or None

    def validate(self, attrs):
        instance = self.instance

        def value(name, default=None):
            if name in attrs:
                return attrs[name]
            return getattr(instance, name) if instance else default

        source = value("from_component")
        target = value("to_component")
        environment = source.environment
        if not instance and not environment_permissions.can(
            self.context["request"], PermissionEnum.UPDATE_INFOSYSTEM, environment
        ):
            raise PermissionDenied()
        if target.environment_id != source.environment_id:
            raise serializers.ValidationError(
                {"to_component": _("Both components must be of one infosystem.")}
            )
        if target.pk == source.pk:
            raise serializers.ValidationError(
                {"to_component": _("A component cannot depend on itself.")}
            )
        port = value("port")
        duplicate = models.Dependency.objects.filter(
            from_component=source, to_component=target, port=port
        )
        if instance:
            duplicate = duplicate.exclude(pk=instance.pk)
        if duplicate.exists():
            raise serializers.ValidationError(
                {"port": _("This dependency already exists.")}
            )
        if not instance:
            attrs.setdefault("confirmed", True)
        dependencies.assert_acyclic(
            environment.pk,
            source,
            target,
            value("type", enums.DependencyTypes.DEPENDS_ON),
            value("confirmed", True),
            value("dismissed", False),
            instance.pk if instance else None,
        )
        return attrs


CONFIDENCE_HELP = _(
    "high: a rule names this source (a remote group, or a range holding its "
    "address alone). low: the rule admits a whole subnet or range, or the "
    "hint is a guess; check before relying on it."
)


class DetectionHintSerializer(serializers.Serializer):
    from_component = serializers.CharField(help_text=_("Name of the component."))
    to_component = serializers.CharField(help_text=_("Name of the component."))
    port = serializers.IntegerField(
        allow_null=True, help_text=_("Null when the rule admits any port.")
    )
    protocol = serializers.CharField(allow_null=True)
    confidence = serializers.CharField(help_text=CONFIDENCE_HELP)
    reason = serializers.CharField(
        help_text=_(
            "Why this is not a suggestion: the rule admits any port from the "
            "group, there is no shared network or router, or the egress rules "
            "of the source do not admit the traffic."
        )
    )
    rule = serializers.JSONField(help_text=_("The ingress rule."))
    via = serializers.JSONField(
        allow_null=True,
        help_text=_("The network, subnet or router of the path, when there is one."),
    )


class BroadRuleSerializer(serializers.Serializer):
    to_component = serializers.CharField(help_text=_("Name of the component."))
    port = serializers.IntegerField()
    protocol = serializers.CharField()
    cidr = serializers.CharField()
    security_group = serializers.CharField()
    sources_count = serializers.IntegerField(
        help_text=_("How many other components the range admits.")
    )
    summarized = serializers.BooleanField(
        help_text=_(
            "True when the range admits too many components to suggest an "
            "edge from each: no edge is made from this rule. False when its "
            "edges are made, with low confidence."
        )
    )


class UnfilteredPortSerializer(serializers.Serializer):
    component = serializers.CharField(help_text=_("Name of the component."))
    instance = serializers.CharField()
    port = serializers.CharField()
    ips = serializers.ListField(child=serializers.CharField())


class DetectionReportSerializer(serializers.Serializer):
    hints = DetectionHintSerializer(
        many=True,
        help_text=_(
            "Possible dependencies that are not suggested, with the reason; "
            "low confidence."
        ),
    )
    broad_rules = BroadRuleSerializer(
        many=True,
        help_text=_(
            "Rules admitting a whole subnet or range, which do not tell which "
            "source calls the component."
        ),
    )
    unfiltered_ports = UnfilteredPortSerializer(
        many=True,
        help_text=_(
            "Ports with port security disabled: no security group filters "
            "their traffic, so no rule says anything about them."
        ),
    )


class DetectResultSerializer(DetectionReportSerializer):
    created = DependencySerializer(
        many=True,
        help_text=_(
            "The dependencies found now and stored as unconfirmed suggestions. "
            "One that is already stored, dismissed ones too, is not repeated."
        ),
    )


class ProposedComponentSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=150)
    resources = serializers.ListField(child=serializers.UUIDField(), allow_empty=True)


class DetectRequestSerializer(serializers.Serializer):
    customer = serializers.SlugRelatedField(
        slug_field="uuid", queryset=structure_models.Customer.objects.all()
    )
    project = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=structure_models.Project.available_objects.all(),
        required=False,
        allow_null=True,
    )
    components = ProposedComponentSerializer(many=True)

    def validate(self, attrs):
        customer = attrs["customer"]
        if not has_permission(
            self.context["request"], PermissionEnum.CREATE_INFOSYSTEM, customer
        ):
            raise PermissionDenied()
        project = attrs.get("project")
        if project is not None and project.customer_id != customer.id:
            raise serializers.ValidationError(
                {"project": _("The project must belong to the organization.")}
            )
        names = [component["name"] for component in attrs["components"]]
        if len(set(names)) != len(names):
            raise serializers.ValidationError(
                {"components": _("Component names must be unique.")}
            )
        wanted = [
            uuid.hex
            for component in attrs["components"]
            for uuid in component["resources"]
        ]
        if len(set(wanted)) != len(wanted):
            raise serializers.ValidationError(
                {"components": _("A resource can be in one component only.")}
            )
        resources = resources_models.Resource.objects.filter(
            uuid__in=wanted, project__customer=customer
        )
        if project is not None:
            resources = resources.filter(project=project)
        by_uuid = {resource.uuid.hex: resource for resource in resources}
        if len(by_uuid) != len(wanted):
            # The same answer for a resource of another organization and for
            # one that does not exist.
            raise serializers.ValidationError(
                {
                    "components": _(
                        "Every resource must belong to the organization, and "
                        "to the project when one is given."
                    )
                }
            )
        attrs["groups"] = {
            component["name"]: [by_uuid[uuid.hex] for uuid in component["resources"]]
            for component in attrs["components"]
        }
        return attrs


class DetectedDependencySerializer(serializers.Serializer):
    from_component = serializers.CharField(help_text=_("Name of a proposed component."))
    to_component = serializers.CharField(help_text=_("Name of a proposed component."))
    type = serializers.CharField(help_text=DEPENDENCY_TYPE_HELP)
    criticality = serializers.CharField(help_text=DEPENDENCY_CRITICALITY_HELP)
    port = serializers.IntegerField()
    protocol = serializers.CharField(allow_blank=True)
    confidence = serializers.CharField(help_text=CONFIDENCE_HELP)
    detail = serializers.JSONField()


class DetectProposedResultSerializer(DetectionReportSerializer):
    dependencies = DetectedDependencySerializer(
        many=True, help_text=_("High-confidence edges first.")
    )


class SuggestionQuerySerializer(serializers.Serializer):
    month = serializers.DateField(
        required=False,
        allow_null=True,
        help_text=_(
            "First day of the month the suggestions are priced for, not "
            "before the current one; defaults to next month."
        ),
    )

    def validate_month(self, month):
        return EstimateRequestSerializer().validate_month(month)


class SuggestionChangeSerializer(serializers.Serializer):
    """A change as the estimate endpoint takes it, with UUIDs."""

    action = serializers.CharField(help_text=_("resize, switch, add or remove."))
    resource = serializers.CharField(required=False)
    plan = serializers.CharField(required=False)
    component = serializers.CharField(required=False)
    project = serializers.CharField(required=False)
    limits = serializers.DictField(child=serializers.IntegerField(), required=False)
    name = serializers.CharField(required=False)


class SuggestionSerializer(serializers.Serializer):
    kind = serializers.CharField(
        help_text=_(
            "redundancy, planned or cheaper_plan, which carry changes; "
            "price_change or unpriced, which are informational."
        )
    )
    key = serializers.CharField(
        help_text=_("Identifies the suggestion across requests.")
    )
    title = serializers.CharField()
    detail = serializers.CharField(
        allow_blank=True, help_text=_("The concrete proposal or finding.")
    )
    component_uuid = serializers.CharField(allow_null=True)
    resource_uuid = serializers.CharField(allow_null=True)
    changes = SuggestionChangeSerializer(
        many=True,
        help_text=_(
            "The changes that make the suggestion, as the estimate takes "
            "them; empty for an informational one."
        ),
    )
    monthly_difference = _money(
        allow_null=True,
        help_text=_(
            "How the suggestion moves the infosystem's monthly cost, or null "
            "when it is not known."
        ),
    )
    yearly_difference = _money(allow_null=True)
    effective_month = serializers.DateField(
        allow_null=True,
        help_text=_("For price_change: the first day of the month it applies from."),
    )
    plan_description = serializers.CharField(
        allow_blank=True,
        help_text=_(
            "The description of the plan the suggestion moves to, which may "
            "promise a different service level."
        ),
    )
    plus_usage = serializers.BooleanField(
        help_text=_(
            "What the suggestion adds is also billed by usage, which the "
            "differences leave out."
        )
    )


class CopyTargetsQuerySerializer(serializers.Serializer):
    resource = serializers.CharField(
        help_text=_("UUID of a resource bound to the infosystem.")
    )


class CopyTargetPlanSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)


class CopyTargetSerializer(serializers.Serializer):
    offering_uuid = serializers.CharField()
    offering_name = serializers.CharField()
    site = serializers.CharField(allow_blank=True)
    jurisdiction = serializers.CharField(allow_blank=True)
    same_site = serializers.BooleanField(
        help_text=_("The resource's own offering, or one at its site.")
    )
    default_plan_uuid = serializers.CharField()
    plans = CopyTargetPlanSerializer(many=True)


class SelectorPreviewRequestSerializer(serializers.Serializer):
    selector = serializers.JSONField(
        allow_null=True,
        help_text=_(
            "The selector to try, as a component takes it; empty or null "
            "selects nothing."
        ),
    )
    component = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.Component.objects.all(),
        required=False,
        allow_null=True,
        help_text=_(
            "A component of the infosystem whose selector would change: its "
            "live bindings are compared with what the selector picks."
        ),
    )

    def validate_selector(self, selector):
        return validate_selector(selector)

    def validate_component(self, component):
        if component is None:
            return None
        if component.environment_id != self.context["environment"].id:
            raise serializers.ValidationError(_("Not a component of this infosystem."))
        if component.kind != enums.ComponentKinds.BOUND:
            raise serializers.ValidationError(
                _("Only a bound component has resources.")
            )
        return component


class PreviewResourceSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()
    state = serializers.CharField()
    project_name = serializers.CharField()
    offering_name = serializers.CharField()
    plan_name = serializers.CharField(allow_blank=True)


class PreviewUnboundResourceSerializer(PreviewResourceSerializer):
    reason = serializers.CharField()


class PreviewHeldResourceSerializer(PreviewResourceSerializer):
    # Null when the caller cannot see the infosystem that holds the resource.
    component_uuid = serializers.CharField(allow_null=True)
    component_name = serializers.CharField(allow_null=True)
    environment_uuid = serializers.CharField(allow_null=True)
    environment_name = serializers.CharField(allow_null=True)


class SelectorPreviewSerializer(serializers.Serializer):
    would_bind = PreviewResourceSerializer(
        many=True,
        help_text=_("Selected resources that nothing holds: they would be bound."),
    )
    kept = PreviewResourceSerializer(
        many=True,
        help_text=_("Selected resources the component holds already."),
    )
    would_unbind = PreviewUnboundResourceSerializer(
        many=True,
        help_text=_(
            "Resources the component's selector bound that it would no "
            "longer select. Manual bindings are kept and not listed."
        ),
    )
    held_elsewhere = PreviewHeldResourceSerializer(
        many=True,
        help_text=_("Selected resources another component holds: they stay with it."),
    )


class InfosystemEnvironmentSummarySerializer(serializers.ModelSerializer):
    uuid = serializers.CharField(source="uuid.hex", read_only=True)
    project_name = serializers.ReadOnlyField(source="project.name", allow_null=True)
    components_count = serializers.SerializerMethodField()

    class Meta:
        model = models.InfosystemEnvironment
        fields = (
            "uuid",
            "name",
            "kind",
            "state",
            "project_name",
            "components_count",
        )

    def get_components_count(self, environment) -> int:
        return len(environment.components.all())


class InfosystemSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    """An infosystem as it is registered, with its environments: those the
    caller sees."""

    customer = serializers.SlugRelatedField(
        slug_field="uuid", queryset=structure_models.Customer.objects.all()
    )
    customer_name = serializers.ReadOnlyField(source="customer.name")
    template = serializers.SlugRelatedField(
        slug_field="uuid", read_only=True, allow_null=True
    )
    template_name = serializers.ReadOnlyField(source="template.name", allow_null=True)
    environments = serializers.SerializerMethodField()

    class Meta:
        model = models.Infosystem
        fields = (
            "url",
            "uuid",
            "name",
            "description",
            "customer",
            "customer_name",
            "external_ref",
            "template",
            "template_name",
            "environments",
            "created",
            "modified",
        )
        protected_fields = ("customer",)
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "infosystem-detail"},
        }
        validators = [
            UniqueTogetherValidator(
                queryset=models.Infosystem.objects.all(),
                fields=("customer", "name"),
                message=_("The organization already has an infosystem of this name."),
            )
        ]

    @extend_schema_field(InfosystemEnvironmentSummarySerializer(many=True))
    def get_environments(self, infosystem):
        request = self.context.get("request")
        environments = infosystem.environments.all()
        visible = {
            e.pk
            for e in filters.visible_to(
                models.InfosystemEnvironment.objects.filter(infosystem=infosystem),
                request.user if request else None,
            )
        }
        order = {
            kind: index
            for index, (kind, _label) in enumerate(enums.EnvironmentKinds.CHOICES)
        }
        shown = sorted(
            (e for e in environments if e.pk in visible),
            key=lambda e: (order.get(e.kind, 99), e.name),
        )
        return InfosystemEnvironmentSummarySerializer(shown, many=True).data

    def validate(self, attrs):
        # Required of a new row, so without it there is an instance.
        customer = (
            attrs.get("customer") or cast(models.Infosystem, self.instance).customer
        )
        if not has_permission(
            self.context["request"], PermissionEnum.CREATE_INFOSYSTEM, customer
        ) and not (
            self.instance
            and has_permission(
                self.context["request"], PermissionEnum.UPDATE_INFOSYSTEM, customer
            )
        ):
            raise PermissionDenied()
        return attrs


class TemplateComponentSerializer(serializers.ModelSerializer):
    uuid = serializers.CharField(source="uuid.hex", read_only=True)
    category = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=catalog_models.Category.objects.all(),
        allow_null=True,
        required=False,
    )
    category_title = serializers.ReadOnlyField(source="category.title", allow_null=True)
    sizing = serializers.DictField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        help_text=_("Amounts by category component type, in its unit."),
    )

    class Meta:
        model = models.TemplateComponent
        fields = (
            "uuid",
            "name",
            "description",
            "role",
            "category",
            "category_title",
            "offering_type",
            "sizing",
            "count",
            "required_count",
            "critical",
            "entry_point",
        )


class TemplateDependencySerializer(serializers.Serializer):
    from_component = serializers.CharField(help_text=_("Component name."))
    to_component = serializers.CharField(help_text=_("Component name."))
    type = serializers.ChoiceField(
        choices=enums.DependencyTypes.CHOICES, default=enums.DependencyTypes.DEPENDS_ON
    )
    port = serializers.IntegerField(
        min_value=1, max_value=65535, required=False, allow_null=True
    )
    protocol = serializers.CharField(max_length=16, required=False, allow_blank=True)


class CategoryComponentRefSerializer(serializers.Serializer):
    type = serializers.CharField()
    name = serializers.CharField()
    measured_unit = serializers.CharField(allow_blank=True)


class InfosystemTemplateSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    """A typical infosystem curated by staff. Its components are replaced as
    a whole on every write."""

    components = TemplateComponentSerializer(many=True, required=False)
    dependencies = serializers.SerializerMethodField()
    dependencies_input = TemplateDependencySerializer(
        many=True, required=False, write_only=True, source="dependency_rows"
    )
    category_components = serializers.SerializerMethodField(
        help_text=_("The components each category of the template is sized in.")
    )

    class Meta:
        model = models.InfosystemTemplate
        fields = (
            "url",
            "uuid",
            "name",
            "description",
            "state",
            "version",
            "components",
            "dependencies",
            "dependencies_input",
            "category_components",
            "created",
            "modified",
        )
        read_only_fields = ("version",)
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "infosystem-template-detail"},
        }

    @extend_schema_field(TemplateDependencySerializer(many=True))
    def get_dependencies(self, template):
        return [
            {
                "from_component": d.from_component.name,
                "to_component": d.to_component.name,
                "type": d.type,
                "port": d.port,
                "protocol": d.protocol,
            }
            for d in template.dependencies.select_related(
                "from_component", "to_component"
            )
        ]

    @extend_schema_field(
        serializers.DictField(child=CategoryComponentRefSerializer(many=True))
    )
    def get_category_components(self, template):
        categories = {
            c.category_id: c.category
            for c in template.components.select_related("category")
            if c.category_id
        }
        return {
            category.uuid.hex: [
                {"type": c.type, "name": c.name, "measured_unit": c.measured_unit}
                for c in category.components.all()
            ]
            for category in categories.values()
        }

    def validate(self, attrs):
        components = attrs.get("components")
        rows = attrs.get("dependency_rows")
        if components is not None:
            names = [c["name"] for c in components]
            if len(names) != len(set(names)):
                raise serializers.ValidationError(
                    {"components": _("Name every component once.")}
                )
        else:
            names = (
                list(self.instance.components.values_list("name", flat=True))
                if self.instance
                else []
            )
        for row in rows or []:
            for key in ("from_component", "to_component"):
                if row[key] not in names:
                    raise serializers.ValidationError(
                        {"dependencies_input": _("Unknown component %s.") % row[key]}
                    )
            if row["from_component"] == row["to_component"]:
                raise serializers.ValidationError(
                    {"dependencies_input": _("A component cannot depend on itself.")}
                )
        return attrs

    def _write_children(self, template, components, rows):
        if components is not None:
            template.components.all().delete()
            for data in components:
                models.TemplateComponent.objects.create(template=template, **data)
        if rows is not None or components is not None:
            template.dependencies.all().delete()
            by_name = {c.name: c for c in template.components.all()}
            for row in rows or []:
                models.TemplateDependency.objects.create(
                    template=template,
                    from_component=by_name[row["from_component"]],
                    to_component=by_name[row["to_component"]],
                    type=row.get("type", enums.DependencyTypes.DEPENDS_ON),
                    port=row.get("port"),
                    protocol=row.get("protocol") or "",
                )

    def create(self, validated_data):
        components = validated_data.pop("components", [])
        rows = validated_data.pop("dependency_rows", [])
        template = super().create(validated_data)
        self._write_children(template, components, rows)
        return template

    def update(self, instance, validated_data):
        components = validated_data.pop("components", None)
        rows = validated_data.pop("dependency_rows", None)
        if components is not None or rows is not None:
            validated_data["version"] = instance.version + 1
        template = super().update(instance, validated_data)
        self._write_children(template, components, rows)
        return template


def environment_scale_field():
    return serializers.DecimalField(
        max_digits=4,
        decimal_places=2,
        min_value=Decimal("0.05"),
        max_value=Decimal(4),
        required=False,
        allow_null=True,
        help_text=_(
            "The environment's sizing as a share of production's, 1 being the "
            "same; the environment kind's own if empty."
        ),
    )


def environment_one_of_each_field():
    return serializers.BooleanField(
        required=False,
        allow_null=True,
        default=None,
        help_text=_(
            "Whether the environment runs one of each function instead of as "
            "many as production; the environment kind's own if empty."
        ),
    )


class TemplateQuoteRequestSerializer(serializers.Serializer):
    customer = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=structure_models.Customer.objects.all(),
        required=False,
        allow_null=True,
        help_text=_(
            "Price for this organization: only the plans it may order, at "
            "their own prices, before its discounts and credit. Without it, "
            "the list prices of the offerings every organization may order."
        ),
    )
    project = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=structure_models.Project.available_objects.all(),
        required=False,
        allow_null=True,
        help_text=_(
            "Where the resources would be ordered; the first project of the organization if empty."
        ),
    )
    tier = serializers.ChoiceField(
        choices=["small", "medium", "large"], default="medium"
    )
    kind = serializers.ChoiceField(
        choices=enums.EnvironmentKinds.CHOICES,
        default=enums.EnvironmentKinds.PRODUCTION,
    )
    choices = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        help_text=_("The offering uuid to use, by template component uuid."),
    )
    scale = environment_scale_field()
    one_of_each = environment_one_of_each_field()
    platform = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=catalog_models.Category.objects.all(),
        required=False,
        allow_null=True,
        help_text=_(
            "The category of the runtime platform the compute functions run "
            "on, one of the platforms listed; as the template names if empty."
        ),
    )

    def validate_platform(self, value):
        if value is not None and value.pk not in {
            entry["category"].pk for entry in template_library.platforms()
        }:
            raise serializers.ValidationError(_("Not a runtime platform."))
        return value

    def validate(self, attrs):
        customer = attrs.get("customer")
        project = attrs.get("project")
        if customer is None:
            if project is not None:
                raise serializers.ValidationError(
                    {"customer": _("Name the organization of the project.")}
                )
            attrs["customer"] = attrs["project"] = None
            return attrs
        if project is not None and project.customer_id != customer.id:
            raise serializers.ValidationError(
                {"project": _("The project must belong to the organization.")}
            )
        if project is None:
            project = (
                structure_models.Project.available_objects.filter(customer=customer)
                .order_by("created")
                .first()
            )
            if project is None:
                raise serializers.ValidationError(
                    {"project": _("The organization has no project to price in.")}
                )
            attrs["project"] = project
        return attrs


class CapacitySizingSerializer(serializers.Serializer):
    key = serializers.CharField(
        max_length=100,
        help_text=_("The caller's name for the sizing: an environment and a year."),
    )
    sizing = serializers.DictField(
        child=serializers.IntegerField(min_value=0),
        help_text=_("Amounts by category component type, such as vcpu, ram, storage."),
    )


class CapacityQuoteRequestSerializer(TemplateQuoteRequestSerializer):
    """Raw capacity to price on the offerings of a category: the forecast's
    environments, each in each of its years."""

    tier = None
    kind = None
    choices = None
    scale = None
    one_of_each = None
    platform = None
    customer = serializers.SlugRelatedField(
        slug_field="uuid", queryset=structure_models.Customer.objects.all()
    )
    category = serializers.SlugRelatedField(
        slug_field="uuid", queryset=catalog_models.Category.objects.all()
    )
    offering = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=catalog_models.Offering.objects.all(),
        required=False,
        allow_null=True,
        help_text=_("Price on this offering only; every fitting one if empty."),
    )
    sizings = CapacitySizingSerializer(many=True)
    exact = serializers.BooleanField(
        default=False,
        help_text=_(
            "Simulate the organization's month, with its discounts and "
            "credit, instead of the plans' own estimates. Slow: for a few "
            "sizings on one offering."
        ),
    )

    def validate_sizings(self, value):
        if not value:
            raise serializers.ValidationError(_("Give at least one sizing."))
        keys = [item["key"] for item in value]
        if len(set(keys)) != len(keys):
            raise serializers.ValidationError(_("Each sizing needs a key of its own."))
        return value


class InfosystemCapacityRequestSerializer(serializers.Serializer):
    category = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=catalog_models.Category.objects.all(),
        help_text=_("The category whose components the capacity is summed in."),
    )


class EnvironmentCapacitySerializer(serializers.Serializer):
    uuid = serializers.CharField(source="environment.uuid.hex")
    name = serializers.CharField(source="environment.name")
    kind = serializers.CharField(source="environment.kind")
    amounts = serializers.DictField(
        child=serializers.FloatField(),
        help_text=_(
            "The limits of the live resources bound to the environment's "
            "components in the category, summed by category component type."
        ),
    )
    resources_count = serializers.IntegerField(
        help_text=_("How many resources the amounts are summed from.")
    )


class InfosystemCapacitySerializer(serializers.Serializer):
    environments = EnvironmentCapacitySerializer(many=True)


class TemplateApplyRequestSerializer(TemplateQuoteRequestSerializer):
    customer = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=structure_models.Customer.objects.all(),
        required=False,
    )
    infosystem = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.Infosystem.objects.all(),
        required=False,
        allow_null=True,
        help_text=_(
            "Adds the environment to this infosystem; a new one is created otherwise."
        ),
    )
    name = serializers.CharField(
        max_length=150,
        required=False,
        allow_blank=True,
        help_text=_("The name of the new infosystem."),
    )
    environment_name = serializers.CharField(
        max_length=150, required=False, allow_blank=True
    )

    def validate(self, attrs):
        infosystem = attrs.get("infosystem")
        if infosystem is not None:
            attrs["customer"] = infosystem.customer
        elif not attrs.get("customer") or not attrs.get("name"):
            raise serializers.ValidationError(
                _("Name an infosystem, or the organization and name of a new one.")
            )
        elif models.Infosystem.objects.filter(
            customer=attrs["customer"], name=attrs["name"]
        ).exists():
            raise serializers.ValidationError(
                {"name": _("The organization already has an infosystem of this name.")}
            )
        if not has_permission(
            self.context["request"], PermissionEnum.CREATE_INFOSYSTEM, attrs["customer"]
        ):
            raise PermissionDenied()
        return super().validate(attrs)


class QuoteCandidateSerializer(serializers.Serializer):
    offering_uuid = serializers.CharField()
    offering_name = serializers.CharField()
    provider_name = serializers.CharField()
    plan_uuid = serializers.CharField(allow_null=True)
    plan_name = serializers.CharField(allow_null=True)
    limits = serializers.DictField()
    unit_monthly = serializers.DecimalField(
        max_digits=22, decimal_places=2, allow_null=True
    )
    monthly = serializers.DecimalField(max_digits=22, decimal_places=2, allow_null=True)
    fits = serializers.BooleanField()
    problem = serializers.CharField(allow_blank=True)
    usage_components = serializers.ListField(child=serializers.CharField())


class QuoteComponentSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()
    role = serializers.CharField()
    category_uuid = serializers.CharField(allow_null=True)
    category_title = serializers.CharField(allow_null=True)
    sizing = serializers.DictField(child=serializers.IntegerField())
    count = serializers.IntegerField()
    candidates = QuoteCandidateSerializer(many=True)
    chosen_offering_uuid = serializers.CharField(allow_null=True)
    monthly = serializers.DecimalField(max_digits=22, decimal_places=2, allow_null=True)
    cheapest_monthly = serializers.DecimalField(
        max_digits=22, decimal_places=2, allow_null=True
    )


class PlatformSerializer(serializers.Serializer):
    key = serializers.CharField()
    name = serializers.CharField()
    description = serializers.CharField()
    category_uuid = serializers.CharField(source="category.uuid.hex")
    category_title = serializers.CharField(source="category.title")


class ServiceComponentSerializer(serializers.Serializer):
    type = serializers.CharField()
    name = serializers.CharField()
    measured_unit = serializers.CharField(allow_blank=True)
    billing_type = serializers.CharField()
    limit_period = serializers.CharField()
    price = serializers.DecimalField(max_digits=22, decimal_places=10)
    amount = serializers.DecimalField(max_digits=22, decimal_places=2)
    quantity = serializers.BooleanField(
        help_text=_("Whether the caller says how much of it.")
    )
    charge = serializers.ChoiceField(
        choices=[service_pricing.MONTHLY, service_pricing.ONE_TIME],
        help_text=_("Whether its price is billed every month or once."),
    )
    problem = serializers.CharField(required=False)


class ServicePlanSerializer(serializers.Serializer):
    uuid = serializers.CharField(source="uuid.hex")
    name = serializers.CharField()
    unit = serializers.CharField()
    components = serializers.SerializerMethodField()

    @extend_schema_field(ServiceComponentSerializer(many=True))
    def get_components(self, plan):
        return ServiceComponentSerializer(
            service_pricing.components(plan), many=True
        ).data


class ServiceOfferingSerializer(serializers.Serializer):
    uuid = serializers.CharField(source="uuid.hex")
    name = serializers.CharField()
    description = serializers.CharField()
    category_uuid = serializers.CharField(source="category.uuid.hex")
    category_title = serializers.CharField(source="category.title")
    provider_name = serializers.CharField(source="customer.name")
    plans = serializers.SerializerMethodField()

    @extend_schema_field(ServicePlanSerializer(many=True))
    def get_plans(self, offering):
        """The plans the organization in the context may order."""
        return ServicePlanSerializer(
            service_pricing.plans(
                offering, self.context.get("customer"), self.context.get("project")
            ),
            many=True,
        ).data


class ServiceLineSerializer(serializers.Serializer):
    type = serializers.CharField()
    name = serializers.CharField()
    measured_unit = serializers.CharField(allow_blank=True)
    billing_type = serializers.CharField()
    charge = serializers.CharField()
    quantity = serializers.DecimalField(
        source="quantity_ordered", max_digits=12, decimal_places=2
    )
    cost = serializers.DecimalField(max_digits=22, decimal_places=2)


class ServiceQuoteItemSerializer(serializers.Serializer):
    key = serializers.CharField()
    offering_uuid = serializers.CharField(source="offering.uuid.hex")
    offering_name = serializers.CharField(source="offering.name")
    category_title = serializers.CharField(source="offering.category.title")
    plan_uuid = serializers.CharField(source="plan.uuid.hex")
    plan_name = serializers.CharField(source="plan.name")
    monthly = serializers.DecimalField(max_digits=22, decimal_places=2)
    one_time = serializers.DecimalField(max_digits=22, decimal_places=2)
    lines = ServiceLineSerializer(many=True)


class ServiceQuoteSerializer(serializers.Serializer):
    services = ServiceQuoteItemSerializer(many=True)
    monthly = serializers.DecimalField(max_digits=22, decimal_places=2)
    one_time = serializers.DecimalField(max_digits=22, decimal_places=2)


class QuoteSerializer(serializers.Serializer):
    tier = serializers.CharField()
    kind = serializers.CharField()
    scale = serializers.DecimalField(
        max_digits=4,
        decimal_places=2,
        help_text=_("The sizing priced as a share of production's."),
    )
    one_of_each = serializers.BooleanField(
        help_text=_("Whether one of each function is priced, not production's count.")
    )
    components = QuoteComponentSerializer(many=True)
    monthly = serializers.DecimalField(max_digits=22, decimal_places=2)
    yearly = serializers.DecimalField(max_digits=22, decimal_places=2)
    complete = serializers.BooleanField(
        help_text=_("Whether every function has an offering that covers it.")
    )


class CapacityQuoteRowSerializer(serializers.Serializer):
    key = serializers.CharField()
    plan_uuid = serializers.CharField(allow_null=True)
    plan_name = serializers.CharField(allow_null=True)
    limits = serializers.DictField()
    monthly = serializers.DecimalField(max_digits=22, decimal_places=2, allow_null=True)
    fits = serializers.BooleanField()
    problem = serializers.CharField(allow_blank=True)
    usage_components = serializers.ListField(child=serializers.CharField())


class CapacityQuoteOfferingSerializer(serializers.Serializer):
    offering_uuid = serializers.CharField()
    offering_name = serializers.CharField()
    provider_name = serializers.CharField()
    complete = serializers.BooleanField(
        help_text=_("Whether a plan of the offering covers every sizing.")
    )
    rows = CapacityQuoteRowSerializer(many=True)


class CapacityQuoteComponentSerializer(serializers.Serializer):
    type = serializers.CharField()
    name = serializers.CharField()
    measured_unit = serializers.CharField(allow_blank=True)


class CapacityQuoteSerializer(serializers.Serializer):
    exact = serializers.BooleanField(
        help_text=_(
            "Whether the prices are the organization's own, simulated, or "
            "the plans' estimates before its discounts and credit."
        )
    )
    category_uuid = serializers.CharField()
    category_title = serializers.CharField()
    components = CapacityQuoteComponentSerializer(many=True)
    offerings = CapacityQuoteOfferingSerializer(many=True)


def serialize_capacity_quote(result) -> dict:
    def row(item):
        found = item["candidate"]
        if found is None:
            return {
                "key": item["key"],
                "plan_uuid": None,
                "plan_name": None,
                "limits": {},
                "monthly": item["monthly"],
                "fits": True,
                "problem": "",
                "usage_components": [],
            }
        return {
            "key": item["key"],
            "plan_uuid": found.plan.uuid.hex if found.plan else None,
            "plan_name": found.plan.name if found.plan else None,
            "limits": found.limits,
            "monthly": found.monthly,
            "fits": found.fits,
            "problem": found.problem,
            "usage_components": found.usage_components,
        }

    category = result["category"]
    return {
        "exact": result["exact"],
        "category_uuid": category.uuid.hex,
        "category_title": category.title,
        "components": [
            {
                "type": component.type,
                "name": component.name,
                "measured_unit": component.measured_unit or "",
            }
            for component in category.components.all()
        ],
        "offerings": [
            {
                "offering_uuid": item["offering"].uuid.hex,
                "offering_name": item["offering"].name,
                "provider_name": item["offering"].customer.name,
                "complete": item["complete"],
                "rows": [row(r) for r in item["rows"]],
            }
            for item in result["offerings"]
        ],
    }


def serialize_quote(result) -> dict:
    def candidate(c):
        return {
            "offering_uuid": c.offering.uuid.hex,
            "offering_name": c.offering.name,
            "provider_name": c.offering.customer.name,
            "plan_uuid": c.plan.uuid.hex if c.plan else None,
            "plan_name": c.plan.name if c.plan else None,
            "limits": c.limits,
            "unit_monthly": c.unit_monthly,
            "monthly": c.monthly,
            "fits": c.fits,
            "problem": c.problem,
            "usage_components": c.usage_components,
        }

    return {
        "tier": result["tier"],
        "kind": result["profile"],
        "scale": result["scale"],
        "one_of_each": result["one_of_each"],
        "monthly": result["monthly"],
        "yearly": result["yearly"],
        "complete": result["complete"],
        "components": [
            {
                "uuid": row["component"].uuid.hex,
                "name": row["component"].name,
                "role": row["component"].role,
                "category_uuid": row["component"].category.uuid.hex
                if row["component"].category
                else None,
                "category_title": row["component"].category.title
                if row["component"].category
                else None,
                "sizing": row["sizing"],
                "count": row["count"],
                "candidates": [candidate(c) for c in row["candidates"]],
                "chosen_offering_uuid": row["chosen"].offering.uuid.hex
                if row["chosen"]
                else None,
                "monthly": row["chosen"].monthly if row["chosen"] else None,
                "cheapest_monthly": row["cheapest"].monthly
                if row["cheapest"]
                else None,
            }
            for row in result["components"]
        ],
    }


class CloneEnvironmentRequestSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=enums.EnvironmentKinds.CHOICES)
    name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    project = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=structure_models.Project.available_objects.all(),
        required=False,
        allow_null=True,
    )


class ServiceItemSerializer(serializers.Serializer):
    key = serializers.RegexField(
        r"^[a-z0-9-]{1,40}$",
        help_text=_("The caller's id for the service."),
    )
    offering = serializers.SlugRelatedField(
        slug_field="uuid", queryset=catalog_models.Offering.objects.all()
    )
    plan = serializers.SlugRelatedField(
        slug_field="uuid", queryset=catalog_models.Plan.objects.all()
    )
    quantities = serializers.DictField(
        child=serializers.DecimalField(
            max_digits=12, decimal_places=2, min_value=Decimal(0)
        ),
        required=False,
        help_text=_(
            "How much of each limit and usage component, by type: a limit as "
            "ordered, a usage as expected in a month."
        ),
    )


def services_field():
    return ServiceItemSerializer(
        many=True,
        required=False,
        help_text=_("Services ordered with the infosystem, priced beside it."),
    )


class ServiceQuoteRequestSerializer(TemplateQuoteRequestSerializer):
    tier = None
    kind = None
    choices = None
    scale = None
    one_of_each = None
    platform = None
    services = services_field()


class CostPlanEnvironmentSerializer(serializers.Serializer):
    key = serializers.RegexField(
        r"^[a-z0-9-]{1,40}$",
        help_text=_("The caller's id for the environment: exclusions name it."),
    )
    name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    kind = serializers.ChoiceField(choices=enums.EnvironmentKinds.CHOICES)
    scale = environment_scale_field()
    one_of_each = environment_one_of_each_field()


class CostPlanRequestSerializer(TemplateQuoteRequestSerializer):
    """The calculator's inputs: a template priced a month in each of its
    environments, test, staging and production unless named."""

    kind = None
    scale = None
    one_of_each = None
    services = services_field()
    environments = CostPlanEnvironmentSerializer(
        many=True,
        required=False,
        help_text=_(
            "The environments to price, in order; at least one of kind "
            "production, whose offerings the others use."
        ),
    )

    def validate_environments(self, value):
        if len(value) > template_quotes.MAX_PLAN_ENVIRONMENTS:
            raise serializers.ValidationError(
                _("At most %(count)s environments can be priced at once.")
                % {"count": template_quotes.MAX_PLAN_ENVIRONMENTS}
            )
        keys = [item["key"] for item in value]
        if len(set(keys)) != len(keys):
            raise serializers.ValidationError(
                _("Each environment needs a key of its own.")
            )
        if value and not any(
            item["kind"] == enums.EnvironmentKinds.PRODUCTION for item in value
        ):
            raise serializers.ValidationError(
                _("A cost plan needs a production environment.")
            )
        return value

    @staticmethod
    def plan_environments(validated_data):
        return [
            template_quotes.PlanEnvironment(
                key=item["key"],
                kind=item["kind"],
                name=item.get("name", ""),
                scale=item.get("scale"),
                one_of_each=item.get("one_of_each"),
            )
            for item in validated_data.get("environments") or []
        ] or None

    excluded = serializers.DictField(
        child=serializers.ListField(child=serializers.CharField()),
        required=False,
        help_text=_(
            "Template component uuids left out of a phase, by environment kind "
            "(test, staging, production)."
        ),
    )


class DraftComponentSerializer(serializers.Serializer):
    """A function of a template put together in the calculator."""

    uuid = serializers.RegexField(
        r"^[0-9a-f]{32}$",
        help_text=_(
            "The caller's id for the function, 32 hex digits: choices and "
            "exclusions name it."
        ),
    )
    name = serializers.CharField(max_length=150)
    role = serializers.ChoiceField(
        choices=enums.ComponentRoles.CHOICES, default=enums.ComponentRoles.OTHER
    )
    category = serializers.SlugRelatedField(
        slug_field="uuid", queryset=catalog_models.Category.objects.all()
    )
    offering_type = serializers.CharField(
        max_length=100, required=False, allow_blank=True, default=""
    )
    sizing = serializers.DictField(
        child=serializers.IntegerField(min_value=0),
        help_text=_("Amounts by category component type, such as vcpu, ram, storage."),
    )
    count = serializers.IntegerField(min_value=1, max_value=100, default=1)


class DraftRequestMixin(serializers.Serializer):
    """The functions of a template put together in the calculator, priced
    or started as a saved template's would be."""

    components = DraftComponentSerializer(many=True)

    def validate_components(self, value):
        if not value:
            raise serializers.ValidationError(_("Add at least one function."))
        if len(value) > template_quotes.MAX_DRAFT_COMPONENTS:
            raise serializers.ValidationError(
                _("At most %(count)s functions can be priced at once.")
                % {"count": template_quotes.MAX_DRAFT_COMPONENTS}
            )
        for field in ("uuid", "name"):
            values = [item[field] for item in value]
            if len(set(values)) != len(values):
                raise serializers.ValidationError(
                    _("Each function needs a %(field)s of its own.") % {"field": field}
                )
        return value

    @staticmethod
    def draft(validated_data) -> template_quotes.Draft:
        return template_quotes.Draft(
            name=str(_("Custom")),
            components=[
                models.TemplateComponent(
                    # As saved components hold it, so that ``uuid.hex`` works.
                    uuid=cast(
                        Field, models.TemplateComponent._meta.get_field("uuid")
                    ).to_python(item["uuid"]),
                    name=item["name"],
                    role=item["role"],
                    category=item["category"],
                    offering_type=item["offering_type"],
                    sizing={k: v for k, v in item["sizing"].items() if v},
                    count=item["count"],
                    required_count=1,
                )
                for item in validated_data["components"]
            ],
        )


class DraftQuoteRequestSerializer(DraftRequestMixin, TemplateQuoteRequestSerializer):
    pass


class DraftCostPlanRequestSerializer(DraftRequestMixin, CostPlanRequestSerializer):
    pass


class DraftApplyRequestSerializer(DraftRequestMixin, TemplateApplyRequestSerializer):
    pass


class TemplateExtendRequestSerializer(serializers.Serializer):
    environment = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.InfosystemEnvironment.objects.all()
    )
    tier = serializers.ChoiceField(
        choices=["small", "medium", "large"], default="medium"
    )
    choices = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        help_text=_("The offering uuid to use, by template component uuid."),
    )
    components = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_("The template component uuids to add; all of them if empty."),
    )


class TemplateExtendResultSerializer(serializers.Serializer):
    added = serializers.ListField(child=serializers.CharField())
    kept = serializers.ListField(
        child=serializers.CharField(),
        help_text=_(
            "Functions the environment already has a component of that name "
            "for: not added, and the template's connections attach to them."
        ),
    )
    dependencies = serializers.IntegerField()
