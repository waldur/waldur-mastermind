"""What every catalog command shares: who acts, and the offering row lock."""

from __future__ import annotations

import dataclasses
from typing import cast

from rest_framework.request import Request

from waldur_core.core.models import User
from waldur_mastermind.marketplace.catalog import models as catalog_models


@dataclasses.dataclass(frozen=True)
class OfferingActor:
    """Who changes an offering, with the request for the checks that read it."""

    user: User | None
    call: Request | None = None
    #: No caller stands behind the change: a deployment loads it. Checks on
    #: the caller's rights do not apply then; checks on the data do. Set only
    #: by ``system()``, never inferred from a missing request.
    is_system: bool = False

    @classmethod
    def from_request(cls, request: Request) -> OfferingActor:
        return cls(user=cast(User, request.user), call=request)

    @classmethod
    def system(cls, user: User | None) -> OfferingActor:
        return cls(user=user, is_system=True)

    @property
    def request(self) -> Request:
        if self.call is None:
            raise RuntimeError(
                "A check that reads the caller's request ran for a system actor."
            )
        return self.call


def _lock_offering(offering: catalog_models.Offering) -> catalog_models.Offering:
    """Re-read ``offering`` under a row lock. The caller holds a transaction."""
    return catalog_models.Offering.objects.select_for_update(of=("self",)).get(
        pk=offering.pk
    )
