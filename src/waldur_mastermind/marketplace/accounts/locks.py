"""Multi-table row-lock protocols for ``marketplace.accounts``.

Encapsulates only indivisible multi-table lock sequences whose acquisition
order must hold across modules (modeled after ``waldur_core.checklist.locks``).
Single-table ``select_for_update()`` calls stay inline next to their business
logic.
"""

from __future__ import annotations

from collections.abc import Sequence

from django.db.models import Q

from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.posix import models as posix_models

from . import models as accounts_models

DEFAULT_OFFERING_USER_SELECT_RELATED: tuple[str, ...] = (
    "offering",
    "offering__customer",
    "user",
    "service_provider_account",
)
DEFAULT_PROVIDER_ACCOUNT_SELECT_RELATED: tuple[str, ...] = (
    "service_provider",
    "user",
)


def lock_offering_user_with_parents(
    offering_user: accounts_models.OfferingUser,
    *,
    include_posix_pools: bool = False,
    select_related: Sequence[str] = DEFAULT_OFFERING_USER_SELECT_RELATED,
    parent_select_related: Sequence[str] = DEFAULT_PROVIDER_ACCOUNT_SELECT_RELATED,
) -> tuple[accounts_models.OfferingUser, accounts_models.ServiceProviderAccount | None]:
    """Lock ``[PosixIdPool ->] ServiceProviderAccount -> OfferingUser`` in one call.

    Pre-locks candidate ``PosixIdPool`` rows (when ``include_posix_pools=True``)
    and candidate ``ServiceProviderAccount`` rows for the user at the offering's
    provider in deterministic primary-key order before locking ``OfferingUser``.
    Shared by ``accounts.services.set_posix_attributes`` and
    ``posix.maintenance._apply_metadata_changes`` so parent-first lock order
    holds even if ``offering_user`` was concurrently adopted after being loaded.

    Returns ``(locked_offering_user, locked_parent_or_none)``.
    """
    offering_id = offering_user.offering_id
    user_id = offering_user.user_id
    parent_pk = offering_user.service_provider_account_id

    offering_customer_ids = catalog_models.Offering.objects.filter(
        pk=offering_id
    ).values("customer_id")

    if include_posix_pools:
        list(
            posix_models.PosixIdPool.objects.select_for_update(of=("self",))
            .filter(
                Q(offering_id=offering_id)
                | Q(service_provider__customer_id__in=offering_customer_ids)
            )
            .order_by("pk")
        )

    parent_filter = Q(
        service_provider__customer_id__in=offering_customer_ids,
        user_id=user_id,
    )
    if parent_pk is not None:
        parent_filter |= Q(pk=parent_pk)
    parent_qs = accounts_models.ServiceProviderAccount.objects.select_for_update(
        of=("self",)
    )
    if parent_select_related:
        parent_qs = parent_qs.select_related(*parent_select_related)
    locked_parents = {
        account.pk: account
        for account in parent_qs.filter(parent_filter).order_by("pk")
    }

    ou_qs = accounts_models.OfferingUser.objects.select_for_update(of=("self",))
    if select_related:
        ou_qs = ou_qs.select_related(*select_related)
    locked = ou_qs.get(pk=offering_user.pk)

    locked_parent_id = locked.service_provider_account_id
    parent = (
        locked_parents.get(locked_parent_id) if locked_parent_id is not None else None
    )
    if locked.is_provider_backed and locked_parent_id is not None and parent is None:
        fallback_qs = accounts_models.ServiceProviderAccount.objects.select_for_update(
            of=("self",)
        )
        if parent_select_related:
            fallback_qs = fallback_qs.select_related(*parent_select_related)
        parent = fallback_qs.get(pk=locked_parent_id)
    return locked, parent
