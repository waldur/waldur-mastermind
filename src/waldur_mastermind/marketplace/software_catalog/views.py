import logging

from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import exceptions as rf_exceptions
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response

from waldur_core.configuration import config
from waldur_core.core import views as core_views
from waldur_core.core.facets import FacetsMixin
from waldur_core.core.mixins import EagerLoadMixin
from waldur_core.core.serializers import RestrictedSerializerMixin
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import permission_factory
from waldur_core.structure import permissions as structure_permissions
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.shared.public_access import (
    PUBLIC_CATALOG_ACCESS,
    PublicViewsetMixin,
)
from waldur_mastermind.marketplace.software_catalog.loaders import (
    cpu_targets_for_catalog,
    detect_eessi_version,
    detect_spack_version,
)

from . import filters, models, serializers, software_modules, tasks

logger = logging.getLogger(__name__)


@extend_schema_view(
    list=extend_schema(
        summary="List software catalogs",
        description="Returns a paginated list of available software catalogs, such as EESSI or Spack.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a software catalog",
        description="Returns the details of a specific software catalog, including its name, version, and the number of packages it contains.",
    ),
    create=extend_schema(
        summary="Create a software catalog",
        description="Creates a new software catalog. Requires staff permissions.",
    ),
    update=extend_schema(
        summary="Update a software catalog",
        description="Updates an existing software catalog. Requires staff permissions.",
    ),
    partial_update=extend_schema(
        summary="Partially update a software catalog",
        description="Partially updates an existing software catalog. Requires staff permissions.",
    ),
    destroy=extend_schema(
        summary="Delete a software catalog",
        description="Deletes a software catalog. Requires staff permissions.",
    ),
)
class SoftwareCatalogViewSet(
    PublicViewsetMixin,
    EagerLoadMixin,
    RestrictedSerializerMixin,
    core_views.ActionsViewSet,
):
    """ViewSet for SoftwareCatalog model with standard DRF patterns."""

    queryset = models.SoftwareCatalog.objects.all()
    serializer_class = serializers.SoftwareCatalogSerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = filters.SoftwareCatalogFilter

    unsafe_methods_permissions = [structure_permissions.is_staff]
    # cpu_targets has the same visibility as catalog retrieve.
    public_actions = ("list", "retrieve", "cpu_targets")
    access_declarations = {
        "list": [PUBLIC_CATALOG_ACCESS],
        "retrieve": [PUBLIC_CATALOG_ACCESS],
        "cpu_targets": [PUBLIC_CATALOG_ACCESS],
    }

    @extend_schema(
        summary="Discover available software catalog versions",
        description=(
            "Queries upstream sources (EESSI, Spack) for available catalog versions "
            "without creating anything. Returns detected versions and whether "
            "an update is available compared to existing database records."
        ),
        responses={200: serializers.SoftwareCatalogDiscoverSerializer(many=True)},
    )
    @action(detail=False, methods=["get"])
    def discover(self, request):
        catalog_sources = [
            {
                "name": "EESSI",
                "catalog_type": "binary_runtime",
                "detect": detect_eessi_version,
                "detect_args": [config.SOFTWARE_CATALOG_EESSI_API_URL],
            },
            {
                "name": "Spack",
                "catalog_type": "source_package",
                "detect": detect_spack_version,
                "detect_args": [config.SOFTWARE_CATALOG_SPACK_DATA_URL],
            },
        ]

        results = []
        for source in catalog_sources:
            entry = {
                "name": source["name"],
                "catalog_type": source["catalog_type"],
                "latest_version": None,
                "existing": False,
                "existing_version": None,
                "update_available": False,
            }

            try:
                entry["latest_version"] = source["detect"](*source["detect_args"])
            except Exception as e:
                logger.warning(f"Could not detect version for {source['name']}: {e}")
                entry["latest_version"] = None

            existing_versions = list(
                models.SoftwareCatalog.objects.filter(
                    name=source["name"],
                    catalog_type=source["catalog_type"],
                )
                .order_by("-modified")
                .values_list("version", flat=True)
            )
            if existing_versions:
                entry["existing"] = True
                # Newest-modified row for backward-compatible single field;
                # update_available when upstream is not among any stored versions.
                entry["existing_version"] = existing_versions[0]
                entry["update_available"] = (
                    entry["latest_version"] is not None
                    and entry["latest_version"] not in existing_versions
                )

            results.append(entry)

        response_serializer = serializers.SoftwareCatalogDiscoverSerializer(
            results, many=True
        )
        return Response(response_serializer.data)

    discover_permissions = [structure_permissions.is_staff]

    @extend_schema(
        summary="List CPU targets for a software catalog",
        description=(
            "Returns CPU family and microarchitecture choices for this catalog's "
            "version, taken from metadata.architectures_map. "
            "cpu_microarchitecture matches SoftwareTarget.target_subtype and the "
            "cpu_microarchitecture package filter, including vendor-prefixed "
            "paths such as intel/sapphirerapids. Does not scan package targets. "
            "Catalogs without an architectures map (for example Spack) return "
            "an empty list."
        ),
        responses={200: serializers.SoftwareCatalogCpuTargetSerializer(many=True)},
        filters=False,
    )
    @action(detail=True, methods=["get"], filter_backends=[], pagination_class=None)
    def cpu_targets(self, request, uuid=None):
        catalog = self.get_object()
        targets = cpu_targets_for_catalog(catalog)
        serializer = self.get_serializer(targets, many=True)
        return Response(serializer.data)

    cpu_targets_serializer_class = serializers.SoftwareCatalogCpuTargetSerializer

    @extend_schema(
        summary="Import a new software catalog",
        description=(
            "Creates a new catalog record and triggers async data loading via Celery. "
            "Returns 202 Accepted immediately. Staff only."
        ),
        request=serializers.SoftwareCatalogImportSerializer,
        responses={202: None},
    )
    @action(detail=False, methods=["post"])
    def import_catalog(self, request):
        serializer = serializers.SoftwareCatalogImportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        name = serializer.validated_data["name"]
        catalog_type = tasks.NAME_TO_CATALOG_TYPE[name]

        # Multiple versions of the same catalog name/type are allowed (e.g. EESSI
        # 2023.06 and 2026.06). Only block when this exact version already exists.
        try:
            if name == "EESSI":
                version = detect_eessi_version(config.SOFTWARE_CATALOG_EESSI_API_URL)
            else:
                version = detect_spack_version(config.SOFTWARE_CATALOG_SPACK_DATA_URL)
        except Exception as e:
            raise rf_exceptions.ValidationError(
                f"Could not detect upstream version for {name}: {e}"
            ) from e

        if models.SoftwareCatalog.objects.filter(
            name=name, catalog_type=catalog_type, version=version
        ).exists():
            raise rf_exceptions.ValidationError(
                f"A catalog with name={name}, version={version}, "
                f"and type={catalog_type} already exists."
            )

        tasks.import_software_catalog.delay(name, catalog_type)
        return Response(
            {"status": "importing", "name": name, "version": version},
            status=status.HTTP_202_ACCEPTED,
        )

    import_catalog_permissions = [structure_permissions.is_staff]
    import_catalog_serializer_class = serializers.SoftwareCatalogImportSerializer

    @extend_schema(
        request=None,
        summary="Trigger async update for an existing catalog",
        description=(
            "Triggers a Celery task to update the given catalog from its upstream source. "
            "Returns 202 Accepted immediately. Staff only."
        ),
        responses={202: None},
    )
    @action(detail=True, methods=["post"])
    def update_catalog(self, request, uuid=None):
        catalog = self.get_object()

        matched = tasks.catalog_config_for(catalog) is not None
        if not matched:
            raise rf_exceptions.ValidationError(
                f"No loader configuration found for {catalog.name} ({catalog.catalog_type})."
            )

        tasks.update_single_software_catalog.delay(catalog.uuid.hex)
        return Response(
            {"status": "updating", "catalog_uuid": str(catalog.uuid)},
            status=status.HTTP_202_ACCEPTED,
        )

    update_catalog_permissions = [structure_permissions.is_staff]


@extend_schema_view(
    list=extend_schema(
        summary="List software packages",
        description="Returns a paginated list of software packages available in the catalogs. Can be filtered by catalog, offering, or various package attributes.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a software package",
        description="Returns the details of a specific software package, including its description, homepage, and available versions.",
    ),
    create=extend_schema(
        summary="Create a software package",
        description="Creates a new software package within a catalog. Requires staff permissions.",
    ),
    update=extend_schema(
        summary="Update a software package",
        description="Updates an existing software package. Requires staff permissions.",
    ),
    partial_update=extend_schema(
        summary="Partially update a software package",
        description="Partially updates an existing software package. Requires staff permissions.",
    ),
    destroy=extend_schema(
        summary="Delete a software package",
        description="Deletes a software package. Requires staff permissions.",
    ),
)
class SoftwarePackageViewSet(
    FacetsMixin, PublicViewsetMixin, EagerLoadMixin, core_views.ActionsViewSet
):
    """ViewSet for SoftwarePackage model with standard DRF patterns."""

    queryset = models.SoftwarePackage.objects.select_related(
        "catalog"
    ).prefetch_related("versions__targets", "parent_softwares", "extensions")
    serializer_class = serializers.SoftwarePackageSerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = filters.SoftwarePackageFilter
    facet_fields = filters.SOFTWARE_PACKAGE_FACETS
    # Counts what list shows, to whoever list is open to.
    public_actions = ("list", "retrieve", "facets")

    unsafe_methods_permissions = [structure_permissions.is_staff]
    access_declarations = {
        "list": [PUBLIC_CATALOG_ACCESS],
        "retrieve": [PUBLIC_CATALOG_ACCESS],
        "facets": [PUBLIC_CATALOG_ACCESS],
    }


@extend_schema_view(
    list=extend_schema(
        summary="List software versions",
        description="Returns a paginated list of software versions. Can be filtered by package, catalog, offering, or CPU architecture.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a software version",
        description="Returns the details of a specific software version, including its release date and target count.",
    ),
    create=extend_schema(
        summary="Create a software version",
        description="Creates a new version for a software package. Requires staff permissions.",
    ),
    update=extend_schema(
        summary="Update a software version",
        description="Updates an existing software version. Requires staff permissions.",
    ),
    partial_update=extend_schema(
        summary="Partially update a software version",
        description="Partially updates an existing software version. Requires staff permissions.",
    ),
    destroy=extend_schema(
        summary="Delete a software version",
        description="Deletes a software version. Requires staff permissions.",
    ),
)
class SoftwareVersionViewSet(
    PublicViewsetMixin, EagerLoadMixin, core_views.ActionsViewSet
):
    """ViewSet for SoftwareVersion model with standard DRF patterns."""

    queryset = models.SoftwareVersion.objects.select_related(
        "package__catalog"
    ).prefetch_related("targets")
    serializer_class = serializers.SoftwareVersionSerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = filters.SoftwareVersionFilter

    unsafe_methods_permissions = [structure_permissions.is_staff]
    # resolve reads the same catalog data as list.
    public_actions = ("list", "retrieve", "resolve")
    access_declarations = {
        "list": [PUBLIC_CATALOG_ACCESS],
        "retrieve": [PUBLIC_CATALOG_ACCESS],
        "resolve": [PUBLIC_CATALOG_ACCESS],
    }

    @extend_schema(
        summary="Resolve software module names against an offering's catalogs",
        description=(
            "For each module name (Name/Version, e.g. GROMACS/2024.1-foss-2023b), "
            "returns the matching version among the software catalogs linked to "
            "the offering: matched on package name and module_version, falling "
            "back to version. Extension packages are not matched. When several "
            "versions match, an exact module_version match wins, then a version "
            "without a module_version, then one with a target for build, then "
            "the newest catalog. With build, the target whose location is or "
            "ends with it is returned too. Names without a match come back with "
            f"version null. At most {software_modules.MAX_MODULES} modules per "
            "request; duplicates are returned once. A read-only lookup: it is a "
            "POST only because that many module names do not fit in a URL."
        ),
        request=serializers.SoftwareModuleResolveSerializer,
        responses={200: serializers.ResolvedSoftwareModuleSerializer(many=True)},
        filters=False,
    )
    @action(detail=False, methods=["post"], filter_backends=[], pagination_class=None)
    def resolve(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        resolved = software_modules.resolve_modules(
            serializer.validated_data["offering_uuid"],
            serializer.validated_data["modules"],
            serializer.validated_data.get("build", ""),
        )
        response_serializer = serializers.ResolvedSoftwareModuleSerializer(
            resolved, many=True, context=self.get_serializer_context()
        )
        return Response(response_serializer.data)

    resolve_serializer_class = serializers.SoftwareModuleResolveSerializer
    # Not the staff-only unsafe_methods_permissions: resolve writes nothing.
    resolve_permissions = []


@extend_schema_view(
    list=extend_schema(
        summary="List software targets",
        description="Returns a paginated list of software targets, which represent specific builds of a software version for a given CPU architecture.",
    ),
    retrieve=extend_schema(
        summary="Retrieve a software target",
        description="Returns the details of a specific software target, including its CPU family, microarchitecture, and path.",
    ),
    create=extend_schema(
        summary="Create a software target",
        description="Creates a new target for a software version. Requires staff permissions.",
    ),
    update=extend_schema(
        summary="Update a software target",
        description="Updates an existing software target. Requires staff permissions.",
    ),
    partial_update=extend_schema(
        summary="Partially update a software target",
        description="Partially updates an existing software target. Requires staff permissions.",
    ),
    destroy=extend_schema(
        summary="Delete a software target",
        description="Deletes a software target. Requires staff permissions.",
    ),
)
class SoftwareTargetViewSet(
    PublicViewsetMixin, EagerLoadMixin, core_views.ActionsViewSet
):
    """ViewSet for SoftwareTarget model with standard DRF patterns."""

    queryset = models.SoftwareTarget.objects.select_related("version__package__catalog")
    serializer_class = serializers.SoftwareTargetSerializer
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = filters.SoftwareTargetFilter

    unsafe_methods_permissions = [structure_permissions.is_staff]
    access_declarations = {
        "list": [PUBLIC_CATALOG_ACCESS],
        "retrieve": [PUBLIC_CATALOG_ACCESS],
    }


class ProviderOfferingSoftwareCatalogMixin:
    """Software catalogs attached to a provider offering.

    Its actions are served under /api/marketplace-provider-offerings/: the
    composition root, waldur_mastermind.marketplace.provider_offerings, mixes
    it into ProviderOfferingViewSet, so the offering is looked up, and its
    visibility applied, as for every other action there.
    """

    @extend_schema(
        summary="Add a software catalog to an offering",
        description="Associates a software catalog with an offering and configures enabled CPU architectures.",
        request=serializers.OfferingSoftwareCatalogSerializer,
        responses={201: serializers.SoftwareCatalogUUIDSerializer},
    )
    @action(detail=True, methods=["post"])
    def add_software_catalog(self, request, uuid=None):
        offering: catalog_models.Offering = self.get_object()
        data = request.data.copy()
        data["offering"] = offering.uuid.hex
        serializer = serializers.OfferingSoftwareCatalogSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(
            {"uuid": serializer.instance.uuid},
            status=status.HTTP_201_CREATED,
        )

    add_software_catalog_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    add_software_catalog_serializer_class = (
        serializers.OfferingSoftwareCatalogSerializer
    )

    @extend_schema(
        summary="Update software catalog configuration",
        description="Updates the configuration of a software catalog associated with an offering, such as enabled architectures or partition.",
        request=serializers.OfferingSoftwareCatalogUpdateSerializer,
        responses={200: serializers.OfferingSoftwareCatalogSerializer},
    )
    @action(
        detail=True,
        methods=["patch"],
    )
    def update_software_catalog(self, request, uuid=None):
        offering = self.get_object()
        offering_catalog_uuid = request.data.get("offering_catalog_uuid")
        try:
            offering_catalog = models.OfferingSoftwareCatalog.objects.get(
                uuid=offering_catalog_uuid, offering=offering
            )
        except models.OfferingSoftwareCatalog.DoesNotExist:
            return Response(
                {"error": "Software catalog association not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = serializers.OfferingSoftwareCatalogUpdateSerializer(
            offering_catalog, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        updated_catalog = serializer.save()

        response_serializer = serializers.OfferingSoftwareCatalogSerializer(
            updated_catalog, context=self.get_serializer_context()
        )
        return Response(response_serializer.data)

    update_software_catalog_serializer_class = (
        serializers.OfferingSoftwareCatalogUpdateSerializer
    )

    update_software_catalog_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]

    @extend_schema(
        summary="Remove a software catalog from an offering",
        description="Disassociates a software catalog from an offering.",
        request=serializers.RemoveSoftwareCatalogSerializer,
        responses={204: None},
    )
    @action(
        detail=True,
        methods=["post"],
    )
    def remove_software_catalog(self, request, uuid=None):
        offering = self.get_object()
        offering_catalog_uuid = request.data.get("offering_catalog_uuid")
        try:
            offering_catalog = models.OfferingSoftwareCatalog.objects.get(
                uuid=offering_catalog_uuid, offering=offering
            )
        except models.OfferingSoftwareCatalog.DoesNotExist:
            return Response(
                {"error": "Software catalog association not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        offering_catalog.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    remove_software_catalog_serializer_class = (
        serializers.RemoveSoftwareCatalogSerializer
    )

    remove_software_catalog_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
