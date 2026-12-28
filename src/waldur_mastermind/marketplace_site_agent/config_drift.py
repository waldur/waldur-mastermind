"""Which configuration version a site agent runs, and what drifted since.

An agent with ``configuration_source: waldur`` loads its offering's
configuration once, at start, and reports the version it loaded. Waldur keeps
a digest of every version it serves (``AgentConfigurationSnapshot``), so the
version an agent runs can be compared with the one Waldur serves now.

The digest holds no value but the role backends (plugin names): every other
setting, each component field and the policy are kept as a hash, and a
difference is reported by key. The served configuration leaves secrets out,
but a plugin may keep a credential under a key no schema marks as one; a diff
must not show it, nor may the agent log it.

History is bounded per offering: a version is kept while it is the current
one, while some agent of the offering reports it, or for a day after it was
last served, so an agent that loaded it has time to report it. A report not
renewed for a week is of a process that stopped running: it is forgotten, so
that it neither shows a restart as needed forever nor keeps its version.

Serving is a read, and site_agent_config is served to the UI and, by the
service provider endpoint, for many offerings at once; so a serve writes only
when the version is new, or to refresh its last_served at most hourly.
"""

from __future__ import annotations

import datetime
import hashlib
import json
from typing import Any, cast

from django.utils import timezone

from waldur_mastermind.marketplace_site_agent import config_builder, models
from waldur_mastermind.marketplace_site_agent.enums import (
    ConfigChangeKinds,
    ConfigChangeSections,
)

ROLE_KEYS = ("backend_type", *config_builder.ROLE_FIELDS)
OFFERING_KEYS = ("name",)
BACKEND_SETTINGS = "backend_settings"
BACKEND_COMPONENTS = "backend_components"
POLICY_SETTINGS = "policy_settings"


# How long a version no agent reports is kept after it was last served.
KEEP_UNREPORTED_FOR = datetime.timedelta(days=1)
# How stale last_served may get before a serve refreshes it; well below
# KEEP_UNREPORTED_FOR, so a version still being served is never pruned.
REFRESH_SERVED_AFTER = datetime.timedelta(hours=1)
# A report not renewed for this long is of a process that no longer runs.
FORGET_REPORTS_AFTER = datetime.timedelta(days=7)


def _hash(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _flat_hashes(settings: Any, prefix: str = "") -> dict[str, str]:
    """Hash of each leaf of nested settings, by dotted key."""
    if not isinstance(settings, dict):
        return {}
    hashes: dict[str, str] = {}
    for key, value in settings.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict) and value:
            hashes.update(_flat_hashes(value, f"{path}."))
        else:
            hashes[path] = _hash(value)
    return hashes


def digest(offering_config: dict[str, Any]) -> dict[str, Any]:
    """The redacted digest of an offering block as site_agent_config serves it."""
    result: dict[str, Any] = {
        ConfigChangeSections.OFFERING: {
            key: _hash(offering_config[key])
            for key in OFFERING_KEYS
            if key in offering_config
        },
        "roles": {
            key: offering_config[key]
            for key in ROLE_KEYS
            if offering_config.get(key) is not None
        },
        "settings": {
            key: _hash(value)
            for key, value in offering_config.items()
            if key
            not in (
                *OFFERING_KEYS,
                *ROLE_KEYS,
                BACKEND_SETTINGS,
                BACKEND_COMPONENTS,
                POLICY_SETTINGS,
            )
        },
        "backend_settings": _flat_hashes(offering_config.get(BACKEND_SETTINGS)),
        "components": {
            name: {field: _hash(value) for field, value in component.items()}
            for name, component in (
                offering_config.get(BACKEND_COMPONENTS) or {}
            ).items()
            if isinstance(component, dict)
        },
        "policy": _flat_hashes(offering_config.get(POLICY_SETTINGS)),
    }
    return result


def _change(section, key, kind, fields=None, old_backend=None, new_backend=None):
    return {
        "section": section,
        "key": key,
        "change": kind,
        "fields": fields or [],
        "old_backend": old_backend,
        "new_backend": new_backend,
    }


def _kind(old: dict, new: dict, key: str) -> str | None:
    if key not in old and key not in new:
        return None
    if key not in old:
        return ConfigChangeKinds.ADDED
    if key not in new:
        return ConfigChangeKinds.REMOVED
    return ConfigChangeKinds.CHANGED if old[key] != new[key] else None


def _keyed_changes(section: str, old: dict, new: dict) -> list[dict[str, Any]]:
    changes = []
    for key in sorted(set(old) | set(new)):
        kind = _kind(old, new, key)
        if kind:
            changes.append(_change(section, key, kind))
    return changes


def diff(old: dict[str, Any], new: dict[str, Any]) -> list[dict[str, Any]]:
    """What changed between two digests: keys only, and role backends by name."""
    changes = _keyed_changes(
        ConfigChangeSections.OFFERING,
        old.get(ConfigChangeSections.OFFERING, {}),
        new.get(ConfigChangeSections.OFFERING, {}),
    )

    old_roles, new_roles = old.get("roles", {}), new.get("roles", {})
    for key in ROLE_KEYS:
        kind = _kind(old_roles, new_roles, key)
        if kind:
            changes.append(
                _change(
                    ConfigChangeSections.ROLE,
                    key,
                    kind,
                    old_backend=old_roles.get(key),
                    new_backend=new_roles.get(key),
                )
            )

    changes += _keyed_changes(
        ConfigChangeSections.SETTING, old.get("settings", {}), new.get("settings", {})
    )
    changes += _keyed_changes(
        ConfigChangeSections.BACKEND_SETTING,
        old.get("backend_settings", {}),
        new.get("backend_settings", {}),
    )

    old_components, new_components = (
        old.get("components", {}),
        new.get("components", {}),
    )
    for name in sorted(set(old_components) | set(new_components)):
        kind = _kind(old_components, new_components, name)
        if kind == ConfigChangeKinds.CHANGED:
            fields = [
                change["key"]
                for change in _keyed_changes(
                    ConfigChangeSections.COMPONENT,
                    old_components[name],
                    new_components[name],
                )
            ]
            changes.append(
                _change(ConfigChangeSections.COMPONENT, name, kind, fields=fields)
            )
        elif kind:
            changes.append(_change(ConfigChangeSections.COMPONENT, name, kind))

    changes += _keyed_changes(
        ConfigChangeSections.POLICY, old.get("policy", {}), new.get("policy", {})
    )
    return changes


def live_reports():
    """Reports renewed recently enough to be of a running process."""
    return models.AgentConfigurationReport.objects.filter(
        reported_at__gte=timezone.now() - FORGET_REPORTS_AFTER
    )


def prune(offering, current_version: str) -> None:
    """Forget the offering's stale reports, then versions nothing needs any more."""
    now = timezone.now()
    models.AgentConfigurationReport.objects.filter(
        identity__offering=offering, reported_at__lt=now - FORGET_REPORTS_AFTER
    ).delete()
    reported = models.AgentConfigurationReport.objects.filter(
        identity__offering=offering
    ).values("configuration_version")
    models.AgentConfigurationSnapshot.objects.filter(
        offering=offering,
        last_served__lt=now - KEEP_UNREPORTED_FOR,
    ).exclude(version=current_version).exclude(version__in=reported).delete()


def record_served(offering, served: dict[str, Any]) -> None:
    """Keep the digest of the version site_agent_config serves for the offering.

    Refreshing an existing row comes first: it is the common case, and a row
    refreshed is no longer one a parallel prune may delete. Only when nothing
    was refreshed is the row looked up and, if missing, created; a version
    seen for the first time is when older ones may have become unneeded.
    """
    version = served["version"]
    now = timezone.now()
    refreshed = models.AgentConfigurationSnapshot.objects.filter(
        offering=offering,
        version=version,
        last_served__lt=now - REFRESH_SERVED_AFTER,
    ).update(last_served=now)
    if refreshed:
        return
    _, created = models.AgentConfigurationSnapshot.objects.get_or_create(
        offering=offering,
        version=version,
        defaults={"digest": digest(served["offering"]), "last_served": now},
    )
    if created:
        prune(offering, version)


def report_status(
    report: models.AgentConfigurationReport, current: dict[str, Any]
) -> dict[str, Any]:
    """Whether the agent process of ``report`` runs ``current``, and what changed."""
    loaded = report.configuration_version
    restart_needed = loaded != current["version"]
    changes: list[dict[str, Any]] = []
    changes_known = True
    if restart_needed:
        snapshot = models.AgentConfigurationSnapshot.objects.filter(
            offering=report.identity.offering, version=loaded
        ).first()
        if snapshot is None:
            changes_known = False
        else:
            changes = diff(snapshot.digest, digest(current["offering"]))
    return {
        "agent_mode": report.agent_mode,
        "loaded_version": loaded,
        "current_version": current["version"],
        "reported_at": report.reported_at,
        "restart_needed": restart_needed,
        "changes_known": changes_known,
        "changes": changes,
    }


def report_loaded_version(identity, agent_mode: str, version: str) -> dict[str, Any]:
    """Record the version an agent process loaded; return its status."""
    report, _ = models.AgentConfigurationReport.objects.update_or_create(
        identity=identity,
        agent_mode=agent_mode,
        defaults={"configuration_version": version, "reported_at": timezone.now()},
    )
    current = config_builder.offering_agent_config(identity.offering)
    prune(identity.offering, cast(str, current["version"]))
    return report_status(report, current)


def identity_status(identity) -> list[dict[str, Any]]:
    """Status of each agent process that reported for the identity."""
    reports = list(live_reports().filter(identity=identity))
    if not reports:
        return []
    current = config_builder.offering_agent_config(identity.offering)
    return [report_status(report, current) for report in reports]
