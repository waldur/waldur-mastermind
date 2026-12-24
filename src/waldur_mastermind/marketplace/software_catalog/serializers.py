import uuid as uuid_lib
from collections import defaultdict
from typing import TYPE_CHECKING, cast

from django.db.models import Count, Field, Prefetch
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from waldur_core.core import contributions
from waldur_mastermind.marketplace.shared.fields import LazyModelSlugRelatedField
from waldur_mastermind.marketplace.slurm_qos.serializers import (
    PartitionSummarySerializer,
)

from . import availability, cpu_availability, models, services, software_modules


class SoftwareCatalogUUIDSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(help_text="UUID of the software catalog")


class CatalogSummarySerializer(serializers.ModelSerializer):
    """Summary serializer for SoftwareCatalog used in nested context."""

    supports_cpu_target_restrictions = serializers.BooleanField(read_only=True)

    class Meta:
        model = models.SoftwareCatalog
        fields = (
            "uuid",
            "name",
            "version",
            "description",
            "supports_cpu_target_restrictions",
        )


class RemoveSoftwareCatalogSerializer(serializers.Serializer):
    offering_catalog_uuid = serializers.UUIDField(
        help_text="UUID of the offering catalog to remove"
    )


def get_requested_offering_uuid(request) -> str | None:
    """The ``offering_uuid`` query parameter, if valid and of an offering the caller can see.

    An offering the caller can neither order nor manage is treated as absent,
    so its installation state reads as null rather than leaking.
    """
    value = request.query_params.get("offering_uuid") if request else None
    if not value:
        return None
    try:
        value = uuid_lib.UUID(value).hex
    except ValueError:
        return None
    if not availability.offering_visible(request, value):
        return None
    return value


INSTALLED_NULL_HELP_TEXT = _(
    "Null without offering_uuid, for an offering the caller can neither "
    "order nor manage, for extension packages, or when the offering's link "
    "to the catalog does not track installation."
)


def installed_field(help_text):
    """The ``installed`` field: the ``software_installed`` annotation, null if absent.

    The serializers' ``setup_eager_loading`` annotate ``software_installed``
    only when the request names an offering the caller can see.
    """
    return serializers.BooleanField(
        source="software_installed",
        read_only=True,
        allow_null=True,
        help_text=format_lazy("{} {}", help_text, INSTALLED_NULL_HELP_TEXT),
    )


class SoftwareCatalogSerializer(serializers.HyperlinkedModelSerializer):
    """Serializer for unified SoftwareCatalog model."""

    package_count = serializers.SerializerMethodField()
    version_count = serializers.SerializerMethodField()
    target_count = serializers.SerializerMethodField()
    catalog_type_display = serializers.CharField(
        source="get_catalog_type_display", read_only=True
    )
    supports_cpu_target_restrictions = serializers.BooleanField(read_only=True)
    pushed = serializers.BooleanField(
        read_only=True,
        help_text=_(
            "Whether push_catalog created this catalog; only such catalogs accept "
            "pushes"
        ),
    )
    owner_uuid = serializers.SlugRelatedField(
        source="owner",
        slug_field="uuid",
        read_only=True,
        allow_null=True,
        help_text=_(
            "Organization that owns this pushed catalog: only its offerings may "
            "push to it or link it, except by staff"
        ),
    )
    owner_name = serializers.CharField(
        source="owner.name", read_only=True, allow_null=True, default=None
    )

    class Meta:
        model = models.SoftwareCatalog
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "name",
            "version",
            "catalog_type",
            "catalog_type_display",
            "supports_cpu_target_restrictions",
            "source_url",
            "description",
            "metadata",
            "auto_update_enabled",
            "pushed",
            "owner_uuid",
            "owner_name",
            "last_update_attempt",
            "last_successful_update",
            "update_errors",
            "package_count",
            "version_count",
            "target_count",
        )
        read_only_fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "catalog_type_display",
            "supports_cpu_target_restrictions",
            "last_update_attempt",
            "last_successful_update",
            "package_count",
            "version_count",
            "target_count",
        )
        extra_kwargs = {
            "url": {
                "view_name": "marketplace-software-catalog-detail",
                "lookup_field": "uuid",
            }
        }

    def validate(self, attrs):
        """Refuse a duplicate as the unique_together validator used to.

        Uniqueness is now two conditional constraints, for which DRF builds
        no validator. Name, version and type are unique within the
        catalog's owner; CRUD never sets an owner, so a new catalog has none.
        """
        attrs = super().validate(attrs)
        identity = {}
        for field in ("name", "version", "catalog_type"):
            if field in attrs:
                identity[field] = attrs[field]
            elif self.instance is not None:
                identity[field] = getattr(self.instance, field)
            else:
                identity[field] = cast(
                    Field, models.SoftwareCatalog._meta.get_field(field)
                ).get_default()
        owner = self.instance.owner if self.instance else None
        duplicates = models.SoftwareCatalog.objects.filter(**identity, owner=owner)
        if self.instance is not None:
            duplicates = duplicates.exclude(pk=self.instance.pk)
        if duplicates.exists():
            raise serializers.ValidationError(
                _("The fields name, version, catalog_type must make a unique set."),
                code="unique",
            )
        return attrs

    @extend_schema_field(serializers.IntegerField())
    def get_package_count(self, obj):
        """Get total number of packages in this catalog."""
        return obj.packages.count()

    @extend_schema_field(serializers.IntegerField())
    def get_version_count(self, obj):
        """Get total number of versions across all packages in this catalog."""
        return models.SoftwareVersion.objects.filter(package__catalog=obj).count()

    @extend_schema_field(serializers.IntegerField())
    def get_target_count(self, obj):
        """Get total number of targets across all versions in this catalog."""
        return models.SoftwareTarget.objects.filter(
            version__package__catalog=obj
        ).count()


class SoftwareCatalogImportSerializer(serializers.Serializer):
    """Input serializer for the import_catalog action."""

    name = serializers.ChoiceField(choices=["EESSI", "Spack"])


class SoftwareCatalogDiscoverSerializer(serializers.Serializer):
    """Read-only serializer for the discover action response schema."""

    name = serializers.CharField()
    catalog_type = serializers.CharField()
    latest_version = serializers.CharField()
    existing = serializers.BooleanField()
    existing_version = serializers.CharField(allow_null=True)
    update_available = serializers.BooleanField()


class SoftwareCatalogCpuTargetSerializer(serializers.Serializer):
    """CPU choice for linking a catalog to an offering.

    ``cpu_microarchitecture`` is the value to store in
    ``enabled_cpu_microarchitectures`` and to send as the
    ``cpu_microarchitecture`` filter. It matches ``SoftwareTarget.target_subtype``.
    """

    cpu_family = serializers.CharField()
    cpu_microarchitecture = serializers.CharField()
    full_arch = serializers.CharField()


class NestedSoftwareTargetSerializer(serializers.ModelSerializer):
    """Nested serializer for unified SoftwareTarget model."""

    # Declared explicitly so the schema renders an array; a bare JSONField is
    # mapped to a free-form object by JSONFieldExtension.
    gpu_architectures = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_(
            "List of GPU architectures this target supports "
            "(e.g., ['nvidia/cc70', 'nvidia/cc90'])"
        ),
    )

    class Meta:
        model = models.SoftwareTarget
        fields = (
            "uuid",
            "target_type",
            "target_name",
            "target_subtype",
            "location",
            "metadata",
            "gpu_architectures",
        )


class SoftwareModuleSerializer(serializers.Serializer):
    module_name = serializers.CharField(required=False)
    module_version = serializers.CharField(required=False)


class SoftwareToolchainSerializer(serializers.Serializer):
    name = serializers.CharField(required=False)
    version = serializers.CharField(required=False)


class NestedSoftwareVersionSerializer(serializers.ModelSerializer):
    """Nested serializer for SoftwareVersion model."""

    targets = NestedSoftwareTargetSerializer(many=True, read_only=True)

    # Expose key EESSI fields at top level for convenience
    module = serializers.SerializerMethodField()
    required_modules = serializers.SerializerMethodField()
    extensions = serializers.SerializerMethodField()
    toolchain = serializers.SerializerMethodField()
    toolchain_families_compatibility = serializers.SerializerMethodField()
    installed = installed_field(
        _("Whether this version is installed for the offering given by offering_uuid.")
    )

    class Meta:
        model = models.SoftwareVersion
        fields = (
            "uuid",
            "version",
            "module_version",
            "release_date",
            "targets",
            "module",
            "required_modules",
            "extensions",
            "toolchain",
            "toolchain_families_compatibility",
            "installed",
        )

    @extend_schema_field(SoftwareModuleSerializer(allow_null=True))
    def get_module(self, obj):
        """Return structured module info."""
        return obj.metadata.get("module", {})

    @extend_schema_field(serializers.ListField())
    def get_required_modules(self, obj):
        """Return structured required_modules list."""
        return obj.metadata.get("required_modules", [])

    @extend_schema_field(serializers.ListField())
    def get_extensions(self, obj):
        """Return extensions bundled with this version."""
        return obj.metadata.get("extensions", [])

    @extend_schema_field(SoftwareToolchainSerializer(allow_null=True))
    def get_toolchain(self, obj):
        """Return toolchain info."""
        return obj.metadata.get("toolchain", {})

    @extend_schema_field(serializers.ListField())
    def get_toolchain_families_compatibility(self, obj):
        """Return toolchain compatibility list."""
        return obj.metadata.get("toolchain_families_compatibility", [])


class NestedParentSoftwareSerializer(serializers.HyperlinkedModelSerializer):
    versions = serializers.SerializerMethodField()

    class Meta:
        model = models.SoftwarePackage
        fields = ("uuid", "name", "url", "versions")
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-software-package-detail",
            },
        }

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_versions(self, obj):
        return list(obj.versions.values_list("version", flat=True))


class SoftwarePackageSerializer(serializers.HyperlinkedModelSerializer):
    """Serializer for unified SoftwarePackage model."""

    catalog_name = serializers.CharField(source="catalog.name", read_only=True)
    catalog_version = serializers.CharField(source="catalog.version", read_only=True)
    catalog_type = serializers.CharField(source="catalog.catalog_type", read_only=True)
    catalog_type_display = serializers.CharField(
        source="catalog.get_catalog_type_display", read_only=True
    )
    version_count = serializers.SerializerMethodField()
    extension_count = serializers.SerializerMethodField()
    versions = NestedSoftwareVersionSerializer(many=True, read_only=True)
    parent_softwares = NestedParentSoftwareSerializer(many=True, read_only=True)
    extensions = NestedParentSoftwareSerializer(many=True, read_only=True)
    categories = serializers.ListField(child=serializers.CharField(), read_only=True)
    licenses = serializers.ListField(child=serializers.CharField(), read_only=True)
    maintainers = serializers.ListField(child=serializers.CharField(), read_only=True)
    installed = installed_field(
        _("Whether any version is installed for the offering given by offering_uuid.")
    )

    class Meta:
        model = models.SoftwarePackage
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "catalog",
            "name",
            "description",
            "homepage",
            "categories",
            "licenses",
            "maintainers",
            "is_extension",
            "parent_softwares",
            "extensions",
            "catalog_name",
            "catalog_version",
            "catalog_type",
            "catalog_type_display",
            "version_count",
            "extension_count",
            "versions",
            "installed",
        )
        read_only_fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "catalog_name",
            "catalog_version",
            "catalog_type",
            "catalog_type_display",
            "version_count",
            "extension_count",
            "versions",
        )
        extra_kwargs = {
            "url": {
                "view_name": "marketplace-software-package-detail",
                "lookup_field": "uuid",
            },
            "catalog": {
                "view_name": "marketplace-software-catalog-detail",
                "lookup_field": "uuid",
            },
        }

    @staticmethod
    def eager_load(queryset, request=None):
        versions = models.SoftwareVersion.objects.prefetch_related("targets")
        offering_uuid = get_requested_offering_uuid(request)
        if offering_uuid:
            queryset = queryset.annotate(
                software_installed=availability.package_installed(offering_uuid)
            )
            versions = versions.annotate(
                software_installed=availability.version_installed(offering_uuid)
            ).filter(
                cpu_availability.OfferingCpuRule.for_offering(offering_uuid).versions()
            )
        return queryset.prefetch_related(
            Prefetch("versions", queryset=versions), "parent_softwares", "extensions"
        )

    @extend_schema_field(serializers.IntegerField())
    def get_version_count(self, obj):
        """Get number of versions for this package."""
        return obj.versions.count()

    @extend_schema_field(serializers.IntegerField())
    def get_extension_count(self, obj):
        """Get number of extension packages for this package."""
        return obj.extension_count


class SoftwareVersionSerializer(serializers.HyperlinkedModelSerializer):
    """Serializer for unified SoftwareVersion model."""

    package_name = serializers.CharField(source="package.name", read_only=True)
    catalog_type = serializers.CharField(
        source="package.catalog.catalog_type", read_only=True
    )
    target_count = serializers.SerializerMethodField()

    # Expose key EESSI fields at top level for convenience
    module = serializers.SerializerMethodField()
    required_modules = serializers.SerializerMethodField()
    extensions = serializers.SerializerMethodField()
    toolchain = serializers.SerializerMethodField()
    toolchain_families_compatibility = serializers.SerializerMethodField()
    installed = installed_field(
        _("Whether this version is installed for the offering given by offering_uuid.")
    )

    class Meta:
        model = models.SoftwareVersion
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "version",
            "module_version",
            "release_date",
            "dependencies",
            "metadata",
            "package_name",
            "catalog_type",
            "target_count",
            "module",
            "required_modules",
            "extensions",
            "toolchain",
            "toolchain_families_compatibility",
            "installed",
        )
        read_only_fields = fields
        extra_kwargs = {
            "url": {
                "view_name": "marketplace-software-version-detail",
                "lookup_field": "uuid",
            }
        }

    @staticmethod
    def eager_load(queryset, request=None):
        offering_uuid = get_requested_offering_uuid(request)
        if not offering_uuid:
            return queryset
        return queryset.annotate(
            software_installed=availability.version_installed(offering_uuid)
        )

    @extend_schema_field(serializers.IntegerField())
    def get_target_count(self, obj):
        """Get number of targets for this version."""
        return obj.targets.count()

    @extend_schema_field(SoftwareModuleSerializer(allow_null=True))
    def get_module(self, obj):
        """Return structured module info."""
        return obj.metadata.get("module", {})

    @extend_schema_field(serializers.ListField())
    def get_required_modules(self, obj):
        """Return structured required_modules list."""
        return obj.metadata.get("required_modules", [])

    @extend_schema_field(serializers.ListField())
    def get_extensions(self, obj):
        """Return extensions bundled with this version."""
        return obj.metadata.get("extensions", [])

    @extend_schema_field(SoftwareToolchainSerializer(allow_null=True))
    def get_toolchain(self, obj):
        """Return toolchain info."""
        return obj.metadata.get("toolchain", {})

    @extend_schema_field(serializers.ListField())
    def get_toolchain_families_compatibility(self, obj):
        """Return toolchain compatibility list."""
        return obj.metadata.get("toolchain_families_compatibility", [])


class SoftwareTargetSerializer(serializers.HyperlinkedModelSerializer):
    """Serializer for unified SoftwareTarget model."""

    # Declared explicitly so the schema renders an array; a bare JSONField is
    # mapped to a free-form object by JSONFieldExtension. `read_only` is set
    # here rather than inherited from Meta.read_only_fields, which DRF applies
    # via extra_kwargs and therefore never reaches a declared field.
    gpu_architectures = serializers.ListField(
        child=serializers.CharField(),
        read_only=True,
        help_text=_(
            "List of GPU architectures this target supports "
            "(e.g., ['nvidia/cc70', 'nvidia/cc90'])"
        ),
    )

    class Meta:
        model = models.SoftwareTarget
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "target_type",
            "target_name",
            "target_subtype",
            "location",
            "metadata",
            "gpu_architectures",
        )
        read_only_fields = fields
        extra_kwargs = {
            "url": {
                "view_name": "marketplace-software-target-detail",
                "lookup_field": "uuid",
            }
        }


class SoftwareModuleResolveSerializer(serializers.Serializer):
    offering_uuid = LazyModelSlugRelatedField(
        "marketplace",
        "Offering",
        slug_field="uuid",
        help_text=_("Offering whose linked software catalogs are searched"),
    )
    modules = serializers.ListField(
        # Blank and overlong names are accepted and come back unmatched, so one
        # bad name reported by a site agent does not fail the lookup of the
        # others; the request body size limit bounds them.
        child=serializers.CharField(allow_blank=True),
        min_length=1,
        max_length=software_modules.MAX_MODULES,
        help_text=_(
            "Module names in Name/Version form, e.g. GROMACS/2024.1-foss-2023b"
        ),
    )
    build = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=500,
        help_text=_(
            "Build the modules ran from: a target location or its trailing part, "
            "such as the EESSI software subdirectory x86_64/amd/zen3"
        ),
    )

    def validate_offering_uuid(self, offering):
        # An offering the caller can neither order nor manage reads like an
        # unknown one, as the offering_uuid filters do: the catalogs it links,
        # pushed ones included, stay as private as the offering.
        request = self.context.get("request")
        if request is not None and not availability.offering_visible(
            request, offering.uuid
        ):
            raise serializers.ValidationError(
                self.fields["offering_uuid"]
                .error_messages["does_not_exist"]
                .format(slug_name="uuid", value=self.initial_data["offering_uuid"])
            )
        return offering


class ResolvedSoftwareNewerVersionSerializer(serializers.Serializer):
    uuid = serializers.UUIDField()
    version = serializers.CharField()
    module_version = serializers.CharField()


class ResolvedSoftwareVersionSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(source="version.uuid")
    version = serializers.CharField(source="version.version")
    module_version = serializers.CharField(source="version.module_version")
    release_date = serializers.DateField(source="version.release_date", allow_null=True)
    package_uuid = serializers.UUIDField(source="version.package.uuid")
    package_name = serializers.CharField(source="version.package.name")
    catalog_uuid = serializers.UUIDField(source="version.package.catalog.uuid")
    catalog_name = serializers.CharField(source="version.package.catalog.name")
    catalog_version = serializers.CharField(source="version.package.catalog.version")
    toolchain = serializers.SerializerMethodField()
    required_modules = serializers.SerializerMethodField()
    target = NestedSoftwareTargetSerializer(
        allow_null=True,
        help_text=_("Target of this version matching the requested build"),
    )
    has_gpu_build = serializers.BooleanField(
        help_text=_("Whether any version of the package has a GPU build")
    )
    newer_versions = ResolvedSoftwareNewerVersionSerializer(
        many=True,
        help_text=_("Newer versions of the package in the same catalog, newest first"),
    )

    @extend_schema_field(SoftwareToolchainSerializer(allow_null=True))
    def get_toolchain(self, obj):
        return obj.version.metadata.get("toolchain") or None

    @extend_schema_field(SoftwareModuleSerializer(many=True))
    def get_required_modules(self, obj):
        return [
            {
                "module_name": module.get("module_name", ""),
                "module_version": module.get("module_version", ""),
            }
            for module in obj.version.metadata.get("required_modules") or []
            if isinstance(module, dict)
        ]


class ResolvedSoftwareModuleSerializer(serializers.Serializer):
    module = serializers.CharField(
        help_text=_("Module name as requested, without surrounding whitespace")
    )
    version = serializers.SerializerMethodField()

    @extend_schema_field(ResolvedSoftwareVersionSerializer(allow_null=True))
    def get_version(self, obj):
        if obj.version is None:
            return None
        return ResolvedSoftwareVersionSerializer(obj, context=self.context).data


if TYPE_CHECKING:
    # What the mixin below is mixed into.
    _SerializerHost = serializers.Serializer
else:
    _SerializerHost = object


class VisibleCatalogFieldMixin(_SerializerHost):
    """Narrows the ``catalog`` field to the catalogs the request's user may read.

    A hidden pushed catalog is then refused as an unknown uuid would be, in
    the same error and next to any other field's, so a link request does not
    reveal that it exists.
    """

    def get_fields(self):
        fields = super().get_fields()
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields
        request = self.context.get("request")
        if request is not None and "catalog" in fields:
            catalog_field = cast(serializers.RelatedField, fields["catalog"])
            catalog_field.queryset = models.SoftwareCatalog.objects.filter_for_user(
                request.user
            )
        return fields


class OfferingSoftwareCatalogSerializer(
    VisibleCatalogFieldMixin, serializers.ModelSerializer
):
    """Serializer for OfferingSoftwareCatalog model."""

    offering_name = serializers.CharField(source="offering.name", read_only=True)
    catalog_name = serializers.CharField(source="catalog.name", read_only=True)
    catalog_version = serializers.CharField(source="catalog.version", read_only=True)
    offering = LazyModelSlugRelatedField("marketplace", "Offering", slug_field="uuid")
    catalog = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.SoftwareCatalog.objects.all()
    )
    partition = LazyModelSlugRelatedField(
        "marketplace",
        "OfferingPartition",
        slug_field="uuid",
        required=False,
        allow_null=True,
    )
    partition_name = serializers.CharField(
        source="partition.partition_name", read_only=True
    )
    # Declared explicitly so the schema renders an array; a bare JSONField is
    # mapped to a free-form object by JSONFieldExtension.
    enabled_cpu_family = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_("List of enabled CPU families: ['x86_64', 'aarch64']"),
    )
    enabled_cpu_microarchitectures = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_("List of enabled CPU microarchitectures: ['generic', 'zen3']"),
    )

    class Meta:
        model = models.OfferingSoftwareCatalog
        fields = (
            "uuid",
            "created",
            "modified",
            "offering",
            "catalog",
            "offering_name",
            "catalog_name",
            "catalog_version",
            "enabled_cpu_family",
            "enabled_cpu_microarchitectures",
            "partition",
            "partition_name",
            "tracks_installation",
        )

    def validate(self, attrs):
        partition = attrs.get("partition")
        if partition and partition.offering_id != attrs["offering"].id:
            raise serializers.ValidationError(
                {"partition": _("Partition does not belong to this offering.")}
            )
        return attrs


class OfferingSoftwareCatalogUpdateSerializer(
    VisibleCatalogFieldMixin, serializers.ModelSerializer
):
    """Serializer for updating OfferingSoftwareCatalog model."""

    offering_catalog_uuid = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.OfferingSoftwareCatalog.objects.all(),
        write_only=True,
    )
    catalog = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.SoftwareCatalog.objects.all()
    )
    partition = LazyModelSlugRelatedField(
        "marketplace",
        "OfferingPartition",
        slug_field="uuid",
        required=False,
        allow_null=True,
    )
    # Declared explicitly so the schema renders an array; a bare JSONField is
    # mapped to a free-form object by JSONFieldExtension.
    enabled_cpu_family = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_("List of enabled CPU families: ['x86_64', 'aarch64']"),
    )
    enabled_cpu_microarchitectures = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_("List of enabled CPU microarchitectures: ['generic', 'zen3']"),
    )

    class Meta:
        model = models.OfferingSoftwareCatalog
        fields = (
            "offering_catalog_uuid",
            "catalog",
            "enabled_cpu_family",
            "enabled_cpu_microarchitectures",
            "partition",
            "tracks_installation",
        )

    def validate_catalog(self, catalog):
        link = cast(models.OfferingSoftwareCatalog, self.instance)
        already_linked = (
            models.OfferingSoftwareCatalog.objects.filter(
                offering_id=link.offering_id, catalog=catalog
            )
            .exclude(pk=link.pk)
            .exists()
        )
        if already_linked:
            raise serializers.ValidationError(
                _("This software catalog is already linked to the offering.")
            )
        return catalog

    def validate_partition(self, partition):
        link = cast(models.OfferingSoftwareCatalog, self.instance)
        if partition and partition.offering_id != link.offering_id:
            raise serializers.ValidationError(
                _("Partition does not belong to this offering.")
            )
        return partition

    def update(self, instance, validated_data):
        validated_data.pop("offering_catalog_uuid", None)
        return services.update_link(instance, validated_data)


class NestedSoftwareCatalogSerializer(serializers.ModelSerializer):
    catalog = CatalogSummarySerializer(read_only=True)
    partition = PartitionSummarySerializer(read_only=True, allow_null=True)
    package_count = serializers.SerializerMethodField()
    # Declared explicitly so the schema renders an array; a bare JSONField is
    # mapped to a free-form object by JSONFieldExtension.
    enabled_cpu_family = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_("List of enabled CPU families: ['x86_64', 'aarch64']"),
    )
    enabled_cpu_microarchitectures = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_("List of enabled CPU microarchitectures: ['generic', 'zen3']"),
    )

    class Meta:
        model = models.OfferingSoftwareCatalog
        fields = (
            "uuid",
            "catalog",
            "enabled_cpu_family",
            "enabled_cpu_microarchitectures",
            "package_count",
            "partition",
            "tracks_installation",
        )

    @extend_schema_field(serializers.IntegerField())
    def get_package_count(self, obj):
        """Get total number of packages in this catalog."""
        # Counted for a whole page by load_offering_software_catalogs.
        count = getattr(obj, "catalog_package_count", None)
        return obj.catalog.packages.count() if count is None else count


def load_offering_software_catalogs(offerings, ctx):
    """The software catalogs of each offering, with their package counts."""
    catalogs = defaultdict(list)
    for item in (
        models.OfferingSoftwareCatalog.objects.filter(
            offering_id__in=[offering.pk for offering in offerings]
        )
        .select_related("catalog", "partition")
        .annotate(catalog_package_count=Count("catalog__packages"))
    ):
        catalogs[item.offering_id].append(item)
    return dict(catalogs)


# The software catalogs of an offering, on its detail serializers; catalog
# keeps their place with "software_catalogs" in Meta.fields.
OFFERING_SOFTWARE_CATALOGS = contributions.Contribution(
    key="software_catalog.offering_catalogs",
    load=load_offering_software_catalogs,
    fields={
        "software_catalogs": contributions.Projection(
            NestedSoftwareCatalogSerializer(many=True, read_only=True), default=[]
        )
    },
)
