"""Preset sections for the infosystems: the shipped templates the calculator
quotes, the sites and availability promises of offerings, the systems with
their environments, components and dependencies.

Mixed into ``import_structure``'s command, whose ``_import_plain_rows``,
``_row_of`` and ``stats`` they use. Imported after resources and orders, so
that components find the resources their selectors name; bindings are not
written by the preset but derived from those selectors once the environments
are in, as the periodic re-evaluation would.
"""

from decimal import Decimal

from django.db import transaction

from waldur_core.structure.models import Customer, Project
from waldur_mastermind.demo_presets import dr_sections
from waldur_mastermind.infosystem import bindings, template_library
from waldur_mastermind.infosystem import models as infosystem_models
from waldur_mastermind.marketplace.catalog.models import Category, Offering, Plan

# In import order: each section's rows reference the ones before it.
SECTIONS = (
    "infosystem_templates",
    "offering_sites",
    "offering_promises",
    "infosystems",
    "infosystem_environments",
    "infosystem_components",
    "infosystem_dependencies",
    *dr_sections.SECTIONS,
)


def _decimal(value):
    return None if value in (None, "") else Decimal(str(value))


class InfosystemSections(dr_sections.DRSections):
    def import_infosystem_sections(self, data):
        self._safe_import(
            "infosystem_templates",
            lambda: self.import_infosystem_templates(
                data.get("infosystem_templates", [])
            ),
        )
        self._safe_import(
            "offering_sites",
            lambda: self.import_offering_sites(data.get("offering_sites", [])),
        )
        self._safe_import(
            "offering_promises",
            lambda: self.import_offering_promises(data.get("offering_promises", [])),
        )
        self._safe_import(
            "infosystems",
            lambda: self.import_infosystems(data.get("infosystems", [])),
        )
        self._safe_import(
            "infosystem_environments",
            lambda: self.import_infosystem_environments(
                data.get("infosystem_environments", [])
            ),
        )
        self._safe_import(
            "infosystem_components",
            lambda: self.import_infosystem_components(
                data.get("infosystem_components", [])
            ),
        )
        self._safe_import(
            "infosystem_dependencies",
            lambda: self.import_infosystem_dependencies(
                data.get("infosystem_dependencies", [])
            ),
        )
        self._safe_import(
            "infosystem_environments",
            lambda: self.bind_infosystem_environments(
                data.get("infosystem_environments", [])
            ),
        )
        # After the bindings, which the operations' manifests are built from.
        self.import_dr_sections(data)

    def import_infosystem_templates(self, keys):
        """The shipped templates of ``keys``, published, as
        ``load_infosystem_templates`` loads them: after the categories, which
        their functions are priced in."""
        if not keys:
            return
        self.stdout.write("Loading infosystem templates...")
        stats = self.stats["infosystem_templates"]
        if self.dry_run:
            stats["created"] += len(keys)
            return
        for _template, created in template_library.load(keys=keys):
            stats["created" if created else "skipped"] += 1

    def import_offering_sites(self, rows):
        """The site an offering's resources run in. Keyed by offering: a site
        has no UUID of its own."""
        if not rows:
            return
        self.stdout.write("Importing offering sites...")
        stats = self.stats["offering_sites"]
        for row in rows:
            try:
                offering = self._row_of(Offering, row.get("offering_uuid"), "offering")
                existing = infosystem_models.OfferingSite.objects.filter(
                    offering=offering
                ).exists()
                if existing and not self.update_existing:
                    stats["skipped"] += 1
                    continue
                if not self.dry_run:
                    with transaction.atomic():
                        infosystem_models.OfferingSite.objects.update_or_create(
                            offering=offering,
                            defaults={
                                "site": row["site"],
                                "jurisdiction": row.get("jurisdiction", ""),
                            },
                        )
                stats["updated" if existing else "created"] += 1
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Skipping offering site of {row.get('offering_uuid')}: {e}"
                    )
                )
                stats["errors"] += 1

    def import_offering_promises(self, rows):
        self._import_plain_rows(
            "offering_promises",
            infosystem_models.OfferingPromise,
            rows,
            lambda row: {
                "offering": self._row_of(
                    Offering, row.get("offering_uuid"), "offering"
                ),
                "availability": _decimal(row["availability"]),
                "source": row.get("source", "contract"),
                "note": row.get("note", ""),
            },
        )

    def import_infosystems(self, rows):
        self._import_plain_rows(
            "infosystems",
            infosystem_models.Infosystem,
            rows,
            lambda row: {
                "customer": self._row_of(
                    Customer, row.get("customer_uuid"), "customer"
                ),
                "name": row["name"],
                "description": row.get("description", ""),
                "external_ref": row.get("external_ref", ""),
            },
        )

    def import_infosystem_environments(self, rows):
        def build(row):
            infosystem = self._row_of(
                infosystem_models.Infosystem,
                row.get("infosystem_uuid"),
                "infosystem",
            )
            return {
                "infosystem": infosystem,
                "customer": infosystem.customer,
                "project": self._optional_row(Project, row.get("project_uuid")),
                "name": row["name"],
                "description": row.get("description", ""),
                "kind": row.get("kind", "production"),
                "state": row.get("state", "active"),
                "availability_target": _decimal(row.get("availability_target")),
            }

        self._import_plain_rows(
            "infosystem_environments",
            infosystem_models.InfosystemEnvironment,
            rows,
            build,
        )

    def import_infosystem_components(self, rows):
        self._import_plain_rows(
            "infosystem_components",
            infosystem_models.Component,
            rows,
            lambda row: {
                "environment": self._row_of(
                    infosystem_models.InfosystemEnvironment,
                    row.get("environment_uuid"),
                    "environment",
                ),
                "name": row["name"],
                "description": row.get("description", ""),
                "role": row.get("role", "other"),
                "kind": row.get("kind", "bound"),
                "selector": row.get("selector", {}),
                "expected_min": row.get("expected_min"),
                "expected_max": row.get("expected_max"),
                "required_count": row.get("required_count", 1),
                "critical": row.get("critical", True),
                "entry_point": row.get("entry_point"),
                "intended_plan": self._optional_row(
                    Plan, row.get("intended_plan_uuid")
                ),
                "category": self._optional_row(Category, row.get("category_uuid")),
                "planned_limits": row.get("planned_limits", {}),
                "planned_count": row.get("planned_count", 1),
                "declared": row.get("declared", {}),
            },
        )

    def import_infosystem_dependencies(self, rows):
        def build(row):
            source = self._row_of(
                infosystem_models.Component,
                row.get("from_component_uuid"),
                "component",
            )
            target = self._row_of(
                infosystem_models.Component,
                row.get("to_component_uuid"),
                "component",
            )
            if source.environment_id != target.environment_id:
                raise ValueError("the components are in different environments")
            return {
                "environment_id": source.environment_id,
                "from_component": source,
                "to_component": target,
                "type": row.get("type", "depends_on"),
                "criticality": row.get("criticality", "hard"),
                "port": row.get("port"),
                "protocol": row.get("protocol"),
                "origin": row.get("origin", "user"),
                "confirmed": row.get("confirmed", False),
            }

        self._import_plain_rows(
            "infosystem_dependencies",
            infosystem_models.Dependency,
            rows,
            build,
        )

    def bind_infosystem_environments(self, rows):
        """Bind the components of the imported environments to the resources
        their selectors name."""
        if self.dry_run:
            return
        for environment in infosystem_models.InfosystemEnvironment.objects.filter(
            uuid__in=[row["uuid"] for row in rows if row.get("uuid")]
        ):
            bindings.sync_environment(environment)
