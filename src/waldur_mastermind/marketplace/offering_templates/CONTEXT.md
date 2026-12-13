# Operations

Operations contains administrative and analytical tools that act across all upstream marketplace contexts without any upstream context depending back on them: declarative offering creation and diffing (`offering_templates`), transactional consolidation of duplicate offerings (`offering_merge`), and read-only cross-domain statistics (`stats`).

## Owns

- Packages: `offering_templates`, `offering_merge`, `stats`
- Template models in `offering_templates.models`: `OfferingTemplate`, `OfferingTemplateVersion`
- Merge journal models in `offering_merge.models`: `OfferingMerge`, `OfferingMergeChange`
- `stats` owns **no database tables**; it runs read-only aggregation queries across upstream contexts and `hooks` providers.

## Ubiquitous language

- **Offering template & version** (`offering_templates.models.OfferingTemplate`, `offering_templates.models.OfferingTemplateVersion`): a parameterized JSON blueprint (`document`, `parameters`) for instantiating or diffing a `catalog.models.Offering` (`offering_templates.engine.fill_document`, `offering_templates.engine.document_diff`), snapshotted into immutable SHA-256 hashed `OfferingTemplateVersion` records on change.
- **Offering merge & journal** (`offering_merge.models.OfferingMerge`, `offering_merge.models.OfferingMergeChange`): a previewable, reversible consolidation of one or more source offerings into a target offering (`Draft` -> `Executing` -> `Executed` / `Failed` -> `Undoing` -> `Undone`), recording row-level before/after snapshots in `OfferingMergeChange` so `offering_merge.engine.undo` can restore prior foreign keys and JSON snapshots.
- **Relation coverage** (`offering_merge.coverage`): static registry (`discover_relations`, `find_uncovered_relations`) ensuring every foreign key and M2M relation pointing to `Offering`, `Plan`, `OfferingComponent`, or `PlanComponent` has an explicit merge/undo strategy.
- **Marketplace stats** (`stats.views.StatsViewSet`, `stats.provider_offering_stats`, `stats.service_provider_stats`): staff, provider, and offering analytics endpoints aggregating resource counts, revenue/invoice metrics (via `hooks.InvoicesReportingProvider`), user demographics, and growth deltas.

## Public interface

- **Read models**: `offering_templates.models.OfferingTemplate`, `offering_templates.models.OfferingTemplateVersion`, `offering_merge.models.OfferingMerge`, `offering_merge.models.OfferingMergeChange`.
- **Template engine & views**:
  - `offering_templates.engine`: `check_parameters`, `find_secrets`, `check_document`, `resolve_parameters`, `fill_document`, `document_diff`, `public_document`
  - `offering_templates.views.OfferingTemplateViewSet`, `offering_templates.views.ProviderOfferingTemplatesMixin` (composed in `provider_offerings`)
  - `offering_templates.services.create_offering_from_template`: imports the filled-in document through `catalog.services.importing.import_offering_document` and records the template version, creates the document's SLURM periodic usage policy (if any) through `hooks.PolicyProvider` in the same transaction; a dry run rolls back
- **Merge engine, tasks & views**:
  - `offering_merge.engine`: `preview`, `suggest_mapping`, `execute`, `undo_blockers`, `undo`, `OfferingMergeError`
  - `offering_merge.coverage`: `discover_relations`, `find_uncovered_relations`, `find_stale_entries`
  - `offering_merge.tasks`: `execute_offering_merge`, `undo_offering_merge`
  - `offering_merge.views.OfferingMergeViewSet`
- **Stats views & composed mixins**:
  - `stats.views.StatsViewSet`
  - `stats.provider_offering_stats.ProviderOfferingStatsMixin` (composed in `provider_offerings`)
  - `stats.service_provider_stats.ServiceProviderStatsMixin` (composed in `service_providers`)

## Subscribed events

- **None.** `offering_templates`, `offering_merge`, and `stats` connect no model or domain signal receivers in `apps.MarketplaceConfig.ready`; they run strictly on explicit API requests or Celery tasks (`offering_merge.tasks.execute_offering_merge`, `offering_merge.tasks.undo_offering_merge`).

## Core invariants

- **Top of the marketplace context DAG**: no other marketplace context may import `offering_templates`, `offering_merge`, or `stats` (the legacy `Offering.template` FK in `catalog.models` is an accepted schema-only link tracked in `docs/guides/modularization.md`).
- **Every `Offering` / `Plan` / `OfferingComponent` relation must be covered by merge**: `offering_merge.coverage.find_uncovered_relations` fails tests when a new FK or M2M to catalog entities is added without a merge policy in `offering_merge`.
- **Merges are journalled, verified, and undo-guarded**: `offering_merge.engine.execute` records `OfferingMergeChange` entries, rewrites affected invoice snapshots (`offering_merge.engine.rewrite_invoice_snapshots`), verifies zero leftover rows on source offerings, and `offering_merge.engine.undo_blockers` refuses undo when post-merge mutations would be clobbered.
- **Template secrets never appear in public template documents**: `offering_templates.engine.find_secrets` and `offering_templates.engine.public_document` reject or strip secret values from exported blueprints; dry-run previews roll back cleanly via `offering_templates.services._DryRunRollback`.
- **`stats` is strictly read-only**: endpoints in `stats` never mutate domain models and read billing/support/campaign totals through `hooks` (`hooks.InvoicesReportingProvider`, `hooks.count_unresolved_tickets`, `hooks.count_active_campaigns`).
