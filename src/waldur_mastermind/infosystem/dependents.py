"""What infosystems have built on a plan or an offering, for the marketplace
to name before it is withdrawn (``marketplace.dependents``).

A planned component intends to order its plan. Withdrawing the plan or its
offering does not break anything that exists, so it is never refused, but the
provider is told which infosystems counted on it.
"""

from django.utils.translation import gettext as _

from waldur_mastermind.marketplace import dependents as marketplace_dependents
from waldur_mastermind.marketplace import models as marketplace_models

from . import enums, models

Changes = marketplace_dependents.Changes

NAMED = 5


def provider(change, obj):
    planned = models.Component.objects.filter(kind=enums.ComponentKinds.PLANNED)
    if change in (Changes.PLAN_ARCHIVED, Changes.PLAN_DELETED) and isinstance(
        obj, marketplace_models.Plan
    ):
        planned = planned.filter(intended_plan=obj)
    elif change in (
        Changes.OFFERING_WITHDRAWN,
        Changes.OFFERING_DELETED,
    ) and isinstance(obj, marketplace_models.Offering):
        planned = planned.filter(intended_plan__offering=obj)
    else:
        return None
    names = sorted(
        set(
            planned.exclude(infosystem__state=enums.InfosystemStates.RETIRED)
            .values_list("infosystem__name", flat=True)
            .distinct()
        )
    )
    if not names:
        return None
    listed = ", ".join(names[:NAMED])
    if len(names) > NAMED:
        listed += _(" and %(count)s more") % {"count": len(names) - NAMED}
    return marketplace_dependents.Dependent(
        summary=_("Infosystems plan to order it: %(names)s.") % {"names": listed}
    )
