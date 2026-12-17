# Marketplace Software Catalogs

This guide covers the software catalog system in Waldur's marketplace, including support for EESSI (European Environment for Scientific Software Installations), Spack, and other software catalogs.

## Overview

The software catalog system allows marketplace offerings to expose large collections of scientific and HPC software packages from external catalogs. Instead of manually tracking individual software installations, offerings can reference comprehensive software catalogs with thousands of packages. Waldur supports multiple catalog sources including:

- **EESSI**: Binary runtime environment with pre-compiled HPC software
- **Spack**: Source-based package manager for scientific computing
- **Future support**: conda-forge, modules, and custom catalogs

## Architecture

### Unified Catalog Loader Framework

Waldur uses a unified catalog loader framework that provides:

- **BaseCatalogLoader**: Abstract base class for all catalog loaders
- **EESSICatalogLoader**: Loader for EESSI catalogs from new API format
- **SpackCatalogLoader**: Loader for Spack catalogs from repology.json format
- **Extensible design**: Support for additional catalog types

### Data Models

The system uses relational models for efficient storage and querying:

- **SoftwareCatalog**: Represents a software catalog (e.g., EESSI 2023.06, Spack 2024.12)
- **SoftwarePackage**: Individual software packages within catalogs
- **SoftwareVersion**: Specific versions of packages
- **SoftwareTarget**: Architecture/platform-specific installations or build variants
- **OfferingSoftwareCatalog**: Links offerings to available catalogs

### Catalog Types

- **binary_runtime**: Pre-compiled software ready to use (EESSI)
- **source_package**: Source packages requiring compilation (Spack)
- **package_manager**: Traditional package managers (future: conda, pip)
- **environment_module**: Module-based software stacks

## Loading Software Catalogs

### EESSI Catalog Loading

The EESSI loader uses the new EESSI API format which supports both main software packages and extensions (Python packages, R packages, etc.).

#### Load EESSI Catalog

```bash
# Load EESSI catalog (dry run first to see what will be created)
DJANGO_SETTINGS_MODULE=waldur_core.server.settings uv run waldur load_eessi_catalog --dry-run

# Load the actual catalog with extensions
DJANGO_SETTINGS_MODULE=waldur_core.server.settings uv run waldur load_eessi_catalog

# Load without extensions
DJANGO_SETTINGS_MODULE=waldur_core.server.settings uv run waldur load_eessi_catalog --no-extensions

# Update existing catalog with new data
DJANGO_SETTINGS_MODULE=waldur_core.server.settings uv run waldur load_eessi_catalog --update-existing
```

#### EESSI Command Options

- `--catalog-name`: Name of the software catalog (default: EESSI)
- `--catalog-version`: EESSI version (auto-detected from API if not provided)
- `--api-url`: Base URL for EESSI API (default: <https://www.eessi.io/api_data/data/>)
- `--extensions/--no-extensions`: Include/exclude extension packages (default: include)
- `--dry-run`: Show what would be done without making changes
- `--update-existing`: Update existing catalog data if it exists

### Spack Catalog Loading

The Spack loader supports the repology.json format from packages.spack.io, providing access to thousands of scientific computing packages.

#### Load Spack Catalog

```bash
# Load Spack catalog (dry run first to see what will be created)
DJANGO_SETTINGS_MODULE=waldur_core.server.settings uv run waldur load_spack_catalog --dry-run

# Load the actual catalog
DJANGO_SETTINGS_MODULE=waldur_core.server.settings uv run waldur load_spack_catalog

# Load with custom data URL
DJANGO_SETTINGS_MODULE=waldur_core.server.settings uv run waldur load_spack_catalog \
  --data-url "https://custom.spack.site/data/repology.json"

# Update existing catalog
DJANGO_SETTINGS_MODULE=waldur_core.server.settings uv run waldur load_spack_catalog --update-existing
```

#### Spack Command Options

- `--catalog-name`: Name of the software catalog (default: Spack)
- `--catalog-version`: Spack version (auto-detected from data timestamp if not provided)
- `--data-url`: URL for Spack repology.json data
- `--dry-run`: Show what would be done without making changes
- `--update-existing`: Update existing catalog data if it exists

### What Gets Created

Both management commands create:

- **SoftwareCatalog** entry with detected version and metadata
- **SoftwarePackage** entries for each software package
- **SoftwareVersion** entries for each package version
- **SoftwareTarget** entries for architecture/platform combinations or build variants

> **Management commands vs daily task:** Management commands (`load_eessi_catalog`, `load_spack_catalog`) will create new catalog records if none exist. The daily automated task (`update_software_catalogs`) only updates existing catalog records — it never creates new ones. This prevents orphaned catalogs from being auto-created when no offering references them.

## Automated Catalog Updates

Waldur provides automated daily updates for software catalogs through Celery tasks.

### Configuration Settings

Configure automated updates through the settings:

#### EESSI Settings

- `SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED`: Enable automated EESSI updates (default: **false**)
- `SOFTWARE_CATALOG_EESSI_VERSION`: EESSI version to load (auto-detect if empty)
- `SOFTWARE_CATALOG_EESSI_API_URL`: Base URL for EESSI API data
- `SOFTWARE_CATALOG_EESSI_INCLUDE_EXTENSIONS`: Include Python/R extensions (default: true)

#### Spack Settings

- `SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED`: Enable automated Spack updates (default: **false**)
- `SOFTWARE_CATALOG_SPACK_VERSION`: Spack version to load (auto-detect if empty)
- `SOFTWARE_CATALOG_SPACK_DATA_URL`: URL for Spack repology.json data

#### General Settings

- `SOFTWARE_CATALOG_UPDATE_EXISTING_PACKAGES`: Update existing packages during refresh (default: true)
- `SOFTWARE_CATALOG_CLEANUP_ENABLED`: Enable automatic cleanup of old catalog data (default: true)
- `SOFTWARE_CATALOG_RETENTION_DAYS`: Number of days to retain catalogs that have not been successfully updated (default: 90)

### Scheduled Updates

The `update_software_catalogs` task runs daily at 3 AM and:

1. **Updates only existing catalogs**: The task never creates new catalog records. If no catalog exists in the database for a given name/type, the task skips it with a warning. Create catalogs first via the API, management commands, or the `discover` / `import_catalog` endpoints.
2. **Per-catalog opt-out**: Catalogs with `auto_update_enabled` set to `false` are skipped. If every catalog of a source is opted out, the task reports it as skipped with reason `auto_update_disabled`.
3. **Multi-version catalogs**: When several rows share a name/type (EESSI releases such as `2023.06` / `2026.06`, or Spack snapshot dates), **each version is refreshed independently**. The version string is never rewritten; import a new upstream version to add another row.
4. **Independent Processing**: Each catalog source is updated independently - failures don't affect other sources
5. **Configuration Validation**: Validates settings before attempting updates
6. **Error Isolation**: Individual catalog failures are logged but don't prevent other updates
7. **Comprehensive Logging**: Detailed logging for monitoring and troubleshooting

`import_catalog` creates the upstream-detected version when that exact `(name, version, type)` is not already stored. Another EESSI/Spack version already in the database does **not** block the import.

> **Note:** Both `SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED` and `SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED` default to `false`. Enable them explicitly after creating the initial catalog records.

### Scheduled Cleanup

The `cleanup_old_software_catalogs` task runs daily at 4 AM (after updates) when `SOFTWARE_CATALOG_CLEANUP_ENABLED` is true:

1. **True duplicates only**: Rows that share the same `(name, version, catalog_type, owner)` — for example two EESSI `2026.06` catalogs — are collapsed to the newest row. Offering links are remapped when safe. **Distinct versions are never collapsed** (EESSI `2023.06` and `2026.06` both remain).
2. **Retention**: A catalog whose `last_successful_update` is older than `SOFTWARE_CATALOG_RETENTION_DAYS` is deleted only if all of these hold:
    - no offering or partition links to it;
    - its source's daily update is enabled (`SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED` / `SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED`);
    - its `auto_update_enabled` is `true`.

    A catalog that nothing refreshes keeps its import date, so it is treated as pinned rather than stale. A linked catalog that has fallen out of the retention window is kept, and the task logs a warning for it.

A catalog pushed through the API (see [Pushed Catalogs](#pushed-catalogs-and-installation-state)) has no upstream source: only pushes refresh it. Retention cleanup deletes one when no push has loaded into it within `SOFTWARE_CATALOG_RETENTION_DAYS` (or, if none ever loaded, it was created before that), no push is waiting to load, and no offering links to it (a link to a partition is an offering link too). A pushed catalog still linked is kept however old it is; its owner can delete it (see [Ownership and Visibility](#ownership-and-visibility)).

### Manual Trigger

You can manually trigger catalog updates:

```bash
# Trigger all enabled catalog updates
DJANGO_SETTINGS_MODULE=waldur_core.server.settings uv run waldur celery call marketplace.update_software_catalogs
```

## Associate Catalogs with Offerings

Link the loaded software catalogs to your marketplace offerings:

```bash
# Find your offering and catalog UUIDs
# List offerings and catalogs using REST API
curl "https://your-waldur.example.com/api/marketplace-provider-offerings/"
curl "https://your-waldur.example.com/api/marketplace-software-catalogs/"

# Associate catalog with offering via API
curl -X POST "https://your-waldur.example.com/api/marketplace-provider-offerings/<offering_uuid>/add_software_catalog/" \
  -H "Authorization: Token your-token" \
  -H "Content-Type: application/json" \
  -d '{
    "catalog": "<catalog_uuid>",
    "enabled_cpu_family": ["x86_64", "aarch64"],
    "enabled_cpu_microarchitectures": ["generic"]
  }'
```

## Understanding Software Catalog Targets

### EESSI Architecture Targets

EESSI provides software optimized for different CPU architectures and microarchitectures:

#### Common CPU Targets

- `x86_64/generic` - General x86_64 compatibility
- `x86_64/intel/haswell` - Intel Haswell and newer
- `x86_64/intel/skylake_avx512` - Intel Skylake with AVX-512
- `x86_64/amd/zen2` - AMD Zen2 architecture
- `x86_64/amd/zen3` - AMD Zen3 architecture
- `aarch64/generic` - General ARM64 compatibility
- `aarch64/neoverse_n1` - ARM Neoverse N1 cores

#### EESSI Extension Support

The new EESSI API format includes support for extension packages:

- **Python packages**: NumPy, SciPy, TensorFlow, PyTorch, etc.
- **R packages**: Bioconductor, CRAN packages
- **Perl modules**: CPAN modules
- **Ruby gems**: Scientific Ruby libraries
- **Octave packages**: Signal processing, optimization

Extensions are linked to their parent software packages via a many-to-many relationship. A single extension can belong to multiple parents (e.g., `adwaita-icon-theme` can be an extension of both GTK3 and GTK4). The EESSI loader collects parent information from all versions of an extension, not just the first.

### Spack Build Variants

Spack supports flexible build configurations through targets:

#### Target Types

- `build_variant/default` - Standard build configuration
- `platform/windows` - Windows-compatible packages
- `external/system` - System-provided packages (detectable)
- `build_system/build-tool` - Build tools and compilers

#### Spack Categories

- `build-tools` - Compilers, build systems, make tools
- `detectable` - Externally provided packages
- `windows` - Windows compatibility
- Custom categories based on package metadata

### Why Targets Matter

1. **Performance**: Architecture-specific builds can be 20-50% faster
2. **Compatibility**: Ensures software runs on target hardware
3. **Instruction Sets**: Leverages specific CPU features (AVX, NEON, etc.)
4. **HPC Requirements**: Critical for scientific computing workloads
5. **Build Flexibility**: Spack provides multiple build configurations

## Available API Endpoints

The software catalog system provides the following API endpoints:

- **marketplace-software-catalogs**: View and manage software catalogs
- **marketplace-software-packages**: Browse software packages within catalogs
- **marketplace-software-versions**: View software versions for packages
- **marketplace-software-targets**: View architecture-specific installations

### Discover Available Catalog Versions

Staff users can check what catalog versions are available upstream without creating anything:

```bash
curl "https://your-waldur.example.com/api/marketplace-software-catalogs/discover/" \
  -H "Authorization: Token your-token"
```

Example response:

```json
[
  {
    "name": "EESSI",
    "catalog_type": "binary_runtime",
    "latest_version": "2025.06",
    "existing": true,
    "existing_version": "2024.01",
    "update_available": true
  },
  {
    "name": "Spack",
    "catalog_type": "source_package",
    "latest_version": "2026.01.15",
    "existing": false,
    "existing_version": null,
    "update_available": false
  }
]
```

| Field | Type | Description |
|-------|------|-------------|
| `name` | string | Catalog name (EESSI or Spack) |
| `catalog_type` | string | Catalog type identifier |
| `latest_version` | string or null | Detected upstream version, null if detection failed |
| `existing` | boolean | Whether a catalog record exists in the database |
| `existing_version` | string or null | Version of the existing catalog record |
| `update_available` | boolean | True when upstream version differs from existing |

This endpoint makes lightweight HTTP calls to the upstream sources (EESSI API, Spack repology) to detect the latest version. It does not download package data or modify the database. Requires staff permissions.

### CPU targets for an offering

`GET /api/marketplace-software-catalogs/{uuid}/cpu_targets/` returns the CPU choices for **that catalog's version**. It reads `metadata.architectures_map` and does not scan package targets.

Use the response when linking a catalog to an offering. Store `cpu_family` in `enabled_cpu_family` and `cpu_microarchitecture` in `enabled_cpu_microarchitectures`. The microarchitecture value is `SoftwareTarget.target_subtype` (for example `intel/sapphirerapids`, `amd/zen3`, `generic`), which is also the `cpu_microarchitecture` list filter.

`full_arch` is the hardware path from the map (for example `x86_64/intel/graniterapids`). When a map value points at a different build, `cpu_microarchitecture` follows that build so package filters still match imported targets.

Catalogs without an architectures map, including Spack, return `[]`. The same empty list is returned when `catalog.version` is not a key in `architectures_map`.

### Software offered in the HPC workspace and AI assistant

When a user looks for software for a job, Waldur offers a version from a linked EESSI catalog only if it will load on the chosen partition:

- The link's `enabled_cpu_family` and `enabled_cpu_microarchitectures` limit which builds count. Short values saved by older clients (`zen3`) match the full subtype (`amd/zen3`).
- The partition's `cpu_arch` is resolved through the catalog's `architectures_map` to the build EESSI loads on those nodes (in EESSI 2023.06, `x86_64/amd/zen5` uses the `x86_64/amd/zen4` build), and the version needs a target for that build. A target without a microarchitecture counts as a build for the whole family. A CPU the map lists with no build gets no EESSI software; a CPU the map does not list (or a catalog without a map) is matched on its family only.
- When the partition declares `gpu_arch`, versions with GPU builds must include it. CPU-only versions are still offered.
- A link that tracks installation offers only the versions marked installed for it, in any catalog type. An extension (numpy in Python) is offered when one of its parent packages has a version installed for the link.

For other catalogs, a version built only for other CPU families is not offered; versions without CPU targets, such as Spack recipes, always are.

A catalog counts as EESSI when its type is `binary_runtime` and either its name is `EESSI` or its metadata carries the loader's `architectures_map`. Renaming an imported catalog therefore keeps its `module load EESSI/<version>` line and its daily refresh. A pushed catalog never counts as EESSI, whatever its name or metadata.

Before a job is submitted, Waldur warns (without blocking) when the job loads more than one EESSI version, and when a `module load` or `spack load` line names catalog software that is not offered on the partition. A bare name (`GROMACS`) or a version without its toolchain suffix (`GROMACS/2024.1`) counts as offered when a matching build is. Modules the linked catalogs do not know, such as the site's own, are not checked.

`supports_cpu_target_restrictions` on the catalog (list, retrieve, and the nested catalog inside an offering) is `true` only for `binary_runtime`. Spack (`source_package`) is `false`. Use that flag to show or hide the CPU fields. An empty `cpu_targets` list on a catalog where the flag is `true` means this version has no map entries, not that CPU restrictions do not apply.

```bash
curl "https://your-waldur.example.com/api/marketplace-software-catalogs/<catalog_uuid>/cpu_targets/"
```

```json
[
  {
    "cpu_family": "x86_64",
    "cpu_microarchitecture": "intel/sapphirerapids",
    "full_arch": "x86_64/intel/sapphirerapids"
  }
]
```

### Software Catalog Management Actions

Offering-software catalog associations are managed through offering actions:

- `add_software_catalog`: Associate a catalog with an offering
- `update_software_catalog`: Update catalog configuration for an offering
- `remove_software_catalog`: Remove catalog association from offering

These actions are available on the `marketplace-provider-offerings` endpoint.

## API Usage

### Browse Available Catalogs

```bash
# List all software catalogs
curl "https://your-waldur.example.com/api/marketplace-software-catalogs/"

# Filter catalogs by name
curl "https://your-waldur.example.com/api/marketplace-software-catalogs/?name=EESSI"
```

Example response:

```json
{
  "count": 1,
  "results": [
    {
      "url": "https://your-waldur.example.com/api/marketplace-software-catalogs/abc-123/",
      "uuid": "abc-123-def-456",
      "name": "EESSI",
      "version": "2023.06",
      "source_url": "https://software.eessi.io/",
      "description": "European Environment for Scientific Software Installations",
      "package_count": 582
    }
  ]
}
```

### Browse Software Packages

```bash
# List packages in a catalog
curl "https://your-waldur.example.com/api/marketplace-software-packages/?catalog_uuid=abc-123-def-456"

# Search for specific software by name
curl "https://your-waldur.example.com/api/marketplace-software-packages/?name=sampleapp"

# Search across name, description, and versions
curl "https://your-waldur.example.com/api/marketplace-software-packages/?query=computing"

# Filter by offering and catalog version
curl "https://your-waldur.example.com/api/marketplace-software-packages/?offering_uuid=def-456&catalog_version=2023.06"

# Filter by extension type (e.g., packages with Python extensions)
curl "https://your-waldur.example.com/api/marketplace-software-packages/?extension_type=python"

# Filter by extension name (e.g., packages bundling numpy)
curl "https://your-waldur.example.com/api/marketplace-software-packages/?extension_name=numpy"

# Filter extensions by parent package UUID
curl "https://your-waldur.example.com/api/marketplace-software-packages/?parent_software_uuid=parent-uuid"

# Order by catalog version
curl "https://your-waldur.example.com/api/marketplace-software-packages/?o=catalog_version"
```

Example response:

```json
{
  "count": 582,
  "results": [
    {
      "url": "https://your-waldur.example.com/api/marketplace-software-packages/package-uuid/",
      "uuid": "package-uuid",
      "name": "SampleApp",
      "description": "Scientific computing application...",
      "homepage": "https://example.com/sampleapp",
      "catalog": "abc-123-def-456",
      "version_count": 12
    }
  ]
}
```

### Package Detail with Nested Versions and Targets

When viewing package details, the response includes nested versions with their targets and EESSI-specific metadata:

```bash
# Get package detail with nested versions and targets
curl "https://your-waldur.example.com/api/marketplace-software-packages/package-uuid/"
```

Example detailed response:

```json
{
  "uuid": "package-uuid",
  "name": "GROMACS",
  "description": "Molecular dynamics simulation package...",
  "homepage": "https://www.gromacs.org/",
  "catalog": "abc-123-def-456",
  "is_extension": false,
  "parent_softwares": [],
  "version_count": 2,
  "extension_count": 0,
  "versions": [
    {
      "uuid": "version-uuid-1",
      "version": "2024.4",
      "release_date": "2024-01-15",
      "module": {
        "full_module_name": "GROMACS/2024.4-foss-2023b",
        "module_name": "GROMACS",
        "module_version": "2024.4-foss-2023b"
      },
      "required_modules": [
        {
          "full_module_name": "EESSI/2023.06",
          "module_name": "EESSI",
          "module_version": "2023.06"
        },
        {
          "full_module_name": "GCCcore/13.2.0",
          "module_name": "GCCcore",
          "module_version": "13.2.0"
        }
      ],
      "extensions": [
        {"type": "python", "name": "gmxapi", "version": "0.4.2"}
      ],
      "toolchain": {"name": "foss", "version": "2023b"},
      "toolchain_families_compatibility": ["2023b_foss"],
      "targets": [
        {
          "uuid": "target-uuid-1",
          "target_type": "cpu_architecture",
          "target_name": "x86_64",
          "target_subtype": "generic",
          "location": "/cvmfs/software.eessi.io/versions/2023.06/software/linux/x86_64/generic",
          "gpu_architectures": ["nvidia/cc70", "nvidia/cc80", "nvidia/cc90"]
        },
        {
          "uuid": "target-uuid-2",
          "target_type": "cpu_architecture",
          "target_name": "aarch64",
          "target_subtype": "generic",
          "location": "/cvmfs/software.eessi.io/versions/2023.06/software/linux/aarch64/generic",
          "gpu_architectures": []
        }
      ]
    }
  ]
}
```

#### Version Response Fields (EESSI)

| Field | Type | Description |
|-------|------|-------------|
| `module` | object | Structured module information with `full_module_name`, `module_name`, `module_version` |
| `required_modules` | array | List of required module objects with structured info |
| `extensions` | array | Bundled extensions (e.g., Python packages) with `type`, `name`, `version` |
| `toolchain` | object | Toolchain info with `name` and `version` |
| `toolchain_families_compatibility` | array | List of compatible toolchain families |
| `targets` | array | Available architecture targets |

### Browse Software Versions

```bash
# Get versions for a package
curl "https://your-waldur.example.com/api/marketplace-software-versions/?package_uuid=package-uuid"

# Filter by CPU family
curl "https://your-waldur.example.com/api/marketplace-software-versions/?package_uuid=package-uuid&cpu_family=x86_64"
```

### Browse Installation Targets

```bash
# Get available targets for a version
curl "https://your-waldur.example.com/api/marketplace-software-targets/?version_uuid=version-uuid"

# Filter by CPU family
curl "https://your-waldur.example.com/api/marketplace-software-targets/?cpu_family=x86_64"

# Filter by CPU microarchitecture
curl "https://your-waldur.example.com/api/marketplace-software-targets/?cpu_microarchitecture=generic"

# Repeat a CPU filter to match any of several values
curl "https://your-waldur.example.com/api/marketplace-software-targets/?cpu_microarchitecture=amd/zen3&cpu_microarchitecture=intel/sapphirerapids"
```

`cpu_family` and `cpu_microarchitecture` take several values on the package, version and target lists; a row matches if it has a target for any of them.

### GPU Architecture Filtering

Software targets include a `gpu_architectures` field — a flat list of GPU architectures the target supports (e.g., `["nvidia/cc70", "nvidia/cc80", "nvidia/cc90"]`). This field is extracted from the nested `metadata["gpu_arch"]` structure for efficient filtering.

#### Filter Packages by GPU Support

```bash
# Find packages with GPU-enabled builds
curl "https://your-waldur.example.com/api/marketplace-software-packages/?has_gpu=true"

# Find packages without GPU support
curl "https://your-waldur.example.com/api/marketplace-software-packages/?has_gpu=false"

# Find packages supporting a specific GPU architecture
curl "https://your-waldur.example.com/api/marketplace-software-packages/?gpu_arch=nvidia/cc90"
```

#### Filter Versions by GPU Support

```bash
# Find versions with GPU-enabled builds
curl "https://your-waldur.example.com/api/marketplace-software-versions/?has_gpu=true"

# Find versions for a specific GPU architecture
curl "https://your-waldur.example.com/api/marketplace-software-versions/?gpu_arch=nvidia/cc70"
```

#### Filter Targets by GPU Support

```bash
# Find targets with GPU architectures
curl "https://your-waldur.example.com/api/marketplace-software-targets/?has_gpu=true"

# Find targets supporting a specific GPU architecture
curl "https://your-waldur.example.com/api/marketplace-software-targets/?gpu_arch=nvidia/cc80"
```

#### GPU Architecture in Responses

Target responses include the `gpu_architectures` field:

```json
{
  "uuid": "target-uuid",
  "target_type": "cpu_architecture",
  "target_name": "x86_64",
  "target_subtype": "generic",
  "location": "/cvmfs/software.eessi.io/versions/2023.06/software/linux/x86_64/generic",
  "gpu_architectures": ["nvidia/cc70", "nvidia/cc80", "nvidia/cc90"],
  "metadata": {
    "full_arch": "x86_64/generic",
    "gpu_arch": {
      "x86_64/generic": ["nvidia/cc70", "nvidia/cc80", "nvidia/cc90"]
    }
  }
}
```

| Field | Type | Description |
|-------|------|-------------|
| `gpu_architectures` | array of strings | Flat list of supported GPU architectures (e.g., `nvidia/cc70`, `amd/gfx90a`) |
| `has_gpu` | boolean filter | Filter by presence/absence of GPU support |
| `gpu_arch` | string filter | Filter by specific GPU architecture string |

## Linking Catalogs to Offerings

### Associate Catalog with Offering

Offering-software catalog associations are managed through offering actions, not a separate endpoint:

```bash
# Add software catalog to offering
curl -X POST "https://your-waldur.example.com/api/marketplace-provider-offerings/{offering_uuid}/add_software_catalog/" \
  -H "Authorization: Token your-token" \
  -H "Content-Type: application/json" \
  -d '{
    "catalog": "catalog-uuid",
    "enabled_cpu_family": ["x86_64", "aarch64"],
    "enabled_cpu_microarchitectures": ["generic"]
  }'
```

A pushed catalog can be linked only to offerings of the organization that owns it, except by staff; see [Ownership and Visibility](#ownership-and-visibility).

### Update Offering Software Catalog Configuration

```bash
# Update software catalog configuration for an offering
curl -X PATCH "https://your-waldur.example.com/api/marketplace-provider-offerings/{offering_uuid}/update_software_catalog/" \
  -H "Authorization: Token your-token" \
  -H "Content-Type: application/json" \
  -d '{
    "offering_catalog_uuid": "offering-catalog-uuid",
    "enabled_cpu_family": ["x86_64", "aarch64"],
    "enabled_cpu_microarchitectures": ["generic", "amd/zen3"]
  }'
```

### Remove Software Catalog from Offering

```bash
# Remove software catalog from offering
curl -X POST "https://your-waldur.example.com/api/marketplace-provider-offerings/{offering_uuid}/remove_software_catalog/" \
  -H "Authorization: Token your-token" \
  -H "Content-Type: application/json" \
  -d '{
    "offering_catalog_uuid": "offering-catalog-uuid"
  }'
```

### Query Offering Software

```bash
# Get offering details with associated software catalogs
curl "https://your-waldur.example.com/api/marketplace-provider-offerings/{offering_uuid}/"

# Get software packages available for an offering
curl "https://your-waldur.example.com/api/marketplace-software-packages/?offering_uuid=offering-uuid"
```

## Pushed Catalogs and Installation State

Staff, or an offering's managers and its organization's owners, can create and fill a catalog in one call instead of loading it from an upstream source, typically from a site agent that publishes the software its cluster offers. Offering managers record which versions of a linked catalog are installed.

### Push a Catalog

`push_catalog` takes staff, or `SOFTWARE_CATALOG.PUSH` on the offering the push names (see [Push Without a Staff Account](#push-without-a-staff-account)). A pushed catalog is identified by `(name, version, catalog_type)` within the organization of the offering the push names (see [Ownership and Visibility](#ownership-and-visibility)). A push into an existing catalog of the same identity updates it, and with `sync: true` replaces its content, so give each cluster's catalog its own name within the organization. Another organization may push the same name: it gets its own catalog. The identity of a catalog an upstream loader manages, including one loaded with `--catalog-name`, cannot be pushed. The names `EESSI` and `Spack` are reserved for those loaders under any type and in any case (`eessi` is refused too). To mark the installed versions of a linked EESSI catalog, use `set_software_availability` instead.

```bash
curl -X POST "https://your-waldur.example.com/api/marketplace-software-catalogs/push_catalog/" \
  -H "Authorization: Token staff-token" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Cluster A software",
    "version": "2026.10",
    "catalog_type": "binary_runtime",
    "description": "Modules installed on cluster A",
    "sync": true,
    "offering_uuid": "offering-uuid",
    "tracks_installation": true,
    "packages": [
      {
        "name": "GROMACS",
        "homepage": "https://www.gromacs.org/",
        "versions": [
          {
            "version": "2024.1",
            "module_version": "2024.1-foss-2023b",
            "targets": [
              {"target_type": "cpu_architecture", "target_name": "x86_64", "target_subtype": "amd/zen3"}
            ]
          },
          {"version": "2025.1", "module_version": "2025.1-foss-2024a", "installed": false}
        ]
      }
    ]
  }'
```

- The payload mirrors the loader dataclasses (`software_catalog/loaders/base.py`): packages → versions → targets. Extensions set `is_extension` and name their parents, which must be top-level packages of the same payload.
- A homepage that is not a valid URL of at most 200 characters is dropped; it does not reject the push.
- The catalog is created if it does not exist, owned by the organization of `offering_uuid`. With `offering_uuid`, it is linked to the offering if it is not linked yet. Anyone but staff must name `offering_uuid` and hold `SOFTWARE_CATALOG.PUSH` on that offering, its organization or its service provider.
- The payload is validated, stored, and loaded by the `marketplace.load_pushed_software_catalog` Celery task. The response is `202` with `catalog_uuid` and `offering_catalog_uuid` (null without `offering_uuid`); the outcome appears in the catalog's `last_update_attempt`, `last_successful_update` and `update_errors`.
- The catalog's `description`, `source_url` and `metadata` are set from each payload, so every chunk carries them.
- Existing packages, versions and targets are updated to the payload. With `sync: true`, those absent from it are deleted; with `sync: false` they are kept. A package listed with no versions keeps no versions under `sync: true`; upstream refreshes, which also sync, treat such a package the same way.
- `tracks_installation` (requires `offering_uuid`) is applied to the offering's link when the payload loads, not when it is accepted. On a tracking link, each pushed top-level version is recorded as installed, or not installed with `"installed": false`, in the same transaction as the load, so the link never tracks installation without that state. Unset, the link's setting is left as it is.
- Payloads pushed before the previous one is loaded are loaded in order, so a large catalog can be pushed in chunks with `sync: false`; an extension goes in the same chunk as its parents. A payload with `sync: true` replaces the content pushed before it. If it fails to load, it replaces nothing: the pushes before it load as if it had not been sent, from the previous `sync: true` payload or the oldest one, and its error is in `update_errors`. The `tracks_installation` and `installed` state those earlier pushes carried for their offerings is still applied, against the content that loads and before any later push for the same offering, so the later push wins.
- `SOFTWARE_CATALOG_PUSH_MAX_CATALOGS` (default 20, `0` for no limit) bounds the number of pushed catalogs an organization owns. A push that would create one more returns 400; pushes into existing catalogs, and staff pushes, are not limited.
- `SOFTWARE_CATALOG_PUSH_MAX_ENTRIES` (default 100000) bounds the number of packages, versions and targets in one push. The request body is also bounded by the reverse proxy in front of the API: the Helm chart's API ingress accepts 10 MB. Entries vary a lot in size; EESSI's top-level modules take about 0.5 KB each, its extensions about 1.5 KB, so a push near the entry limit needs a larger proxy limit or chunks.
- A pushed catalog is refreshed only by later pushes. `cleanup_old_software_catalogs` expires one that no push has loaded within `SOFTWARE_CATALOG_RETENTION_DAYS` once no offering links it and no push is waiting to load (see [Scheduled Cleanup](#scheduled-cleanup)).

### Push Without a Staff Account

A push for an offering is authorized by `SOFTWARE_CATALOG.PUSH`, held on that offering, its organization or its service provider. `permissions.yaml` grants it to offering managers, organization owners and service provider managers, so a site agent's account pushes for the offerings it manages with no extra grant. A deployment can remove it from those roles with `drop_permissions` in `permissions-override.yaml`, or give it to a narrower role in `custom-roles.yaml` (see [Assign to Roles via permissions.yaml](waldur-permissions.md#2-assign-to-roles-via-permissionsyaml)).

A personal access token for the agent lists `SOFTWARE_CATALOG.PUSH`. It may be bound to the offering it pushes for when the role is held on that offering (an offering manager); a token bound to the offering cannot use a role held on its organization.

The permission says for which offerings an account may publish; ownership says which catalogs it may write. A site-wide role that carries `SOFTWARE_CATALOG.PUSH` pushes for every offering, into catalogs owned by each offering's organization, so grant it site-wide only to an account trusted with every provider's catalogs.

### Ownership and Visibility

A push that creates a catalog makes the organization of the offering it names the catalog's owner. The owner never changes. A push looks its catalog up by name, version and type among the catalogs of that organization, so two organizations pushing `Cluster XYZ 2026` get two catalogs and neither learns of the other.

| Who | Pushes to the catalog | Links it to an offering | Deletes it |
|---|---|---|---|
| Staff | When the push names an offering of the owner (a staff push without an offering reaches only the catalog of that name with no owner) | Any offering | Always |
| Holder of `SOFTWARE_CATALOG.PUSH` on an offering (offering manager, organization owner, service provider manager) | When that offering belongs to the owner | The offering the push names, if it belongs to the owner, through the push itself | Only when held on the owning organization or its service provider |
| Holder of `OFFERING.UPDATE` on an offering | Never, without the push permission | Offerings of the owner, with `add_software_catalog`, if they can see the catalog: a member of the owning organization always can, an offering manager only through an offering they see that links it. A catalog they cannot see is refused as an unknown UUID. | Never |

- Every offering of the owner pushes to and links its catalog, so two clusters of one provider can share one catalog. Two offerings of the same provider that push the same name write into the same catalog.
- An organization owns at most `SOFTWARE_CATALOG_PUSH_MAX_CATALOGS` pushed catalogs (default 20). An agent that puts a date into the catalog name or version therefore stops at the limit instead of adding a catalog every night.
- Deleting a catalog deletes its links to offerings. An offering manager alone cannot delete one, because the catalog may be linked to other offerings of the organization.
- A catalog no push created (EESSI, Spack), or that staff pushed without an offering, has no owner. Catalogs without an owner share one namespace: a staff push without an offering writes into the one of that name, and only staff can push to or delete it. A catalog no push created is linked to any offering, as before.
- When the owning organization is deleted, its pushed catalogs are deleted with it.

A pushed catalog lists what one cluster offers, so it is shown where its offerings are. The catalog, package, version and target endpoints, including `cpu_targets`, show:

- Catalogs no push created, to everyone who may browse the marketplace (anonymous visitors too, while `ANONYMOUS_USER_CAN_VIEW_OFFERINGS` is on).
- A pushed catalog to anyone who can see an offering it is linked to, in the marketplace (the same rule as the public offering list, organization groups included) or as staff of that offering's provider. The software of a public offering is therefore visible before ordering, and that of a private offering stays as private as the offering.
- A pushed catalog to members of the organization that owns it, including when it is linked to no offering yet.
- Everything to staff and support.

A catalog hidden from the caller is not found by UUID.

Catalogs carry `owner_uuid` and `owner_name`. To list the catalogs an organization's offerings may link, as in an "Add catalog" picker, filter with `linkable_by_customer_uuid`: catalogs no push created and those the organization owns. `pushed` and `owner_customer_uuid` filter on each half.

```bash
curl "https://your-waldur.example.com/api/marketplace-software-catalogs/?linkable_by_customer_uuid=customer-uuid"
```

### Record What Is Installed

Installation state is kept per offering link, so a shared catalog such as EESSI can be linked and only the locally installed versions marked. The caller needs `OFFERING.UPDATE` or `SOFTWARE_CATALOG.PUSH` on the offering, its organization or its service provider (an offering manager, organization owner or service provider manager), so a site agent's token scoped to pushing can record it too. `tracks_installation: true` switches tracking on for the link in the same transaction; it can also be set on the link with `update_software_catalog`.

```bash
curl -X POST "https://your-waldur.example.com/api/marketplace-provider-offerings/{offering_uuid}/set_software_availability/" \
  -H "Authorization: Token your-token" \
  -H "Content-Type: application/json" \
  -d '{
    "offering_catalog_uuid": "offering-catalog-uuid",
    "tracks_installation": true,
    "sync": true,
    "items": [
      {"module": "GROMACS/2024.1-foss-2023b", "installed": true},
      {"package": "Python", "version": "3.12.1", "installed": false}
    ]
  }'
```

- An item names a version by Lmod module name or by package and version. Both match among the catalog's top-level packages on `module_version` first; without such a match, a version string names every version with that `version`, so `GROMACS 2024.1` covers all of its builds.
- With `sync: true`, versions not named by the call become not installed. On a tracking link, a version never named is not installed.
- The response counts the versions marked installed and not installed and returns `unmatched` items; they are not an error. The same size limit applies to `items`.
- A link that does not track installation rejects the call unless it sets `tracks_installation: true`; until then every version of it counts as available.
- Switching tracking off, with a push or `update_software_catalog`, deletes the link's installation state. Switched back on, the link starts from nothing installed.

### Read Installation State

Package and version payloads carry `installed` when the request has `offering_uuid`: `true` or `false` on a tracking link, `null` otherwise. A package is installed when any of its versions is; nested versions carry their own state. Extension packages are never matched by availability items, so they are `null` and follow their parent.

```bash
# Versions not installed for an offering
curl "https://your-waldur.example.com/api/marketplace-software-versions/?offering_uuid=offering-uuid&installed=false"

# Packages with at least one installed version
curl "https://your-waldur.example.com/api/marketplace-software-packages/?offering_uuid=offering-uuid&installed=true"
```

The `installed` filter requires `offering_uuid`. Extensions, and rows of catalogs whose link does not track installation, match neither `true` nor `false`.

An `offering_uuid` of an offering the caller can neither order nor manage reads as an unknown one: the `offering_uuid` and `installed` filters return an empty list and `installed` is `null`, so a private offering's software and catalog links stay as private as the offering.

The `cpu_family` and `cpu_microarchitecture` filters count a version of a pushed catalog without CPU targets, as pushed from a cluster's module tree, as available on every CPU (upstream versions without CPU targets, such as Spack's, match no CPU filter), and a CPU target without a microarchitecture as matching every `cpu_microarchitecture` value. Send `cpu_family` as well to keep such targets to their family.

## Catalog Management Commands

### Available Commands

The software catalog system provides management commands for different catalog types:

- **load_eessi_catalog**: Load EESSI catalogs using the new API format
- **load_spack_catalog**: Load Spack catalogs from repology.json format

### Common Command Features

All catalog loading commands support:

- `--dry-run`: Preview changes without modifying the database
- `--update-existing`: Update existing packages and versions
- Automatic version detection from source data
- Comprehensive error handling and logging
- Statistics reporting on created/updated records

### Data Loading Process

The unified catalog loader framework follows this process:

1. **Validation**: Verify command arguments and connectivity
2. **Fetch**: Download catalog data from remote sources
3. **Transform**: Convert source format to unified data models
4. **Load**: Create or update database records
5. **Report**: Provide statistics and completion status

Both loaders handle:

- **Extension packages**: Link child packages to one or more parent software packages
- **Multiple architectures**: Support diverse target platforms
- **Metadata preservation**: Store catalog-specific information
- **Error recovery**: Continue processing despite individual failures

## Permissions

### Catalog Management (Staff Only)

- **SoftwareCatalog**: Only staff can create/modify catalogs through the CRUD endpoints; pushed catalogs are created by `push_catalog` (see [Pushed Catalogs and Installation State](#pushed-catalogs-and-installation-state)), and the organization that owns one may delete it
- **SoftwarePackage**: Only staff can manage package information
- **SoftwareVersion**: Only staff can manage version data
- **SoftwareTarget**: Only staff can manage target information
- **Discover endpoint**: Only staff can query upstream sources for available versions

### Offering Integration (Offering Managers)

- **OfferingSoftwareCatalog**: Offering managers can associate catalogs with their offerings through offering actions (`add_software_catalog`, `update_software_catalog`, `remove_software_catalog`)
- **Pushed catalogs and installation state**: Staff, or holders of `SOFTWARE_CATALOG.PUSH` on an offering of the organization that owns the catalog, push catalogs with `push_catalog`; offering managers and site agents record installed versions with `set_software_availability`
- **Reading catalogs**: catalogs no push created are public; a pushed catalog is shown to who can see an offering it is linked to and to its owning organization

## Integration Details

### EESSI API Format

The EESSI loader uses the dict-based format from [EESSI API PR #11](https://github.com/EESSI/api_data/pull/11) with structured objects for `module` and `required_modules`:

```json
{
  "timestamp": "2026-01-27T10:00:00Z",
  "architectures_map": {
    "2023.06": ["x86_64/generic", "aarch64/generic", "x86_64/zen3"]
  },
  "software": {
    "GROMACS": {
      "description": "Molecular dynamics simulation package",
      "homepage": "https://www.gromacs.org/",
      "categories": ["chem"],
      "versions": [
        {
          "version": "2024.4",
          "cpu_arch": ["x86_64/generic", "aarch64/generic"],
          "gpu_arch": {
            "x86_64/generic": ["nvidia/cc70", "nvidia/cc80", "nvidia/cc90"]
          },
          "toolchain": {"name": "foss", "version": "2023b"},
          "toolchain_families_compatibility": ["2023b_foss"],
          "module": {
            "full_module_name": "GROMACS/2024.4-foss-2023b",
            "module_name": "GROMACS",
            "module_version": "2024.4-foss-2023b"
          },
          "required_modules": [
            {
              "full_module_name": "EESSI/2023.06",
              "module_name": "EESSI",
              "module_version": "2023.06"
            },
            {
              "full_module_name": "GCCcore/13.2.0",
              "module_name": "GCCcore",
              "module_version": "13.2.0"
            }
          ],
          "extensions": [
            {"type": "python", "name": "gmxapi", "version": "0.4.2"}
          ]
        }
      ]
    }
  }
}
```

#### Key Fields

| Field | Type | Description |
|-------|------|-------------|
| `module` | object | Structured module info: `full_module_name`, `module_name`, `module_version` |
| `required_modules` | array of objects | Each with `full_module_name`, `module_name`, `module_version` |
| `gpu_arch` | object | Map of CPU arch to GPU arch lists (e.g., `{"x86_64/generic": ["nvidia/cc70"]}`) |
| `extensions` | array | Bundled packages with `type`, `name`, `version` |
| `toolchain_families_compatibility` | array | Compatible toolchain families (e.g., `"2023b_foss"`) |

#### Extension Structure

In the EESSI API, each version of an extension references its parent software. The loader collects parent references from **all** versions, so an extension that references different parents across versions will be linked to all of them via the `parent_softwares` many-to-many relationship.

```json
{
  "timestamp": "2026-01-27T10:00:00Z",
  "software": {
    "numpy": {
      "description": "Fundamental package for array computing with Python",
      "homepage": "https://numpy.org/",
      "categories": ["math", "lib"],
      "versions": [
        {
          "version": "1.26.0",
          "cpu_arch": ["x86_64/generic"],
          "parent_software": {"name": "SciPy-bundle", "version": "2023.11"},
          "module": {
            "full_module_name": "SciPy-bundle/2023.11-gfbf-2023b",
            "module_name": "SciPy-bundle",
            "module_version": "2023.11-gfbf-2023b"
          },
          "required_modules": [
            {
              "full_module_name": "EESSI/2023.06",
              "module_name": "EESSI",
              "module_version": "2023.06"
            }
          ]
        }
      ]
    }
  }
}
```

The Waldur API response for extension packages includes a list of parent software objects:

```json
{
  "uuid": "extension-uuid",
  "name": "numpy",
  "is_extension": true,
  "parent_softwares": [
    {"uuid": "parent-uuid-1", "name": "SciPy-bundle", "url": "https://..."},
    {"uuid": "parent-uuid-2", "name": "Python", "url": "https://..."}
  ]
}
```

### Spack Repology Format

Spack uses the repology.json format from packages.spack.io:

```json

{
  "last_update": "2024-12-02 10:00:00",
  "num_packages": 8000,
  "packages": {
    "cmake": {
      "summary": "A cross-platform, open-source build system",
      "homepages": ["https://cmake.org"],
      "categories": ["build-tools"],
      "licenses": ["BSD-3-Clause"],
      "maintainers": ["kitware-spack"],
      "version": [
        {
          "version": "3.28.1",
          "downloads": ["https://github.com/Kitware/CMake/releases/download/v3.28.1/cmake-3.28.1.tar.gz"]
        }
      ],
      "dependencies": ["openssl", "ncurses"]
    }
  }
}

```

### Catalog Metadata Comparison

| Feature | EESSI | Spack |
|---------|-------|-------|
| **Format** | New API (JSON) | Repology (JSON) |
| **Type** | Binary runtime | Source packages |
| **Architecture Support** | CPU-specific builds | Build variants |
| **Extensions** | Python, R, Perl, etc. | Dependencies only |
| **Toolchain Info** | Full toolchain details | Build dependencies |
| **Installation Paths** | CVMFS paths | Download URLs |
| **Categories** | Scientific domains | Package types |
| **Updates** | API timestamp | Git commit date |

## SLURM Partitions and Software Catalogs

For detailed information about SLURM partition configuration and their integration with software catalogs, see the dedicated [Marketplace SLURM Partitions](marketplace-slurm-partitions.md) guide.

This includes:
- SLURM partition model configuration
- Partition management APIs (add, update, remove)
- Partition-specific software catalog associations
- CPU/GPU architecture targeting for different partitions
- Connecting software GPU requirements to partition capabilities
