import django_filters

from waldur_core.core import filters as core_filters

from . import enums, models


class InfosystemFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid"
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", field_name="project__uuid"
    )
    state = django_filters.MultipleChoiceFilter(choices=enums.InfosystemStates.CHOICES)
    o = django_filters.OrderingFilter(fields=("name", "created", "modified"))

    class Meta:
        model = models.Infosystem
        fields = []


class ComponentFilter(django_filters.FilterSet):
    infosystem_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-detail", field_name="infosystem__uuid"
    )
    kind = django_filters.MultipleChoiceFilter(choices=enums.ComponentKinds.CHOICES)
    role = django_filters.MultipleChoiceFilter(choices=enums.ComponentRoles.CHOICES)

    class Meta:
        model = models.Component
        fields = []


class BindingFilter(django_filters.FilterSet):
    component_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-component-detail", field_name="component__uuid"
    )
    infosystem_uuid = core_filters.RelatedUUIDFilter(
        view_name="infosystem-detail", field_name="component__infosystem__uuid"
    )
    resource_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-resource-detail", field_name="resource__uuid"
    )
    is_live = django_filters.BooleanFilter(
        field_name="unbound_at", lookup_expr="isnull"
    )

    class Meta:
        model = models.Binding
        fields = []
