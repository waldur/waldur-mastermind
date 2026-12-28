from typing import TYPE_CHECKING, Any

import django_filters
from django.db.models import Exists, OuterRef, Q
from django.utils.translation import gettext_lazy as _
from django_filters import DateFromToRangeFilter
from django_filters.widgets import BooleanWidget
from rest_framework import exceptions as rf_exceptions

from waldur_core.core import filters as core_filters
from waldur_core.core.facets import Facet
from waldur_core.core.filters import LooseMultipleChoiceFilter
from waldur_mastermind.marketplace.software_catalog.enums import SoftwareCatalogTypes

from . import availability, models
from .cpu_availability import OfferingCpuRule, cpu_available_versions


class SoftwareCatalogFilter(django_filters.FilterSet):
    """Filter for SoftwareCatalog model."""

    name = django_filters.CharFilter(lookup_expr="icontains")
    version = django_filters.CharFilter(lookup_expr="icontains")
    catalog_type = django_filters.ChoiceFilter(
        choices=SoftwareCatalogTypes.choices,
        label="Catalog type",
        help_text="Filter by catalog type (binary_runtime, source_package, package_manager)",
    )
    description = django_filters.CharFilter(
        lookup_expr="icontains",
        label="Description",
        help_text="Filter catalogs by description (case-insensitive partial match)",
    )
    auto_update_enabled = django_filters.BooleanFilter(
        widget=BooleanWidget,
        label="Auto-update enabled",
        help_text="Filter catalogs by auto-update status",
    )
    pushed = django_filters.BooleanFilter(
        widget=BooleanWidget,
        label="Pushed",
        help_text="Filter catalogs created by push_catalog (true) or loaded from "
        "an upstream source (false)",
    )
    owner_customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="owner__uuid",
        label="Owner organization UUID",
        help_text="Filter pushed catalogs owned by an organization",
    )
    linkable_by_customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        method="filter_linkable_by_customer",
        label="Linkable by organization UUID",
        help_text="Filter catalogs an organization's offerings may link: those "
        "loaded from an upstream source, and those pushed for that organization",
    )

    o = django_filters.OrderingFilter(
        fields=(
            ("name", "name"),
            ("version", "version"),
            ("catalog_type", "catalog_type"),
            ("created", "created"),
            ("modified", "modified"),
        ),
        field_labels={
            "name": "Catalog name",
            "version": "Version",
            "catalog_type": "Catalog type",
            "created": "Created date",
            "modified": "Modified date",
        },
    )

    class Meta:
        model = models.SoftwareCatalog
        fields = ["name", "version", "catalog_type"]

    def filter_linkable_by_customer(self, queryset, name, value):
        # The rule of may_link_catalog_to_offering for anyone but staff.
        return queryset.filter(Q(pushed=False) | Q(owner__uuid=value))


if TYPE_CHECKING:
    # What the mixin below is mixed into.
    _FilterSetHost = django_filters.FilterSet
else:
    _FilterSetHost = object


class OfferingSoftwareFilterMixin(_FilterSetHost):
    """The ``offering_uuid`` and ``installed`` filters of packages, versions and targets.

    An offering the caller can neither order nor manage matches nothing, the
    same as an unknown uuid, so its links and installation state stay as
    private as the offering.

    ``catalog_lookup`` is the path from the filtered model to its catalog.
    ``offering_cpu_rows`` picks, from the offering's ``OfferingCpuRule``,
    the rows its catalog links allow by CPU, or leaves the rows whole when
    None.
    ``installed_expression`` builds, from an offering uuid, the same
    expression the serializer's ``installed`` field is computed from, so the
    filter and the field always agree: rows whose link does not track
    installation match neither true nor false.
    """

    catalog_lookup = "catalog"
    installed_expression: Any = None
    offering_cpu_rows = None

    def filter_offering_uuid(self, queryset, name, value):
        if not availability.offering_visible(self.request, value):
            return queryset.none()
        queryset = queryset.filter(
            **{f"{self.catalog_lookup}__offerings__offering__uuid": value}
        ).distinct()
        if self.offering_cpu_rows:
            queryset = queryset.filter(
                self.offering_cpu_rows(OfferingCpuRule.for_offering(value))
            )
        return queryset

    def filter_installed(self, queryset, name, value):
        offering_uuid = self.form.cleaned_data.get("offering_uuid")
        if not offering_uuid:
            raise rf_exceptions.ValidationError(
                {"installed": _("The installed filter requires offering_uuid.")}
            )
        if not availability.offering_visible(self.request, offering_uuid):
            return queryset.none()
        expression = self.installed_expression(offering_uuid)
        return queryset.alias(installed_filter=expression).filter(
            installed_filter=value
        )


class SoftwarePackageFilter(OfferingSoftwareFilterMixin, django_filters.FilterSet):
    """Filter for SoftwarePackage model."""

    installed_expression = staticmethod(availability.package_installed)

    @staticmethod
    def offering_cpu_rows(rule: OfferingCpuRule):
        return rule.packages()

    query = django_filters.CharFilter(
        method="filter_query",
        label="query",
        help_text="Query packages by name, description, or version (case-insensitive partial match)",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        method="filter_offering_uuid",
        label="Offering UUID",
        help_text="Filter packages available for a specific offering. A link to a "
        "catalog without CPU target restrictions, or with none set, lists every "
        "package of the catalog; a restricted link lists those with a version it "
        "allows by CPU family and microarchitecture, and narrows the versions "
        "listed. Each link's restriction applies to its own catalog only. An "
        "offering the caller can neither order nor manage matches no packages.",
    )
    installed = django_filters.BooleanFilter(
        method="filter_installed",
        widget=BooleanWidget,
        label="Installed",
        help_text="Filter packages with any version installed for offering_uuid (true), "
        "or with none installed (false). Requires offering_uuid; extension "
        "packages and packages of catalogs whose link does not track "
        "installation match neither, and an offering the caller can neither "
        "order nor manage matches nothing.",
    )
    catalog_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-category-group-detail",
        field_name="catalog__uuid",
        label="Catalog UUID",
        help_text="Filter packages from a specific software catalog",
    )
    catalog_name = django_filters.CharFilter(
        field_name="catalog__name",
        lookup_expr="icontains",
        label="Catalog name",
        help_text="Filter packages by catalog name (case-insensitive partial match)",
    )
    catalog_version = django_filters.CharFilter(
        field_name="catalog__version",
        lookup_expr="icontains",
        label="Catalog version",
        help_text="Filter packages by catalog version (case-insensitive partial match)",
    )
    # The facets' values are whole names and versions: "2023" must not also
    # select "2023.06".
    catalog_name_exact = django_filters.CharFilter(
        field_name="catalog__name",
        label="Catalog name (exact)",
        help_text="Filter packages by exact catalog name",
    )
    catalog_version_exact = django_filters.CharFilter(
        field_name="catalog__version",
        label="Catalog version (exact)",
        help_text="Filter packages by exact catalog version",
    )
    name = django_filters.CharFilter(
        lookup_expr="icontains",
        label="Package name",
        help_text="Filter packages by name (case-insensitive partial match)",
    )
    name_exact = django_filters.CharFilter(
        field_name="name",
        lookup_expr="iexact",
        label="Package name (exact)",
        help_text="Filter packages by exact name (case-insensitive)",
    )
    description = django_filters.CharFilter(
        lookup_expr="icontains",
        label="Description",
        help_text="Filter packages by description (case-insensitive partial match)",
    )
    cpu_family = LooseMultipleChoiceFilter(
        method="filter_cpu_family",
        label="CPU Family",
        help_text="Filter packages available for any of the given CPU families (e.g., x86_64, aarch64). "
        "Versions of pushed catalogs without CPU targets count as available "
        "on every CPU.",
    )
    cpu_microarchitecture = LooseMultipleChoiceFilter(
        method="filter_cpu_microarchitecture",
        label="CPU Microarchitecture",
        help_text="Filter packages available for any of the given CPU microarchitectures (e.g., generic, amd/zen3, intel/sapphirerapids). "
        "Versions of pushed catalogs without CPU targets count as available "
        "on every CPU.",
    )
    has_version = django_filters.CharFilter(
        method="filter_has_version",
        label="Has version",
        help_text="Filter packages that have a specific version",
    )
    extension_type = django_filters.CharFilter(
        method="filter_by_extension_type",
        label="Extension type",
        help_text="Filter packages having extensions of a specific type (e.g., 'python')",
    )
    extension_name = django_filters.CharFilter(
        method="filter_by_extension_name",
        label="Extension name",
        help_text="Filter packages having extensions with a specific name",
    )
    is_extension = django_filters.BooleanFilter(
        widget=BooleanWidget,
        label="Is extension",
        help_text="Filter packages that are extensions of other packages",
    )
    parent_software_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-software-package-detail",
        field_name="parent_softwares__uuid",
        label="Parent software UUID",
        help_text="Filter extension packages belonging to a specific parent package",
    )
    category = django_filters.CharFilter(
        method="filter_category",
        label="Category",
        help_text="Filter packages by category (e.g., bio, hpc, chemistry)",
    )
    license = django_filters.CharFilter(
        method="filter_license",
        label="License",
        help_text="Filter packages by license (e.g., GPL-3.0, MIT)",
    )
    catalog_type = django_filters.ChoiceFilter(
        choices=SoftwareCatalogTypes.choices,
        field_name="catalog__catalog_type",
        label="Catalog type",
        help_text="Filter packages by catalog type (binary_runtime, source_package, package_manager)",
    )
    toolchain_families_compatibility = django_filters.CharFilter(
        method="filter_toolchain_families_compatibility",
        label="Toolchain families compatibility",
        help_text="Filter packages compatible with a specific toolchain family (e.g., foss_2022b)",
    )
    toolchain_name = django_filters.CharFilter(
        method="filter_toolchain_name",
        label="Toolchain name",
        help_text="Filter packages by toolchain name (e.g., foss, gfbf)",
    )
    has_gpu = django_filters.BooleanFilter(
        method="filter_has_gpu",
        widget=BooleanWidget,
        label="Has GPU support",
        help_text="Filter packages that have GPU-enabled builds",
    )
    gpu_arch = django_filters.CharFilter(
        method="filter_gpu_arch",
        label="GPU architecture",
        help_text="Filter packages by GPU architecture (e.g., nvidia/cc90)",
    )

    o = django_filters.OrderingFilter(
        fields=(
            ("name", "name"),
            ("catalog__name", "catalog_name"),
            ("catalog__version", "catalog_version"),
            ("created", "created"),
            ("modified", "modified"),
        ),
        field_labels={
            "name": "Package name",
            "catalog_name": "Catalog name",
            "catalog_version": "Catalog version",
            "created": "Created date",
            "modified": "Modified date",
        },
    )

    class Meta:
        model = models.SoftwarePackage
        fields = ["catalog_uuid", "name", "description"]

    def filter_cpu_family(self, queryset, name, value: list[str]):
        """Filter packages with versions available for CPU family."""
        return queryset.filter(
            Exists(
                models.SoftwareVersion.objects.filter(package=OuterRef("pk")).filter(
                    cpu_available_versions(value)
                )
            )
        )

    def filter_cpu_microarchitecture(self, queryset, name, value: list[str]):
        """Filter packages with versions available for CPU microarchitecture."""
        return queryset.filter(
            Exists(
                models.SoftwareVersion.objects.filter(package=OuterRef("pk")).filter(
                    cpu_available_versions(value, microarchitecture=True)
                )
            )
        )

    def filter_has_version(self, queryset, name, value):
        """Filter packages that have a specific version."""
        return queryset.filter(versions__version=value).distinct()

    def filter_query(self, queryset, name, value):
        """Search packages by name, description, or version."""
        if not value:
            return queryset

        return queryset.filter(
            Q(name__icontains=value)
            | Q(description__icontains=value)
            | Q(versions__version__icontains=value)
        ).distinct()

    def filter_by_extension_type(self, queryset, name, value):
        """Filter packages having extensions of a specific type (e.g., 'python')."""
        return queryset.filter(
            versions__metadata__extensions__contains=[{"type": value}]
        ).distinct()

    def filter_by_extension_name(self, queryset, name, value):
        """Filter packages having extensions with a specific name."""
        return queryset.filter(
            versions__metadata__extensions__contains=[{"name": value}]
        ).distinct()

    def filter_toolchain_families_compatibility(self, queryset, name, value):
        """Filter packages with versions compatible with a specific toolchain family."""
        return queryset.filter(
            versions__metadata__toolchain_families_compatibility__contains=[value]
        ).distinct()

    def filter_category(self, queryset, name, value):
        """Filter packages by category."""
        return queryset.filter(categories__contains=[value]).distinct()

    def filter_license(self, queryset, name, value):
        """Filter packages by license."""
        return queryset.filter(licenses__contains=[value]).distinct()

    def filter_toolchain_name(self, queryset, name, value):
        """Filter packages by toolchain name (via version metadata)."""
        return queryset.filter(versions__metadata__toolchain__name=value).distinct()

    def filter_has_gpu(self, queryset, name, value):
        """Filter packages that have at least one GPU-enabled target."""
        # Exists: at least one non-empty gpu_architectures target (not "all targets").
        has_gpu_target = models.SoftwareTarget.objects.filter(
            version__package_id=OuterRef("pk"),
        ).exclude(gpu_architectures=[])
        if value:
            return queryset.filter(Exists(has_gpu_target)).distinct()
        return queryset.exclude(Exists(has_gpu_target)).distinct()

    def filter_gpu_arch(self, queryset, name, value):
        """Filter packages by specific GPU architecture (e.g., nvidia/cc90)."""
        return queryset.filter(
            versions__targets__gpu_architectures__contains=[value]
        ).distinct()


class SoftwareVersionFilter(OfferingSoftwareFilterMixin, django_filters.FilterSet):
    """Filter for SoftwareVersion model."""

    catalog_lookup = "package__catalog"
    installed_expression = staticmethod(availability.version_installed)

    @staticmethod
    def offering_cpu_rows(rule: OfferingCpuRule):
        return rule.versions()

    package_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-software-package-detail", field_name="package__uuid"
    )
    catalog_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-category-group-detail",
        field_name="package__catalog__uuid",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        method="filter_offering_uuid",
        help_text="Filter versions available for a specific offering: those the "
        "offering's link to their catalog allows by CPU family and "
        "microarchitecture. A link to a catalog without CPU target restrictions, "
        "or with none set, allows every version. An offering the caller can "
        "neither order nor manage matches no versions.",
    )
    installed = django_filters.BooleanFilter(
        method="filter_installed",
        widget=BooleanWidget,
        label="Installed",
        help_text="Filter versions installed (true) or not installed (false) for "
        "offering_uuid. Requires offering_uuid; versions of extension packages "
        "and of catalogs whose link does not track installation match neither, "
        "and an offering the caller can neither order nor manage matches nothing.",
    )
    package_name = django_filters.CharFilter(
        field_name="package__name", lookup_expr="icontains"
    )
    version = django_filters.CharFilter(lookup_expr="icontains")
    version_exact = django_filters.CharFilter(
        field_name="version",
        lookup_expr="exact",
        label="Version (exact)",
        help_text="Filter versions by exact version string",
    )
    cpu_family = LooseMultipleChoiceFilter(method="filter_cpu_family")
    cpu_microarchitecture = LooseMultipleChoiceFilter(
        method="filter_cpu_microarchitecture"
    )
    toolchain_families_compatibility = django_filters.CharFilter(
        method="filter_toolchain_families_compatibility",
        label="Toolchain families compatibility",
        help_text="Filter versions compatible with a specific toolchain family (e.g., foss_2022b)",
    )
    toolchain_name = django_filters.CharFilter(
        method="filter_toolchain_name",
        label="Toolchain name",
        help_text="Filter versions by toolchain name (e.g., foss, gfbf)",
    )
    toolchain_version = django_filters.CharFilter(
        method="filter_toolchain_version",
        label="Toolchain version",
        help_text="Filter versions by toolchain version (e.g., 2023b)",
    )
    release_date = DateFromToRangeFilter(
        label="Release date range",
        help_text="Filter versions by release date range (release_date_after, release_date_before)",
    )
    catalog_type = django_filters.ChoiceFilter(
        choices=SoftwareCatalogTypes.choices,
        field_name="package__catalog__catalog_type",
        label="Catalog type",
        help_text="Filter versions by catalog type (binary_runtime, source_package, package_manager)",
    )
    has_gpu = django_filters.BooleanFilter(
        method="filter_has_gpu",
        widget=BooleanWidget,
        label="Has GPU support",
        help_text="Filter versions that have GPU-enabled builds",
    )
    gpu_arch = django_filters.CharFilter(
        method="filter_gpu_arch",
        label="GPU architecture",
        help_text="Filter versions by GPU architecture (e.g., nvidia/cc90)",
    )

    o = django_filters.OrderingFilter(
        fields=(
            ("version", "version"),
            ("package__name", "package_name"),
            ("release_date", "release_date"),
            ("created", "created"),
        ),
        field_labels={
            "version": "Version",
            "package_name": "Package name",
            "release_date": "Release date",
            "created": "Created date",
        },
    )

    class Meta:
        model = models.SoftwareVersion
        fields = ["package_uuid", "version"]

    def filter_cpu_family(self, queryset, name, value: list[str]):
        return queryset.filter(cpu_available_versions(value))

    def filter_cpu_microarchitecture(self, queryset, name, value: list[str]):
        return queryset.filter(cpu_available_versions(value, microarchitecture=True))

    def filter_toolchain_families_compatibility(self, queryset, name, value):
        """Filter versions compatible with a specific toolchain family."""
        return queryset.filter(
            metadata__toolchain_families_compatibility__contains=[value]
        )

    def filter_toolchain_name(self, queryset, name, value):
        """Filter versions by toolchain name."""
        return queryset.filter(metadata__toolchain__name=value)

    def filter_toolchain_version(self, queryset, name, value):
        """Filter versions by toolchain version."""
        return queryset.filter(metadata__toolchain__version=value)

    def filter_has_gpu(self, queryset, name, value):
        """Filter versions that have at least one GPU-enabled target."""
        has_gpu_target = models.SoftwareTarget.objects.filter(
            version_id=OuterRef("pk"),
        ).exclude(gpu_architectures=[])
        if value:
            return queryset.filter(Exists(has_gpu_target)).distinct()
        return queryset.exclude(Exists(has_gpu_target)).distinct()

    def filter_gpu_arch(self, queryset, name, value):
        """Filter versions by specific GPU architecture (e.g., nvidia/cc90)."""
        return queryset.filter(targets__gpu_architectures__contains=[value]).distinct()


def _iexact_any(field: str, values) -> Q:
    """Case-insensitive match against any of the given values."""
    query = Q()
    for value in values:
        query |= Q(**{f"{field}__iexact": value})
    return query


class SoftwareTargetFilter(OfferingSoftwareFilterMixin, django_filters.FilterSet):
    """Filter for SoftwareTarget model."""

    catalog_lookup = "version__package__catalog"

    version_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-software-version-detail", field_name="version__uuid"
    )
    package_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-software-package-detail",
        field_name="version__package__uuid",
    )
    catalog_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-category-group-detail",
        field_name="version__package__catalog__uuid",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail", method="filter_offering_uuid"
    )
    cpu_family = LooseMultipleChoiceFilter(method="filter_cpu_family")
    cpu_microarchitecture = LooseMultipleChoiceFilter(
        method="filter_cpu_microarchitecture"
    )
    path = django_filters.CharFilter(
        field_name="location",
        lookup_expr="icontains",
        label="Path",
        help_text="Filter targets by location/path (case-insensitive partial match)",
    )
    target_type = django_filters.CharFilter(
        lookup_expr="iexact",
        label="Target type",
        help_text="Filter targets by type (e.g., architecture, platform, variant)",
    )
    target_name = django_filters.CharFilter(
        lookup_expr="icontains",
        label="Target name",
        help_text="Filter targets by name (e.g., x86_64, aarch64)",
    )
    target_subtype = django_filters.CharFilter(
        lookup_expr="icontains",
        label="Target subtype",
        help_text="Filter targets by subtype (e.g., microarchitecture, distribution)",
    )
    has_gpu = django_filters.BooleanFilter(
        method="filter_has_gpu",
        widget=BooleanWidget,
        label="Has GPU support",
        help_text="Filter targets that have GPU architectures",
    )
    gpu_arch = django_filters.CharFilter(
        method="filter_gpu_arch",
        label="GPU architecture",
        help_text="Filter targets by GPU architecture (e.g., nvidia/cc90)",
    )

    o = django_filters.OrderingFilter(
        fields=(
            ("target_name", "cpu_family"),
            ("target_subtype", "cpu_microarchitecture"),
            ("version__package__name", "package_name"),
            ("target_type", "target_type"),
            ("target_name", "target_name"),
            ("created", "created"),
        ),
        field_labels={
            "cpu_family": "CPU Family",
            "cpu_microarchitecture": "CPU Microarchitecture",
            "package_name": "Package name",
            "target_type": "Target type",
            "target_name": "Target name",
            "created": "Created date",
        },
    )

    class Meta:
        model = models.SoftwareTarget
        fields = ["cpu_family", "cpu_microarchitecture", "target_type", "target_name"]

    def filter_cpu_family(self, queryset, name, value: list[str]):
        return queryset.filter(target_type="cpu_architecture").filter(
            _iexact_any("target_name", value)
        )

    def filter_cpu_microarchitecture(self, queryset, name, value: list[str]):
        return queryset.filter(target_type="cpu_architecture").filter(
            _iexact_any("target_subtype", value)
        )

    def filter_has_gpu(self, queryset, name, value):
        """Filter targets that have GPU architectures."""
        if value:
            return queryset.exclude(gpu_architectures=[])
        return queryset.filter(gpu_architectures=[])

    def filter_gpu_arch(self, queryset, name, value):
        """Filter targets by specific GPU architecture (e.g., nvidia/cc90)."""
        return queryset.filter(gpu_architectures__contains=[value])


SOFTWARE_PACKAGE_FACETS = (
    # By name and version, as the catalogue table filters: the same catalog
    # name comes in several versions.
    Facet(
        "catalog_name",
        field="catalog__name",
        label="catalog__name",
        params=("catalog_name_exact", "catalog_name", "catalog_uuid"),
    ),
    Facet(
        "catalog_version",
        field="catalog__version",
        label="catalog__version",
        params=("catalog_version_exact", "catalog_version"),
    ),
    Facet(
        "catalog_type",
        field="catalog__catalog_type",
        params=("catalog_type",),
        labels=SoftwareCatalogTypes.choices,
    ),
    Facet("category", field="categories", params=("category",), array=True),
    Facet("license", field="licenses", params=("license",), array=True),
    Facet(
        "toolchain",
        field="versions__metadata__toolchain__name",
        params=("toolchain_name",),
    ),
    Facet(
        "gpu_arch",
        field="versions__targets__gpu_architectures",
        params=("gpu_arch",),
        array=True,
    ),
)
