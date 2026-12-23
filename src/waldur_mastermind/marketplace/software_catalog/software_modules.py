"""Resolving software module names against an offering's catalogues.

Software usage is reported per Lmod module name, such as
``GROMACS/2024.1-foss-2023b``. To show catalogue details next to it, a module
name is matched to a ``SoftwareVersion`` of a catalogue linked to the
offering: on package name and ``module_version``, falling back to
``version``. Every lookup is batched over the whole list of names, so the
number of queries does not grow with it.
"""

import re
from collections import defaultdict
from dataclasses import dataclass, field

from django.db.models import Q

from waldur_mastermind.marketplace.catalog import models as catalog_models

from . import models

MAX_MODULES = 200


def split_module_name(module_name: str) -> tuple[str, str]:
    """Split an Lmod module name into package name and module version.

    EESSI modules use flat ``Name/Version`` naming, e.g.
    ``GROMACS/2024.1-foss-2023b`` → (``GROMACS``, ``2024.1-foss-2023b``).
    Hierarchical names (``Compiler/GCC/12.3.0/OpenMPI/4.1.5``) are not
    supported: everything after the first ``/`` is taken as the version.
    """
    name, _, version = module_name.partition("/")
    return name, version


def version_sort_key(version: str) -> tuple:
    """Natural ordering key for catalogue version strings.

    Upstream versions are not PEP 440 (``2023b``, ``1.2.3-beta``), so numbers
    compare numerically and everything else by text: ``2024.10`` > ``2024.9``.
    """
    return tuple(
        (int(part), "") if part.isdigit() else (-1, part.lower())
        for part in re.findall(r"\d+|[A-Za-z]+", version)
    )


def target_matches_build(target: models.SoftwareTarget, build: str) -> bool:
    """Whether a target is the given build.

    A build is either the target's full location or its trailing part, such as
    EESSI's software subdirectory ``x86_64/amd/zen3`` for
    ``/cvmfs/software.eessi.io/versions/2023.06/software/linux/x86_64/amd/zen3``.
    """
    build = build.strip("/")
    location = target.location.rstrip("/")
    return bool(build) and (location == build or location.endswith("/" + build))


@dataclass
class ResolvedModule:
    module: str
    version: models.SoftwareVersion | None = None
    target: models.SoftwareTarget | None = None
    has_gpu_build: bool = False
    newer_versions: list[dict] = field(default_factory=list)


def resolve_modules(
    offering: catalog_models.Offering, module_names: list[str], build: str = ""
) -> list[ResolvedModule]:
    """Resolve module names to catalogue versions of the offering.

    Only catalogues linked to the offering are searched, and extension
    packages are never matched, since a module is always a top-level package.
    Names are returned in the given order, without duplicates; a name without
    a match keeps ``version=None``.
    """
    module_names = list(dict.fromkeys(module_names))
    results = [ResolvedModule(module=name) for name in module_names]

    wanted = {}
    for result in results:
        name, version = split_module_name(result.module)
        if name and version:
            wanted[result.module] = (name, version)
    if not wanted:
        return results

    candidates = models.SoftwareVersion.objects.filter(
        package__catalog__offerings__offering=offering,
        package__is_extension=False,
        package__name__in={name for name, _ in wanted.values()},
    ).filter(
        Q(module_version__in={version for _, version in wanted.values()})
        | Q(version__in={version for _, version in wanted.values()})
    )
    candidates = list(candidates.select_related("package__catalog"))
    by_name = defaultdict(list)
    for candidate in candidates:
        by_name[candidate.package.name].append(candidate)

    # The target each candidate has for the build, looked up before choosing
    # among candidates: a build path can name the catalogue the job ran from.
    build_targets = {}
    if build:
        for target in models.SoftwareTarget.objects.filter(
            version__in=candidates
        ).order_by("id"):
            if target_matches_build(target, build):
                build_targets.setdefault(target.version_id, target)

    for result in results:
        if result.module not in wanted:
            continue
        name, version = wanted[result.module]
        matches = [
            candidate
            for candidate in by_name[name]
            if version in (candidate.module_version, candidate.version)
        ]
        if not matches:
            continue
        # Stable sorts, least significant first. In order of precedence: an
        # exact module_version match, then a version without a module_version
        # (the whole identity of a Spack-style version), then a version built
        # for the requested build, then the newest catalogue; the rest is only
        # for determinism.
        matches.sort(key=lambda candidate: (candidate.module_version, candidate.pk))
        matches.sort(
            key=lambda candidate: version_sort_key(candidate.package.catalog.version),
            reverse=True,
        )
        matches.sort(key=lambda candidate: candidate.pk not in build_targets)
        matches.sort(
            key=lambda candidate: (
                candidate.module_version != version,
                candidate.module_version != "",
            )
        )
        result.version = matches[0]
        result.target = build_targets.get(result.version.pk)

    matched = [(result, result.version) for result in results if result.version]
    if not matched:
        return results

    package_ids = {version.package_id for _, version in matched}
    gpu_packages = set(
        models.SoftwareTarget.objects.filter(version__package_id__in=package_ids)
        .exclude(gpu_architectures=[])
        .values_list("version__package_id", flat=True)
        .distinct()
    )

    package_versions = defaultdict(list)
    for row in models.SoftwareVersion.objects.filter(package_id__in=package_ids).values(
        "uuid", "package_id", "version", "module_version"
    ):
        package_versions[row["package_id"]].append(row)

    for result, matched_version in matched:
        package_id = matched_version.package_id
        result.has_gpu_build = package_id in gpu_packages
        current = version_sort_key(matched_version.version)
        result.newer_versions = sorted(
            (
                row
                for row in package_versions[package_id]
                if version_sort_key(row["version"]) > current
            ),
            key=lambda row: (
                version_sort_key(row["version"]),
                row["module_version"],
            ),
            reverse=True,
        )
    return results
