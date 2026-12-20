"""A deployment's offering catalog: offerings declared in a file and loaded
on every deployment (``load_offerings``), and its reverse (``export_offerings``).

An entry of the file pins an offering by UUID and holds the document
``catalog.exporting.export_offering_document`` writes::

    - uuid: 5f1c0000000000000000000000000001
      provider: {slug: hpc-centre, name: HPC Centre}
      category: HPC
      state: active
      manage: [components, plans, plugin_options]
      document: {offering: {...}, components: [...], plans: [...]}

The provider and the category may be pinned by uuid instead, and are then
created when absent (``provider: {uuid, name, service_provider_uuid}``,
``category: {uuid, title}``), so that a catalog loads on an empty database
and a site agent can name the service provider. A document may also hold the
offering's SLURM periodic usage policy, in the section offering templates use
(``slurm_periodic_usage_policy``).

Each entry is written through ``import_offering_document`` as a system actor,
in its own transaction: a bad entry is reported and rolled back, the others
load. Every offering written is recorded (``catalog.models.LoadedOffering``)
with a digest of its entry, so an unchanged entry is not written again and an
offering the file stops listing, or lists with ``state: absent``, is known to
be removed. What happens to a removed offering is the caller's ``prune``:
nothing but a report, archiving, or deleting one no resource ever used.
Resources are never terminated here.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from collections.abc import Iterable
from typing import Any
from uuid import UUID

import yaml
from django.db import transaction
from django.utils.translation import gettext as _
from rest_framework import serializers

from waldur_core.core.models import User
from waldur_core.core.utils import is_uuid_like
from waldur_core.core.yaml_utils import load_yaml
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import hooks as marketplace_hooks
from waldur_mastermind.marketplace.catalog import (
    exporting,
    offering_checks,
    offering_resources,
)
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog.services._common import OfferingActor
from waldur_mastermind.marketplace.catalog.services.configuration import (
    update_offering_category,
)
from waldur_mastermind.marketplace.catalog.services.importing import (
    import_offering_document,
)
from waldur_mastermind.marketplace.catalog.services.offerings import (
    OfferingStateAction,
    change_offering_state,
    delete_offering,
)
from waldur_mastermind.marketplace.enums import OfferingStates

PRUNE_NONE = "none"
PRUNE_ARCHIVE = "archive"
PRUNE_DELETE = "delete"
PRUNE_MODES = (PRUNE_NONE, PRUNE_ARCHIVE, PRUNE_DELETE)

ABSENT = "absent"

# The offering's SLURM periodic usage policy, as offering templates hold it
# (``offering_templates.POLICY_SECTION``). Written whenever the document
# holds it, whatever ``manage`` names.
POLICY_SECTION = "slurm_periodic_usage_policy"

# The states an entry may ask for, by the name the file uses.
STATES = {
    "draft": OfferingStates.DRAFT,
    "active": OfferingStates.ACTIVE,
    "paused": OfferingStates.PAUSED,
    "unavailable": OfferingStates.UNAVAILABLE,
    "archived": OfferingStates.ARCHIVED,
}
STATE_NAMES = {value: name for name, value in STATES.items()}

# The sections an entry's ``manage`` may name, and the import switch of each.
# Without ``manage`` every section the document holds is written.
SECTIONS = {
    "components": "import_components",
    "plans": "import_plans",
    "plugin_options": "import_plugin_options",
    "screenshots": "import_screenshots",
    "files": "import_files",
    "endpoints": "import_endpoints",
    "organization_groups": "import_organization_groups",
    "terms_of_service": "import_terms_of_service",
}


class EntryError(ValueError):
    """An entry of the catalog that cannot be loaded as written."""


class CatalogueFileError(ValueError):
    """A catalog file that cannot be read, so nothing of it is loaded."""


def read_offering_catalogue(path: str) -> list[Any]:
    """The entries of the catalog file at ``path``; an empty file has none."""
    try:
        with open(path, encoding="utf-8") as catalogue_file:
            entries = load_yaml(catalogue_file.read())
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
        raise CatalogueFileError(f"Cannot read {path}: {e}")
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise CatalogueFileError(f"{path} must hold a list of offerings.")
    return entries


def catalogue_source(path: str) -> str:
    """The name a file's offerings are recorded under unless told otherwise:
    its file name, as ``initdb`` loads it."""
    return os.path.basename(path)


@dataclasses.dataclass
class CatalogueReport:
    """What a load did, by offering: ``"<name> (<uuid>)"`` strings."""

    created: list[str] = dataclasses.field(default_factory=list)
    updated: list[str] = dataclasses.field(default_factory=list)
    unchanged: list[str] = dataclasses.field(default_factory=list)
    #: Removed from the file, left as they are (no prune).
    removed: list[str] = dataclasses.field(default_factory=list)
    archived: list[str] = dataclasses.field(default_factory=list)
    deleted: list[str] = dataclasses.field(default_factory=list)
    warnings: list[str] = dataclasses.field(default_factory=list)
    errors: list[str] = dataclasses.field(default_factory=list)

    def summary(self) -> str:
        return (
            f"{len(self.created)} created, {len(self.updated)} updated, "
            f"{len(self.unchanged)} unchanged, {len(self.removed)} removed "
            f"from the file, {len(self.archived)} archived, "
            f"{len(self.deleted)} deleted, {len(self.errors)} errors."
        )


def entry_digest(entry: dict[str, Any]) -> str:
    """A digest of an entry as written, the same for the same entry."""
    text = json.dumps(entry, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _label(offering: catalog_models.Offering) -> str:
    return f"{offering.name} ({offering.uuid.hex})"


def _entry_uuid(entry) -> str | None:
    """The entry's offering UUID as 32 hex digits, or None if it has none."""
    if not isinstance(entry, dict):
        return None
    value = entry.get("uuid")
    if not isinstance(value, str) or not is_uuid_like(value):
        return None
    # Every spelling UUID() takes (hyphens, braces, urn:uuid:) is the same
    # offering, so it must be the same key when removed offerings are found.
    return UUID(value).hex


def _state_actions(current: int, desired: int) -> list[OfferingStateAction]:
    """The state actions that take an offering from ``current`` to ``desired``."""
    if current == desired:
        return []
    if desired == OfferingStates.ARCHIVED:
        return ["archive"]
    if desired == OfferingStates.DRAFT:
        return ["draft"]
    actions: list[OfferingStateAction] = []
    if current != OfferingStates.ACTIVE:
        actions.append("activate")
    if desired == OfferingStates.PAUSED:
        actions.append("pause")
    elif desired == OfferingStates.UNAVAILABLE:
        actions.append("make_unavailable")
    return actions


def _uuid(value, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not is_uuid_like(value):
        raise EntryError(_("%s must be 32 hexadecimal digits.") % field)
    return UUID(value).hex


def _provider(value, warnings: list[str]) -> structure_models.Customer:
    """The provider organization of an entry.

    Pinned by ``uuid``, the organization is made a service provider, and is
    created with that uuid when the entry gives its name too. Named by
    ``slug``, it must already be one: a slug follows an organization's name,
    so anyone who can have an organization created could otherwise claim the
    file's offerings before the first load. Without a match the organization
    is created, as a service provider, when the entry gives its name too. A
    service provider the load creates gets ``service_provider_uuid``.
    """
    if isinstance(value, str):
        value = {"slug": value}
    if not isinstance(value, dict):
        raise EntryError(_("provider: give the organization's slug or uuid."))
    service_provider_uuid = _uuid(
        value.get("service_provider_uuid"), "provider: service_provider_uuid"
    )
    name = value.get("name")
    customer_uuid = _uuid(value.get("uuid"), "provider: uuid")
    if customer_uuid is not None:
        customer = structure_models.Customer.objects.filter(uuid=customer_uuid).first()
        if customer is None:
            if not isinstance(name, str) or not name:
                raise EntryError(
                    _(
                        "provider: no organization has the uuid %s; give its "
                        "name to create it."
                    )
                    % customer_uuid
                )
            customer = _create_customer(customer_uuid, name, value.get("slug"))
        _service_provider(customer, service_provider_uuid, warnings)
        return customer
    if not isinstance(value.get("slug"), str):
        raise EntryError(_("provider: give the organization's slug or uuid."))
    slug = value["slug"]
    customers = list(structure_models.Customer.objects.filter(slug=slug)[:2])
    if len(customers) > 1:
        raise EntryError(_("provider: several organizations have the slug %s.") % slug)
    if customers:
        customer = customers[0]
        if not catalog_models.ServiceProvider.objects.filter(
            customer=customer
        ).exists():
            raise EntryError(
                _(
                    "provider: organization %(slug)s is not a service provider. "
                    "Make it one, or pin it by uuid, to load offerings for it."
                )
                % {"slug": slug}
            )
        _service_provider(customer, service_provider_uuid, warnings)
        return customer
    if not isinstance(name, str) or not name:
        raise EntryError(
            _("provider: no organization has the slug %s; give its name to create it.")
            % slug
        )
    customer = structure_models.Customer.objects.create(name=name, slug=slug)
    _service_provider(customer, service_provider_uuid, warnings)
    return customer


def _create_customer(customer_uuid: str, name: str, slug) -> structure_models.Customer:
    if slug is not None and (not isinstance(slug, str) or not slug):
        raise EntryError(_("provider: slug must be text."))
    if slug and structure_models.Customer.objects.filter(slug=slug).exists():
        raise EntryError(_("provider: another organization has the slug %s.") % slug)
    # Without a slug, one is made from the name.
    return structure_models.Customer.objects.create(
        uuid=customer_uuid, name=name, slug=slug or ""
    )


def _service_provider(customer, service_provider_uuid, warnings) -> None:
    """Make ``customer`` a service provider, with ``service_provider_uuid``
    when it is not one yet. An existing one keeps its uuid: agents and API
    clients may already name it."""
    existing = catalog_models.ServiceProvider.objects.filter(customer=customer).first()
    if existing is not None:
        if service_provider_uuid and existing.uuid.hex != service_provider_uuid:
            warnings.append(
                _(
                    "provider: organization %(customer)s is already the service "
                    "provider %(existing)s, not %(given)s; it keeps its uuid."
                )
                % {
                    "customer": customer.uuid.hex,
                    "existing": existing.uuid.hex,
                    "given": service_provider_uuid,
                }
            )
        return
    if service_provider_uuid is None:
        catalog_models.ServiceProvider.objects.create(customer=customer)
        return
    if catalog_models.ServiceProvider.objects.filter(
        uuid=service_provider_uuid
    ).exists():
        raise EntryError(
            _(
                "provider: service_provider_uuid %s is another organization's "
                "service provider."
            )
            % service_provider_uuid
        )
    catalog_models.ServiceProvider.objects.create(
        customer=customer, uuid=service_provider_uuid
    )


def _category(value) -> catalog_models.Category | None:
    """The category of an entry: by title, which must name one category, or
    pinned by uuid, and created with its title when absent."""
    if value is None:
        return None
    if isinstance(value, dict):
        return _pinned_category(value)
    if not isinstance(value, str):
        raise EntryError(_("category: give the category's title, or its uuid."))
    categories = list(catalog_models.Category.objects.filter(title=value)[:2])
    if not categories:
        raise EntryError(_("category: no category is titled %s.") % value)
    if len(categories) > 1:
        raise EntryError(
            _(
                "category: several categories are titled %s; pin it by uuid "
                "instead ({uuid, title})."
            )
            % value
        )
    return categories[0]


def _pinned_category(value: dict) -> catalog_models.Category:
    category_uuid = _uuid(value.get("uuid"), "category: uuid")
    if category_uuid is None:
        raise EntryError(_("category: give the category's uuid, or its title."))
    category = catalog_models.Category.objects.filter(uuid=category_uuid).first()
    if category is not None:
        # Used as it is: what the portal made of it is its own.
        return category
    title = value.get("title")
    description = value.get("description") or ""
    if not isinstance(title, str) or not title:
        raise EntryError(
            _("category: no category has the uuid %s; give its title to create it.")
            % category_uuid
        )
    if not isinstance(description, str):
        raise EntryError(_("category: description must be text."))
    return catalog_models.Category.objects.create(
        uuid=category_uuid, title=title, description=description
    )


def _import_params(entry, customer, category, offering_uuid) -> dict[str, Any]:
    params: dict[str, Any] = {
        "customer": customer,
        "category": category,
        "offering_uuid": offering_uuid,
        "overwrite_existing": True,
        "keep_state": True,
        # Secrets are never read from the file.
        "import_secret_options": False,
    }
    manage = entry.get("manage")
    if manage is None:
        params.update({switch: True for switch in SECTIONS.values()})
        return params
    if not isinstance(manage, list) or not all(
        isinstance(section, str) for section in manage
    ):
        raise EntryError(_("manage: give a list of sections."))
    unknown = sorted(set(manage) - set(SECTIONS))
    if unknown:
        raise EntryError(
            _("manage: unknown sections %(unknown)s; known are %(known)s.")
            % {"unknown": ", ".join(unknown), "known": ", ".join(SECTIONS)}
        )
    params.update({switch: section in manage for section, switch in SECTIONS.items()})
    return params


def _document(entry, warnings, label) -> dict[str, Any]:
    document = entry.get("document")
    if not isinstance(document, dict) or not isinstance(document.get("offering"), dict):
        raise EntryError(_("document: give the offering's export document."))
    document = dict(document)
    if document.pop("secret_options", None) is not None:
        warnings.append(
            _("%s: secret options are never loaded from the catalog file.") % label
        )
    offering_checks.check_import_size(document)
    return document


def _load_entry(entry, offering_uuid, source, user, force, report) -> None:
    """Write one entry: the offering, its state and its record."""
    label = f"entry {offering_uuid}"
    state = entry.get("state")
    if state is not None and state not in STATES:
        raise EntryError(
            _("state: give one of %s, or absent.") % ", ".join([*STATES, ABSENT])
        )
    digest = entry_digest(entry)
    existing = (
        catalog_models.Offering.objects.filter(uuid=offering_uuid)
        .select_related("loaded_from")
        .first()
    )
    record = getattr(existing, "loaded_from", None) if existing else None
    if record and record.source != source:
        raise EntryError(
            _("the offering is loaded from another catalog file, %s.") % record.source
        )
    if existing and existing.state == OfferingStates.ARCHIVED:
        _keep_archived(existing, state, source, digest, report)
        return
    if existing and record and record.digest == digest and not force:
        report.unchanged.append(_label(existing))
        return

    customer = _provider(entry.get("provider"), report.warnings)
    category = _category(entry.get("category"))
    if existing is None and category is None:
        raise EntryError(_("category: a new offering needs one."))
    document = _document(entry, report.warnings, label)
    policy = document.pop(POLICY_SECTION, None)
    if policy is not None and not isinstance(policy, dict):
        raise EntryError(_("%s: give the policy's settings.") % POLICY_SECTION)
    actor = OfferingActor.system(user)
    imported = import_offering_document(
        import_data=document,
        params=_import_params(
            entry,
            customer,
            # An existing offering stays where it is when the entry names no
            # category; the import would otherwise go looking for one.
            category or existing.category,
            offering_uuid,
        ),
        actor=actor,
    )
    offering = imported.offering
    report.warnings.extend(f"{_label(offering)}: {w}" for w in imported.warnings)
    if category and not imported.created and offering.category != category:
        offering = update_offering_category(offering=offering, category=category)
    if policy is not None:
        _put_policy(offering, policy, user)
    if state is not None:
        for action in _state_actions(offering.state, STATES[state]):
            offering = change_offering_state(
                offering=offering, action=action, actor=user
            )
    catalog_models.LoadedOffering.objects.update_or_create(
        offering=offering, defaults={"source": source, "digest": digest}
    )
    (report.created if imported.created else report.updated).append(_label(offering))


def _put_policy(offering, section: dict, user) -> None:
    """Give the offering the policy its document holds: checked against the
    components it has once imported, and created or updated as the system."""
    components = [
        {
            "type": component.type,
            "billing_type": component.billing_type,
            "limit_period": component.limit_period,
        }
        for component in offering.components.all()
    ]
    try:
        checked = marketplace_hooks.check_template_policy(section, components)
        marketplace_hooks.put_template_policy(offering, checked, user)
    except LookupError as e:
        raise EntryError(f"{POLICY_SECTION}: {e}")
    except serializers.ValidationError as e:
        raise serializers.ValidationError({POLICY_SECTION: e.detail})


def _keep_archived(offering, state, source, digest, report) -> None:
    """An archived offering is not loaded: it is not edited, as the offering
    API does not edit one, and it is not brought back, since a merge archives
    the offerings it merged and those must stay archived. Someone moves it
    to draft to have the file load it again."""
    if state != "archived":
        report.warnings.append(
            _(
                "%s is archived, so it is left as it is. Move it to draft to "
                "load it from the file again, or list it as archived."
            )
            % _label(offering)
        )
        return
    catalog_models.LoadedOffering.objects.update_or_create(
        offering=offering, defaults={"source": source, "digest": digest}
    )
    report.unchanged.append(_label(offering))


def _remove(record, prune, user, report) -> None:
    offering = record.offering
    label = _label(offering)
    if prune == PRUNE_NONE:
        report.removed.append(label)
        return
    if prune == PRUNE_DELETE and not offering_resources.get().offering_has_resources(
        offering
    ):
        # No resource ever used it, so nothing is billed or recorded against it.
        try:
            with transaction.atomic():
                delete_offering(offering=offering, actor=user, as_staff=True)
        # What refuses the deletion (a call requesting the offering, say) may
        # still let it be archived, which stops its orders all the same.
        except Exception as e:  # noqa: BLE001
            report.warnings.append(
                _("%(label)s was archived, not deleted: %(error)s")
                % {"label": label, "error": _error_text(e)}
            )
        else:
            report.deleted.append(label)
            return
    if offering.state != OfferingStates.ARCHIVED:
        change_offering_state(offering=offering, action="archive", actor=user)
    # Archived, it is no longer the file's: a later file may list it again.
    record.delete()
    report.archived.append(label)


def load_offering_catalogue(
    entries: list[Any],
    *,
    source: str,
    user: User | None = None,
    prune: str = PRUNE_NONE,
    allow_empty: bool = False,
    force: bool = False,
) -> CatalogueReport:
    """Load a catalog file's ``entries``, recorded under ``source``.

    ``user``, when given, is named on the revisions and changes the load
    makes. ``force`` writes unchanged entries again. ``prune`` is what
    becomes of an offering recorded for ``source`` that ``entries`` no longer
    list, or list as absent: reported only (``none``), archived, or deleted
    when no resource ever used it and archived otherwise (``delete``). An
    empty catalog prunes nothing unless ``allow_empty``; one with an entry
    whose UUID cannot be read prunes nothing at all, since that entry may be
    an offering the file still means to list.
    """
    if prune not in PRUNE_MODES:
        raise ValueError(f"Unknown prune mode: {prune}")
    report = CatalogueReport()
    listed: set[str] = set()
    absent: set[str] = set()
    unreadable = False

    for index, entry in enumerate(entries):
        offering_uuid = _entry_uuid(entry)
        if offering_uuid is None:
            unreadable = True
            report.errors.append(
                _("entry %d: give the offering's uuid, 32 hexadecimal digits.")
                % (index + 1)
            )
            continue
        if offering_uuid in listed or offering_uuid in absent:
            report.errors.append(
                _("entry %(index)d: offering %(uuid)s is listed twice.")
                % {"index": index + 1, "uuid": offering_uuid}
            )
            # Which entry the file means is unclear: keep the offering.
            absent.discard(offering_uuid)
            listed.add(offering_uuid)
            continue
        if entry.get("state") == ABSENT:
            absent.add(offering_uuid)
            continue
        listed.add(offering_uuid)
        try:
            with transaction.atomic():
                _load_entry(entry, offering_uuid, source, user, force, report)
        # One entry never stops the others from loading, as with roles.
        except Exception as e:  # noqa: BLE001
            report.errors.append(
                f"entry {index + 1} ({offering_uuid}): {_error_text(e)}"
            )

    records = catalog_models.LoadedOffering.objects.filter(
        source=source
    ).select_related("offering")
    removed = [r for r in records if r.offering.uuid.hex not in listed]
    for offering_uuid in sorted(absent):
        if not any(r.offering.uuid.hex == offering_uuid for r in removed):
            report.warnings.append(
                _(
                    "Offering %s is listed as absent but was not loaded from "
                    "this catalog file; it is left alone."
                )
                % offering_uuid
            )
    if not removed:
        return report
    if unreadable:
        report.warnings.append(
            _(
                "Nothing was removed: an entry without a readable uuid may be "
                "one of the offerings missing from the file."
            )
        )
        return report
    if not entries and not allow_empty:
        report.warnings.append(
            _(
                "Nothing was removed: the catalog file is empty. Load it "
                "with --allow-empty to remove every offering loaded from it."
            )
        )
        return report
    for record in removed:
        try:
            with transaction.atomic():
                _remove(record, prune, user, report)
        except Exception as e:  # noqa: BLE001
            report.errors.append(f"{_label(record.offering)}: {_error_text(e)}")
    return report


def _error_text(error: Exception) -> str:
    detail = getattr(error, "detail", None)
    if detail is not None:
        return json.dumps(detail, default=str, ensure_ascii=False)
    return str(error)


def export_offering_catalogue(
    offerings: Iterable[catalog_models.Offering], *, include_media: bool = False
) -> list[dict[str, Any]]:
    """The catalog entries of ``offerings``, as ``load_offering_catalogue``
    reads them. Secret options are left out; screenshots and files only with
    ``include_media``, since they are written into the file in full."""
    params = {
        "include_backend_id": True,
        "include_part_uuids": True,
        "include_secret_options": False,
        "include_screenshots": include_media,
        "include_files": include_media,
    }
    entries = []
    for offering in offerings:
        document = exporting.export_offering_document(offering, params, request=None)
        # The entry names the category and the state itself.
        document["offering"].pop("category_name", None)
        document["offering"].pop("state", None)
        policy = marketplace_hooks.template_policy(offering)
        if policy is not None:
            document[POLICY_SECTION] = policy
        category = offering.category
        entries.append(
            {
                "uuid": offering.uuid.hex,
                "provider": _exported_provider(offering.customer),
                "category": (
                    {"uuid": category.uuid.hex, "title": category.title}
                    if category
                    else None
                ),
                "state": STATE_NAMES[offering.state],
                "document": document,
            }
        )
    return entries


def _exported_provider(customer) -> dict[str, Any] | None:
    """The provider pinned by uuid, with what creates it on another
    database: its name and slug, and its service provider's uuid."""
    if customer is None:
        return None
    provider = {"uuid": customer.uuid.hex, "slug": customer.slug, "name": customer.name}
    service_provider = catalog_models.ServiceProvider.objects.filter(
        customer=customer
    ).first()
    if service_provider is not None:
        provider["service_provider_uuid"] = service_provider.uuid.hex
    return provider
