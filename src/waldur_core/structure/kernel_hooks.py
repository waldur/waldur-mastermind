"""Registration of tenancy capabilities for ``waldur_core.core.hooks``."""

from waldur_core.core.hooks import TenancyProvider
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import managers as structure_managers
from waldur_core.structure import models as structure_models


def build_tenancy_provider() -> TenancyProvider:
    """Build a ``TenancyProvider`` backed by ``waldur_core.structure``.

    Each callback resolves the underlying function via module attribute lookup
    at call time so tests patching ``structure.managers.*`` or
    ``structure.filters.*`` continue to intercept calls.
    """
    return TenancyProvider(
        get_customer_model=lambda: structure_models.Customer,
        get_project_model=lambda: structure_models.Project,
        filter_visible_users=lambda queryset, user: (
            structure_filters.filter_visible_users(queryset, user)
        ),
        filter_queryset_for_user=lambda queryset, user: (
            structure_managers.filter_queryset_for_user(queryset, user)
        ),
        get_connected_customers=lambda user, role=None: (
            structure_managers.get_connected_customers(user, role)
        ),
        get_connected_projects=lambda user, role=None: (
            structure_managers.get_connected_projects(user, role)
        ),
        filter_customer_by_ip_address=lambda user_ip: (
            structure_managers.filter_customer_by_ip_address(user_ip)
        ),
    )
