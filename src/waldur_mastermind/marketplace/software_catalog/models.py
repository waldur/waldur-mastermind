from typing import TYPE_CHECKING, cast

from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django.utils.translation import gettext_lazy as _
from model_utils.models import TimeStampedModel

from waldur_core.core import models as core_models
from waldur_core.structure import models as structure_models

from . import managers

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager


class SoftwareCatalog(core_models.UuidMixin, TimeStampedModel):
    """
    Generic software catalog supporting multiple package management systems.

    Supports various catalog types:
    - binary_runtime: Pre-compiled software (EESSI)
    - source_package: Build recipes (Spack)
    - package_manager: Package manager repos (conda-forge, PyPI)

    Staff load catalogs from upstream (EESSI, Spack). Staff, or holders of
    ``SOFTWARE_CATALOG.PUSH`` on an offering, push other catalogs through
    ``push_catalog``. A pushed catalog belongs to the organization of the
    offering named by the push that created it; anyone but staff may link it
    only to that organization's offerings.

    Name, version and type identify a catalog within its owner: each
    organization's pushes have their own names, and the catalogs with no
    owner (upstream ones, and those staff pushed without an offering) share
    one namespace.
    """

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        packages: RelatedManager["SoftwarePackage"]
        pending_imports: RelatedManager["PendingSoftwareCatalogImport"]

    CATALOG_TYPE_CHOICES = [
        ("binary_runtime", _("Binary Runtime (EESSI)")),
        ("source_package", _("Source Package (Spack)")),
        ("package_manager", _("Package Manager (conda, pip)")),
    ]

    name = models.CharField(
        max_length=100, help_text=_("Catalog name (e.g., EESSI, Spack)")
    )
    version = models.CharField(
        max_length=50, help_text=_("Catalog version (e.g., 2023.06, 0.21.0)")
    )
    catalog_type = models.CharField(
        max_length=50,
        choices=CATALOG_TYPE_CHOICES,
        default="binary_runtime",  # Default to EESSI-like for existing catalogs
        help_text=_("Type of software catalog"),
    )
    source_url = models.URLField(blank=True, help_text=_("Catalog source URL"))
    description = models.TextField(blank=True)

    # Flexible storage for catalog-specific metadata
    metadata = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Catalog-specific metadata (architecture maps, API endpoints, etc.)"
        ),
    )

    # Auto-update configuration
    auto_update_enabled = models.BooleanField(
        default=True,
        help_text=_("Whether to automatically update this catalog via scheduled tasks"),
    )
    # Set when push_catalog creates the catalog, and cleared when an upstream
    # loader writes into it: a push may update only a catalog that has it.
    pushed = models.BooleanField(
        default=False,
        editable=False,
        help_text=_("Whether this catalog was created by push_catalog"),
    )
    # Set from the offering of the push that created the catalog, and never
    # changed after: catalogs that no push created, or that a staff push
    # without an offering created, have none. The catalog lists software of the owner's
    # offerings only, so it goes with the organization.
    owner = models.ForeignKey(
        structure_models.Customer,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        editable=False,
        related_name="owned_software_catalogs",
        help_text=_("Organization whose offerings push to this catalog"),
    )
    last_update_attempt = models.DateTimeField(null=True, blank=True)
    last_successful_update = models.DateTimeField(null=True, blank=True)
    update_errors = models.TextField(blank=True)

    # A manager with the methods of its queryset, which ty does not infer.
    objects = cast(
        "managers.SoftwareCatalogQuerySet",
        managers.SoftwareCatalogQuerySet.as_manager(),
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["name", "version", "catalog_type"],
                condition=models.Q(owner__isnull=True),
                name="software_catalog_unique_without_owner",
            ),
            models.UniqueConstraint(
                fields=["name", "version", "catalog_type", "owner"],
                condition=models.Q(owner__isnull=False),
                name="software_catalog_unique_per_owner",
            ),
        ]
        ordering = ["name", "catalog_type", "version", "id"]

    def __str__(self):
        return f"{self.name} {self.version} ({self.get_catalog_type_display()})"

    @property
    def supports_cpu_target_restrictions(self) -> bool:
        """Whether an offering link may restrict this catalog by CPU target.

        Binary runtimes (EESSI) publish CPU builds. Source catalogs such as
        Spack store other target types and do not use these restrictions.
        """
        return self.catalog_type == "binary_runtime"


class SoftwarePackage(core_models.UuidMixin, TimeStampedModel):
    """
    Generic software package supporting multiple catalog types.

    Includes common fields across EESSI, Spack, and other package systems.
    """

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        versions: RelatedManager["SoftwareVersion"]
        extensions: RelatedManager["SoftwarePackage"]

    catalog = models.ForeignKey(
        SoftwareCatalog, on_delete=models.CASCADE, related_name="packages"
    )
    name = models.CharField(max_length=200, db_index=True)
    description = models.TextField(blank=True)
    homepage = models.URLField(blank=True, null=True)

    # Generic classification fields (common across catalogs)
    categories = models.JSONField(
        default=list,
        blank=True,
        help_text=_("Package categories (e.g., ['bio', 'hpc', 'build-tools'])"),
    )
    licenses = models.JSONField(
        default=list,
        blank=True,
        help_text=_("Software licenses (e.g., ['GPL-3.0', 'MIT'])"),
    )
    maintainers = models.JSONField(
        default=list, blank=True, help_text=_("Package maintainers")
    )

    # Extension/hierarchy support (for Python packages, R packages, etc.)
    is_extension = models.BooleanField(
        default=False,
        help_text=_("Whether this package is an extension of another package"),
    )
    parent_softwares = models.ManyToManyField(
        "self",
        symmetrical=False,
        blank=True,
        related_name="extensions",
        help_text=_(
            "Parent packages for extensions (e.g., Python package within Python)"
        ),
    )

    class Meta:
        unique_together = ("catalog", "name")
        ordering = ["name", "id"]
        indexes = [
            models.Index(fields=["catalog", "name"]),
            models.Index(fields=["name"]),
            models.Index(fields=["is_extension"]),
        ]

    def __str__(self):
        return f"{self.name} ({self.catalog})"

    @property
    def extension_count(self):
        """Count of extension packages."""
        return self.extensions.count()


class SoftwareVersion(core_models.UuidMixin, TimeStampedModel):
    """
    Generic software version supporting multiple catalog types.

    Stores common version metadata and catalog-specific data in flexible fields.
    """

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        targets: RelatedManager["SoftwareTarget"]

    package = models.ForeignKey(
        SoftwarePackage, on_delete=models.CASCADE, related_name="versions"
    )
    version = models.CharField(max_length=100)
    module_version = models.CharField(
        max_length=150,
        blank=True,
        default="",
        help_text=_("EESSI EasyBuild module version"),
    )
    release_date = models.DateField(null=True, blank=True)

    # Generic dependency tracking (catalog-agnostic)
    dependencies = models.JSONField(
        default=list,
        blank=True,
        help_text=_("Package dependencies (format varies by catalog type)"),
    )

    # Flexible metadata storage for all catalog-specific data
    metadata = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Version-specific metadata (toolchains, build info, modules, etc.)"
        ),
    )

    class Meta:
        unique_together = ("package", "version", "module_version")
        ordering = ["package", "version", "module_version", "id"]
        indexes = [
            models.Index(fields=["package", "version"]),
            models.Index(fields=["package", "module_version"]),
            models.Index(fields=["version"]),
        ]

    def __str__(self):
        if self.module_version:
            return f"{self.package.name} {self.version} ({self.module_version})"
        return f"{self.package.name} {self.version}"

    @property
    def catalog_type(self):
        """Return the catalog type for this version."""
        return self.package.catalog.catalog_type


class SoftwareTarget(core_models.UuidMixin, TimeStampedModel):
    """
    Generic deployment target for software versions.

    Represents where/how software can be deployed - architecture for binary catalogs,
    build variants for source catalogs, etc.
    """

    version = models.ForeignKey(
        SoftwareVersion, on_delete=models.CASCADE, related_name="targets"
    )

    # Generic target identification
    target_type = models.CharField(
        max_length=50,
        db_index=True,
        default="architecture",
        help_text=_("Type of target (architecture, platform, variant, etc.)"),
    )
    target_name = models.CharField(
        max_length=100,
        db_index=True,
        default="generic",
        help_text=_("Target identifier (x86_64/generic, linux, variant_name, etc.)"),
    )

    # Optional secondary classification (for hierarchical targets)
    target_subtype = models.CharField(
        max_length=50,
        blank=True,
        db_index=True,
        help_text=_("Target subtype (microarchitecture, distribution, etc.)"),
    )

    # Generic path/location (filesystem path, URL, etc.)
    location = models.CharField(
        max_length=500,
        blank=True,
        help_text=_("Target location (CVMFS path, download URL, etc.)"),
    )

    # Flexible metadata for target-specific data
    metadata = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Target-specific metadata (build options, system requirements, etc.)"
        ),
    )

    gpu_architectures = models.JSONField(
        default=list,
        blank=True,
        help_text=_(
            "List of GPU architectures this target supports (e.g., ['nvidia/cc70', 'nvidia/cc90'])"
        ),
    )

    class Meta:
        ordering = ["-created", "id"]
        unique_together = ("version", "target_type", "target_name", "target_subtype")
        indexes = [
            models.Index(fields=["target_type", "target_name"]),
            models.Index(fields=["version", "target_type"]),
            models.Index(fields=["target_type", "target_subtype"]),
        ]

    def __str__(self):
        if self.target_subtype:
            return f"{self.version} - {self.target_type}:{self.target_name}/{self.target_subtype}"
        return f"{self.version} - {self.target_type}:{self.target_name}"


class OfferingSoftwareCatalog(core_models.UuidMixin, TimeStampedModel):
    """
    Link between offerings and software catalogs with enabled targets.
    """

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        availability: RelatedManager["OfferingSoftwareAvailability"]

    offering = models.ForeignKey(
        "Offering", on_delete=models.CASCADE, related_name="software_catalogs"
    )
    catalog = models.ForeignKey(
        SoftwareCatalog, on_delete=models.CASCADE, related_name="offerings"
    )
    enabled_cpu_family = models.JSONField(
        default=list,
        help_text=_("List of enabled CPU families: ['x86_64', 'aarch64']"),
    )
    enabled_cpu_microarchitectures = models.JSONField(
        default=list,
        help_text=_("List of enabled CPU microarchitectures: ['generic', 'zen3']"),
    )
    partition = models.ForeignKey(
        "OfferingPartition",
        on_delete=models.CASCADE,
        related_name="software_catalogs",
        null=True,
        blank=True,
        help_text=_(
            "Optional SLURM partition this software catalog is associated with"
        ),
    )
    tracks_installation = models.BooleanField(
        default=False,
        help_text=_(
            "Whether the offering records which versions of this catalog are installed. "
            "When disabled, every version counts as available."
        ),
    )

    class Meta:
        unique_together = ("offering", "catalog")

    def __str__(self):
        return f"{self.offering.name} - {self.catalog}"


class OfferingSoftwareAvailability(TimeStampedModel):
    """Whether a version of a linked catalog is installed for the offering.

    Only read when the link tracks installation. A version without a row is
    not installed.
    """

    offering_catalog = models.ForeignKey(
        OfferingSoftwareCatalog,
        on_delete=models.CASCADE,
        related_name="availability",
    )
    version = models.ForeignKey(
        SoftwareVersion,
        on_delete=models.CASCADE,
        related_name="offering_availability",
    )
    installed = models.BooleanField(default=False)

    class Meta:
        unique_together = ("offering_catalog", "version")

    def __str__(self):
        return f"{self.offering_catalog} - {self.version}: {self.installed}"


class PendingSoftwareCatalogImport(TimeStampedModel):
    """A catalog payload pushed through ``push_catalog``, waiting to be loaded.

    The payload is stored rather than passed to Celery, because a full
    catalog is larger than a broker message should be. The load task loads
    the rows of a catalog oldest first, skipping the payloads of those older
    than the newest row with ``sync`` that loads, which replaces them; a
    ``sync`` row that fails to load replaces nothing. The offering link state
    the skipped rows carry is still recorded.

    A push may name an offering link: its ``tracks_installation`` and the
    ``installed`` state of the pushed versions are then written in the same
    transaction as the load.
    """

    catalog = models.ForeignKey(
        SoftwareCatalog,
        on_delete=models.CASCADE,
        related_name="pending_imports",
    )
    offering_catalog = models.ForeignKey(
        "OfferingSoftwareCatalog",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pending_imports",
    )
    tracks_installation = models.BooleanField(null=True, blank=True)
    payload = models.JSONField(encoder=DjangoJSONEncoder)
    sync = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.catalog} ({self.created})"
