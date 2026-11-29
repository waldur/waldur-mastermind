from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.validators import UniqueTogetherValidator

from waldur_core.core import access
from waldur_core.core import serializers as core_serializers
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import has_permission
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import OfferingStates

from . import availability as availability_module
from . import bindings, dependencies, enums, filters, models
from . import permissions as infosystem_permissions

# Who InfosystemSerializer.validate lets create an infosystem: the permission
# held on the organisation the request names. Change the two together.
CREATES_INFOSYSTEM = access.permission(PermissionEnum.CREATE_INFOSYSTEM, ["customer"])
# Who ComponentSerializer.validate lets add a component: the permission to
# change the infosystem, held on it or on its organisation. Change the two
# together.
CREATES_COMPONENT = infosystem_permissions.declared(
    PermissionEnum.UPDATE_INFOSYSTEM, "infosystem"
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


class InfosystemRefSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()


def _visibility(context) -> filters.InfosystemVisibility:
    """One per request, so that a list asks who sees what once."""
    request = context.get("request")
    return context.setdefault(
        "infosystem_visibility",
        filters.InfosystemVisibility(request.user if request else None),
    )


def _referrers(context, infosystems) -> tuple[list, int]:
    """The infosystems the caller may see, by name, and how many others."""
    visibility = _visibility(context)
    unique = {infosystem.pk: infosystem for infosystem in infosystems}.values()
    shown = sorted(
        (infosystem for infosystem in unique if visibility.shown(infosystem)),
        key=lambda infosystem: (infosystem.name, infosystem.pk),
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


class InfosystemSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    customer = serializers.SlugRelatedField(
        slug_field="uuid", queryset=structure_models.Customer.objects.all()
    )
    customer_name = serializers.ReadOnlyField(source="customer.name")
    project = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=structure_models.Project.available_objects.all(),
        required=False,
        allow_null=True,
    )
    project_name = serializers.ReadOnlyField(source="project.name", allow_null=True)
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
        model = models.Infosystem
        view_name = "infosystem-detail"
        fields = (
            "url",
            "uuid",
            "name",
            "description",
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
        protected_fields = ("customer",)
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "infosystem-detail"},
        }

    def get_components_count(self, infosystem) -> int:
        # Annotated by the view's queryset; a created instance has none.
        count = getattr(infosystem, "components_count", None)
        return infosystem.components.count() if count is None else count

    def _referrers(self, infosystem):
        cache = self.context.setdefault("infosystem_referrers", {})
        if infosystem.pk not in cache:
            # Prefetched by the view's queryset; a created instance has none.
            shared = getattr(infosystem, "shared_components", None)
            if shared is None:
                references = models.Component.objects.filter(
                    referenced__infosystem=infosystem
                ).select_related("infosystem")
            else:
                references = [r for c in shared for r in c.references.all()]
            cache[infosystem.pk] = _referrers(
                self.context,
                [r.infosystem for r in references if r.infosystem_id != infosystem.pk],
            )
        return cache[infosystem.pk]

    @extend_schema_field(InfosystemRefSerializer(many=True))
    def get_referenced_by(self, infosystem):
        return self._referrers(infosystem)[0]

    def get_referenced_by_hidden_count(self, infosystem) -> int:
        return self._referrers(infosystem)[1]

    def validate(self, attrs):
        customer = attrs.get("customer") or self.instance.customer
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
            and not infosystem_permissions.may_reach_project(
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


class ComponentSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    infosystem = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.Infosystem.objects.all()
    )
    infosystem_name = serializers.ReadOnlyField(source="infosystem.name")
    intended_plan = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=marketplace_models.Plan.objects.all(),
        required=False,
        allow_null=True,
    )
    referenced = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.Component.objects.select_related("infosystem"),
        required=False,
        allow_null=True,
        help_text=_(
            "For a reference only, and given when it is created: the "
            "component of another infosystem of the organization that it "
            "uses. Null once that component is deleted."
        ),
    )
    referenced_component_name = serializers.SerializerMethodField()
    referenced_infosystem_uuid = serializers.SerializerMethodField()
    referenced_infosystem_name = serializers.SerializerMethodField(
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
            "infosystem",
            "infosystem_name",
            "name",
            "description",
            "role",
            "kind",
            "selector",
            "expected_min",
            "expected_max",
            "intended_plan",
            "declared",
            "required_count",
            "critical",
            "entry_point",
            "referenced",
            "referenced_component_name",
            "referenced_infosystem_uuid",
            "referenced_infosystem_name",
            "broken",
            "referenced_by",
            "referenced_by_hidden_count",
            "live_bindings_count",
            "details_hidden",
            "created",
            "modified",
        )
        protected_fields = ("infosystem", "referenced")
        # The unique name only: the generated check of the unique reference
        # would make referenced required. That one is checked in validate,
        # with a message of its own.
        validators = [
            UniqueTogetherValidator(
                queryset=models.Component.objects.all(),
                fields=("infosystem", "name"),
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
        "declared",
        "referenced",
        "referenced_component_name",
        "referenced_infosystem_uuid",
        "referenced_infosystem_name",
        "live_bindings_count",
    )

    def _owner(self, component):
        """The referenced component when the caller may see its infosystem."""
        owner = component.referenced
        if owner is None or not _visibility(self.context).shown(owner.infosystem):
            return None
        return owner

    def get_referenced_component_name(self, component) -> str | None:
        owner = self._owner(component)
        return owner.name if owner else None

    def get_referenced_infosystem_uuid(self, component) -> str | None:
        owner = self._owner(component)
        return owner.infosystem.uuid.hex if owner else None

    def get_referenced_infosystem_name(self, component) -> str | None:
        owner = self._owner(component)
        return owner.infosystem.name if owner else None

    def get_broken(self, component) -> bool:
        return component.is_broken

    def _referrers(self, component):
        cache = self.context.setdefault("component_referrers", {})
        if component.pk not in cache:
            cache[component.pk] = _referrers(
                self.context,
                [reference.infosystem for reference in component.references.all()],
            )
        return cache[component.pk]

    @extend_schema_field(InfosystemRefSerializer(many=True))
    def get_referenced_by(self, component):
        return self._referrers(component)[0]

    def get_referenced_by_hidden_count(self, component) -> int:
        return self._referrers(component)[1]

    def get_live_bindings_count(self, component) -> int | None:
        # Annotated by the view's queryset; a created instance has none.
        count = getattr(component, "live_bindings_count", None)
        if count is None:
            count = component.bindings.filter(unbound_at__isnull=True).count()
        return count

    def get_details_hidden(self, component) -> bool:
        details = self.context.setdefault(
            "component_details",
            filters.ComponentDetails(self.context["request"].user),
        )
        # Annotated by the view's queryset; a created instance has none.
        if hasattr(component, "live_binding_project_ids"):
            project_ids = component.live_binding_project_ids or []
        else:
            project_ids = component.bindings.filter(
                unbound_at__isnull=True
            ).values_list("resource__project_id", flat=True)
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
        infosystem = attrs.get("infosystem") or self.instance.infosystem
        if not self.instance and not infosystem_permissions.can(
            self.context["request"], PermissionEnum.UPDATE_INFOSYSTEM, infosystem
        ):
            raise PermissionDenied()

        def value(name):
            if name in attrs:
                return attrs[name]
            return getattr(self.instance, name, None) if self.instance else None

        kind = value("kind") or enums.ComponentKinds.BOUND
        self._validate_reference(attrs, infosystem, kind, value)
        self._validate_reach(attrs, infosystem, kind, value)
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
            and not plan_available(plan, infosystem.customer)
        ):
            raise serializers.ValidationError(
                {"intended_plan": _("The plan is not available to the organization.")}
            )
        return attrs

    def _validate_reach(self, attrs, infosystem, kind, value):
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
        project = infosystem.project
        if project is None and selector.get("project_uuid"):
            project = structure_models.Project.available_objects.filter(
                uuid=bindings._hex(selector["project_uuid"]) or None,
                customer=infosystem.customer,
            ).first()
            if project is None:
                raise serializers.ValidationError(
                    {"selector": _("The project must belong to the organization.")}
                )
        if not infosystem_permissions.may_reach_project(
            self.context["request"], infosystem.customer, project
        ):
            raise PermissionDenied(
                _(
                    "Selecting resources of a project, or of the whole "
                    "organization, needs permission there."
                )
            )

    def _validate_reference(self, attrs, infosystem, kind, value):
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
            self._validate_owner(attrs.get("referenced"), infosystem)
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

    def _validate_owner(self, owner, infosystem):
        if owner is None:
            raise serializers.ValidationError(
                {"referenced": _("A reference needs the component it refers to.")}
            )
        request = self.context["request"]
        if not _visibility(self.context).shown(owner.infosystem):
            # The answer for a component that does not exist.
            raise serializers.ValidationError(
                {
                    "referenced": _("Object with uuid=%s does not exist.")
                    % owner.uuid.hex
                }
            )
        # Creating a reference changes both infosystems: the owner's
        # component gains a user.
        if not infosystem_permissions.can(
            request, PermissionEnum.UPDATE_INFOSYSTEM, owner.infosystem
        ):
            raise PermissionDenied(
                _("You may not change the infosystem that owns the component.")
            )
        if owner.infosystem.customer_id != infosystem.customer_id:
            raise serializers.ValidationError(
                {
                    "referenced": _(
                        "The component must belong to an infosystem of the "
                        "same organization."
                    )
                }
            )
        if owner.infosystem_id == infosystem.pk:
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
            infosystem=infosystem, referenced=owner
        ).exists():
            raise serializers.ValidationError(
                {"referenced": _("The infosystem already refers to this component.")}
            )


class BindingSerializer(serializers.HyperlinkedModelSerializer):
    component = serializers.SlugRelatedField(slug_field="uuid", read_only=True)
    component_name = serializers.ReadOnlyField(source="component.name")
    infosystem = serializers.SlugRelatedField(
        slug_field="uuid", source="component.infosystem", read_only=True
    )
    is_live = serializers.BooleanField(read_only=True)
    unbind_reason = serializers.SerializerMethodField()

    class Meta:
        model = models.Binding
        view_name = "infosystem-binding-detail"
        fields = (
            "url",
            "uuid",
            "component",
            "component_name",
            "infosystem",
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
        queryset=marketplace_models.Resource.objects.all(),
    )
    scope_kind = serializers.CharField(required=False, allow_blank=True, default="")
    scope_name = serializers.CharField(required=False, allow_blank=True, default="")

    def validate_resource(self, resource):
        # Checked first, so that nothing is said about another organization's
        # resource, its state included.
        if not bindings.in_scope(self.context["component"].infosystem, resource):
            raise serializers.ValidationError(
                _(
                    "The resource must belong to the infosystem's "
                    "organization, and to its project when it has one."
                )
            )
        infosystem = self.context["component"].infosystem
        if not infosystem_permissions.may_reach_project(
            self.context["request"], infosystem.customer, resource.project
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
        if component.infosystem.state == enums.InfosystemStates.RETIRED:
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
                        "infosystem": held.component.infosystem.name,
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
    infosystem_name = serializers.CharField(allow_null=True)


class AnalysisReferencedSerializer(serializers.Serializer):
    component_uuid = serializers.CharField()
    component_name = serializers.CharField()
    infosystem_uuid = serializers.CharField()
    infosystem_name = serializers.CharField()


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
        slug_field="uuid", queryset=marketplace_models.Offering.objects.all()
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
    infosystem_name = serializers.CharField(allow_null=True)
    infosystem_uuid = serializers.CharField(allow_null=True)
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
        queryset=marketplace_models.Resource.objects.all(),
        required=False,
        allow_null=True,
    )
    plan = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=marketplace_models.Plan.objects.all(),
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
    owner_infosystem_uuid = serializers.CharField(allow_null=True)
    owner_infosystem_name = serializers.CharField(allow_null=True)
    broken = serializers.BooleanField(
        help_text=_("The referenced component was deleted.")
    )


class EstimateSharedSerializer(serializers.Serializer):
    component_uuid = serializers.CharField()
    component_name = serializers.CharField()
    used_by_count = serializers.IntegerField(
        help_text=_("How many other infosystems refer to the component.")
    )
    used_by = InfosystemRefSerializer(
        many=True,
        help_text=_("Those of them the caller may see."),
    )


class EstimateSerializer(serializers.Serializer):
    year = serializers.IntegerField()
    month = serializers.IntegerField()
    monthly = EstimateTotalSerializer(
        allow_null=True,
        help_text=_("Recurring cost of the whole organization in the month. ")
        + PROJECT_ONLY,
    )
    yearly = EstimateTotalSerializer(
        allow_null=True,
        help_text=_("Recurring cost of the whole organization over a year. ")
        + PROJECT_ONLY,
    )
    one_off = serializers.DecimalField(
        max_digits=22,
        decimal_places=2,
        help_text=_("The sum of one_off_lines."),
    )
    infosystem_current_monthly = serializers.DecimalField(
        max_digits=22,
        decimal_places=2,
        allow_null=True,
        help_text=_(
            "The current monthly cost of the infosystem's bound resources. "
            "Null for a user who holds no role in the organization itself "
            "while some of those resources are in projects they have no role in."
        ),
    )
    infosystem_monthly = EstimateTotalSerializer(
        allow_null=True,
        help_text=_(
            "Recurring monthly cost of the infosystem's bound resources and "
            "of the resources the changes add, before and after. Null as "
            "infosystem_current_monthly is."
        ),
    )
    infosystem_yearly = EstimateTotalSerializer(
        allow_null=True,
        help_text=_(
            "The same resources' recurring cost over a year, scaled as "
            "yearly is. Null as infosystem_current_monthly is."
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
        + PROJECT_ONLY,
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
    infosystem = serializers.SlugRelatedField(slug_field="uuid", read_only=True)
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

    class Meta:
        model = models.Dependency
        view_name = "infosystem-dependency-detail"
        fields = (
            "url",
            "uuid",
            "infosystem",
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
        infosystem = source.infosystem
        if not instance and not infosystem_permissions.can(
            self.context["request"], PermissionEnum.UPDATE_INFOSYSTEM, infosystem
        ):
            raise PermissionDenied()
        if target.infosystem_id != source.infosystem_id:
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
            infosystem.pk,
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
        resources = marketplace_models.Resource.objects.filter(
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
        if component.infosystem_id != self.context["infosystem"].id:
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
    infosystem_uuid = serializers.CharField(allow_null=True)
    infosystem_name = serializers.CharField(allow_null=True)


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
