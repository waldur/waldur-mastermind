"""The availability of an infosystem, calculated from the promises of the
offerings along its service path. Pure functions: ``analysis`` gathers the
inputs from the database, this module does the arithmetic.

**Resource.** ``a(r)`` is the promise of the resource's offering, unknown
without one.

**Component, per site k.** Copies in one site share its failures (power,
network, the cloud's control plane), so the site's own availability ``s_k``
multiplies the pool of its copies::

    P_k = 1 − Π(1 − a(r))         one copy needed
    P_k = P(at least m of them up) m copies needed (k-of-n, exact)
    A_k = s_k × P_k

**Component across sites.** ``A = 1 − Π_k(1 − A_k)`` when one copy is needed.
When m > 1 copies are needed the states of the sites are enumerated: the
component is up when at least m copies are up in the sites that are up. That
is exact, and the same as the product above when m = 1.

**A planned component** is its intended plan's offering promise times its
site; **an external one** its declared availability; **a reference** the
value of the component it refers to.

**Service path.** The entry points are the components marked as such;
otherwise those of role web; otherwise those nothing depends on, but for
access and monitoring. The path is the entry points and everything they reach
over hard dependencies, critical components only, access components never.
``A(service) = Π A(c)`` over the path, each component once. Any unknown on
the path makes the result partial: ``at_most`` is the product of what is
known.

**Operator access.** The access components (a bastion) and what they reach
over hard dependencies, calculated the same way and reported apart: it never
lowers the service figure.

**Single points of failure** are looked for on the path only: fewer than
``required_count + 1`` copies is a single copy; copies all in one site are
single-site.

A component whose details the caller may not see contributes unknown, never
a number they could not verify.
"""

from __future__ import annotations

import itertools
from collections import deque
from dataclasses import dataclass, field

from . import enums

# Statuses of a result.
KNOWN = "known"
PARTIAL = "partial"
UNKNOWN = "unknown"

# Why a component does not count toward the service figure.
SOFT_DEPENDENCY = "soft-dependency"
NOT_CRITICAL = "not-critical"
OFF_PATH = "off-path"
OPERATOR_ACCESS = "operator-access"
HIDDEN = "hidden"

STATUSES = (KNOWN, PARTIAL, UNKNOWN)
EXCLUSION_REASONS = (SOFT_DEPENDENCY, NOT_CRITICAL, OFF_PATH, OPERATOR_ACCESS, HIDDEN)

# Why a component on the path is a single point of failure.
SINGLE_COPY = "single-copy"
SINGLE_SITE = "single-site"
SPOF_REASONS = (SINGLE_COPY, SINGLE_SITE)

# How a component's value is found.
FROM_RESOURCES = "resources"
FROM_PLAN = "planned"
DECLARED = "declared"
# A broken reference, or a component nothing stands behind.
NOTHING = "nothing"

MINUTES_PER_YEAR = 365 * 24 * 60
MINUTES_PER_MONTH = MINUTES_PER_YEAR / 12

# Beyond this many sites the states of a quorum's sites are not enumerated:
# the sites are taken as independent pools instead.
MAX_ENUMERATED_SITES = 12

NEVER_ENTRY_ROLES = (enums.ComponentRoles.ACCESS, enums.ComponentRoles.MONITORING)


@dataclass(frozen=True, order=True)
class Offering:
    """An offering whose promise is missing: named, and identified so that
    a client can link to where its provider states one."""

    name: str
    uuid: str = ""
    customer_uuid: str = ""


def _offering(missing) -> Offering:
    return missing if isinstance(missing, Offering) else Offering(str(missing))


@dataclass(frozen=True)
class Resource:
    name: str
    offering: str
    # The offering's promise, 0..1; None when it states none.
    value: float | None
    # What tells two sites apart, and the name shown.
    site_key: str
    site: str
    # The site's own availability: the promise of the offering that defines
    # it. 1 when the resource's own offering is the site; None when unknown.
    site_value: float | None
    # The offerings whose promise is missing for this resource: Offering, or
    # a name alone.
    missing: tuple = ()


@dataclass(frozen=True)
class Planned:
    offering: str
    value: float | None
    site_key: str
    site: str
    site_value: float | None
    missing: tuple = ()


@dataclass
class Component:
    name: str
    role: str = enums.ComponentRoles.OTHER
    required_count: int = 1
    critical: bool = True
    # True or False when set by hand; None when derived.
    entry_point: bool | None = None
    hidden: bool = False
    source: str = FROM_RESOURCES
    resources: list[Resource] = field(default_factory=list)
    planned: Planned | None = None
    declared: float | None = None


@dataclass(frozen=True)
class Edge:
    source: str
    target: str
    hard: bool = True


def at_least(values: list[float], needed: int) -> float:
    """The probability that at least ``needed`` of independent events with
    probabilities ``values`` happen (the Poisson-binomial tail)."""
    if needed <= 0:
        return 1.0
    if needed > len(values):
        return 0.0
    # up[k]: the probability that exactly k of those seen so far are up.
    up = [1.0] + [0.0] * len(values)
    for value in values:
        for k in range(len(values), 0, -1):
            up[k] = up[k] * (1 - value) + up[k - 1] * value
        up[0] *= 1 - value
    return sum(up[needed:])


def _sites(resources: list[Resource]) -> dict[str, list[Resource]]:
    grouped: dict[str, list[Resource]] = {}
    for resource in resources:
        grouped.setdefault(resource.site_key, []).append(resource)
    return grouped


def _site_value(resources: list[Resource]) -> float | None:
    values = [resource.site_value for resource in resources]
    if any(value is None for value in values):
        return None
    # Offerings of one mapped site that promise differently: the lower one.
    return min(values)


def _component_value(component: Component) -> tuple[float | None, list[dict]]:
    """The component's availability and its per-site terms."""
    if component.hidden or component.source == NOTHING:
        return None, []
    if component.source == DECLARED:
        return component.declared, []
    if component.source == FROM_PLAN:
        planned = component.planned
        if planned is None:
            return None, []
        value = None
        if planned.value is not None and planned.site_value is not None:
            value = planned.site_value * planned.value
        return value, [
            {
                "site": planned.site,
                "site_value": planned.site_value,
                "resources": [],
                "pool_value": planned.value,
                "value": value,
            }
        ]
    needed = max(component.required_count, 1)
    grouped = _sites(component.resources)
    terms = []
    known = True
    states = []
    for _key, resources in sorted(grouped.items(), key=lambda item: item[1][0].site):
        site_value = _site_value(resources)
        values = [resource.value for resource in resources]
        pool = None
        value = None
        if all(v is not None for v in values):
            pool = at_least(values, needed)
            if site_value is not None:
                value = site_value * pool
        if value is None:
            known = False
        else:
            states.append((site_value, values))
        terms.append(
            {
                "site": resources[0].site,
                "site_value": site_value,
                "resources": [
                    {"name": r.name, "offering": r.offering, "value": r.value}
                    for r in sorted(resources, key=lambda r: r.name)
                ],
                "pool_value": pool,
                "value": value,
            }
        )
    if not known or not states:
        return None, terms
    return _across_sites(states, needed), terms


def _across_sites(states: list[tuple[float, list[float]]], needed: int) -> float:
    if needed == 1 or len(states) > MAX_ENUMERATED_SITES:
        down = 1.0
        for site_value, values in states:
            down *= 1 - site_value * at_least(values, needed)
        return 1 - down
    total = 0.0
    for up in itertools.product((True, False), repeat=len(states)):
        probability = 1.0
        values = []
        for is_up, (site_value, site_values) in zip(up, states):
            probability *= site_value if is_up else 1 - site_value
            if is_up:
                values.extend(site_values)
        if probability:
            total += probability * at_least(values, needed)
    return total


def _missing(component: Component) -> set:
    if component.hidden:
        return set()
    if component.source == FROM_PLAN and component.planned:
        return {_offering(m) for m in component.planned.missing}
    if component.source == FROM_RESOURCES:
        return {_offering(m) for r in component.resources for m in r.missing}
    return set()


def entry_points(components: list[Component], edges: list[Edge]) -> tuple[list, bool]:
    """The entry points, and whether they were derived."""
    explicit = [c.name for c in components if c.entry_point is True]
    if explicit:
        return explicit, False
    allowed = [c for c in components if c.entry_point is not False]
    web = [c.name for c in allowed if c.role == enums.ComponentRoles.WEB]
    if web:
        return web, True
    depended_on = {edge.target for edge in edges if edge.source != edge.target}
    return [
        c.name
        for c in allowed
        if c.name not in depended_on and c.role not in NEVER_ENTRY_ROLES
    ], True


def _reach(starts, edges, allowed, hard_only=True) -> list[str]:
    """The components reachable from ``starts`` over the edges, through
    ``allowed`` components only, in the order they are reached."""
    out: dict[str, list[str]] = {}
    for edge in edges:
        if edge.hard or not hard_only:
            out.setdefault(edge.source, []).append(edge.target)
    seen = []
    queue = deque(name for name in starts if name in allowed)
    while queue:
        name = queue.popleft()
        if name in seen:
            continue
        seen.append(name)
        queue.extend(n for n in sorted(out.get(name, [])) if n in allowed)
    return seen


def _product(names, values) -> tuple[float | None, float, list[str]]:
    """The product of the values of ``names``, the product of the known ones,
    and the names whose value is unknown."""
    known = 1.0
    unknown = []
    for name in names:
        value = values.get(name)
        if value is None:
            unknown.append(name)
        else:
            known *= value
    return (None if unknown else known), known, unknown


def _downtime(value: float | None) -> dict | None:
    if value is None:
        return None
    return {
        "year_minutes": round((1 - value) * MINUTES_PER_YEAR, 1),
        "month_minutes": round((1 - value) * MINUTES_PER_MONTH, 1),
    }


def single_points_of_failure(
    components: list[Component], path: list[str]
) -> tuple[list[dict], str | None]:
    """The single points of failure on the path, and the one site that holds
    every path component, if any."""
    by_name = {c.name: c for c in components}
    found = []
    sites = set()
    verifiable = True
    for name in sorted(path):
        component = by_name[name]
        if component.hidden:
            verifiable = False
            continue
        if component.source == FROM_PLAN and component.planned:
            sites.add(component.planned.site)
            continue
        if component.source != FROM_RESOURCES:
            continue
        copies = {r.name for r in component.resources}
        held = {r.site for r in component.resources}
        sites |= held
        if len(copies) < max(component.required_count, 1) + 1:
            found.append({"name": name, "reason": SINGLE_COPY})
        elif len(held) == 1:
            found.append({"name": name, "reason": SINGLE_SITE})
    single_site = next(iter(sites)) if verifiable and len(sites) == 1 else None
    return found, single_site


def calculate(
    components: list[Component], edges: list[Edge], target: float | None = None
) -> dict:
    """The availability of the service, as the analysis returns it, with the
    single points of failure and the single site."""
    by_name = {c.name: c for c in components}
    edges = [e for e in edges if e.source in by_name and e.target in by_name]
    values = {}
    terms = {}
    for component in components:
        values[component.name], terms[component.name] = _component_value(component)

    entries, derived = entry_points(components, edges)
    on_service = {
        c.name
        for c in components
        if c.critical and c.role != enums.ComponentRoles.ACCESS
    }
    path = _reach(entries, edges, on_service)
    in_path = set(path)
    reached = set(_reach(path, edges, set(by_name), hard_only=False))

    access = [
        c.name
        for c in components
        if c.role == enums.ComponentRoles.ACCESS and c.critical
    ]
    operator_path = _reach(access, edges, {c.name for c in components if c.critical})

    def reason(component: Component) -> str | None:
        if component.hidden:
            return HIDDEN
        if component.name in in_path:
            return None
        if component.role == enums.ComponentRoles.ACCESS:
            return OPERATOR_ACCESS
        if not component.critical:
            return NOT_CRITICAL
        if component.name in reached:
            return SOFT_DEPENDENCY
        return OFF_PATH

    rows = []
    excluded = []
    for component in components:
        why = reason(component)
        if why:
            excluded.append({"name": component.name, "reason": why})
        rows.append(
            {
                "name": component.name,
                "role": component.role,
                "on_path": component.name in in_path,
                "value": values[component.name],
                "required_count": component.required_count,
                "sites": terms[component.name],
                "exclusion_reason": why,
            }
        )

    value, known, unknown = _product(path, values)
    if not path or len(unknown) == len(path):
        status = UNKNOWN
    elif unknown:
        status = PARTIAL
    else:
        status = KNOWN
    at_most = known if status == PARTIAL else None

    meets_target = None
    if target is not None:
        if status == KNOWN:
            meets_target = value >= target
        elif status == PARTIAL and at_most < target:
            # Even the known part falls short.
            meets_target = False

    known_on_path = [(values[n], n) for n in path if values[n] is not None]
    limiting = min(known_on_path)[1] if known_on_path else None

    operator_access = None
    if operator_path:
        operator_value, _known, _unknown = _product(operator_path, values)
        operator_access = {"value": operator_value, "components": operator_path}

    missing: dict[Offering, set] = {}
    for name in sorted(set(path) | set(operator_path)):
        for offering in _missing(by_name[name]):
            missing.setdefault(offering, set()).add(name)

    spofs, single_site = single_points_of_failure(components, path)
    return {
        "availability": {
            "status": status,
            "value": value if status == KNOWN else None,
            "at_most": at_most,
            "target": target,
            "meets_target": meets_target,
            "downtime": _downtime(value if status == KNOWN else None),
            "entry_points": entries,
            "entry_points_derived": derived,
            "limiting_component": limiting,
            "components": rows,
            "path": path,
            "excluded": excluded,
            "operator_access": operator_access,
            "missing_promises": [
                {
                    "offering": offering.name,
                    "offering_uuid": offering.uuid,
                    "customer_uuid": offering.customer_uuid,
                    "components": sorted(names),
                }
                for offering, names in sorted(missing.items())
            ],
        },
        "single_points_of_failure": spofs,
        "single_site": single_site,
    }
