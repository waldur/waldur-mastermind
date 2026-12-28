"""What a target can honour of a manifest, before anything is restored.

The rules of the DRIM reference validator (``drimcheck.py``, spec §10.5), as
a pure function of ``(manifest, capability descriptor)``: per field one of
``faithful | degraded | dropped | unsupported | unknown``, each with the
descriptor's ``verified`` or ``declared`` status. ``unsupported`` is the only
blocking value; a claim the descriptor does not make is ``unknown``, never a
pass. Three tiers:

1. schema: the manifest against the vendored ``drim-v1beta1`` JSON Schema;
2. semantic: references resolve, depends-on has no cycle, checks exist, and
   level 3 can detect a torn capture (§8.2);
3. capability: landing zones, disks, consistency, networks, security groups,
   startup gates, transport, codecs, and the recovery plan's total against
   the RTO (recovery.py).

The descriptor vocabulary is the post-restore report's (§8.5), so a run can
compare intended, predicted and achieved.
"""

from __future__ import annotations

import functools
import json
import pathlib

import yaml
from django.utils.translation import gettext as _

from waldur_mastermind.infosystem.enums import DRSupportLevels

from . import recovery

HERE = pathlib.Path(__file__).parent
# Copied from the DRIM specification, pinned in spec/SPEC.json.
SPEC = HERE / "spec"
SCHEMA_PATH = SPEC / "manifest.schema.json"
DESCRIPTORS = SPEC / "capability"


@functools.cache
def schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text())


def known_descriptors() -> dict[str, dict]:
    """The descriptors shipped with Waldur, by name."""
    result = {}
    for path in sorted(DESCRIPTORS.glob("*.yaml")):
        descriptor = yaml.safe_load(path.read_text())
        result[descriptor["metadata"]["name"]] = descriptor
    return result


def schema_errors(manifest: dict) -> list[str]:
    # jsonschema loads its whole validator graph on import; only DR uses it,
    # so it is imported here, not at startup (CLAUDE.md, lazy imports).
    import jsonschema

    validator = jsonschema.Draft202012Validator(schema())
    return [
        f"{'/'.join(str(p) for p in error.absolute_path) or '(root)'}: {error.message}"
        for error in sorted(validator.iter_errors(manifest), key=lambda e: e.path)
    ]


@functools.cache
def descriptor_schema() -> dict:
    return json.loads((SPEC / "capability-descriptor.schema.json").read_text())


def _errors(schema_: dict, document) -> list[str]:
    import jsonschema

    validator = jsonschema.Draft202012Validator(schema_)
    return [
        f"{'/'.join(str(p) for p in error.absolute_path) or '(root)'}: {error.message}"
        for error in sorted(validator.iter_errors(document), key=lambda e: e.path)
    ]


def profile_errors(entry: dict) -> list[str]:
    """Problems of a manifest's profile entry against the schema's
    ``profile`` definition."""
    return _errors({"$ref": "#/$defs/profile", "$defs": schema()["$defs"]}, entry)


def descriptor_errors(descriptor) -> list[str]:
    """Problems of a target capability descriptor against its schema."""
    return _errors(descriptor_schema(), descriptor)


def check_errors(checks: list) -> list[str]:
    """Problems of validation checks against the schema's ``check``
    definition, so a misspelt check type is refused when it is entered."""
    import jsonschema

    validator = jsonschema.Draft202012Validator(
        {
            "$defs": schema()["$defs"],
            "type": "array",
            "items": {"$ref": "#/$defs/check"},
        }
    )
    return [
        f"{'/'.join(str(p) for p in error.absolute_path) or '(root)'}: {error.message}"
        for error in validator.iter_errors(checks)
    ]


class Report:
    def __init__(self):
        self.rows: list[dict] = []

    def add(self, area, item, support, why, status="verified", evidence=None):
        self.rows.append(
            {
                "area": area,
                "item": item,
                "support": support,
                "why": why,
                "status": status,
                "evidence": evidence or "",
            }
        )

    def emit(self, area, item, claimed, extra=""):
        note = claimed.get("note", "")
        why = (extra + (" " if extra and note else "") + note).strip() or _(
            "as declared"
        )
        self.add(
            area,
            item,
            claimed["support"],
            why,
            claimed.get("status", "declared"),
            claimed.get("evidence"),
        )

    def as_dict(self, target: str) -> dict:
        blocking = [r for r in self.rows if r["support"] == DRSupportLevels.UNSUPPORTED]
        return {
            "target": target,
            "rows": self.rows,
            "blocking": len(blocking),
            "degraded": sum(
                1 for r in self.rows if r["support"] == DRSupportLevels.DEGRADED
            ),
            "dropped": sum(
                1 for r in self.rows if r["support"] == DRSupportLevels.DROPPED
            ),
            "unknown": sum(
                1 for r in self.rows if r["support"] == DRSupportLevels.UNKNOWN
            ),
            "unverified": sum(
                1
                for r in self.rows
                if r["status"] == "declared"
                and r["support"] in (DRSupportLevels.FAITHFUL, DRSupportLevels.DEGRADED)
            ),
        }


def claim(caps: dict, path: str) -> dict:
    """A capability by dotted path; a missing one is ``unknown``."""
    node = caps
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return {
                "support": DRSupportLevels.UNKNOWN,
                "status": "declared",
                "note": _("the descriptor says nothing about `%(path)s`")
                % {"path": path},
            }
        node = node[part]
    if isinstance(node, dict) and "support" in node:
        return node
    return {
        "support": DRSupportLevels.UNKNOWN,
        "status": "declared",
        "note": _("`%(path)s` is not a claim") % {"path": path},
    }


# --- tier 2: semantic ----------------------------------------------------------


def check_semantics(spec: dict, report: Report):
    components = spec.get("components", [])
    names = {c["name"] for c in components}

    for relationship in spec.get("relationships", []):
        for end in ("from", "to"):
            if relationship.get(end) not in names:
                report.add(
                    "manifest",
                    f"relationships[].{end}={relationship.get(end)}",
                    DRSupportLevels.UNSUPPORTED,
                    _("names a component that does not exist"),
                )

    edges = {n: set() for n in names}
    for relationship in spec.get("relationships", []):
        if (
            relationship.get("type") == "depends-on"
            and relationship.get("from") in names
            and relationship.get("to") in names
        ):
            edges[relationship["from"]].add(relationship["to"])
    ready = set()
    while True:
        more = {n for n in names - ready if edges[n] <= ready}
        if not more:
            break
        ready |= more
    if len(ready) < len(names):
        report.add(
            "manifest",
            "relationships",
            DRSupportLevels.UNSUPPORTED,
            _(
                "cycle among %(names)s: a restore must refuse it before creating "
                "anything (§6.4)"
            )
            % {"names": sorted(names - ready)},
        )

    declared, levels = 0, set()
    for level in spec.get("validation", {}).get("levels", []):
        levels.add(level.get("name"))
        if level.get("name") not in (
            "package",
            "infrastructure",
            "connectivity",
            "application",
        ):
            report.add(
                "manifest",
                f"validation level `{level.get('name')}`",
                DRSupportLevels.UNSUPPORTED,
                _(
                    "not a known level: its checks would be skipped and the run "
                    "still reported as passed"
                ),
            )
        for check in level.get("checks", []):
            declared += 1
            target = check.get("target", "")
            base = target.split(":")[0] if target else ""
            if base and base not in names:
                report.add(
                    "manifest",
                    f"check {check.get('type')} target={target}",
                    DRSupportLevels.UNSUPPORTED,
                    _("target does not resolve to any declared component"),
                )
            if check.get("from") and check["from"] not in names | {"dr-service"}:
                report.add(
                    "manifest",
                    f"check {check.get('type')} from={check['from']}",
                    DRSupportLevels.UNSUPPORTED,
                    _("`from` is neither a component nor dr-service"),
                )
            if check.get("expect") == "blocked":
                report.add(
                    "validation",
                    f"negative assertion {check.get('from', '')} -> {target}",
                    DRSupportLevels.DEGRADED,
                    _(
                        "§8.2a: evidence only if the target is shown to be "
                        "listening; otherwise reported inconclusive"
                    ),
                )
    if declared == 0:
        report.add(
            "validation",
            "checks",
            DRSupportLevels.UNSUPPORTED,
            _("no checks declared at all"),
        )
    else:
        report.add(
            "validation",
            "check census",
            DRSupportLevels.FAITHFUL,
            _("%(count)s checks declared; the report states how many executed")
            % {"count": declared},
        )
    if "application" not in levels:
        report.add(
            "validation",
            "application level",
            DRSupportLevels.DEGRADED,
            _(
                "no level-3 check: a torn or partial capture boots and passes every "
                "infrastructure check (§8.2). Add an application check to the DR "
                "policy."
            ),
        )

    for component in components:
        if component.get("type") == "vm":
            for disk in component.get("disks", []):
                if not disk.get("guestIdentity"):
                    report.add(
                        "disks",
                        f"{component['name']}.{disk['name']}",
                        DRSupportLevels.DEGRADED,
                        _(
                            "no guestIdentity: device paths do not survive a "
                            "restore, so a /dev/vdX reference in the guest will "
                            "move (§6.7)"
                        ),
                    )


# --- tier 3: capability --------------------------------------------------------


def check_capabilities(spec: dict, descriptor: dict, report: Report):
    caps = descriptor.get("capabilities", {})
    zones = descriptor.get("landingZones", {})
    by_name = {c["name"]: c for c in spec.get("components", [])}

    for component in spec.get("components", []):
        kind, name = component.get("type"), component["name"]
        if kind == "external":
            continue
        zone_name = component.get("targetRef", kind)
        zone = zones.get(zone_name)
        if zone is None:
            report.add(
                "landing",
                f"{name} -> {zone_name}",
                DRSupportLevels.UNSUPPORTED,
                _("this target publishes no landing zone `%(zone)s` (has: %(zones)s)")
                % {"zone": zone_name, "zones": sorted(zones)},
            )
            continue
        if kind not in zone.get("accepts", []):
            report.add(
                "landing",
                f"{name} -> {zone_name}",
                DRSupportLevels.UNSUPPORTED,
                _("zone `%(zone)s` accepts %(accepts)s, not `%(kind)s`")
                % {"zone": zone_name, "accepts": zone.get("accepts"), "kind": kind},
            )
        if kind != "vm":
            continue
        for disk in component.get("disks", []):
            if disk.get("guestIdentity"):
                have = claim(caps, "disks.guestIdentity")
                unmet = [
                    key
                    for key in disk["guestIdentity"]
                    if key not in have.get("values", [])
                    and key not in ("uuid", "label")
                ]
                if unmet:
                    report.add(
                        "disks",
                        f"{name}.{disk['name']} guestIdentity {unmet}",
                        DRSupportLevels.DROPPED,
                        _("target honors %(values)s only")
                        % {"values": have.get("values")},
                    )
                else:
                    report.emit("disks", f"{name}.{disk['name']} guestIdentity", have)
        report.emit(
            "disks", f"{name} device paths", claim(caps, "disks.devicePathStable")
        )

        requested = (component.get("consistency") or {}).get("requested")
        if requested == "quiesced":
            usable = [
                method
                for method in ("fs-freeze", "vm-poweroff")
                if claim(caps, f"consistency.{method}")["support"]
                == DRSupportLevels.FAITHFUL
            ]
            if usable:
                report.add(
                    "consistency",
                    f"{name} requested=quiesced",
                    DRSupportLevels.FAITHFUL,
                    _("achievable via %(methods)s, the only order-independent methods")
                    % {"methods": usable},
                )
            else:
                report.add(
                    "consistency",
                    f"{name} requested=quiesced",
                    DRSupportLevels.UNSUPPORTED,
                    _(
                        "no order-independent method: snapshot capture depends on "
                        "order and must not be reported quiesced"
                    ),
                )
        elif requested == "crash":
            report.emit(
                "consistency",
                f"{name} requested=crash",
                claim(caps, "consistency.independent-snapshots"),
            )

        for network in component.get("networks", []):
            mode = (network.get("addresses") or {}).get("mode")
            if mode in ("static-remap", "preserve"):
                report.emit(
                    "network",
                    f"{name}/{network['name']} address recovery",
                    claim(caps, "network.addressRecovery"),
                )
                report.emit(
                    "network",
                    f"{name}/{network['name']} guest self-view",
                    claim(caps, "network.selfAddress"),
                )

        for adaptation in component.get("restore", {}).get("guestAdaptation", []):
            claimed = claim(caps, f"guestAdaptation.{adaptation['type']}")
            if claimed["support"] in (
                DRSupportLevels.UNSUPPORTED,
                DRSupportLevels.UNKNOWN,
            ) and adaptation.get("required"):
                report.add(
                    "guestAdaptation",
                    f"{name} {adaptation['type']}",
                    DRSupportLevels.UNSUPPORTED,
                    _("declared required and this target cannot perform it"),
                )
            else:
                report.emit("guestAdaptation", f"{name} {adaptation['type']}", claimed)

    # Security groups are target-wide, as the reference validator reports them.
    if any(
        "topology" in component or component.get("networks")
        for component in spec.get("components", [])
    ):
        for kind in ("portAllow", "portDeny", "cidrScoped", "icmp", "egressRules"):
            report.emit(
                "network",
                f"security groups: {kind}",
                claim(caps, f"network.securityGroups.{kind}"),
            )

    for relationship in spec.get("relationships", []):
        gate = relationship.get("startupGate")
        if not gate or gate.get("check") == "none":
            continue
        source = by_name.get(relationship["from"], {})
        target = by_name.get(relationship["to"], {})
        source_zone = source.get("targetRef", source.get("type"))
        target_zone = target.get("targetRef", target.get("type"))
        prober = gate.get("from", "dr-service")
        prober_zone = (
            prober
            if prober == "dr-service"
            else by_name.get(prober, {}).get(
                "targetRef", by_name.get(prober, {}).get("type")
            )
        )
        if prober_zone not in zones.get(target_zone, {}).get("reachableFrom", []):
            report.add(
                "orchestration",
                f"gate {relationship['from']}->{relationship['to']}",
                DRSupportLevels.DROPPED,
                _(
                    "`from: %(prober)s` has no declared path to zone `%(zone)s`: "
                    "the gate cannot be executed"
                )
                % {"prober": prober, "zone": target_zone},
            )
        elif source_zone == target_zone:
            report.emit(
                "orchestration",
                f"gate {relationship['from']}->{relationship['to']}",
                claim(caps, "orchestration.startupGateIntraZone"),
            )
        else:
            report.emit(
                "orchestration",
                f"gate {relationship['from']}->{relationship['to']}",
                claim(caps, "orchestration.startupGateCrossZone"),
            )

    report.emit("codecs", "gzip", claim(caps, "codecs.gzip"))
    isolation = (
        spec.get("launchModes", {})
        .get("validation", {})
        .get("network", {})
        .get("isolation")
    )
    if isolation == "strict":
        report.emit(
            "orchestration",
            "validation isolation: strict",
            claim(caps, "network.isolation"),
        )


def run(
    manifest: dict,
    descriptor: dict | None,
    rto_seconds: int | None = None,
    extra_rows: tuple | list = (),
    plan: dict | None = None,
) -> dict:
    """The pre-flight report. Its RTO row is the recovery plan's total
    against the RTO: ``plan`` when given, with what earlier runs measured,
    else one derived from the manifest and the descriptor alone."""
    report = Report()
    for row in extra_rows:
        report.add(**row)
    errors = schema_errors(manifest)
    if errors:
        for error in errors[:20]:
            report.add("schema", "drim-v1beta1", DRSupportLevels.UNSUPPORTED, error)
    else:
        report.add(
            "schema",
            "drim-v1beta1",
            DRSupportLevels.FAITHFUL,
            _("the manifest validates"),
        )
    spec = manifest.get("spec", {})
    check_semantics(spec, report)
    if descriptor:
        check_capabilities(spec, descriptor, report)
        target = descriptor.get("metadata", {}).get("name", "")
    else:
        report.add(
            "target",
            "capability descriptor",
            DRSupportLevels.UNKNOWN,
            _(
                "no DR profile with a capability descriptor: nothing is known of "
                "what a target can honor"
            ),
        )
        target = ""
    if plan is None:
        plan = recovery.derive(manifest, descriptor, rto_seconds)
    row = recovery.rto_row(plan)
    if row is not None:
        report.add(**row)
    report.rows.sort(
        key=lambda r: (
            r["area"],
            -DRSupportLevels.values.index(r["support"]),
            r["item"],
        )
    )
    return report.as_dict(target)
