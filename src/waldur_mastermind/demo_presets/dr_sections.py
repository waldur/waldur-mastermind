"""Preset sections for disaster recovery: the stores, target profiles and
policies of the infosystems, their gates, and a history of operations with
what each left behind (events, packages, validation runs and their levels,
gate runs and who acted on them).

Every time is given relative to the moment the preset is loaded (``"-26h"``,
``"-3d"``, ``"-90m"``), so a demo loaded on any day reads as current: the
newest backup is within the recovery point objective and nothing is stale.
Rows are written as they are, with no DR service call, event or webhook:
the history is a record of what happened, and every operation in it is
over, so the periodic DR tasks find nothing to do.

Mixed into ``import_structure``'s command after the infosystem sections,
whose bindings the manifests are built from.
"""

import datetime
import re
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone

from waldur_core.core.models import User
from waldur_core.structure.models import Customer, Project
from waldur_mastermind.infosystem import enums as infosystem_enums
from waldur_mastermind.infosystem import models as infosystem_models
from waldur_mastermind.infosystem.drim import gates as dr_gates
from waldur_mastermind.infosystem.drim import manifest as dr_manifest
from waldur_mastermind.marketplace.catalog.models import Offering

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.core.management.base import BaseCommand
    from django.db.models import Manager, Model

SECTIONS = ("dr_stores", "dr_profiles", "dr_policies", "dr_gates", "dr_operations")

_OFFSET = re.compile(r"^-(\d+)([smhd])$")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
REVISION_FORMAT = "%Y-%m-%dT%H-%M-%SZ"


def when(value, now):
    """A time given relative to ``now`` (``"-26h"``), or None."""
    if value in (None, ""):
        return None
    match = _OFFSET.match(str(value))
    if not match:
        raise ValueError(f"{value!r} is not a time before the load, like '-26h'")
    amount, unit = match.groups()
    return now - datetime.timedelta(**{_UNITS[unit]: int(amount)})


def _checks(manifest, policy, verdict):
    """The checks of a validation run at each level, named as the DR service
    names them from the manifest."""
    spec = manifest.get("spec") or {}
    components = [c["name"] for c in spec.get("components") or []]
    flows = [
        f"tcp {row['from']} -> {row['startupGate']['target']}"
        for row in spec.get("relationships") or []
        if row.get("startupGate")
    ]
    application = [
        f"{check['type']} {check['target']}"
        for check in policy.application_checks or []
        if check.get("type") and check.get("target")
    ]
    return {
        infosystem_enums.DRValidationLevels.PACKAGE: [
            {"name": "checksum", "verdict": verdict},
            {"name": "manifest-schema", "verdict": verdict},
        ],
        infosystem_enums.DRValidationLevels.INFRASTRUCTURE: [
            {
                "name": f"vm-running {name}",
                "verdict": verdict,
                "modeAchieved": "static-remap",
            }
            for name in components
        ],
        infosystem_enums.DRValidationLevels.CONNECTIVITY: [
            {"name": name, "verdict": verdict} for name in flows
        ],
        infosystem_enums.DRValidationLevels.APPLICATION: [
            {"name": name, "verdict": verdict} for name in application
        ],
    }


if TYPE_CHECKING:

    class ImportCommandHost(BaseCommand):
        """What ``import_structure``'s command gives the sections mixed into it."""

        stats: dict[str, dict[str, int]]
        dry_run: bool
        update_existing: bool

        def _safe_import(
            self, import_type: str, import_func: Callable[[], object]
        ) -> None: ...

        def _import_plain_rows(
            self,
            section: str,
            model: type[Model],
            rows: list[dict],
            build: Callable[[dict], dict],
            quiet: bool = False,
        ) -> list[dict]: ...

        @staticmethod
        def _row_of[M: Model](
            model: type[M], uuid, what: str, manager: Manager[M] | None = None
        ) -> M: ...

        @staticmethod
        def _optional_row[M: Model](
            model: type[M], uuid, manager: Manager[M] | None = None
        ) -> M | None: ...

else:
    ImportCommandHost = object


class DRSections(ImportCommandHost):
    def import_dr_sections(self, data):
        self._dr_now = timezone.now()
        self._dr_manifests = {}
        for section in SECTIONS:
            rows = data.get(section, [])
            importer = getattr(self, f"import_{section}")
            self._safe_import(
                section, lambda importer=importer, rows=rows: importer(rows)
            )

    def _dr_when(self, value):
        return when(value, self._dr_now)

    def _dr_user(self, uuid):
        return User.objects.filter(uuid=uuid).first() if uuid else None

    def _dr_skip(self, section, model, uuid):
        """True when the row is there already and is to be left alone."""
        if model.objects.filter(uuid=uuid).exists() and not self.update_existing:
            self.stats[section]["skipped"] += 1
            return True
        return False

    def _dr_rows(self, section, rows, write):
        if not rows:
            return
        self.stdout.write(f"Importing {section.replace('_', ' ')}...")
        for row in rows:
            try:
                if self.dry_run:
                    self.stats[section]["created"] += 1
                    continue
                with transaction.atomic():
                    outcome = write(row)
                if outcome:
                    self.stats[section][outcome] += 1
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to import {section} row "
                        f"{row.get('uuid') or row.get('environment_uuid')}: {e}"
                    )
                )
                self.stats[section]["errors"] += 1

    def _dr_save(self, model, uuid, values):
        """Create or update by uuid through ``save()``, which encrypts a
        store's secret key as ``update()`` would not."""
        instance = model.objects.filter(uuid=uuid).first()
        outcome = "updated" if instance else "created"
        instance = instance or model(uuid=uuid)
        for key, value in values.items():
            setattr(instance, key, value)
        instance.save()
        return instance, outcome

    def import_dr_stores(self, rows):
        def write(row):
            if self._dr_skip("dr_stores", infosystem_models.DRStore, row["uuid"]):
                return None
            _store, outcome = self._dr_save(
                infosystem_models.DRStore,
                row["uuid"],
                {
                    "customer": self._row_of(
                        Customer, row["customer_uuid"], "customer"
                    ),
                    "name": row["name"],
                    "endpoint": row["endpoint"],
                    "bucket": row["bucket"],
                    "region": row.get("region", ""),
                    "access_key": row["access_key"],
                    "secret_key": row["secret_key"],
                    "verify_ssl": row.get("verify_ssl", True),
                    "encryption": row.get(
                        "encryption", infosystem_enums.DREncryption.NONE
                    ),
                    "object_lock_days": row.get("object_lock_days"),
                },
            )
            return outcome

        self._dr_rows("dr_stores", rows, write)

    def import_dr_profiles(self, rows):
        def write(row):
            if self._dr_skip("dr_profiles", infosystem_models.DRProfile, row["uuid"]):
                return None
            _profile, outcome = self._dr_save(
                infosystem_models.DRProfile,
                row["uuid"],
                {
                    "customer": self._row_of(
                        Customer, row["customer_uuid"], "customer"
                    ),
                    "name": row["name"],
                    "target_offering": self._optional_row(
                        Offering, row.get("target_offering_uuid")
                    ),
                    "target_project": self._optional_row(
                        Project, row.get("target_project_uuid")
                    ),
                    "platform": row.get("platform", {}),
                    "networks": row.get("networks", {}),
                    "externals": row.get("externals", {}),
                    "capability": row.get("capability", {}),
                },
            )
            return outcome

        self._dr_rows("dr_profiles", rows, write)

    def import_dr_policies(self, rows):
        """A policy has no uuid of its own: it is the environment's."""

        def write(row):
            environment = self._row_of(
                infosystem_models.InfosystemEnvironment,
                row["environment_uuid"],
                "environment",
            )
            existing = infosystem_models.DRPolicy.objects.filter(
                environment=environment
            ).first()
            if existing and not self.update_existing:
                return "skipped"
            policy, _created = infosystem_models.DRPolicy.objects.update_or_create(
                environment=environment,
                defaults={
                    "store": self._optional_row(
                        infosystem_models.DRStore, row.get("store_uuid")
                    ),
                    "schedule": row.get("schedule", ""),
                    "retention": row.get("retention", {}),
                    "validate_every_seconds": row.get("validate_every_seconds"),
                    "rpo_seconds": row.get("rpo_seconds"),
                    "rto_seconds": row.get("rto_seconds"),
                    "consistency": row.get(
                        "consistency", infosystem_enums.DRConsistency.CRASH
                    ),
                    "address_mode": row.get(
                        "address_mode", infosystem_enums.DRAddressModes.STATIC_REMAP
                    ),
                    "secrets_required": row.get("secrets_required", []),
                    "application_checks": row.get("application_checks", []),
                    "rpo_breach_reported_since": None,
                },
            )
            policy.profiles.set(
                infosystem_models.DRProfile.objects.filter(
                    uuid__in=row.get("profile_uuids", [])
                )
            )
            if row.get("created"):
                infosystem_models.DRPolicy.objects.filter(pk=policy.pk).update(
                    created=self._dr_when(row["created"])
                )
            return "updated" if existing else "created"

        self._dr_rows("dr_policies", rows, write)

    def import_dr_gates(self, rows):
        def write(row):
            if self._dr_skip("dr_gates", infosystem_models.DRGate, row["uuid"]):
                return None
            policy = infosystem_models.DRPolicy.objects.get(
                environment__uuid=row["environment_uuid"]
            )
            values = {
                key: row[key]
                for key in (
                    "operation",
                    "position",
                    "level",
                    "is_enabled",
                    "order",
                    "instructions",
                    "approvals_required",
                    "secret_names",
                    "confirmations_required",
                    "owner_role",
                    "timeout_seconds",
                )
                if key in row
            }
            _gate, outcome = self._dr_save(
                infosystem_models.DRGate,
                row["uuid"],
                {
                    "policy": policy,
                    "kind": row["kind"],
                    "title": row["title"],
                    **values,
                },
            )
            return outcome

        self._dr_rows("dr_gates", rows, write)

    def _dr_manifest(self, environment):
        """What a backup captures: the infosystem as it is."""
        if environment.pk not in self._dr_manifests:
            self._dr_manifests[environment.pk] = dr_manifest.build(environment)
        return self._dr_manifests[environment.pk]

    def import_dr_operations(self, rows):
        """Operations in the order given, each with its events and what it
        left behind; a later operation may name an earlier one's package."""

        def write(row):
            if self._dr_skip(
                "dr_operations", infosystem_models.DROperation, row["uuid"]
            ):
                return None
            environment = self._row_of(
                infosystem_models.InfosystemEnvironment,
                row["environment_uuid"],
                "environment",
            )
            policy = environment.dr_policy
            if row.get("state") not in infosystem_enums.TERMINAL_DR_STATES:
                raise ValueError("a preset operation must be over")
            # Rewritten whole: its events, run and gate runs go with it, and
            # its package, which would otherwise outlive it.
            infosystem_models.DRPackage.objects.filter(
                uuid=(row.get("package") or {}).get("uuid")
            ).delete()
            infosystem_models.DROperation.objects.filter(uuid=row["uuid"]).delete()

            # As the service requests each (drim.service): a backup carries
            # the infosystem as it is; a validation or a recovery the
            # package it restores, with only its own gates, and a recovery
            # its target too.
            source = row.get("package_of")
            if source:
                package = infosystem_models.DRPackage.objects.get(
                    operation__uuid=source
                )
                operation_gates = dr_gates.of_policy(policy, row["operation"])
                manifest = dr_manifest.for_operation(
                    package, policy, row["operation"], operation_gates
                )
                gate_specs = dr_gates.snapshot(operation_gates)
                parameters = {
                    "revision": package.revision,
                    "indexChecksum": package.index_checksum,
                }
                if row["operation"] == infosystem_enums.DROperations.RECOVER:
                    target = policy.profiles.get(uuid=row["profile_uuid"])
                    parameters["profile"] = dr_manifest.slug(target.name, "profile")
            else:
                package = None
                manifest = self._dr_manifest(environment)
                gate_specs = {}
                parameters = {}
            created = self._dr_when(row["created"])
            finished = self._dr_when(row["finished"])
            operation = infosystem_models.DROperation.objects.create(
                uuid=row["uuid"],
                environment=environment,
                operation=row["operation"],
                state=row["state"],
                parameters=parameters,
                manifest=manifest,
                gate_specs=gate_specs,
                stage=row.get("stage", ""),
                progress_percent=row.get("progress_percent", 100),
                reason_code=row.get("reason_code", ""),
                requested_by=self._dr_user(row.get("requested_by_uuid")),
                claimed_by=self._dr_user(row.get("claimed_by_uuid")),
                claimed_at=self._dr_when(row.get("claimed")),
                finished_at=finished,
                store=policy.store,
            )
            self._dr_events(operation, row.get("events", []))
            if "package" in row:
                package = self._dr_package(operation, manifest, row["package"])
            if "validation" in row:
                self._dr_validation(
                    operation, policy, manifest, package, row["validation"]
                )
            for gate_run in row.get("gate_runs", []):
                self._dr_gate_run(operation, gate_run)
            # Last, as every save above stamps the operation modified now.
            infosystem_models.DROperation.objects.filter(pk=operation.pk).update(
                created=created, modified=finished
            )
            return "created"

        self._dr_rows("dr_operations", rows, write)

    def _dr_events(self, operation, events):
        for seq, event in enumerate(events):
            at = self._dr_when(event["at"])
            infosystem_models.DREvent.objects.create(
                operation=operation,
                seq=seq,
                event=event["event"],
                payload=event.get("payload", {}),
                emitted_at=at,
                received_at=at,
                source=event.get("source", infosystem_enums.DREventSources.SERVICE),
                user=self._dr_user(event.get("user_uuid")),
            )
        operation.last_seq = len(events) - 1
        operation.save(update_fields=["last_seq"])

    def _dr_package(self, operation, manifest, row):
        created = self._dr_when(row["created"])
        components = [
            c["name"] for c in (manifest.get("spec") or {}).get("components", [])
        ]
        size = int(row.get("size_bytes", 0))
        artifacts = {
            f"{name}-disk-0": {
                "sizeBytes": size // max(len(components), 1),
                "sha256": f"{index:064x}",
                "format": "raw",
                "compression": "none",
            }
            for index, name in enumerate(components, 1)
        }
        package = infosystem_models.DRPackage.objects.create(
            uuid=row["uuid"],
            environment=operation.environment,
            operation=operation,
            store=operation.store,
            revision=created.strftime(REVISION_FORMAT),
            manifest=manifest,
            index={"artifacts": artifacts},
            capture={"mode": "full", "method": "volume-upload-to-image"},
            size_bytes=size,
            index_checksum=row["index_checksum"],
            package_format_version="2.0.0",
        )
        # Protection reads the newest backup's package by when it was made.
        infosystem_models.DRPackage.objects.filter(pk=package.pk).update(
            created=created, modified=created
        )
        package.refresh_from_db()
        return package

    def _dr_validation(self, operation, policy, manifest, package, row):
        verdict = row["verdict"]
        started = self._dr_when(row["started"])
        finished = self._dr_when(row["finished"])
        checks = _checks(manifest, policy, verdict)
        seconds = row.get("level_seconds", {})
        run = infosystem_models.DRValidationRun.objects.create(
            uuid=row["uuid"],
            operation=operation,
            environment=operation.environment,
            package=package,
            number=row["number"],
            revision=package.revision if package else "",
            verdict=verdict,
            started_at=started,
            finished_at=finished,
            executed=sum(len(level) for level in checks.values()),
            clone_seconds=row.get("clone_seconds"),
            torn_down=True,
            # The uuid is still the preset's string until the row is reread.
            report_path=f"validations/{str(operation.uuid)}/report.json",
            report_sha256=row.get("report_sha256", ""),
            signature_algorithm="ed25519",
            public_key_fingerprint=row.get("public_key_fingerprint", ""),
        )
        for position, level in enumerate(infosystem_enums.DRValidationLevels.values):
            infosystem_models.DRValidationLevel.objects.create(
                run=run,
                level=level,
                position=position,
                verdict=verdict,
                seconds=seconds.get(level),
                checks=checks[level],
            )
        if package is not None:
            package.validation_summary = {
                "revision": package.revision,
                "verdict": verdict,
                "levels": [
                    {
                        "level": level,
                        "verdict": verdict,
                        "durationSeconds": seconds.get(level),
                    }
                    for level in infosystem_enums.DRValidationLevels.values
                ],
            }
            package.last_validated = finished
            package.save(update_fields=["validation_summary", "last_validated"])

    def _dr_gate_run(self, operation, row):
        gate = infosystem_models.DRGate.objects.get(uuid=row["gate_uuid"])
        opened = self._dr_when(row["opened"])
        run = infosystem_models.DRGateRun.objects.create(
            uuid=row["uuid"],
            operation=operation,
            gate=gate,
            gate_ref=dr_gates.gate_id(gate),
            spec=dr_gates.run_spec(gate),
            state=row["state"],
            opened_at=opened,
            deadline=opened + datetime.timedelta(seconds=gate.timeout_seconds),
            cleared_at=self._dr_when(row.get("cleared")),
        )
        for action in row.get("actions", []):
            user = self._dr_user(action["user_uuid"])
            infosystem_models.DRGateAction.objects.create(
                run=run,
                user=user,
                user_name=user.full_name if user else "",
                kind=action["kind"],
                secret_name=action.get("secret_name", ""),
                comment=action.get("comment", ""),
                created=self._dr_when(action["at"]),
            )
