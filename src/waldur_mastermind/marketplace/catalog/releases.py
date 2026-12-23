"""Releases of an offering, and the rules for ordering one and changing it.

A provider may publish releases of what an offering delivers
(``catalog.models.OfferingRelease``), each with a SemVer 2.0.0 version and a
changelog. A release travels under the name ``release_version``, which only
the offering's release option may take (``release_option``):

- a create order names the release it asks for in
  ``attributes["release_version"]``, which the order form fills from the
  release option, an order option of the ``release`` type placed among the
  offering's other options; the new resource starts with it in its
  options, so ``Resource.options["release_version"]`` is the release it runs;
- a release change is an ordinary option change: an update order with
  ``old_options`` and ``new_options`` that hold only ``release_version``
  (``release_change_attributes``). Completing it merges ``new_options`` into
  the resource's options, as for any option change, and so records the
  target. It is placed only through ``switch_release``, which checks the
  rules below; ``update_options`` refuses to change the release
  (``check_options_keep_release``).

Releases are off unless the offering's ``plugin_options`` turn them on
(``releases_enabled``). The same plugin options decide which release may
replace which; the release option's label names a release, and its required
flag makes an order name one (``ReleaseSettings``).

Versions are ordered by SemVer precedence: ``1.0.0-alpha.1 < 1.0.0-beta.1 <
1.0.0-rc.1 < 1.0.0-rc.2 < 1.0.0``. A leading ``v`` and build metadata
(``+...``) are allowed and do not take part in the order.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_core.core.exceptions import IncorrectStateException
from waldur_mastermind.common.serializers import RELEASE_FIELD_TYPE
from waldur_mastermind.marketplace import plugins
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import offering_resources
from waldur_mastermind.marketplace.catalog.plugin_options import ReleasePluginOptions
from waldur_mastermind.marketplace.enums import (
    RELEASE_STABILITY_ORDER,
    ReleaseStabilities,
    ReleaseUpgradePolicies,
)

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise


# semver.org's pattern, with an optional leading "v".
_IDENTIFIER = r"(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)"
SEMVER_PATTERN = re.compile(
    r"^v?(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    rf"(?:-(?P<prerelease>{_IDENTIFIER}(?:\.{_IDENTIFIER})*))?"
    r"(?:\+(?P<build>[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$"
)

STABILITY_ALPHA = ReleaseStabilities.ALPHA
STABILITY_STABLE = ReleaseStabilities.STABLE
# Least stable first.
STABILITIES = RELEASE_STABILITY_ORDER
STABILITY_CHOICES = ReleaseStabilities.choices
_STABILITY_MARKER = re.compile(r"^(alpha|beta|rc)\d*$", re.IGNORECASE)

UPGRADE_NONE = ReleaseUpgradePolicies.NONE
UPGRADE_PATCH = ReleaseUpgradePolicies.PATCH
UPGRADE_MINOR = ReleaseUpgradePolicies.MINOR
UPGRADE_ANY = ReleaseUpgradePolicies.ANY
UPGRADE_POLICY_CHOICES = ReleaseUpgradePolicies.choices

RELEASE_ATTRIBUTE = "release_version"
RESERVED_ATTRIBUTES = (RELEASE_ATTRIBUTE,)


def release_of(values: dict[str, Any] | None) -> str:
    """The release that order attributes or resource options name, empty for
    none."""
    return str((values or {}).get(RELEASE_ATTRIBUTE) or "")


def without_release(values: dict[str, Any] | None) -> dict[str, Any]:
    """``values`` without the release."""
    return {
        key: value for key, value in (values or {}).items() if key != RELEASE_ATTRIBUTE
    }


def is_release_change(attributes: dict[str, Any] | None) -> bool:
    """Whether update order ``attributes`` move the resource to another
    release. An option change that repeats the release it runs is not one."""
    attributes = attributes or {}
    target = release_of(attributes.get("new_options"))
    return bool(target) and target != release_of(attributes.get("old_options"))


def release_change_attributes(current: str, target: str) -> dict[str, Any]:
    """The attributes of the option change that moves a resource running
    ``current`` (empty for none) to ``target``."""
    return {
        "old_options": {RELEASE_ATTRIBUTE: current},
        "new_options": {RELEASE_ATTRIBUTE: target},
    }


def with_ordered_release(
    options: dict[str, Any] | None, attributes: dict[str, Any] | None
) -> dict[str, Any] | None:
    """A new resource's ``options`` with the release its order asks for."""
    release = release_of(attributes)
    if not release:
        return options
    return {**(options or {}), RELEASE_ATTRIBUTE: release}


def check_options_keep_release(
    current: dict[str, Any] | None, submitted: dict[str, Any]
) -> dict[str, Any]:
    """``submitted`` option values without the release, refused when they
    change it: only ``switch_release`` moves a resource to another release,
    under the offering's rules. Values that repeat the current release, as a
    client sending the whole option set does, pass."""
    if RELEASE_ATTRIBUTE not in submitted:
        return submitted
    if release_of(submitted) != release_of(current):
        raise serializers.ValidationError(
            {
                RELEASE_ATTRIBUTE: _(
                    "The release is changed with switch_release, not with "
                    "the other options."
                )
            }
        )
    return {key: value for key, value in submitted.items() if key != RELEASE_ATTRIBUTE}


@dataclasses.dataclass(frozen=True)
class Version:
    """A parsed SemVer version. Compare versions with ``key``."""

    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...]

    @property
    def key(self) -> tuple:
        # A version without a pre-release ranks above every pre-release of it.
        # Pre-release identifiers compare one by one: numbers numerically and
        # below text, and a longer list above a shorter one it starts with.
        identifiers = tuple(
            (0, int(part), "") if part.isdigit() else (1, 0, part)
            for part in self.prerelease
        )
        return (
            self.major,
            self.minor,
            self.patch,
            0 if self.prerelease else 1,
            identifiers,
        )

    @property
    def stability(self) -> str:
        """``stable`` without a pre-release; otherwise what its first
        identifier says (``rc``, ``beta``, ``alpha``), and ``alpha`` when it
        says none of these."""
        if not self.prerelease:
            return STABILITY_STABLE
        match = _STABILITY_MARKER.match(self.prerelease[0])
        return match.group(1).lower() if match else STABILITY_ALPHA


def parse(version: str) -> Version:
    """The parsed ``version``; ValueError when it is not SemVer 2.0.0."""
    match = SEMVER_PATTERN.match(version or "")
    if not match:
        raise ValueError(version)
    prerelease = match.group("prerelease")
    return Version(
        major=int(match.group("major")),
        minor=int(match.group("minor")),
        patch=int(match.group("patch")),
        prerelease=tuple(prerelease.split(".")) if prerelease else (),
    )


def validate_version(version: str) -> Version:
    try:
        return parse(version)
    except ValueError:
        raise serializers.ValidationError(
            _("Enter a SemVer 2.0.0 version, such as 1.2.0, v1.2.0 or v1.2.0-rc.1.")
        )


def sort_key(version: str) -> tuple:
    """Sort key of ``version``; versions that do not parse sort first."""
    try:
        return (1, parse(version).key)
    except ValueError:
        return (0, ())


def stability_rank(stability: str) -> int:
    return STABILITIES.index(stability)


def release_option(offering: catalog_models.Offering) -> dict[str, Any] | None:
    """The order option that picks the release, if the offering has one: the
    option of the release type, which only ``release_version`` can name."""
    options = (offering.options or {}).get("options") or {}
    option = options.get(RELEASE_ATTRIBUTE)
    if isinstance(option, dict) and option.get("type") == RELEASE_FIELD_TYPE:
        return option
    return None


@dataclasses.dataclass(frozen=True)
class ReleaseSettings:
    """The release rules of an offering, from its plugin options."""

    enabled: bool = False
    label: str = ""
    required: bool = False
    upgrade_policy: str = UPGRADE_ANY
    allow_downgrade: bool = False
    minimum_stability: str = STABILITY_STABLE

    @classmethod
    def of(cls, offering: catalog_models.Offering) -> ReleaseSettings:
        """The rules in the offering's plugin options. What the release is
        called, and whether an order must name one, are the label and the
        required flag of its release option (``release_option``)."""
        options = ReleasePluginOptions.of(offering)
        picker = release_option(offering) or {}
        return cls(
            enabled=options.releases_enabled,
            label=str(picker.get("label") or ""),
            required=bool(picker.get("required")),
            upgrade_policy=options.release_upgrade_policy,
            allow_downgrade=options.release_allow_downgrade,
            minimum_stability=options.release_minimum_stability,
        )

    def is_stable_enough(self, version: Version) -> bool:
        return stability_rank(version.stability) >= stability_rank(
            self.minimum_stability
        )


def is_offered(release: catalog_models.OfferingRelease, settings: ReleaseSettings):
    """Whether ``release`` may be ordered, or moved to."""
    return release.is_available and settings.is_stable_enough(parse(release.version))


def find(
    releases: Iterable[catalog_models.OfferingRelease], version: str
) -> catalog_models.OfferingRelease | None:
    """The release published as exactly ``version``: ``1.0.0`` does not name
    a release published as ``v1.0.0``, nor does ``v1.0.0+build.5``."""
    for release in releases:
        if release.version == version:
            return release
    return None


def find_same_precedence(
    releases: Iterable[catalog_models.OfferingRelease], version: str
) -> catalog_models.OfferingRelease | None:
    """A release equal to ``version`` by SemVer precedence, such as ``v1.0.0``
    for ``1.0.0+build.5``. An offering publishes one release per precedence,
    so that each exact version stands for a different release."""
    try:
        wanted = parse(version).key
    except ValueError:
        return None
    for release in releases:
        if parse(release.version).key == wanted:
            return release
    return None


def ordered(
    releases: Iterable[catalog_models.OfferingRelease], newest_first: bool = True
) -> list[catalog_models.OfferingRelease]:
    return sorted(
        releases, key=lambda release: sort_key(release.version), reverse=newest_first
    )


def integration_refusal(
    offering: catalog_models.Offering,
) -> StrOrPromise | None:
    """Why the integration behind ``offering`` supports no releases at all, or
    None (``PluginSpec.supports_releases``)."""
    return plugins.manager.get_release_refusal(offering)


def integration_change_refusal(
    offering: catalog_models.Offering,
) -> StrOrPromise | None:
    """Why the integration behind ``offering`` cannot move a resource to
    another release, or None. A site agent that does not report support for
    release changes would mark them done without making them
    (``PluginSpec.release_change_refusal``)."""
    return plugins.manager.get_release_change_refusal(offering)


def check_new_order_release(
    offering: catalog_models.Offering, version: str | None
) -> str:
    """The release a new resource of ``offering`` is ordered with, exactly as
    the offering published it; empty when it is ordered without one.

    Raises ValidationError when the offering takes no releases and one is
    given, when the release is unknown, deprecated or less stable than the
    offering allows, or when the offering requires one and none is given.
    """
    settings = ReleaseSettings.of(offering)
    if not settings.enabled:
        if version:
            raise serializers.ValidationError(
                {"release_version": _("This offering has no releases.")}
            )
        return ""
    if version or settings.required:
        unsupported = integration_refusal(offering)
        if unsupported:
            raise serializers.ValidationError({"release_version": unsupported})
    if not version:
        if settings.required:
            raise serializers.ValidationError(
                {"release_version": _("Choose a release.")}
            )
        return ""
    release = find(offering.releases.all(), version)
    if release is None:
        raise serializers.ValidationError(
            {"release_version": _("This offering has no release %s.") % version}
        )
    if not is_offered(release, settings):
        raise serializers.ValidationError(
            {"release_version": _("Release %s cannot be ordered.") % release.version}
        )
    return release.version


def with_new_order_release(
    offering: catalog_models.Offering, attributes: dict[str, Any]
) -> dict[str, Any]:
    """``attributes`` of a create order with the release checked
    (``check_new_order_release``); left out when the order names none."""
    attributes = dict(attributes)
    version = check_new_order_release(offering, release_of(attributes))
    if version:
        attributes[RELEASE_ATTRIBUTE] = version
    else:
        attributes.pop(RELEASE_ATTRIBUTE, None)
    return attributes


def with_edited_order_release(
    offering: catalog_models.Offering,
    stored: dict[str, Any] | None,
    submitted: dict[str, Any],
) -> dict[str, Any]:
    """``submitted`` attributes of a pending create order, with its release
    checked as at placement when the edit changes it. An edit that leaves the
    release out keeps the one ordered; one that repeats it is not checked
    again, so a release deprecated since does not block an unrelated edit."""
    submitted = dict(submitted)
    ordered = release_of(stored)
    if RELEASE_ATTRIBUTE not in submitted:
        if ordered:
            submitted[RELEASE_ATTRIBUTE] = ordered
        return submitted
    if release_of(submitted) == ordered:
        return submitted
    return with_new_order_release(offering, submitted)


def lock_release(offering: catalog_models.Offering, version: str) -> None:
    """Lock ``offering``'s release ``version`` until the caller's transaction
    ends, so that ``delete_release`` waits for an order naming it to be saved
    and then sees it. Raises ValidationError when it is gone meanwhile."""
    if not version:
        return
    locked = (
        catalog_models.OfferingRelease.objects.select_for_update()
        .filter(offering=offering, version=version)
        .first()
    )
    if locked is None:
        raise serializers.ValidationError(
            {"release_version": _("This offering has no release %s.") % version}
        )


def refusal(
    settings: ReleaseSettings,
    current: str,
    release: catalog_models.OfferingRelease,
) -> str | None:
    """Why a resource that runs ``current`` (empty for none) cannot move to
    ``release``; None when it can."""
    if settings.upgrade_policy == UPGRADE_NONE:
        return str(_("This offering does not allow changing the release."))
    if not release.is_available:
        return str(_("Release %s is deprecated.") % release.version)
    target = parse(release.version)
    if not settings.is_stable_enough(target):
        return str(
            _("Release %(version)s is less stable than the offering allows (%(min)s).")
            % {"version": release.version, "min": settings.minimum_stability}
        )
    if not current:
        return None
    try:
        source = parse(current)
    except ValueError:
        # A version the resource holds that no longer parses cannot be
        # compared; it may move to any release the offering offers.
        return None
    if target.key == source.key:
        return str(_("The resource already runs release %s.") % release.version)
    if target.key < source.key and not settings.allow_downgrade:
        return str(_("This offering does not allow moving to an earlier release."))
    if settings.upgrade_policy == UPGRADE_PATCH and (
        (target.major, target.minor) != (source.major, source.minor)
    ):
        return str(
            _("This offering allows moving within %(major)s.%(minor)s only.")
            % {"major": source.major, "minor": source.minor}
        )
    if settings.upgrade_policy == UPGRADE_MINOR and target.major != source.major:
        return str(
            _("This offering allows moving within major version %s only.")
            % source.major
        )
    if target.key > source.key and release.min_upgrade_from:
        try:
            minimum = parse(release.min_upgrade_from)
        except ValueError:
            minimum = None
        if minimum is not None and source.key < minimum.key:
            return str(
                _("Release %(version)s can only be reached from %(min)s or later.")
                % {"version": release.version, "min": release.min_upgrade_from}
            )
    return None


def targets(
    offering: catalog_models.Offering,
    current: str,
    releases: Iterable[catalog_models.OfferingRelease] | None = None,
) -> list[catalog_models.OfferingRelease]:
    """The releases a resource of ``offering`` running ``current`` may move
    to, newest first. ``releases`` spares the query when the caller has
    already read the offering's releases."""
    settings = ReleaseSettings.of(offering)
    if not settings.enabled:
        return []
    if releases is None:
        releases = offering.releases.all()
    return [
        release
        for release in ordered(releases)
        if refusal(settings, current, release) is None
    ]


def releases_between(
    releases: Iterable[catalog_models.OfferingRelease],
    current: str,
    target: catalog_models.OfferingRelease,
) -> list[catalog_models.OfferingRelease]:
    """What moving from ``current`` to ``target`` brings in, oldest first: the
    releases after ``current`` up to and including ``target``. Only ``target``
    when moving to an earlier release or from none."""
    target_key = parse(target.version).key
    try:
        current_key = parse(current).key if current else None
    except ValueError:
        current_key = None
    if current_key is None or target_key < current_key:
        return [target]
    return [
        release
        for release in ordered(releases, newest_first=False)
        if current_key < parse(release.version).key <= target_key
    ]


def delete_release(release: catalog_models.OfferingRelease) -> None:
    """Delete ``release`` unless a resource runs it or an unfinished order asks
    for it. Holds the release's lock, which an order naming it takes before it
    is saved (``lock_release``), so the check sees every such order."""
    with transaction.atomic():
        offering = catalog_models.Offering.objects.select_for_update().get(
            pk=release.offering_id
        )
        if (
            catalog_models.OfferingRelease.objects.select_for_update()
            .filter(pk=release.pk)
            .first()
            is None
        ):
            return
        if offering_resources.get().release_in_use(offering, release.version):
            raise IncorrectStateException(
                _(
                    "Release %s is in use by a resource or an order. "
                    "Deprecate it instead."
                )
                % release.version
            )
        release.delete()
