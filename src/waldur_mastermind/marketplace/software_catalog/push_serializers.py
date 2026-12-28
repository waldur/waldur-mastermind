"""Request and response serializers of the software catalog push and availability.

``push_catalog`` (staff, or ``SOFTWARE_CATALOG.PUSH`` on the named offering) takes
a whole catalog in the shape of the loader dataclasses
(``loaders.base``) and the offering action
``set_software_availability`` takes installation state per version; see
``push`` and ``availability`` for what they do with
it. Both are bounded by ``SOFTWARE_CATALOG_PUSH_MAX_ENTRIES`` before their
entries are validated one by one.
"""

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.software_catalog.enums import SoftwareCatalogTypes
from waldur_mastermind.marketplace.software_catalog.settings_groups import (
    SoftwareCatalogSettings,
)

from . import availability, push, tasks

# SoftwarePackage.homepage is a URLField with the default maximum length.
HOMEPAGE_MAX_LENGTH = 200


class SoftwareCatalogPushTargetSerializer(serializers.Serializer):
    """A target of a pushed version; mirrors ``loaders.base.TargetData``."""

    target_type = serializers.CharField(max_length=50)
    target_name = serializers.CharField(max_length=100)
    target_subtype = serializers.CharField(
        max_length=50, required=False, allow_blank=True, default=""
    )
    location = serializers.CharField(
        max_length=500, required=False, allow_blank=True, default=""
    )
    metadata = serializers.DictField(required=False, default=dict)
    gpu_architectures = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )


class SoftwareCatalogPushVersionSerializer(serializers.Serializer):
    """A pushed version; mirrors ``loaders.base.VersionData``."""

    version = serializers.CharField(max_length=100)
    module_version = serializers.CharField(
        max_length=150, required=False, allow_blank=True, default=""
    )
    release_date = serializers.DateField(required=False, allow_null=True, default=None)
    dependencies = serializers.ListField(
        child=serializers.JSONField(), required=False, default=list
    )
    metadata = serializers.DictField(required=False, default=dict)
    targets = SoftwareCatalogPushTargetSerializer(
        many=True, required=False, default=list
    )
    installed = serializers.BooleanField(
        required=False,
        default=True,
        help_text=_(
            "Whether the version is installed for the offering of the push. "
            "Recorded only when that offering's link tracks installation."
        ),
    )

    def validate_targets(self, targets):
        keys = [
            (target["target_type"], target["target_name"], target["target_subtype"])
            for target in targets
        ]
        if len(keys) != len(set(keys)):
            raise serializers.ValidationError(
                _("Targets must be unique by type, name and subtype.")
            )
        return targets


class SoftwareCatalogPushPackageSerializer(serializers.Serializer):
    """A pushed package; mirrors ``loaders.base.PackageData``."""

    name = serializers.CharField(max_length=200)
    description = serializers.CharField(required=False, allow_blank=True, default="")
    homepage = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text=_(
            "Package homepage. A value that is not a valid URL of at most 200 "
            "characters is dropped rather than rejecting the push."
        ),
    )
    categories = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    licenses = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    maintainers = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    is_extension = serializers.BooleanField(required=False, default=False)
    parent_software_names = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
        help_text=_("Names of the packages of this payload an extension belongs to."),
    )
    versions = SoftwareCatalogPushVersionSerializer(
        many=True, required=False, default=list
    )

    def validate_homepage(self, homepage):
        # One bad homepage in a catalog of thousands of packages should not
        # reject the push, so it is blanked instead.
        homepage = homepage.strip()
        if len(homepage) > HOMEPAGE_MAX_LENGTH:
            return ""
        try:
            URLValidator()(homepage)
        except DjangoValidationError:
            return ""
        return homepage

    def validate_versions(self, versions):
        # The loader keys versions by module_version, or by version without one.
        keys = [version["module_version"] or version["version"] for version in versions]
        if len(keys) != len(set(keys)):
            raise serializers.ValidationError(
                _(
                    "Versions must be unique by module_version, or by version without one."
                )
            )
        return versions

    def validate(self, attrs):
        if attrs["is_extension"] and not attrs["parent_software_names"]:
            raise serializers.ValidationError(
                {"parent_software_names": _("An extension needs a parent package.")}
            )
        return attrs


class SoftwareCatalogPushSerializer(serializers.Serializer):
    """Input of ``push_catalog``: a whole catalog, optionally for an offering."""

    name = serializers.CharField(max_length=100)
    version = serializers.CharField(max_length=50)
    catalog_type = serializers.ChoiceField(choices=SoftwareCatalogTypes.choices)
    description = serializers.CharField(required=False, allow_blank=True, default="")
    source_url = serializers.URLField(
        max_length=200, required=False, allow_blank=True, default=""
    )
    metadata = serializers.DictField(required=False, default=dict)
    packages = SoftwareCatalogPushPackageSerializer(many=True)
    sync = serializers.BooleanField(
        required=False,
        default=False,
        help_text=_(
            "Delete packages, versions and targets of the catalog that are absent "
            "from this payload."
        ),
    )
    offering_uuid = serializers.UUIDField(
        required=False,
        help_text=_(
            "Offering to link the catalog to, if it is not linked yet. Required "
            "unless the caller is staff. The catalog is looked up, or created, "
            "among those owned by the offering's organization; without an "
            "offering, among those with no owner."
        ),
    )
    tracks_installation = serializers.BooleanField(
        required=False,
        allow_null=True,
        default=None,
        help_text=_(
            "Whether the offering's link tracks installation. Applied when the "
            "push loads, together with the installed state of the pushed "
            "versions. Requires offering_uuid; unset leaves the link as it is. "
            "False also deletes the link's recorded installation state."
        ),
    )

    def to_internal_value(self, data):
        # Bound the payload before validating its entries one by one.
        packages = data.get("packages") if isinstance(data, dict) else None
        if isinstance(packages, list):
            limit = SoftwareCatalogSettings.load().push_max_entries
            if push.count_payload_entries(packages) > limit:
                raise serializers.ValidationError(
                    {
                        "packages": _(
                            "The catalog has more than %(limit)s packages, versions "
                            "and targets."
                        )
                        % {"limit": limit}
                    }
                )
        return super().to_internal_value(data)

    def validate_packages(self, packages):
        names = [package["name"] for package in packages]
        if len(names) != len(set(names)):
            raise serializers.ValidationError(_("Package names must be unique."))

        top_level = {
            package["name"] for package in packages if not package["is_extension"]
        }
        missing = sorted(
            {
                parent
                for package in packages
                if package["is_extension"]
                for parent in package["parent_software_names"]
                if parent not in top_level
            }
        )
        if missing:
            raise serializers.ValidationError(
                _("Parent packages are not top-level packages of the catalog: %s")
                % ", ".join(missing)
            )
        return packages

    def validate(self, attrs):
        reserved = {name.casefold() for name in tasks.NAME_TO_CATALOG_TYPE}
        if attrs["name"].casefold() in reserved:
            # Reserved for the upstream loaders, which look their catalog up
            # by name and version whatever its type. Refused in any case, so
            # a push cannot pass for an upstream catalog by its name.
            raise serializers.ValidationError({"name": push.UPSTREAM_CATALOG_MESSAGE})
        offering_uuid = attrs.pop("offering_uuid", None)
        if offering_uuid is None:
            if attrs["tracks_installation"] is not None:
                raise serializers.ValidationError(
                    {"tracks_installation": _("Requires offering_uuid.")}
                )
            return attrs
        try:
            attrs["offering"] = catalog_models.Offering.objects.get(uuid=offering_uuid)
        except catalog_models.Offering.DoesNotExist:
            raise serializers.ValidationError(
                {"offering_uuid": _("Offering not found.")}
            )
        return attrs


class SoftwareCatalogPushResponseSerializer(serializers.Serializer):
    catalog_uuid = serializers.UUIDField(help_text=_("UUID of the catalog"))
    offering_catalog_uuid = serializers.UUIDField(
        allow_null=True,
        help_text=_(
            "UUID of the link between the offering and the catalog, when the "
            "push names an offering"
        ),
    )


class SoftwareAvailabilityItemSerializer(serializers.Serializer):
    """A version named as {package, version} or as an Lmod {module} name."""

    package = serializers.CharField(required=False, max_length=200)
    version = serializers.CharField(required=False, max_length=150)
    module = serializers.CharField(
        required=False,
        max_length=400,
        help_text=_("Lmod module name, such as GROMACS/2024.1-foss-2023b"),
    )
    installed = serializers.BooleanField()

    def validate(self, attrs):
        by_module = "module" in attrs
        by_package = "package" in attrs or "version" in attrs
        if by_module == by_package:
            raise serializers.ValidationError(
                _("Name a version either by module or by package and version.")
            )
        if by_package and not ("package" in attrs and "version" in attrs):
            raise serializers.ValidationError(
                _("Both package and version are required.")
            )
        if by_module and not all(availability.split_module_name(attrs["module"])):
            raise serializers.ValidationError(
                {"module": _("Module name must have the form name/version.")}
            )
        return attrs


class SetSoftwareAvailabilitySerializer(serializers.Serializer):
    offering_catalog_uuid = serializers.UUIDField(
        help_text=_("UUID of the offering's catalog link")
    )
    sync = serializers.BooleanField(
        required=False,
        default=False,
        help_text=_("Mark versions of the catalog absent from items as not installed."),
    )
    tracks_installation = serializers.BooleanField(
        required=False,
        default=False,
        help_text=_(
            "Switch installation tracking on for the link, in the same "
            "transaction, before recording the items."
        ),
    )
    items = SoftwareAvailabilityItemSerializer(many=True)

    def to_internal_value(self, data):
        items = data.get("items") if isinstance(data, dict) else None
        limit = SoftwareCatalogSettings.load().push_max_entries
        if isinstance(items, list) and len(items) > limit:
            raise serializers.ValidationError(
                {"items": _("More than %(limit)s items.") % {"limit": limit}}
            )
        return super().to_internal_value(data)


class SoftwareAvailabilityResultSerializer(serializers.Serializer):
    installed = serializers.IntegerField(
        help_text=_("Number of versions marked installed")
    )
    not_installed = serializers.IntegerField(
        help_text=_("Number of versions marked not installed, including by sync")
    )
    unmatched = SoftwareAvailabilityItemSerializer(
        many=True,
        help_text=_("Items that name no version of the catalog"),
    )
