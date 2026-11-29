"""Hooks registered by ``waldur_mastermind.proposal`` into ``waldur_core.structure``.

Keeping these registrations in ``proposal`` allows ``waldur_core.structure`` to
stay decoupled from ``waldur_mastermind.proposal``.
"""

from django.db.models import Q

from waldur_core.structure import hooks as structure_hooks

from . import managers, models, project_link


def _resolve_call_manager_customer_ids(call_manager_ids: list[int]):
    return models.CallManagingOrganisation.objects.filter(
        id__in=call_manager_ids
    ).values_list("customer_id", flat=True)


def _resolve_call_customer_ids(call_ids: list[int]):
    return models.Call.objects.filter(id__in=call_ids).values_list(
        "manager__customer_id", flat=True
    )


def _get_proposal_visible_customer_ids(user):
    call_manager_customers = models.CallManagingOrganisation.objects.filter(
        id__in=managers.get_connected_call_organizers(user)
    ).values_list("customer_id", flat=True)
    call_customers = models.Call.objects.filter(
        id__in=managers.get_connected_calls(user)
    ).values_list("manager__customer_id", flat=True)
    return (call_manager_customers, call_customers)


def _build_call_customer_permission_query(user) -> Q:
    return Q(
        callmanagingorganisation__in=managers.get_connected_call_organizers(user)
    ) | Q(callmanagingorganisation__call__in=managers.get_connected_calls(user))


def _bulk_fetch_awarded_proposals(request, project_ids: list[int]) -> dict:
    return project_link.awarded_proposals(project_ids, getattr(request, "user", None))


def register_structure_hooks() -> None:
    """Register proposal customer-visibility and project bulk-fetch hooks."""
    structure_hooks.register_customer_role_scope_source(
        "proposal.call_managing_organisation",
        structure_hooks.CustomerRoleScopeSource(
            model=models.CallManagingOrganisation,
            resolve_customer_ids=_resolve_call_manager_customer_ids,
        ),
    )
    structure_hooks.register_customer_role_scope_source(
        "proposal.call",
        structure_hooks.CustomerRoleScopeSource(
            model=models.Call,
            resolve_customer_ids=_resolve_call_customer_ids,
        ),
    )
    structure_hooks.register_visible_customer_ids_provider(
        "proposal",
        _get_proposal_visible_customer_ids,
    )
    structure_hooks.register_customer_permission_query_builder(
        "proposal",
        _build_call_customer_permission_query,
    )
    structure_hooks.register_project_bulk_fetcher(
        field_name="awarded_proposal",
        bulk_key="awarded_proposals",
        default_factory=dict,
        fetcher=_bulk_fetch_awarded_proposals,
    )
