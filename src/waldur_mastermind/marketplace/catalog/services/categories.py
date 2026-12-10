"""Category form commands: the sections and attributes an offering of a category fills in."""

from __future__ import annotations

from collections.abc import Callable, Collection
from typing import Any

from django.db import IntegrityError, models, transaction
from django.utils.text import slugify

from waldur_mastermind.marketplace.attribute_types import OPTION_ATTRIBUTE_TYPES
from waldur_mastermind.marketplace.catalog import models as catalog_models

GENERATED_KEY_ATTEMPTS = 5


def make_unique_key(
    model: type[models.Model],
    base: str,
    fallback: str,
    taken: Collection[str] = (),
    **scope,
) -> str:
    """Build a key that is free in ``model`` within ``scope``.

    Section and attribute keys are primary keys shared by every category, so a
    key derived from a title alone collides as soon as two categories use the
    same section name; numbering the candidate keeps it readable.
    """
    base = slugify(base).replace("-", "_")[:240] or fallback
    key = base
    suffix = 2
    while key in taken or model._default_manager.filter(key=key, **scope).exists():
        key = f"{base}_{suffix}"
        suffix += 1
    return key


def _create_with_generated_key[Row: models.Model](
    model: type[Row], fields: dict[str, Any], make_key: Callable[[set[str]], str]
) -> Row:
    """Create a row whose key was not given, retrying on a key collision.

    The free key is looked up before the insert, so two requests generating
    the same key at once would otherwise end in an IntegrityError.
    """
    taken: set[str] = set()
    for attempt in range(GENERATED_KEY_ATTEMPTS):
        key = make_key(taken)
        try:
            with transaction.atomic():
                return model._default_manager.create(**fields, key=key)
        except IntegrityError:
            if attempt == GENERATED_KEY_ATTEMPTS - 1:
                raise
            taken.add(key)
    raise AssertionError("unreachable")


def create_section(*, fields: dict[str, Any]) -> catalog_models.Section:
    """Add a section to a category; without a ``key`` one is made from the
    category and section titles."""
    fields = dict(fields)
    if fields.get("key"):
        return catalog_models.Section.objects.create(**fields)
    fields.pop("key", None)
    category = fields["category"]
    return _create_with_generated_key(
        catalog_models.Section,
        fields,
        lambda taken: make_unique_key(
            catalog_models.Section,
            f"{category.title}_{fields['title']}",
            fallback=f"section_{category.uuid.hex[:8]}",
            taken=taken,
        ),
    )


def create_attribute(
    *, fields: dict[str, Any], options: list[dict[str, Any]] | None = None
) -> catalog_models.Attribute:
    """Add an attribute to a section, with its ``options``; without a ``key``
    one is made from the section key and the attribute title."""
    fields = dict(fields)
    with transaction.atomic():
        if fields.get("key"):
            attribute = catalog_models.Attribute.objects.create(**fields)
        else:
            fields.pop("key", None)
            section = fields["section"]
            attribute = _create_with_generated_key(
                catalog_models.Attribute,
                fields,
                lambda taken: make_unique_key(
                    catalog_models.Attribute,
                    f"{section.key}_{fields['title']}",
                    fallback=f"{section.key}_attribute",
                    taken=taken,
                ),
            )
        if options:
            _sync_options(attribute, options)
    return attribute


def update_attribute(
    *,
    attribute: catalog_models.Attribute,
    changes: dict[str, Any],
    options: list[dict[str, Any]] | None = None,
) -> catalog_models.Attribute:
    """Write ``changes`` onto ``attribute``; given ``options`` replace its
    options, matched by key. A type that takes no options drops them, so they
    cannot resurface if the type is switched back.

    The attribute is locked, so two option syncs cannot generate the same
    option key.
    """
    with transaction.atomic():
        attribute = catalog_models.Attribute.objects.select_for_update().get(
            pk=attribute.pk
        )
        for field, value in changes.items():
            setattr(attribute, field, value)
        attribute.save()
        if attribute.type not in OPTION_ATTRIBUTE_TYPES:
            attribute.options.all().delete()
        elif options is not None:
            _sync_options(attribute, options)
    return attribute


def _sync_options(
    attribute: catalog_models.Attribute, options: list[dict[str, Any]]
) -> None:
    existing = {option.key: option for option in attribute.options.all()}
    # Keys named in the request are reserved up front, so an option whose
    # key is generated cannot take one that a later item asks for.
    kept = {item["key"] for item in options if item.get("key")}
    for item in options:
        key = item.get("key")
        option = existing.get(key) if key else None
        if option:
            if option.title != item["title"]:
                option.title = item["title"]
                option.save(update_fields=["title"])
        else:
            key = key or make_unique_key(
                catalog_models.AttributeOption,
                item["title"],
                fallback="option",
                taken=kept,
                attribute=attribute,
            )
            catalog_models.AttributeOption.objects.create(
                attribute=attribute, key=key, title=item["title"]
            )
        kept.add(key)
    attribute.options.exclude(key__in=kept).delete()
