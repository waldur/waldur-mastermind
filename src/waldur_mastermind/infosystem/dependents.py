"""What infosystems have built on a plan or an offering, for the marketplace
to name before it is withdrawn (``marketplace.dependents``).

A planned component intends to order its plan. Withdrawing the plan or its
offering does not break anything that exists, so it is never refused, but the
provider is told which infosystems counted on it.

No organization learns about another's infosystems: the user is told the
names of those they may see, and only how many other organizations have any.
"""

from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from waldur_mastermind.marketplace import dependents as marketplace_dependents
from waldur_mastermind.marketplace.catalog import models as catalog_models

from . import enums, filters, models

Changes = marketplace_dependents.Changes

NAMED = 5


def provider(change, obj, user):
    planned = models.Component.objects.filter(kind=enums.ComponentKinds.PLANNED)
    if change in (Changes.PLAN_ARCHIVED, Changes.PLAN_DELETED) and isinstance(
        obj, catalog_models.Plan
    ):
        planned = planned.filter(intended_plan=obj)
    elif change in (
        Changes.OFFERING_WITHDRAWN,
        Changes.OFFERING_DELETED,
    ) and isinstance(obj, catalog_models.Offering):
        planned = planned.filter(intended_plan__offering=obj)
    else:
        return None
    environments = models.InfosystemEnvironment.objects.filter(
        pk__in=planned.values("environment_id")
    ).exclude(state=enums.InfosystemStates.RETIRED)
    visible = filters.visible_to(environments, user)
    names = sorted(set(visible.values_list("name", flat=True)))
    others = (
        environments.exclude(pk__in=visible.values("pk"))
        .order_by()
        .values("customer_id")
        .distinct()
        .count()
    )
    sentences = []
    if names:
        listed = ", ".join(names[:NAMED])
        if len(names) > NAMED:
            listed += _(" and %(count)s more") % {"count": len(names) - NAMED}
        sentences.append(
            _("Infosystems plan to order it: %(names)s.") % {"names": listed}
        )
    if others:
        sentences.append(
            ngettext(
                "Infosystems in %(count)s other organization plan to order it.",
                "Infosystems in %(count)s other organizations plan to order it.",
                others,
            )
            % {"count": others}
        )
    if not sentences:
        return None
    return marketplace_dependents.Dependent(summary=" ".join(sentences))
