"""The recovery plan of an infosystem, derived before anyone presses Recover.

From the manifest a recovery would carry (the newest complete package's, or
the current one while there is none) and the policy, the stages a recovery
passes, in order:

1. ``transfer``: the package from the store to the target;
2. ``restore``: the volumes imported on the target;
3. ``boot-<n>``: one stage per level of the depends-on DAG (§6.4), with the
   startup gates on the edges into the level. When the manifest gives its
   components roles, the boot is in two phases (§9.6): ``infrastructure``,
   every component that is not web or application and depends on none,
   transitively; then the ``before-applications`` gates; then
   ``applications``, the web and application components and whatever
   depends on them. Without roles the gates follow the whole boot;
4. ``checks``: the application-level checks (§8.2);
5. ``handover``: the cut-over to the recovered system.

The policy's gates (gates.py) sit between them at their positions.

Each stage carries an estimate and the basis of it: ``measured-validation``
(the last validation run's level durations), ``measured-backup`` (the rate
the last backup moved the package at), ``descriptor`` (the target's
capability descriptor, §10.5) or ``default`` (a figure of this module, said
so). The total is compared with the RTO, and what a recovery would miss is
listed as gaps.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from .. import enums, models
from . import durations, gates
from . import manifest as manifest_module
from . import timing as dr_timing

MEASURED_VALIDATION = "measured-validation"
MEASURED_BACKUP = "measured-backup"
DESCRIPTOR = "descriptor"
DEFAULT = "default"
BASES = (MEASURED_VALIDATION, MEASURED_BACKUP, DESCRIPTOR, DEFAULT)

GAP_SECRET_WITHOUT_SOURCE = "secret-without-source"
GAP_COMPONENT_WITHOUT_CHECKS = "component-without-checks"
GAP_SINGLE_POINT_OF_FAILURE = "single-point-of-failure"
GAP_NO_TARGET_PROFILE = "no-target-profile"
GAP_NO_PACKAGE = "no-package"
GAP_KINDS = (
    GAP_SECRET_WITHOUT_SOURCE,
    GAP_COMPONENT_WITHOUT_CHECKS,
    GAP_SINGLE_POINT_OF_FAILURE,
    GAP_NO_TARGET_PROFILE,
    GAP_NO_PACKAGE,
)

# Figures used where nothing better is known; a stage resting on one says so.
DEFAULT_TRANSFER_MBPS = 50
DEFAULT_RESTORE_SECONDS_PER_COMPONENT = 120
DEFAULT_BOOT_SECONDS_PER_LEVEL = 180
DEFAULT_CHECKS_SECONDS = 300
DEFAULT_HANDOVER_SECONDS = 900
DEFAULT_GATE_SECONDS = 900

MB = 1_000_000
GIB = 1024**3

PHASE_INFRASTRUCTURE = enums.DRRecoveryPhases.INFRASTRUCTURE
PHASE_APPLICATIONS = enums.DRRecoveryPhases.APPLICATIONS
PHASES = enums.DRRecoveryPhases.ALL
# The manifest roles a recovery boots after the before-applications gates.
APPLICATION_ROLES = ("web", "application")


@dataclass
class Measured:
    """What earlier runs measured: the package's size, the rate its backup
    moved it at, and the duration of each level of the last validation."""

    package_size_bytes: int | None = None
    backup_mbps: float | None = None
    validation_seconds: dict = field(default_factory=dict)


def _stage(
    key,
    title,
    seconds,
    basis,
    components=(),
    notes=(),
    kind=enums.DRPlanRowTypes.STEP,
    gate=None,
    phase=None,
):
    return {
        "key": key,
        "kind": kind,
        "title": title,
        "components": list(components),
        "estimate_seconds": max(0, int(round(seconds))),
        "basis": basis,
        "notes": list(notes),
        "gate": gate,
        "phase": phase,
    }


def _gate_stage(entry: dict) -> dict:
    kind = entry.get("kind")
    if kind == enums.DRGateKinds.APPROVAL:
        count = entry.get("approvalsRequired", 1)
        need = ngettext(
            "Waits for %(count)s approval.",
            "Waits for %(count)s distinct approvals.",
            count,
        ) % {"count": count}
    elif kind == enums.DRGateKinds.SECRET:
        count = entry.get("confirmationsRequired", 1)
        need = ngettext(
            "Waits for %(count)s confirmation of each of %(secrets)s.",
            "Waits for %(count)s confirmations of each of %(secrets)s.",
            count,
        ) % {"count": count, "secrets": ", ".join(entry.get("secrets") or [])}
    else:
        need = _("Waits for a manual step to be completed.")
    notes = [need]
    if entry.get("timeoutSeconds"):
        notes.append(
            _("The recovery fails if it waits longer than %(timeout)s.")
            % {"timeout": durations.normalize(entry["timeoutSeconds"])}
        )
    return _stage(
        f"gate-{entry.get('id')}",
        entry.get("title", ""),
        DEFAULT_GATE_SECONDS,
        DEFAULT,
        notes=notes,
        kind=enums.DRPlanRowTypes.GATE,
        gate=entry.get("id"),
    )


def rto_of(manifest: dict, rto_seconds: int | None) -> int | None:
    """The policy's RTO, or the one the manifest states."""
    if rto_seconds:
        return rto_seconds
    label = ((manifest.get("metadata") or {}).get("labels") or {}).get("rto")
    try:
        return durations.parse(label) if label else None
    except ValueError:
        return None


def _levels(spec: dict) -> list[list[str]]:
    components = [
        c["name"] for c in spec.get("components", []) if c.get("type") != "external"
    ]
    edges = {name: set() for name in components}
    for relationship in spec.get("relationships", []):
        if (
            relationship.get("type") == "depends-on"
            and relationship.get("from") in edges
            and relationship.get("to") in edges
        ):
            edges[relationship["from"]].add(relationship["to"])
    depth = manifest_module.dependency_levels(edges, components)
    boot_order = {
        c["name"]: (c.get("restore") or {}).get("bootOrder", 0)
        for c in spec.get("components", [])
    }
    levels = []
    for level in range(max(depth.values(), default=-1) + 1):
        names = [name for name in components if depth[name] == level]
        # bootOrder breaks ties within a level (§6.4).
        levels.append(sorted(names, key=lambda n: (boot_order.get(n, 0), n)))
    return levels


def has_roles(spec: dict) -> bool:
    return any(
        c.get("role") for c in spec.get("components", []) if c.get("type") != "external"
    )


def boot_steps(spec: dict) -> list[dict]:
    """The boot of ``spec`` in run order, one step per level of each phase:
    ``level`` its level in the dependency DAG (1: depends on nothing),
    ``phase`` infrastructure or applications (§9.6), None when no component
    has a role, and ``components`` the components it boots. The
    infrastructure phase holds every component that is neither web nor
    application and whose dependency closure holds neither; the
    applications phase the rest. Raises ManifestError on a cycle."""
    levels = _levels(spec)
    if not has_roles(spec):
        return [
            {"level": index + 1, "phase": None, "components": names}
            for index, names in enumerate(levels)
            if names
        ]
    roles = {
        c["name"]: c.get("role")
        for c in spec.get("components", [])
        if c.get("type") != "external"
    }
    edges = {name: set() for name in roles}
    for relationship in spec.get("relationships", []):
        if (
            relationship.get("type") == "depends-on"
            and relationship.get("from") in edges
            and relationship.get("to") in edges
        ):
            edges[relationship["from"]].add(relationship["to"])
    applications = {name for name, role in roles.items() if role in APPLICATION_ROLES}

    def closure(name):
        seen, stack = set(), [name]
        while stack:
            for target in edges[stack.pop()]:
                if target not in seen:
                    seen.add(target)
                    stack.append(target)
        return seen

    late = {
        name for name in roles if name in applications or closure(name) & applications
    }
    steps = []
    for phase, wanted in ((PHASE_INFRASTRUCTURE, False), (PHASE_APPLICATIONS, True)):
        for index, names in enumerate(levels):
            chosen = [n for n in names if (n in late) == wanted]
            if chosen:
                steps.append({"level": index + 1, "phase": phase, "components": chosen})
    return steps


def level_index(steps: list[dict], level: int) -> int | None:
    """Where a before-level gate of ``level`` stops: before the first boot
    step, in run order, of that level or a deeper one. None when the boot
    has no such level: the gate then stops after the last level (§9.6)."""
    return next(
        (index for index, step in enumerate(steps) if step["level"] >= level), None
    )


def applications_index(steps: list[dict]) -> int:
    """Where the before-applications gates stop: before the first step of
    the applications phase, or after the whole boot when there is none."""
    return next(
        (
            index
            for index, step in enumerate(steps)
            if step["phase"] == PHASE_APPLICATIONS
        ),
        len(steps),
    )


def boot_estimate(levels, measured: Measured) -> tuple[float, str]:
    """A boot level's estimate and its basis: the last validation's
    infrastructure level shared among the levels, else a default."""
    infrastructure = measured.validation_seconds.get(
        enums.DRValidationLevels.INFRASTRUCTURE
    )
    if infrastructure is not None and levels:
        return infrastructure / len(levels), MEASURED_VALIDATION
    return DEFAULT_BOOT_SECONDS_PER_LEVEL, DEFAULT


def _application_checks(spec: dict) -> list[dict]:
    for level in (spec.get("validation") or {}).get("levels", []):
        if level.get("name") == "application":
            return level.get("checks") or []
    return []


def _gaps(spec: dict, levels, gate_entries) -> list[dict]:
    gaps = []
    covered = {
        name
        for entry in gate_entries
        if entry.get("kind") == enums.DRGateKinds.SECRET
        for name in entry.get("secrets") or []
    }
    for secret in spec.get("secretsRequired") or []:
        if secret.get("name") not in covered:
            gaps.append(
                {
                    "kind": GAP_SECRET_WITHOUT_SOURCE,
                    "subject": secret.get("name", ""),
                    "detail": _(
                        "No secret gate has custodians confirm this secret: "
                        "nothing in the recovery says who supplies it."
                    ),
                }
            )
    checked = {
        str(check.get("target", "")).split(":")[0]
        for check in _application_checks(spec)
    }
    for level in levels:
        for name in level:
            if name not in checked:
                gaps.append(
                    {
                        "kind": GAP_COMPONENT_WITHOUT_CHECKS,
                        "subject": name,
                        "detail": _(
                            "No application-level check targets it: a torn or "
                            "partial capture of it would pass every other check."
                        ),
                    }
                )
    # Components serving the same dependents are replicas of one another; a
    # depended-on component with no replica is a single point of failure.
    dependents = {}
    for relationship in spec.get("relationships", []):
        if relationship.get("type") == "depends-on":
            dependents.setdefault(relationship.get("to"), set()).add(
                relationship.get("from")
            )
    groups = {}
    for target, sources in dependents.items():
        groups.setdefault(frozenset(sources), []).append(target)
    for sources, targets in sorted(groups.items(), key=lambda item: item[1]):
        if len(targets) == 1:
            gaps.append(
                {
                    "kind": GAP_SINGLE_POINT_OF_FAILURE,
                    "subject": targets[0],
                    "detail": _(
                        "%(sources)s depend on it and nothing else serves them: "
                        "if it does not come back, neither do they."
                    )
                    % {"sources": ", ".join(sorted(sources))},
                }
            )
    return gaps


def derive(
    manifest: dict,
    descriptor: dict | None = None,
    rto_seconds: int | None = None,
    measured: Measured | None = None,
) -> dict:
    """The recovery plan of ``manifest`` on the target ``descriptor``
    describes. A pure function: the measurements come in ``measured``."""
    measured = measured or Measured()
    spec = manifest.get("spec") or {}
    rto = rto_of(manifest, rto_seconds)
    result = {
        "target": (descriptor or {}).get("metadata", {}).get("name", ""),
        "stages": [],
        "estimate_seconds": 0,
        "rto_seconds": rto,
        "within_rto": None,
        "gaps": [],
        "errors": [],
        "notes": [],
    }
    try:
        levels = _levels(spec)
    except manifest_module.ManifestError as e:
        result["errors"] = e.problems
        return result
    components = [name for level in levels for name in level]
    throughput = (descriptor or {}).get("throughput") or {}

    gate_entries = gates.manifest_gates(manifest, enums.DROperations.RECOVER)
    by_position = {position: [] for position in enums.DRGatePositions.values}
    for entry in gate_entries:
        if entry.get("position") in by_position:
            by_position[entry["position"]].append(entry)
    by_position = {
        position: [_gate_stage(entry) for entry in entries]
        for position, entries in by_position.items()
    }
    level_gates = [
        entry
        for entry in gate_entries
        if entry.get("position") == enums.DRGatePositions.BEFORE_LEVEL
    ]

    stages = list(by_position[enums.DRGatePositions.BEFORE_TRANSFER])

    # Transfer: the package's bytes over the target's import rate, else the
    # rate the backup moved them at.
    size = measured.package_size_bytes or (
        sum(
            disk.get("sizeGiB", 0)
            for component in spec.get("components", [])
            if component.get("type") == "vm"
            for disk in component.get("disks", [])
        )
        * GIB
    )
    import_rate = (throughput.get("importMBps") or {}).get("value")
    if import_rate:
        rate, basis = import_rate, DESCRIPTOR
        note = _("%(size).1f GiB at the target's %(rate)s MB/s import rate.") % {
            "size": size / GIB,
            "rate": import_rate,
        }
    elif measured.backup_mbps:
        rate, basis = measured.backup_mbps, MEASURED_BACKUP
        note = _(
            "%(size).1f GiB at %(rate).1f MB/s, the rate the last backup moved it at."
        ) % {"size": size / GIB, "rate": measured.backup_mbps}
    else:
        rate, basis = DEFAULT_TRANSFER_MBPS, DEFAULT
        note = _(
            "%(size).1f GiB at an assumed %(rate)s MB/s: the target publishes "
            "no throughput."
        ) % {"size": size / GIB, "rate": DEFAULT_TRANSFER_MBPS}
    stages.append(
        _stage(
            "transfer",
            _("Transfer the package"),
            size / MB / rate,
            basis,
            notes=[note],
        )
    )

    # Restore: the target's fixed overhead per restore, else a default per
    # component.
    overhead = throughput.get("fixedOverheadSeconds")
    if overhead is not None:
        restore = _stage(
            "restore",
            _("Restore the volumes"),
            overhead,
            DESCRIPTOR,
            components,
            [_("The target's fixed overhead of a restore.")],
        )
    else:
        restore = _stage(
            "restore",
            _("Restore the volumes"),
            DEFAULT_RESTORE_SECONDS_PER_COMPONENT * len(components),
            DEFAULT,
            components,
            [
                _("An assumed %(seconds)s s per component.")
                % {"seconds": DEFAULT_RESTORE_SECONDS_PER_COMPONENT}
            ],
        )
    stages.append(restore)
    stages += by_position[enums.DRGatePositions.AFTER_RESTORE]

    # Boot, level by level.
    relationships = spec.get("relationships", [])
    steps = boot_steps(spec)
    if not has_roles(spec):
        result["notes"].append(
            _(
                "The manifest gives its components no roles: the "
                "before-applications gates follow the whole boot."
            )
        )
    boot_stages = []
    for number, step in enumerate(steps, start=1):
        level = step["components"]
        notes = []
        for relationship in relationships:
            gate = relationship.get("startupGate")
            if relationship.get("from") in level and gate:
                if gate.get("check") == "none":
                    notes.append(
                        _(
                            "%(from)s follows %(to)s unchecked: the ordering "
                            "cannot be verified."
                        )
                        % {"from": relationship["from"], "to": relationship["to"]}
                    )
                else:
                    notes.append(
                        _("%(from)s waits for %(target)s (%(check)s, up to %(limit)s).")
                        % {
                            "from": relationship["from"],
                            "target": gate.get("target"),
                            "check": gate.get("check"),
                            "limit": durations.normalize(gate.get("timeoutSeconds"))
                            or _("no limit"),
                        }
                    )
        seconds, basis = boot_estimate(levels, measured)
        boot_stages.append(
            _stage(
                f"boot-{number}",
                _("Boot level %(level)s") % {"level": number},
                seconds,
                basis,
                level,
                sorted(set(notes)),
                phase=step["phase"],
            )
        )
    # Before each boot step, the before-level gates of its level (those of
    # a level the boot does not reach follow it), then, before the first
    # step of the applications phase, the before-applications gates; after
    # the whole boot when there is none.
    before = {index: [] for index in range(len(steps) + 1)}
    for entry in level_gates:
        index = level_index(steps, entry.get("level") or 0)
        before[len(steps) if index is None else index].append(_gate_stage(entry))
    split = applications_index(steps)
    for index in range(len(steps) + 1):
        stages += before[index]
        if index == split:
            stages += by_position[enums.DRGatePositions.BEFORE_APPLICATIONS]
        if index < len(steps):
            stages.append(boot_stages[index])
    stages += by_position[enums.DRGatePositions.BEFORE_CHECKS]

    checks = _application_checks(spec)
    application = measured.validation_seconds.get(enums.DRValidationLevels.APPLICATION)
    if not checks:
        stages.append(
            _stage(
                "checks",
                _("Application checks"),
                0,
                DEFAULT,
                notes=[
                    _(
                        "No application-level checks: nothing shows the recovered "
                        "system works before it is handed over."
                    )
                ],
            )
        )
    elif application is not None:
        stages.append(
            _stage(
                "checks",
                _("Application checks"),
                application,
                MEASURED_VALIDATION,
                notes=[
                    ngettext(
                        "%(count)s check, as long as the last validation's.",
                        "%(count)s checks, as long as the last validation's.",
                        len(checks),
                    )
                    % {"count": len(checks)}
                ],
            )
        )
    else:
        stages.append(
            _stage(
                "checks",
                _("Application checks"),
                DEFAULT_CHECKS_SECONDS,
                DEFAULT,
                notes=[
                    ngettext(
                        "%(count)s check; no validation has timed it yet.",
                        "%(count)s checks; no validation has timed them yet.",
                        len(checks),
                    )
                    % {"count": len(checks)}
                ],
            )
        )
    stages += by_position[enums.DRGatePositions.BEFORE_HANDOVER]

    cutover = ((spec.get("launchModes") or {}).get("recovery") or {}).get(
        "dnsCutover"
    ) or {}
    stages.append(
        _stage(
            "handover",
            _("Hand over"),
            DEFAULT_HANDOVER_SECONDS,
            DEFAULT,
            notes=[_("The DNS cut-over is manual.")] if cutover.get("manual") else [],
        )
    )

    total = sum(stage["estimate_seconds"] for stage in stages)
    result.update(
        stages=stages,
        estimate_seconds=total,
        within_rto=(total <= rto) if rto else None,
        gaps=_gaps(spec, levels, gate_entries),
    )
    if descriptor is None:
        result["gaps"].append(
            {
                "kind": GAP_NO_TARGET_PROFILE,
                "subject": "",
                "detail": _(
                    "No DR profile with a capability descriptor: nothing says "
                    "what the target can honor or how fast it imports."
                ),
            }
        )
    return result


def rto_row(plan: dict) -> dict | None:
    """The plan's total against the RTO, as a pre-flight row."""
    rto = plan.get("rto_seconds")
    if not rto or not plan.get("stages"):
        return None
    total = plan["estimate_seconds"]
    bases = sorted({stage["basis"] for stage in plan["stages"]})
    if bases == [DEFAULT]:
        support = "unknown"
    else:
        support = "faithful" if total <= rto else "unsupported"
    values = {"hours": total / 3600, "rto": durations.normalize(rto)}
    if support == "unsupported":
        why = _(
            "~%(hours).1f h to recover against a declared %(rto)s: the restore "
            "cannot meet its own RTO"
        )
    elif support == "unknown":
        why = _(
            "~%(hours).1f h to recover against a declared %(rto)s: every stage "
            "rests on default figures"
        )
    else:
        why = _("~%(hours).1f h to recover against a declared %(rto)s")
    return {
        "area": "rto",
        "item": ngettext(
            "recovery plan of %(count)s stage",
            "recovery plan of %(count)s stages",
            len(plan["stages"]),
        )
        % {"count": len(plan["stages"])},
        "support": support,
        "why": why % values,
        "status": "verified"
        if all(b.startswith("measured") for b in bases)
        else "declared",
        "evidence": "basis: "
        + ", ".join(
            f"{stage['key']} {stage['basis']}"
            for stage in plan["stages"]
            if stage["kind"] == enums.DRPlanRowTypes.STEP
        ),
    }


def latest_package(environment) -> models.DRPackage | None:
    """The newest package a completed backup stored."""
    return (
        models.DRPackage.objects.filter(
            environment=environment, operation__state=enums.DRStates.COMPLETED
        )
        .select_related("operation")
        .order_by("-created")
        .first()
    )


def measure(environment, package: models.DRPackage | None) -> Measured:
    measured = Measured()
    if package is not None:
        measured.package_size_bytes = package.size_bytes or None
        operation = package.operation
        if (
            operation is not None
            and operation.operation == enums.DROperations.BACKUP
            and package.size_bytes
        ):
            upload = [
                stage
                for stage in dr_timing.timing(operation)["stages"]
                if stage["stage"] == enums.DRStages.UPLOAD
            ]
            if upload and upload[0]["seconds"]:
                measured.backup_mbps = package.size_bytes / MB / upload[0]["seconds"]
    run = (
        models.DRValidationRun.objects.filter(environment=environment)
        .order_by("-number")
        .first()
    )
    if run is not None:
        measured.validation_seconds = {
            level.level: level.seconds
            for level in run.levels.all()
            if level.seconds is not None
        }
    return measured


def plan_for(environment, profile: models.DRProfile | None = None) -> dict:
    """The recovery plan of the infosystem now: on the package a recovery
    would restore, the policy's first profile unless ``profile`` is given."""
    policy = models.DRPolicy.objects.filter(environment=environment).first()
    if profile is None and policy is not None:
        profile = policy.profiles.first()
    descriptor = profile.capability if profile and profile.capability else None
    package = latest_package(environment)
    gaps = []
    if package is not None:
        manifest = (
            manifest_module.for_recovery(package, policy)
            if policy
            else package.manifest
        )
    else:
        gaps.append(
            {
                "kind": GAP_NO_PACKAGE,
                "subject": "",
                "detail": _(
                    "No complete package yet: the plan is of the system as it "
                    "is now, and there is nothing to recover."
                ),
            }
        )
        try:
            manifest = manifest_module.build(environment)
        except manifest_module.ManifestError as e:
            return {
                "source": "manifest",
                "revision": None,
                "target": (descriptor or {}).get("metadata", {}).get("name", ""),
                "stages": [],
                "estimate_seconds": 0,
                "rto_seconds": policy.rto_seconds if policy else None,
                "within_rto": None,
                "gaps": gaps,
                "errors": e.problems,
                "notes": [],
            }
    plan = derive(
        manifest,
        descriptor,
        policy.rto_seconds if policy else None,
        measure(environment, package),
    )
    plan["source"] = "package" if package else "manifest"
    plan["revision"] = package.revision if package else None
    plan["gaps"] = gaps + plan["gaps"]
    return plan
