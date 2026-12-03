from django.apps import apps
from django.db import models as django_models
from django.db.models import Q

from waldur_core.permissions.pat_filtering import combine_or, ids_q
from waldur_core.structure.managers import (
    get_connected_customers,
    get_connected_projects,
)
from waldur_mastermind.marketplace.enums import ResourceApiKeyStates


class ResourceApiKeyQuerySet(django_models.QuerySet):
    def visible_to(self, user):
        """The keys of resources in projects and organizations where ``user``
        holds a role, and of resources the provider resource view shows them.

        The provider side is admitted through the same manager the other
        provider viewsets use, so an offering- or service-provider-scoped role
        reaches the write actions instead of getting a 404 before the
        permission check runs. Staff and support see every key.
        """
        if user.is_staff or user.is_support:
            return self
        Resource = apps.get_model("marketplace", "Resource")
        provider_resources = Resource.objects.all().filter_for_service_provider(user)
        return self.filter(
            Q(resource__project__in=get_connected_projects(user))
            | Q(resource__project__customer__in=get_connected_customers(user))
            | Q(resource__in=provider_resources)
        )

    def usage_totals(self) -> dict[str, float]:
        """Sum the agent-reported usage of these keys per component type.

        Deleted keys are counted: a key is soft-deleted precisely so that the
        usage it reported stays part of its resource's total. Summed in Python
        because current_usages is a JSON map whose keys differ per offering.
        """
        totals: dict[str, float] = {}
        for usages in self.exclude(current_usages__isnull=True).values_list(
            "current_usages", flat=True
        ):
            for component_type, value in usages.items():
                totals[component_type] = totals.get(component_type, 0) + value
        return totals

    def state_counts(self) -> dict[int, dict[str, int]]:
        """How many of these keys each resource has per state, as
        {resource_id: {state: count}}, deleted keys left out. One grouped query.
        """
        counts: dict[int, dict[str, int]] = {}
        rows = (
            self.exclude(state=ResourceApiKeyStates.DELETED)
            .order_by()
            .values_list("resource_id", "state")
            .annotate(count=django_models.Count("id"))
        )
        for resource_id, state, count in rows:
            counts.setdefault(resource_id, {})[state] = count
        return counts


def pat_filter_resource_api_keys(ids):
    """The API keys a personal access token's bindings reach: those of the
    resources ``pat_filtering``'s rule for Resource reaches, that is, a
    resource it is bound to, or one in a project, organization, offering or
    offering's service provider it is bound to. As there, a binding on the
    organization that owns the offering does not reach a consumer's keys.
    """
    return combine_or(
        ids_q("resource_id", ids.get("resource")),
        ids_q("resource__offering_id", ids.get("offering")),
        ids_q("resource__project_id", ids.get("project")),
        ids_q("resource__project__customer_id", ids.get("customer")),
        ids_q(
            "resource__offering__customer__serviceprovider__id",
            ids.get("service_provider"),
        ),
    )
