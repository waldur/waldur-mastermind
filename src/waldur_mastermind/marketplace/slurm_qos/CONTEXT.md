# Offering features

Offering features groups optional, domain-specific capabilities hung off a `catalog.models.Offering`: SLURM partitions and QoS profiles (`slurm_qos`), HPC software catalogs (`software_catalog`), and provider maintenance windows and reservations (`maintenance`). Nothing in the marketplace depends on these packages, so deployments that do not use them pay no coupling cost.

## Owns

- Packages: `slurm_qos`, `software_catalog`, `maintenance`
- SLURM partition & QoS models in `slurm_qos.models`: `OfferingPartition`, `SlurmOfferingQoS`, `SlurmPartitionQoS`
- Software catalog models in `software_catalog.models`: `SoftwareCatalog`, `SoftwarePackage`, `SoftwareVersion`, `SoftwareTarget`, `OfferingSoftwareCatalog`, `OfferingSoftwareAvailability`, `PendingSoftwareCatalogImport`
- Maintenance models in `maintenance.models`: `MaintenanceAnnouncement`, `MaintenanceAnnouncementOffering`, `MaintenanceAnnouncementTemplate`, `MaintenanceAnnouncementOfferingTemplate`

## Ubiquitous language

- **Partition** (`slurm_qos.models.OfferingPartition`): a SLURM compute queue advertised on an offering with node, CPU, GPU, memory, and time-limit parameters.
- **QoS profile** (`slurm_qos.models.SlurmOfferingQoS`, `slurm_qos.models.SlurmPartitionQoS`): a SLURM Quality-of-Service definition (`flags`, TRES limits, priority, usage factor) attached to an offering and linked to partitions with optional per-partition overrides.
- **Software catalog** (`software_catalog.models.SoftwareCatalog`): a versioned external package repository (such as EESSI or Spack) loaded via `software_catalog.loaders` and bound to offerings through `OfferingSoftwareCatalog` with enabled CPU targets and partition links.
- **Maintenance announcement** (`maintenance.models.MaintenanceAnnouncement`): a scheduled (`Draft` -> `Scheduled` -> `In progress` -> `Completed` / `Cancelled`) service window created by a `ServiceProvider`, affecting one or more offerings (`MaintenanceAnnouncementOffering`) with impact levels (`MaintenanceType`).
- **Site reservation** (`maintenance.reservations.SiteReservation`): a scheduler reservation window derived from or imported into a `MaintenanceAnnouncementOffering` (`maintenance.reservations.desired_reservations`, `maintenance.reservations.import_site_reservations`).

## Public interface

- **Read models**: `slurm_qos.models.OfferingPartition`, `slurm_qos.models.SlurmOfferingQoS`, `software_catalog.models.SoftwareCatalog`, `software_catalog.models.OfferingSoftwareCatalog`, `maintenance.models.MaintenanceAnnouncement`, `maintenance.models.MaintenanceAnnouncementOffering`.
- **Composed offering viewset mixins** (wired in `provider_offerings`):
  - `slurm_qos.views.ProviderOfferingSlurmQosMixin`
  - `software_catalog.views.ProviderOfferingSoftwareCatalogMixin`
  - `maintenance.views.ProviderOfferingMaintenanceMixin`
- **Standalone viewsets**:
  - `software_catalog.views`: `SoftwareCatalogViewSet`, `SoftwarePackageViewSet`, `SoftwareVersionViewSet`, `SoftwareTargetViewSet`
  - `maintenance.views`: `MaintenanceAnnouncementViewSet`, `MaintenanceAnnouncementOfferingViewSet`, `MaintenanceAnnouncementTemplateViewSet`, `MaintenanceAnnouncementOfferingTemplateViewSet`, `PublicMaintenanceAnnouncementViewSet`
- **Serializer & prefetch extensions on `catalog` details** (wired in `apps.MarketplaceConfig.ready`):
  - `slurm_qos.serializers.OFFERING_PARTITIONS` and `slurm_qos.serializers.OFFERING_QOS_PROFILES`
  - `software_catalog.serializers.OFFERING_SOFTWARE_CATALOGS`
- **Catalog loaders & reservation helpers**:
  - `software_catalog.loaders.eessi.EESSICatalogLoader`, `software_catalog.loaders.spack.SpackCatalogLoader`
  - `software_catalog.tasks`: `update_software_catalogs`, `import_software_catalog`, `cleanup_old_software_catalogs`
  - `software_catalog.push.stage_import` (site agents push a catalog for their offering; `software_catalog.permissions.can_push_software_catalog` gates it)
  - `maintenance.reservations`: `desired_reservations`, `import_site_reservations`
  - `maintenance.tasks.process_maintenance_announcement_transitions`

## Subscribed events

- `waldur_core.core.contributions` -> `slurm_qos.serializers.OFFERING_PARTITIONS`, `slurm_qos.serializers.OFFERING_QOS_PROFILES` and `software_catalog.serializers.OFFERING_SOFTWARE_CATALOGS`: fill the `partitions`, `qos_profiles`, and `software_catalogs` slots of `catalog.serializers.ProviderOfferingDetailsSerializer` and its subclasses, loaded once per page, without `catalog` importing these packages.
- Own model signals in `maintenance.handlers`: `maintenance.handlers.log_maintenance_announcement_events` (`post_save`) and `maintenance.handlers.log_maintenance_announcement_deleted` (`pre_delete`) record audit events for `MaintenanceAnnouncement`.

## Core invariants

- **Leaf packages within early catalog extension layer**: `slurm_qos`, `software_catalog`, and `maintenance` depend on `catalog` (and `shared`/kernel) and never on `orders`, `resources`, `accounts`, `usage`, `api_keys`, or `site_agent`.
- **Partition-QoS scoping**: a `SlurmPartitionQoS` link may only join an `OfferingPartition` and a `SlurmOfferingQoS` belonging to the same `Offering` (`slurm_qos.serializers.SetPartitionQoSSerializer`).
- **Pushed software catalogs**: a pushed catalog belongs to the organization of the offering its first push named and is visible only to that organization and to who can see an offering linked to it (`software_catalog.managers.SoftwareCatalogQuerySet`). A link that does not track installation has no installation state (`software_catalog.services.forget_installation`). Whatever writes or deletes a link, its installation state or a catalog locks the catalog before the link, as a load of a pushed catalog does (`software_catalog.services.lock_link`).
- **Unique software catalog versions and targets**: `(catalog, name)` on `SoftwarePackage`, `(package, version)` on `SoftwareVersion`, and `(version, target_type, target_name, target_subtype)` on `SoftwareTarget` are unique; `OfferingSoftwareCatalog` binds `(offering, catalog)` at most once (`software_catalog.models`).
- **CPU restrictions are per link**: an offering's software lists (`offering_uuid` on packages and versions) narrow each catalog by its own link's `enabled_cpu_family` / `enabled_cpu_microarchitectures`; a link to a catalog without CPU target restrictions, or with none set, allows the whole catalog (`software_catalog.cpu_availability.OfferingCpuRule`).
- **Maintenance provider ownership**: every `MaintenanceAnnouncementOffering` linked to a `MaintenanceAnnouncement` must belong to an offering of that announcement's `service_provider` (`maintenance.permissions.check_maintenance_announcement_offering_create_permissions`, `maintenance.serializers.MaintenanceAnnouncementOfferingSerializer`). Links left behind by a moved offering are ignored (`maintenance.models.MaintenanceAnnouncementOfferingQuerySet`), and `maintenance.offering_dependents.provider` refuses the move while maintenance is under way.
- **Scheduled maintenance transitions**: `maintenance.tasks.process_maintenance_announcement_transitions` advances scheduled announcements into `In progress` and `Completed` strictly according to `scheduled_start` and `scheduled_end`.
