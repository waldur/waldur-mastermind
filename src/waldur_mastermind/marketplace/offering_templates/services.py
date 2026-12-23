"""Offering template commands: an offering created from a template."""

from __future__ import annotations

import contextlib
import dataclasses
import uuid
from typing import TYPE_CHECKING, Any, cast

from django.db import transaction
from rest_framework import serializers

from waldur_core.core.middleware import skip_side_effects
from waldur_mastermind.marketplace import hooks as marketplace_hooks
from waldur_mastermind.marketplace.catalog import services as catalog_services

from . import engine, models

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise


class _DryRunRollback(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class TemplateOffering:
    """What ``create_offering_from_template`` did: the offering's UUID (None
    for a dry run, which keeps nothing) and the import's warnings."""

    offering_uuid: uuid.UUID | None
    warnings: list[StrOrPromise]


def create_offering_from_template(
    *,
    template: models.OfferingTemplate,
    document: dict[str, Any],
    parameters: dict[str, Any],
    customer,
    category,
    actor: catalog_services.OfferingActor,
    dry_run: bool,
) -> TemplateOffering:
    """Import ``document``, the template filled in with ``parameters``, as a
    draft offering of ``customer`` in ``category``, and record the template
    and version it came from. The SLURM periodic usage policy the document
    holds, if any, is created with it, in the same transaction.

    The offering is imported as any other (``catalog.services.
    import_offering_document``), so ``actor`` is checked as an import checks
    it. A dry run imports it and rolls it all back; it sends nothing on as it
    writes, such as event log records.
    """
    offering_uuid = None
    warnings: list[StrOrPromise] = []
    side_effects = skip_side_effects() if dry_run else contextlib.nullcontext()
    try:
        with side_effects, transaction.atomic():
            policy = document.get(engine.POLICY_SECTION)
            imported = catalog_services.import_offering_document(
                import_data={
                    key: value
                    for key, value in document.items()
                    if key != engine.POLICY_SECTION
                },
                params={"customer": customer, "category": category},
                actor=actor,
            )
            warnings = imported.warnings
            offering = imported.offering
            # The type stubs cannot resolve the lazy "OfferingTemplate" reference.
            cast(Any, offering).template = template
            offering.template_version = template.version
            offering.template_parameters = parameters
            offering.save(
                update_fields=[
                    "template",
                    "template_version",
                    "template_parameters",
                ]
            )
            if policy is not None:
                warnings = [*warnings, *_create_policy(offering, policy, actor)]
            offering_uuid = offering.uuid
            if dry_run:
                raise _DryRunRollback
    except _DryRunRollback:
        offering_uuid = None
    return TemplateOffering(offering_uuid=offering_uuid, warnings=warnings)


def _create_policy(offering, policy: dict[str, Any], actor) -> list[str]:
    try:
        return marketplace_hooks.create_template_policy(
            offering, policy, actor.user, actor.request
        )
    except LookupError as e:
        raise serializers.ValidationError({engine.POLICY_SECTION: [str(e)]})
    except serializers.ValidationError as e:
        raise serializers.ValidationError({engine.POLICY_SECTION: e.detail})
