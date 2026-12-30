"""A proposal's science fields: the research sub-domains it names, each with a
share in whole percent.

The rules live here so that the API, the submit check, routing, exports and
the structure import agree on them:

- at most ``MAX_FIELDS`` fields, no sub-domain twice, each share 1-100;
- a saved list may total less than 100 (a draft being filled in), never more;
- a submitted proposal's shares total exactly 100;
- the primary field is the one with the largest share, the first listed on a
  tie; its sub-domain routes the proposal to a panel (``panels.route``).
"""

from django.db.models import Prefetch
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.proposal import enums, models

MAX_FIELDS = 20
FULL_SHARE = enums.SCIENCE_FIELDS_FULL_SHARE
# DRF's max_length message format, so the list field can use it too.
TOO_MANY_FIELDS_MESSAGE = _("A proposal names at most {max_length} science fields.")


def prefetch(lookup="science_fields"):
    """Prefetch a proposal's fields with what is shown of them."""
    return Prefetch(
        lookup,
        queryset=models.ProposalScienceField.objects.select_related(
            "sub_domain__domain"
        ).order_by("order", "id"),
    )


def rows(proposal):
    """The proposal's fields in the applicant's order, prefetched or not."""
    if proposal is None or proposal.pk is None:
        return []
    return sorted(proposal.science_fields.all(), key=lambda row: (row.order, row.id))


def primary(proposal):
    """The field with the largest share, the first listed on a tie; None for a
    proposal naming none."""
    fields = rows(proposal)
    if not fields:
        return None
    return min(fields, key=lambda row: (-row.share, row.order, row.id))


def primary_sub_domain(proposal):
    field = primary(proposal)
    return field.sub_domain if field else None


def signature(entries):
    """``[(sub_domain id, share), ...]`` in order, for rows or for validated
    ``{"sub_domain", "share"}`` entries alike: what tells a changed list from a
    re-sent one."""
    result = []
    for entry in entries:
        if isinstance(entry, models.ProposalScienceField):
            result.append((entry.sub_domain_id, entry.share))
        else:
            result.append((entry["sub_domain"].pk, entry["share"]))
    return result


def describe(proposal):
    """The fields as one line, e.g. ``Astrophysics 60%; Plasma physics 40%``."""
    return "; ".join(f"{row.sub_domain.name} {row.share}%" for row in rows(proposal))


def validate_entries(entries, label=None):
    """Refuse a list breaking the rules that hold on every save, naming the
    field by the call's own ``label``, if it gave one. The total of 100 is
    checked on submit only (``Proposal.science_fields_error``)."""
    if len(entries) > MAX_FIELDS:
        raise serializers.ValidationError(
            TOO_MANY_FIELDS_MESSAGE.format(max_length=MAX_FIELDS)
        )
    seen = set()
    for entry in entries:
        # The serializer checks it first; a structure import does not.
        if not 1 <= entry["share"] <= FULL_SHARE:
            raise serializers.ValidationError(
                _("A share is a whole percentage from 1 to 100, not %(share)s.")
                % {"share": entry["share"]}
            )
        sub_domain = entry["sub_domain"]
        if sub_domain.pk in seen:
            raise serializers.ValidationError(
                _("The science sub-domain '%(name)s' is listed more than once.")
                % {"name": sub_domain.name}
            )
        seen.add(sub_domain.pk)
    shares = sum(entry["share"] for entry in entries)
    if shares > FULL_SHARE:
        if label:
            raise serializers.ValidationError(
                _('The shares given under "%(label)s" total %(total)s%%, over 100%%.')
                % {"label": label, "total": shares}
            )
        raise serializers.ValidationError(
            _("The shares of the science fields total %(total)s%%, over 100%%.")
            % {"total": shares}
        )
    return entries


def replace(proposal, entries):
    """Make ``entries`` -- validated ``{"sub_domain", "share"}`` dicts -- the
    proposal's fields, in their order."""
    models.ProposalScienceField.objects.filter(proposal=proposal).delete()
    models.ProposalScienceField.objects.bulk_create(
        [
            models.ProposalScienceField(
                proposal=proposal,
                sub_domain=entry["sub_domain"],
                share=entry["share"],
                order=index,
            )
            for index, entry in enumerate(entries)
        ]
    )
    # Drop a prefetched list so readers of this instance see the new rows.
    getattr(proposal, "_prefetched_objects_cache", {}).pop("science_fields", None)
