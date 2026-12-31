# CLI guide

## ai_assistant

Check the AI Assistant's configuration and score it against the
validation scenario packs. The subcommands are listed below; each
takes --help of its own.

Examples:

```yaml
waldur ai_assistant health
waldur ai_assistant validate_scenarios
waldur ai_assistant test_evaluation
waldur ai_assistant test_evaluation --scenario greeting_no_tool
waldur ai_assistant test_evaluation --user support --preload-tools
waldur ai_assistant test_evaluation --preset credit_realistic
waldur ai_assistant run_all
waldur ai_assistant docs_evaluation --database waldur_docs_eval
waldur ai_assistant docs_evaluation --database waldur_docs_eval --judge
```

```bash

usage: waldur ai_assistant
                           {health,validate_scenarios,test_evaluation,run_all,docs_evaluation} ...

positional arguments:
  {health,validate_scenarios,test_evaluation,run_all,docs_evaluation}
                        Available subcommands
    health              Check the LLM configuration, endpoint and a live
                        request
    validate_scenarios  Parse the scenario packs and report what they cover
    test_evaluation     Put the scenario packs to the live LLM and score the
                        answers
    run_all             health, then validate_scenarios, then test_evaluation
    docs_evaluation     Score the docs search and the assistant's docs answers
                        per role

```

## archive_offering

Archive an offering and terminate all its resources (including child offerings' resources), or clean up invoice items for already-terminated resources.

```bash

usage: waldur archive_offering [--dry-run]
                               {terminate,cleanup-invoices} offering_uuid

positional arguments:
  {terminate,cleanup-invoices}
                        terminate: archive offering(s) and terminate all non-
                        terminated resources. cleanup-invoices: remove current
                        month invoice items for terminated resources.
  offering_uuid         UUID of the parent offering to process.

options:
  --dry-run             List affected resources/items without making changes.

```

## assemble_changelog

Assemble changelog fragments from changelog/next/ into a release file.

```bash

usage: waldur assemble_changelog --release-version RELEASE_VERSION --date DATE
                                 [--release-type {stable,rc}]
                                 [--base-stable BASE_STABLE]
                                 [--previous PREVIOUS]
                                 [--previous-release PREVIOUS_RELEASE]
                                 [--stable-target STABLE_TARGET]
                                 [--summary SUMMARY] [--no-clear] [--dry-run]

options:
  --release-version RELEASE_VERSION
                        Release version (e.g., 8.0.8 or 8.0.8-rc.1)
  --date DATE           Release date in ISO 8601 format (e.g., 2026-04-15)
  --release-type {stable,rc}
                        Release type (default: stable)
  --base-stable BASE_STABLE
                        Previous stable version (for cumulative entries)
  --previous PREVIOUS   Immediately preceding version (for delta)
  --previous-release PREVIOUS_RELEASE
                        Path to the previous version's release file. An RC
                        carries its entries forward; a stable release uses
                        them to work out since_previous
  --stable-target STABLE_TARGET
                        Target stable version (for RC releases)
  --summary SUMMARY     Release summary text
  --no-clear            Do not clear changelog/next/ after assembly
  --dry-run             Validate and print output without writing files

```

## audit_broker_config

Audit Celery / RabbitMQ broker configuration for common publisher-reliability misconfigurations.

## audit_role_changes

Record in the audit log how role definitions changed between two moments.

```yaml
initdb runs it around the migrations and the role configuration:
```

```yaml
waldur audit_role_changes --snapshot roles.json
waldur migrate
waldur audit_role_changes --compare roles.json
```

```bash

usage: waldur audit_role_changes (--snapshot FILE | --compare FILE)
                                 [--source SOURCE]

options:
  --snapshot FILE  Write the current role definitions to FILE.
  --compare FILE   Record every difference between FILE and the current
                   definitions.
  --source SOURCE  What made the changes, as shown in the audit log.

```

## axes_list_attempts

List access attempts

## axes_reset

Reset all access attempts and lockouts

## axes_reset_failure_logs

Reset access failure log records older than given days.

```bash

usage: waldur axes_reset_failure_logs [--age AGE]

options:
  --age AGE  Maximum age for records to keep in days

```

## axes_reset_ip

Reset all access attempts and lockouts for given IP addresses

```bash

usage: waldur axes_reset_ip ip [ip ...]

positional arguments:
  ip

```

## axes_reset_ip_username

Reset all access attempts and lockouts for a given IP address and username

```bash

usage: waldur axes_reset_ip_username ip username

positional arguments:
  ip
  username

```

## axes_reset_logs

Reset access log records older than given days.

```bash

usage: waldur axes_reset_logs [--age AGE]

options:
  --age AGE  Maximum age for records to keep in days

```

## axes_reset_username

Reset all access attempts and lockouts for given usernames

```bash

usage: waldur axes_reset_username username [username ...]

positional arguments:
  username

```

## backfill_credit_ledger

Reconstruct credit drawdown that predates the transaction ledger, from compensation invoice items and minimal-consumption audit events. Run with --dry-run first to see how much evidence survives.

```bash

usage: waldur backfill_credit_ledger [--dry-run] [--customer CUSTOMER_UUID]
                                     [--project PROJECT_UUID] [--since SINCE]
                                     [--until UNTIL]
                                     [--infer-period {previous-month,none}]
                                     [--no-opening-balance] [--force]

options:
  --dry-run             Report what would be written, and write nothing.
  --customer CUSTOMER_UUID
                        Only the credits of the organization with this UUID.
  --project PROJECT_UUID
                        Only the allocation of the project with this UUID. The
                        organization credit is a separate balance and is left
                        alone.
  --since SINCE         Ignore evidence before this billing month (YYYY-MM).
  --until UNTIL         Ignore evidence after this billing month (YYYY-MM).
  --infer-period {previous-month,none}
                        How to date minimal-consumption draws, whose events
                        carry no billing period. 'previous-month' assumes the
                        run billed the month before it was emitted, which
                        holds for scheduled finalization; 'none' leaves the
                        period empty, so the rows count towards the totals but
                        towards no month — and are then not subject to
                        --since/--until.
  --no-opening-balance  Skip the balancing row, leaving only rows backed by
                        evidence. Totals then no longer reconcile to the
                        current value of any credit granted before the ledger
                        existed.
  --force               Redo credits that already carry backfilled rows: the
                        previous reconstruction is deleted and written again.
                        Only rows this command wrote are touched.

```

## backfill_plan_periods

Backfill plan_period on ComponentUsage records where it is NULL. This fixes incorrect quarterly/annual/total usage calculations caused by ComponentUsage records created without a plan_period.

```bash

usage: waldur backfill_plan_periods [--dry-run] [--offering OFFERING_UUID]
                                    [--resource RESOURCE_UUID]
                                    [--start-date START_DATE]
                                    [--end-date END_DATE]

options:
  --dry-run             Only show what would be done without making changes.
  --offering OFFERING_UUID
                        Only process resources belonging to the offering with
                        this UUID.
  --resource RESOURCE_UUID
                        Only process the resource with this UUID.
  --start-date START_DATE
                        Only backfill ComponentUsage records whose
                        billing_period is on or after this date (format: YYYY-
                        MM-DD).
  --end-date END_DATE   Only backfill ComponentUsage records whose
                        billing_period is on or before this date (format:
                        YYYY-MM-DD).

```

## backfill_provider_project_groups

Create POSIX project groups for projects that already have resources at a service provider with project groups enabled, and allocate missing GIDs.

```bash

usage: waldur backfill_provider_project_groups [--provider PROVIDER]
                                               [--dry-run]

options:
  --provider PROVIDER  Limit the run to the service provider with the given
                       UUID. May be given multiple times.
  --dry-run            Report what would be done without writing anything.

```

## check_provider_helpdesks

Check connectivity of all active provider helpdesks.

## check_role_names

Report malformed, mis-scoped and silently global roles.

  Read-only: nothing is created, changed or deleted. Exits with status 1 when
  an error-severity finding is reported, so it can run as an ops check. The
  status follows what the filters actually report.

  Usage:

```yaml
waldur check_role_names
waldur check_role_names --severity warning
waldur check_role_names --format json
waldur check_role_names --check global-custom-role --check org-role-unmanaged
```

```bash

usage: waldur check_role_names [--format {text,json}]
                               [--severity {error,warning,info}]
                               [--check {cannot-grant-member,clone-name-drift,cross-scope-permission,global-custom-role,global-denied-permission,label-equals-name,label-missing,multi-org-binding,name-not-a-code,org-role-unmanaged,scope-prefix-mismatch,system-name-unknown,system-scope-mismatch,template-without-scope}]
                               [--exit-zero]

options:
  --format {text,json}  Output format (default: text)
  --severity {error,warning,info}
                        Lowest severity to report (default: info, i.e.
                        everything)
  --check {cannot-grant-member,clone-name-drift,cross-scope-permission,global-custom-role,global-denied-permission,label-equals-name,label-missing,multi-org-binding,name-not-a-code,org-role-unmanaged,scope-prefix-mismatch,system-name-unknown,system-scope-mismatch,template-without-scope}
                        Report only this check; repeat for several
  --exit-zero           Always exit with status 0, even when errors are
                        reported

```

## check_service_account_usernames

List open project and customer service accounts whose username is invalid or shared with another open service account, and those closed in Waldur only. Read-only.

## check_site_agent_delivery

List what site agents did not carry out: resources whose reported QoS disagrees with their pause or downscale, resources that never confirm the syncs asked of them, offerings whose resync is stalled, and outdated or silent agents. Read-only. Exits 1 when anything is found.

```bash

usage: waldur check_site_agent_delivery [--offering OFFERING]

options:
  --offering OFFERING  UUID of one offering.

```

## check_total_limit_units

Find the resources whose next limit change will be credited a large amount. A TOTAL-period limit change on an OpenStack tenant or SLURM offering used to be billed on the raw new limit (MB, minutes) against the converted first charge (GB, hours), which left the billed total equal to the raw limit. Billing now compares converted limits, so the next limit change of such a resource -- to any component, by an order, set_limits or a backend sync -- credits the whole excess. Those are marked [raw limit billed], with that credit. A terminated resource never changes its limits again, so it is never credited: those are marked for a refund by hand. Any other difference between the billed total and the converted limit is listed too, marked for a check by hand. Only the components the current plan bills as TOTAL limits are checked, which are the ones a limit change bills. Read-only: nothing is changed.

## clean_celery_results

Clean up old Celery task results from the database to prevent bloat.

```bash

usage: waldur clean_celery_results [--hours HOURS] [--dry-run]

options:
  --hours HOURS  Delete results older than this many hours (default: 24)
  --dry-run      Show how many results would be deleted without actually
                 deleting

```

## clean_settings_cache

Clean API configuration settings cache.

## cleanup_slurm_logs

Manually trigger cleanup of old SLURM policy evaluation logs and command history. Uses the SLURM_POLICY_EVALUATION_LOG_RETENTION_DAYS, SLURM_POLICY_COMMAND_HISTORY_RETENTION_DAYS and SLURM_POLICY_COMMAND_HISTORY_MAX_PER_RESOURCE settings.

## cleanup_stale_event_types

Cleanup stale event types in all hooks.

## cleanup_structure

Delete all Waldur structure data from the database.

  This command removes ALL data including:
  - Users, Customers, Service Providers, Projects
  - Marketplace: Categories, Offerings, Plans, Components, Resources, Orders
  - Permissions: Roles, User Roles, Role Permissions
  - Accounts: Project/Customer Service Accounts, Course Accounts
  - Billing: Invoices, Invoice Items, Component Usages, Payments, Payment Profiles
  - Feedback: Reports, Collectors and their audience rules
  - Checklists: Categories, Checklists, Questions, Completions, Answers
  - System: Events, Feeds, Offering Users
  - User Management: Invitations, Group Invitations, Permission Requests
  - The saved versions (django-reversion history) of the deleted rows
  - Uploaded files that no remaining row, saved version or setting points at
   (--skip-media keeps them)

  The cleanup follows reverse dependency order to prevent foreign key violations.
  Invoice item signals are temporarily disconnected to avoid race conditions.

  IMPORTANT: This is a destructive operation that deletes ALL data. Use --dry-run to preview changes.

  Usage:

```yaml
waldur cleanup_structure --dry-run
waldur cleanup_structure
waldur cleanup_structure --skip-users --skip-roles
waldur cleanup_structure --skip-rabbitmq-messages
```

```bash

usage: waldur cleanup_structure [--skip-users] [--skip-roles] [--dry-run]
                                [--skip-rabbitmq-messages] [--fast]
                                [--skip-media] [--strict]

options:
  --skip-users          Skip deleting users.
  --skip-roles          Skip deleting roles and role permissions.
  --dry-run             Show what would be deleted without making changes.
  --skip-rabbitmq-messages
                        Skip sending RabbitMQ messages during cleanup
                        (recommended for large cleanups).
  --fast                Use fast raw SQL DELETE (bypasses all Django signals,
                        much faster for large datasets).
  --skip-media          Keep uploaded files that no row or setting points at
                        any more.
  --strict              Fail when anything could not be deleted, instead of
                        reporting it and carrying on.

```

## cleanup_usage_poll_records

Delete ComponentUsagePollRecord entries.

```bash

usage: waldur cleanup_usage_poll_records
                                         [--older-than-months OLDER_THAN_MONTHS]

options:
  --older-than-months OLDER_THAN_MONTHS
                        Only delete records older than N months (0 = delete
                        all).

```

## collapse_posix_identities

Collapse per-offering POSIX identities of a user into one identity per POSIX ID pool. Dry run unless --apply is given.

```bash

usage: waldur collapse_posix_identities [--pool POOL] [--apply]

options:
  --pool POOL  Limit the run to the POSIX ID pool with the given UUID. May be
               given multiple times.
  --apply      Perform the collapse. Without it the command only reports.

```

## copy_category

Copy structure of categories for the Marketplace

```bash

usage: waldur copy_category source_category_uuid target_category_uuid

positional arguments:
  source_category_uuid  UUID of a category to copy metadata from
  target_category_uuid  UUID of a category to copy metadata to

```

## create_provider

Create a service provider with a linked customer and load categories

```bash

usage: waldur create_provider [-n N] [-c C [C ...]]

options:
  -n N          Customer name
  -c C [C ...]  List of categories to load

```

## createstaffuser

Create a user with a specified username and password. User will be created as staff.

```bash

usage: waldur createstaffuser -u USERNAME -p PASSWORD -e EMAIL

options:
  -u, --username USERNAME
  -p, --password PASSWORD
  -e, --email EMAIL

```

## demo_presets

Manage demo data presets for Waldur.

  Available subcommands:

```yaml
list  - List all available presets
info  - Show detailed information about a preset
load  - Load a preset into the database
export - Export current database state as a preset
```

  Examples:

```yaml
waldur demo_presets list
waldur demo_presets info minimal_quickstart
waldur demo_presets load minimal_quickstart --dry-run
waldur demo_presets load hpc_ai_platform
waldur demo_presets export my_custom_preset --description "My setup"
```

```bash

usage: waldur demo_presets {list,info,load,export} ...

positional arguments:
  {list,info,load,export}
                        Available subcommands
    list                List all available demo presets
    info                Show detailed information about a preset
    load                Load a preset into the database
    export              Export current database state as a preset

```

## downscale_media_images

Downscale existing oversized media images (brand icons, logos, and ImageModelMixin images) in PostgreSQL storage.

```bash

usage: waldur downscale_media_images [--dry-run] [--setting SETTING]
                                     [--quality QUALITY]

options:
  --dry-run          Show what would be downscaled without modifying database
                     records.
  --setting SETTING  Downscale only the image associated with a specific
                     Constance setting (e.g. SIDEBAR_LOGO).
  --quality QUALITY  JPEG/WebP output quality (default: 85).

```

## drop_leftover_openstack_projects

Drop leftover projects from remote OpenStack deployment.
  Leftovers are resources marked as terminated in Waldur but still present in the remote OpenStack.
  Such inconsistency may be caused by split brain problem in the distributed database.

```bash

usage: waldur drop_leftover_openstack_projects [--offering OFFERING]
                                               [--dry-run] [--fuzzy-matching]

options:
  --offering OFFERING  Target marketplace offering name where leftover
                       projects are located.
  --dry-run            Don't make any changes, instead show what projects
                       would be deleted.
  --fuzzy-matching     Try to detect leftovers by name.

```

## drop_stale_permissions

Delete permissions from DB which are no longer in code.

```bash

usage: waldur drop_stale_permissions [--no-audit]

options:
  --no-audit  Do not record the changes in the audit log. For initdb, which
              records the net change of all its steps (see
              audit_role_changes).

```

## dump_settings

Dump all settings that can be changed at runtime to a YAML file.
  This includes all settings, even those with file/image values.

  Usage:

```yaml
waldur dump_settings output.yaml
```

  The output format is compatible with the override_settings command.

  For image/file fields, you can optionally export the actual files to a directory
  using --export-media option.

```bash

usage: waldur dump_settings [--include-secrets] [--include-defaults]
                            [--managed-only] [--export-media MEDIA_DIR]
                            output_file

positional arguments:
  output_file           Output file path for YAML dump of runtime settings

options:
  --include-secrets     Include sensitive values (passwords, tokens) in the
                        output
  --include-defaults    Include settings that are set to their default values
  --managed-only        Dump only the settings a deploy re-applies, whatever
                        their value, each with a comment naming the file or
                        command
  --export-media MEDIA_DIR
                        Export media files (logos, images) to this directory

```

## dumpusers

Dumps information about users, their organizations and projects.

```bash

usage: waldur dumpusers [-o OUTPUT]

options:
  -o, --output OUTPUT  Specifies file to which the output is written. The
                       output will be printed to stdout by default.

```

## estimate_change

Estimate what a change to a customer's resources would cost per month, by billing the next month with and without the change and rolling it back. Nothing is saved. The monthly, yearly and one-off figures are gross: before credit and excluding VAT. The month's credit, its total net of credit and its VAT are given next to them.

```bash

usage: waldur estimate_change [--month MONTH]
                              [--resize RESOURCE_UUID [TYPE=VALUE ...]]
                              [--switch RESOURCE_UUID PLAN_UUID]
                              [--remove RESOURCE_UUID]
                              [--add PLAN_UUID [PROJECT_UUID ...]] [--json]
                              customer_uuid

positional arguments:
  customer_uuid

options:
  --month MONTH         Reference month as YYYY-MM; it must not be invoiced
                        yet. Defaults to next month.
  --resize RESOURCE_UUID [TYPE=VALUE ...]
                        New limits for a resource, in the component's unit.
  --switch RESOURCE_UUID PLAN_UUID
  --remove RESOURCE_UUID
  --add PLAN_UUID [PROJECT_UUID ...]
                        A new resource: plan, project, then optional
                        TYPE=VALUE limits and end_date=YYYY-MM-DD, when it
                        ends; a prepaid component is estimated only with an
                        end date.
  --json

```

## evaluate_slurm_policy

Manually trigger SLURM periodic usage policy evaluation. Can evaluate a specific resource against a specific policy, or all resources for a policy.

```bash

usage: waldur evaluate_slurm_policy -p POLICY_UUID [-r RESOURCE_UUID] [--sync]
                                    [--dry-run]

options:
  -p, --policy POLICY_UUID
                        UUID of the SlurmPeriodicUsagePolicy to evaluate.
  -r, --resource RESOURCE_UUID
                        UUID of a specific resource to evaluate. If omitted,
                        evaluates all resources in the policy's offering.
  --sync                Run evaluation synchronously (blocking) instead of
                        queuing Celery tasks.
  --dry-run             Only calculate and display usage percentages without
                        applying actions.

```

## export_ami_catalog

Export catalog of Amazon images.

## export_auth_social

Export OIDC auth configuration as YAML format

```bash

usage: waldur export_auth_social [-o OUTPUT]

options:
  -o, --output OUTPUT  Specifies file to which the output is written. The
                       output will be printed to stdout by default.

```

## export_model_metadata

Collect and export metadata about Django models

## export_offering

Export an offering from Waldur. Export data includes JSON file with an offering data and a thumbnail. Names of this files include offering ID.

```bash

usage: waldur export_offering -o OFFERING -p PATH

options:
  -o, --offering OFFERING
                        An offering UUID.
  -p, --path PATH       Path to the folder where the export data will be
                        saved.

```

## export_offerings

Write offerings as a catalog file that load_offerings reads: those loaded from a catalog file, a provider's, or the ones named. Secret options are never written.

```bash

usage: waldur export_offerings [-o OUTPUT] [--source SOURCE]
                               [--provider PROVIDER] [--offering OFFERING]
                               [--include-archived] [--include-media]

options:
  -o, --output OUTPUT  File to write; the standard output if omitted.
  --source SOURCE      Export the offerings loaded from this catalog file
                       name.
  --provider PROVIDER  Export the offerings of the organization with this
                       slug.
  --offering OFFERING  Export the offering with this UUID; may be repeated.
  --include-archived   Export archived offerings too.
  --include-media      Write screenshots and files into the catalog, in full.

```

## export_roles

Export roles configuration to YAML format.

  This command exports all system roles or optionally only specific roles.
  The output format is compatible with the import_roles command.

  Usage:

```yaml
waldur export_roles roles.yaml
waldur export_roles roles.yaml --system-only
waldur export_roles roles.yaml --include-inactive
```

```bash

usage: waldur export_roles [--system-only] [--include-inactive]
                           [--role-names [ROLE_NAMES ...]]
                           output_file

positional arguments:
  output_file           Output file path for YAML export of roles
                        configuration

options:
  --system-only         Export only system roles (default: all roles)
  --include-inactive    Include inactive roles in export (default: active
                        only)
  --role-names [ROLE_NAMES ...]
                        Export only specific roles by name

```

## export_structure

Export comprehensive Waldur structure data to JSON format.

  This command exports a complete Waldur system structure including:
  - Users, Customers, Service Providers, Projects
  - Marketplace: Categories, Offering Groups, Offerings with their Screenshots
   and Files, Plans, Components, Resources, Orders
  - Permissions: Roles, User Roles, Role Permissions
  - Accounts: Project/Customer Service Accounts, Course Accounts
  - Billing: Invoices, Invoice Items, Component Usages, Resource Plan Periods,
   Payment Profiles, Payments
  - Feedback: Collectors and their audience rules, Reports
  - Checklists: Categories, Checklists, Questions, Completions, Answers
  - System: Authentication Tokens, Offering Users
  - User Management: Invitations, Group Invitations, Permission Requests

  The exported JSON file can be used for backup, migration, analysis, or import
  using the import_structure command. All UUIDs and relationships are preserved.

  Uploaded files and images the exported rows reference (file fields,
  checklist file answers, /api/media/ links in text) are carried too: the JSON
  lists them, and their content is written beside it, in a folder named after
  the output with .media for its extension (structure.json -> structure.media),
  one file per distinct content named by its SHA-256. Keep the folder with the
  JSON. --no-media leaves the content out; rows still name their files.

  Usage:

```yaml
waldur export_structure -o structure.json
waldur export_structure --output /path/to/structure.json
```

```bash

usage: waldur export_structure -o OUTPUT [--verbose] [--media-dir MEDIA_DIR]
                               [--no-media] [--include-events]

options:
  -o, --output OUTPUT   Path to the output JSON file.
  --verbose             Enable verbose logging output
  --media-dir MEDIA_DIR
                        Where to write the content of the files the export
                        references, one file per distinct content named by its
                        SHA-256. Defaults to the output path with .media for
                        its extension.
  --no-media            Leave uploaded files and images out of the export.
  --include-events      Include audit log events of invoicing, credits and
                        policies, and of calls, proposals and reviews, with
                        their team changes.

```

## find_username_collisions

List accounts whose usernames differ only in case or in characters a username should not hold, so that one person may hold two of them. Writes nothing.

## generate_appservice_registration

Generate a Matrix Application Service registration YAML for the homeserver.

```bash

usage: waldur generate_appservice_registration [--url URL]
                                               [--as-token AS_TOKEN]
                                               [--hs-token HS_TOKEN]

options:
  --url URL            Base URL of the Waldur instance.
  --as-token AS_TOKEN  Override as_token (default: read from the settings).
  --hs-token HS_TOKEN  Override hs_token (default: read from the settings).

```

## generate_mermaid

Generate a Mermaid Class Diagram for specified Django apps and models.

```bash

usage: waldur generate_mermaid [--output OUTPUT_FILE]
                               [--include-models INCLUDE_MODELS]
                               [--exclude-models EXCLUDE_MODELS]
                               [--exclude-field-types EXCLUDE_FIELD_TYPES]
                               [--verbose-names] [--no-inheritance]
                               [--direction {TB,BT,LR,RL}] [--disable-fields]
                               app_label [app_label ...]

positional arguments:
  app_label             Name of the application or applications.

options:
  --output, -o OUTPUT_FILE
                        Save the diagram to a file.
  --include-models, -i INCLUDE_MODELS
                        Models to include (comma-separated, wildcards
                        supported).
  --exclude-models, -e EXCLUDE_MODELS
                        Models to exclude (comma-separated, wildcards
                        supported).
  --exclude-field-types EXCLUDE_FIELD_TYPES
                        Field class names to exclude (e.g.,
                        'TranslationCharField,JsonField').
  --verbose-names       Use model and field verbose_names.
  --no-inheritance      Don't draw inheritance arrows.
  --direction, -d {TB,BT,LR,RL}
                        Direction of the diagram layout.
  --disable-fields      Don't show fields, only model names and relationships.

```

## helpdesk_stats

Display helpdesk statistics summary.

## import_ami_catalog

Import catalog of Amazon images.

```bash

usage: waldur import_ami_catalog [-y] FILE

positional arguments:
  FILE       AMI catalog file.

options:
  -y, --yes  The answer to any question which would be asked will be yes.

```

## import_auth_social

Import OIDC auth configuration in YAML format. The example of auth.yaml:

```yaml
- provider: "keycloak"   # OIDC identity provider in string format. Valid values are: "tara", "eduteams", "keycloak".
label: "Keycloak"    # Human-readable IdP name.
client_id: "waldur"   # A string used in OIDC requests for client identification.
client_secret: OIDC_CLIENT_SECRET
discovery_url: "http://localhost/auth/realms/YOUR_KEYCLOAK_REALM/.well-known/openid-configuration" # OIDC discovery endpoint.
management_url: ""   # Endpoint for user details management.
protected_fields:    # User fields that are imported from IdP.
- "full_name"
- "email"
```

```bash

usage: waldur import_auth_social auth_file

positional arguments:
  auth_file  Specifies location of auth configuration file.

```

## import_marketplace_orders

Create marketplace order for each resource if it does not yet exist.

## import_offering

Import or update an offering in Waldur. You must define offering for updating or category and customer for creating.

```bash

usage: waldur import_offering -p PATH [-c CUSTOMER] [-ct CATEGORY]
                              [-o OFFERING]

options:
  -p, --path PATH       File path to offering data.
  -c, --customer CUSTOMER
                        Customer UUID.
  -ct, --category CATEGORY
                        Category UUID.
  -o, --offering OFFERING
                        Updated offering UUID.

```

## import_reppu_usages

Import component usages from Reppu for a specified year and month.

```bash

usage: waldur import_reppu_usages [-m MONTH] [-y YEAR]
                                  [--reppu-api-url REPPU_API_URL]
                                  [--reppu-api-token REPPU_API_TOKEN]
                                  [--dry-run | --no-dry-run]

options:
  -m, --month MONTH     Month for which data is imported.
  -y, --year YEAR       Year for which data is imported.
  --reppu-api-url REPPU_API_URL
                        Reppu API URL.
  --reppu-api-token REPPU_API_TOKEN
                        Reppu API Token.
  --dry-run, --no-dry-run
                        Dry run mode.

```

## import_roles

Import roles configuration in YAML format

```bash

usage: waldur import_roles [--no-audit] [--defaults DEFAULTS]
                           [--override OVERRIDE]
                           roles_file

positional arguments:
  roles_file           Specifies location of roles configuration file.

options:
  --no-audit           Do not record the changes in the audit log. For initdb,
                       which records the net change of all its steps (see
                       audit_role_changes).
  --defaults DEFAULTS  Roles file the deployment ships (permissions.yaml). A
                       role in roles_file that leaves out a permission this
                       file grants the same role is reported, since importing
                       roles_file removes it.
  --override OVERRIDE  permissions-override.yaml applied after this import.
                       Permissions its add_permissions restore, or its
                       drop_permissions remove on purpose, are not reported as
                       left out.

```

## import_structure

Import comprehensive Waldur structure data from JSON format.

  This command imports a complete Waldur system structure including:
  - Users, Customers, Service Providers, Projects
  - Marketplace: Categories, Offering Groups, Offerings with their Screenshots
   and Files, Plans, Components, Resources, Orders
  - Permissions: Roles, User Roles, Role Permissions
  - Accounts: Project/Customer Service Accounts, Course Accounts
  - Billing: Invoices, Invoice Items, Component Usages, Resource Plan Periods,
   Payment Profiles, Payments
  - Feedback: Collectors and their audience rules, Reports
  - Checklists: Categories, Checklists, Questions, Completions, Answers
  - System: Authentication Tokens, Offering Users
  - User Management: Invitations, Group Invitations, Permission Requests

  The import maintains dependency order and uses transaction isolation for safety.
  RabbitMQ messages are automatically disabled during import to prevent billing issues.

  Uploaded files are read from the folder export_structure wrote beside the
  JSON (--media-dir to point elsewhere) and stored with their uuid, name, type
  and content as exported. A file whose content does not match its SHA-256,
  size or type, or an SVG with a script, is refused and reported, never
  changed. A row naming a file that is neither in the export nor stored is
  reported, not given an empty file.

  Usage:

```yaml
waldur import_structure -i structure.json
waldur import_structure --input structure.json --update
waldur import_structure -i structure.json --skip-users --dry-run
waldur import_structure -i structure.json --skip-rabbitmq-messages --skip-roles
waldur import_structure -i structure.json --strict --dry-run
```

```bash

usage: waldur import_structure -i INPUT [--media-dir MEDIA_DIR] [--update]
                               [--skip-users] [--skip-roles] [--dry-run]
                               [--skip-rabbitmq-messages] [--skip-user-sync]
                               [--protect-owned-settings] [--strict]

options:
  -i, --input INPUT     Path to the input JSON file.
  --media-dir MEDIA_DIR
                        Where the content of the export's files is. Defaults
                        to the input path with .media for its extension.
  --update              Update existing objects instead of skipping them.
  --skip-users          Skip importing users.
  --skip-roles          Skip importing roles and role permissions.
  --dry-run             Show what would be imported without making changes.
  --skip-rabbitmq-messages
                        Skip sending RabbitMQ messages during import
                        (recommended for large imports).
  --skip-user-sync      Skip syncing user activation status after import.
  --protect-owned-settings
                        Skip settings the deployment owns: locked or
                        deployment-managed ones, secrets and settings Waldur
                        changes while it runs.
  --strict              Import the whole file or nothing: any error rolls
                        everything back and fails the command. With --dry-run
                        the rows are written and rolled back, so errors only
                        the database finds show up too.

```

## import_tenant_quotas

Import OpenStack tenant quotas to marketplace.

```bash

usage: waldur import_tenant_quotas [--dry-run]

options:
  --dry-run  Don't make any changes, instead show what objects would be
             created.

```

## init_component_usage_reporting

Backfills the ComponentUsageMonthly reporting table with historical data. Safe to run multiple times (idempotent).

```bash

usage: waldur init_component_usage_reporting [--months MONTHS] [--all-time]

options:
  --months MONTHS  Number of months to look back (default: 12). Use 0 for
                   current month only.
  --all-time       Calculate from the oldest invoice in the database to the
                   current month.

```

## init_matrix_settings

Seed the Matrix settings from the environment. Each seedable setting is read from the environment variable of the same name; other MATRIX_* variables are ignored. Both waldur-helm and waldur-docker-compose set them. Supplied values are overwritten on every run, because the deployment owns them. MATRIX_ENABLED, when not supplied, is switched on only at the first seeding, when neither the tokens marker nor an appservice token is stored, so an administrator who turns chat off keeps it off. Appservice tokens already stored that the deployment did not seed are never replaced.

## init_service_desk_defaults

Seed the terminal issue statuses, and the default request type used by the built-in service desk. Existing rows are left untouched, so the command is safe to re-run. Request types are seeded only when the active backend is one Waldur owns; a deployment backed by a remote service desk gets its types from there.

## link_matrix_account

Link a Waldur user to a Matrix account that already exists on the homeserver. Provisioning refuses to take over accounts this Waldur did not create; use this once you know the account belongs to the user.

```bash

usage: waldur link_matrix_account [--all] [username] [matrix_user_id]

positional arguments:
  username        Waldur username
  matrix_user_id  e.g. @alice:chat.example.org

options:
  --all           Link every user without a Matrix profile to the existing
                  account with their generated Matrix ID. Only for a Waldur
                  database that was restored or reset against a homeserver
                  whose accounts all belong to this Waldur's users.

```

## list_group_invitations_to_review

List active group invitations that their author, or someone who edited them, could not create today. Changes nothing.

## list_missing_resources

List OpenStack resources which are marked as missing at the backend. Deletion is left to the operator: each resource is linked to a marketplace resource, invoice items and order history.

```bash

usage: waldur list_missing_resources [--days DAYS]

options:
  --days DAYS  Only report resources missing for at least this many days
               (default: 7).

```

## load_categories

Loads a categories for the Marketplace

```bash

usage: waldur load_categories category [category ...]

positional arguments:
  category  List of categories to load

```

## load_docs_corpus

Load the documentation corpus that the AI assistant's search_docs tool searches. Defaults to the corpus shipped in the image (/usr/share/waldur/docs-corpus/docs-corpus.jsonl.gz, or $WALDUR_DOCS_CORPUS_PATH). Does nothing when there is no corpus file, and writes nothing when the corpus is unchanged. Invalid lines are skipped; a corpus that cannot be read, or has no valid line, leaves the loaded sections as they were. Never fails, so that a bad corpus does not stop a deployment; --strict fails instead, for tools that must know what is loaded.

```bash

usage: waldur load_docs_corpus [--strict] [path]

positional arguments:
  path      Path to docs-corpus.jsonl.gz.

options:
  --strict  Fail when the file is missing or cannot be loaded.

```

## load_eessi_catalog

Load EESSI software catalog data using the unified catalog loader

```bash

usage: waldur load_eessi_catalog [--json-file JSON_FILE]
                                 [--catalog-name CATALOG_NAME]
                                 [--catalog-version CATALOG_VERSION]
                                 [--api-url API_URL] [--include-extensions]
                                 [--no-extensions] [--dry-run]
                                 [--update-existing] [--no-sync]

options:
  --json-file JSON_FILE
                        Path to JSON file containing EESSI catalog data
  --catalog-name CATALOG_NAME
                        Name of the software catalog (default: EESSI)
  --catalog-version CATALOG_VERSION
                        EESSI catalog version (auto-detect if not provided)
  --api-url API_URL     Base URL for EESSI API data
  --include-extensions  Include extension packages (Python, R packages, etc.)
  --no-extensions       Exclude extension packages
  --dry-run             Show what would be done without making changes
  --update-existing     Update existing catalog data
  --no-sync             Preserve existing records not in source data

```

## load_features

Import features in JSON format

```bash

usage: waldur load_features [--dry-run] features_file

positional arguments:
  features_file  Specifies location of features file.

options:
  --dry-run      Don't make any changes, instead show what objects would be
                 created.

```

## load_infosystem_templates

Create the infosystem templates shipped with the code that are missing; those already loaded are left as staff edited them.

```bash

usage: waldur load_infosystem_templates [--draft]

options:
  --draft  Create them as drafts, for staff to review before publishing.

```

## load_notifications

Sync notifications and their templates from a JSON/YAML config file to the DB.

```bash

usage: waldur load_notifications [--prune] notifications_file

positional arguments:
  notifications_file  Path to a JSON or YAML file mapping notification keys to
                      their enabled status (bool).

options:
  --prune             Delete Notification rows whose key is no longer in the
                      NOTIFICATIONS registry, along with any of their
                      templates that are not shared with a registered
                      notification and have no operator-customised content.
                      Without this flag, orphaned rows are only reported.
                      Never enabled by default (e.g. by initdb) — an
                      unattended boot should not delete data.

```

## load_offerings

Load the offering catalog a deployment declares in a YAML file (/etc/waldur/offerings.yaml), as initdb does on every deployment. Each entry pins an offering by uuid and holds the document the offering export writes. An offering the file no longer lists, or lists with state: absent, is reported; --prune archives or deletes it.

```bash

usage: waldur load_offerings [--source SOURCE] [--prune {none,archive,delete}]
                             [--allow-empty] [--force] [--user USER]
                             [--dry-run] [--strict]
                             catalogue_file

positional arguments:
  catalogue_file        The catalog YAML file.

options:
  --source SOURCE       The name the loaded offerings are recorded under,
                        which tells which offerings the file removed. Defaults
                        to the file's name.
  --prune {none,archive,delete}
                        What becomes of an offering the file removed: none
                        reports it, archive stops its orders and keeps its
                        resources, delete deletes it when no resource ever
                        used it and archives it otherwise. Defaults to
                        WALDUR_OFFERINGS_PRUNE, else none.
  --allow-empty         Let an empty file remove every offering loaded from
                        it.
  --force               Write every entry again, unchanged ones too.
  --user USER           Username named on the revisions and changes the load
                        makes.
  --dry-run             Report what would change and write nothing.
  --strict              Exit with an error if any entry could not be loaded.

```

## load_spack_catalog

Load Spack software catalog data using the unified catalog loader

```bash

usage: waldur load_spack_catalog [--catalog-name CATALOG_NAME]
                                 [--catalog-version CATALOG_VERSION]
                                 [--data-url DATA_URL] [--dry-run]
                                 [--update-existing]

options:
  --catalog-name CATALOG_NAME
                        Name of the software catalog (default: Spack)
  --catalog-version CATALOG_VERSION
                        Spack catalog version (auto-detect if not provided)
  --data-url DATA_URL   URL for Spack repology.json data
  --dry-run             Show what would be done without making changes
  --update-existing     Update existing catalog data (default: true)

```

## load_user_agreements

Imports privacy policy and terms of service into DB

```bash

usage: waldur load_user_agreements [-tos TOS] [-pp PP] [-l LANGUAGE] [-f]

options:
  -tos, --tos TOS       Path to a Terms of service file
  -pp, --pp PP          Path to a Privacy policy file
  -l, --language LANGUAGE
                        ISO 639-1 language code (e.g., 'en', 'de', 'et').
                        Leave empty for the default version.
  -f, --force           Force loading agreements even if they are already
                        defined in DB.

```

## map_offering_sites

Record the site and jurisdiction of offerings whose name matches a pattern, e.g. --pattern 'EE02*' --site EE02 --jurisdiction EE.

```bash

usage: waldur map_offering_sites --pattern PATTERN --site SITE
                                 [--jurisdiction JURISDICTION]
                                 [--provider CUSTOMER_UUID] [--dry-run]

options:
  --pattern PATTERN     Offering name glob.
  --site SITE
  --jurisdiction JURISDICTION
  --provider CUSTOMER_UUID
  --dry-run

```

## matrix_bot

Run the Matrix bot: Waldur's encrypted member of every Waldur room. It answers commands and posts everything Waldur sends as the bot. Run exactly one; a second process refuses to start while the first holds the bot's lease. Until Matrix is on and the homeserver and appservice are configured it waits, and when they change it starts over with the new settings. Switching Matrix off stops it until it is on again.

## mcp_server

Serve the remote MCP endpoint (/mcp), its OAuth resource metadata and /health. All but /health answer 404 while the MCP_ENABLED setting is off.

```bash

usage: waldur mcp_server [--host HOST] [--port PORT] [--db-threads DB_THREADS]
                         [--statement-timeout STATEMENT_TIMEOUT]

options:
  --host HOST
  --port PORT
  --db-threads DB_THREADS
                        Threads that run database calls; each holds one
                        connection.
  --statement-timeout STATEMENT_TIMEOUT
                        Seconds a database statement may run before it is
                        cancelled; 0 turns the limit off.

```

## migrate_fresh

Create the schema of an empty database from the models and record all migrations as applied.

```bash

usage: waldur migrate_fresh [--check] [--database DATABASE]

options:
  --check              Only report whether the database is empty (exit 0) or
                       not (exit 1).
  --database DATABASE  Database alias to initialize (default: default).

```

## migrate_rabbitmq_queues

Migrate RabbitMQ queues from classic to quorum type

```bash

usage: waldur migrate_rabbitmq_queues [--dry-run] [--vhost VHOST]
                                      [--check-only] [--auto-migrate]
                                      [--force]

options:
  --dry-run       Show what would be done without making changes
  --vhost VHOST   RabbitMQ virtual host to migrate (default: /)
  --check-only    Only check if migration is needed (exit code 0=no migration
                  needed, 1=migration needed)
  --auto-migrate  Automatically proceed with migration without interactive
                  prompts
  --force         Force migration even when queues have pending messages
                  (DANGEROUS)

```

## migrate_subscription_queues

Replace classic event subscription and consumer queues with quorum queues

```bash

usage: waldur migrate_subscription_queues [--check-only] [--dry-run]
                                          [--vhost VHOSTS]

options:
  --check-only    Only check whether any queue needs migration (exit code 0 =
                  no migration needed, 1 = migration needed, 2 = RabbitMQ
                  could not be read)
  --dry-run       List the queues that would be replaced without changing them
  --vhost VHOSTS  Only migrate queues in this virtual host (can be repeated)

```

## move_project

Move Waldur project to a different organization.

```bash

usage: waldur move_project -p PROJECT_UUID -c CUSTOMER_UUID
                           [--preserve-user-permissions]

options:
  -p, --project PROJECT_UUID
                        UUID of a project to move.
  -c, --customer CUSTOMER_UUID
                        Target organization UUID
  --preserve-user-permissions
                        Preserve user permissions

```

## move_resource

Move a marketplace resource to a different project.

```bash

usage: waldur move_resource -p PROJECT_UUID -r RESOURCE_UUID

options:
  -p, --project PROJECT_UUID
                        Target project UUID
  -r, --resource RESOURCE_UUID
                        UUID of a marketplace resource to move.

```

## organization_access_subnets

Dumps the addresses allowed to sign in to the portal on behalf of an organization, merging adjacent or overlapping networks. Entries that apply only to resources of an offering are excluded — those are exported by resource_access_subnets.

```bash

usage: waldur organization_access_subnets [-o OUTPUT]

options:
  -o, --output OUTPUT  Specifies file to which the merged subnets will be
                       written. The output will be printed to stdout by
                       default.

```

## override_roles

Override roles configuration in YAML format. The example of roles-override.yaml:

```yaml
- role: CUSTOMER.OWNER
description: "Custom owner role"
is_active: True
add_permissions:
- OFFERING.CREATE
- OFFERING.DELETE
- OFFERING.UPDATE
drop_permissions:
- OFFERING.UPDATE_THUMBNAIL
- OFFERING.UPDATE_ATTRIBUTES
```

```bash

usage: waldur override_roles [--no-audit] roles_file

positional arguments:
  roles_file  Specifies location of roles configuration file.

options:
  --no-audit  Do not record the changes in the audit log. For initdb, which
              records the net change of all its steps (see
              audit_role_changes).

```

## override_settings

Override runtime settings from a YAML file. The example of .yaml file:

  ```yaml
   - WALDUR_SUPPORT_ENABLED: true # Enables support plugin
    WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE: 'zammad' # Specifies zammad as service desk plugin
    ZAMMAD_API_URL: "https://zammad.example.com/api/" # Specifies zammad API URL
    ZAMMAD_TOKEN: "1282361723491" # Specifies zammad token
    ZAMMAD_GROUP: "default-group" # Specifies zammad group
    ZAMMAD_ARTICLE_TYPE: "email" # Specifies zammad article type
    ZAMMAD_COMMENT_COOLDOWN_DURATION: 7 # Specifies zammad comment cooldown duration
  ```

```bash

usage: waldur override_settings [--if-unset] [--lock] [--unlock SETTING]
                                [settings_file]

positional arguments:
  settings_file     Specifies location of file in YAML format containing new
                    settings

options:
  --if-unset        Seed rather than override: skip any setting that already
                    has a stored value, so a change made in the UI survives
                    the next run. Use this for settings an administrator is
                    expected to manage.
  --lock            For a file the deployment applies on every deploy: record
                    the file as managing its settings and lock them, so that
                    they cannot be changed in the UI only to be reverted on
                    the next deploy. Settings the file managed before but no
                    longer holds are handed back to administrators.
  --unlock SETTING  Let administrators change SETTING in the UI again, keeping
                    its value. Can be repeated, and needs no file. This lasts
                    until the next deploy: a --lock file that still holds the
                    setting puts its value back and locks it again.

```

## override_templates

Override notification template content from a YAML file. Use --clean to reset templates not present in the file to their filesystem default.

```bash

usage: waldur override_templates [-c] templates_file

positional arguments:
  templates_file  Path to a YAML file mapping template names to their content.

options:
  -c, --clean     Reset templates not present in the file to their filesystem
                  default (full sync mode).

```

## pgmigrate

Load data with disabled signals.

```bash

usage: waldur pgmigrate [--path PATH]

options:
  --path, -p PATH  Path to dumped database.

```

## print_docs_requires_vocabulary

Print, as JSON, every key a documentation section's `requires` term may name: settings, feature flags, offering types and capabilities. Docs CI validates the corpus against it.

## print_events_enums

Prints all event types as typescript enums.

## print_features_description

Prints all Waldur feature description as typescript code.

## print_features_docs

Prints all Waldur feature toggles in markdown format.

## print_features_enums

Prints all Waldur feature toggles as typescript enums.

## print_mixins

Prints all mixin classes in the codebase in markdown format.

```bash

usage: waldur print_mixins [--output-file OUTPUT_FILE]

options:
  --output-file OUTPUT_FILE
                        Output file path (optional, defaults to stdout)

```

## print_notifications

Prints Mastermind notifications with a description and templates

## print_permission_enums

Prints all Waldur permission and role enums as TypeScript code.

## print_permissions_description

Prints all Waldur permissions description as typescript code.

## print_registered_handlers

Prints all registered signal handlers in markdown format.

```bash

usage: waldur print_registered_handlers [--output-file OUTPUT_FILE]
                                        [--handler-type {signals,custom_signals,all}]

options:
  --output-file OUTPUT_FILE
                        Output file path (optional, defaults to stdout)
  --handler-type {signals,custom_signals,all}
                        Type of handlers to collect (default: all)

```

## print_scheduled_jobs

Prints all scheduled background jobs in markdown format.

```bash

usage: waldur print_scheduled_jobs [--output-file OUTPUT_FILE]

options:
  --output-file OUTPUT_FILE
                        Output file path (optional, defaults to stdout)

```

## print_settings_description

Prints all Waldur feature description as typescript code.

## probe_broker_latency

Publish N no-op messages and report publish-confirm RTT percentiles. Safe on production; messages have no effect.

```bash

usage: waldur probe_broker_latency [--samples SAMPLES] [--countdown COUNTDOWN]
                                   [--p99-threshold-ms P99_THRESHOLD_MS]
                                   [--policy-class POLICY_CLASS] [--json]

options:
  --samples SAMPLES     Number of publishes to attempt (default: 100).
  --countdown COUNTDOWN
                        Celery countdown in seconds. The probe payload lands
                        in a celery_delayed_* bucket sized for this delay and
                        never executes within the probe's lifetime (default:
                        86400).
  --p99-threshold-ms P99_THRESHOLD_MS
                        If set, exit non-zero when p99 publish-confirm RTT
                        exceeds this many milliseconds. Useful for CI
                        alerting.
  --policy-class POLICY_CLASS
                        Dotted path of a policy class for the no-op payload
                        (default: waldur_mastermind.policy.models.OfferingEsti
                        matedCostPolicy). Any class that
                        evaluate_policies_async can import will work; the task
                        body short-circuits because scope_id=-1 matches no
                        rows.
  --json                Emit results as a single JSON object on stdout.

```

## provision_matrix_rooms

Create Matrix rooms for existing projects that do not have one yet. Provisioning itself runs asynchronously via Celery, and each room invites every project member, so on large deployments run it in batches with --limit to avoid homeserver rate limits.

```bash

usage: waldur provision_matrix_rooms [--customer CUSTOMER] [--limit LIMIT]
                                     [--dry-run]

options:
  --customer CUSTOMER  Limit to projects of a single customer, given by UUID.
  --limit LIMIT        Stop after provisioning this many rooms (0 = no limit).
  --dry-run            List the projects that would get a room, without
                       creating any.

```

## pull_openstack_usage

Trigger OpenStack usage billing poll synchronously.

## pull_openstack_volume_metadata

Pull OpenStack volumes metadata to marketplace.

```bash

usage: waldur pull_openstack_volume_metadata [--dry-run]

options:
  --dry-run  Don't make any changes, instead show what objects would be
             created.

```

## pull_support_priorities

Pull priorities from support backend.

## pull_support_users

Pull users from support backend.

## push_tenant_quotas

Push OpenStack tenant quotas from marketplace to backend.

```bash

usage: waldur push_tenant_quotas [--dry-run]

options:
  --dry-run  Don't make any changes, instead show what objects would be
             created.

```

## rebill_historical_usage

Re-bill ComponentUsage records whose invoice item is missing or stale because their invoice was already finalized when the usage was reported or corrected (e.g. via waldur_site_load_historical_usage in waldur-site-agent). Staff-only, one-off correction tool. Never run automatically or on a schedule. Pass -v 2 (or -v 3) for debug-level logging of every decision this command makes.

```bash

usage: waldur rebill_historical_usage [--execute] [--offering OFFERING_UUID]
                                      [--resource RESOURCE_UUID]
                                      [--start-date START_DATE]
                                      [--end-date END_DATE]
                                      [--allow-aggregated-discount-recompute]

options:
  --execute             Actually apply the correction. Without this flag the
                        command always runs as a dry run -- it computes and
                        prints the exact same plan (inside one transaction
                        spanning every resource-period in the run,
                        deliberately rolled back at the very end) but writes
                        nothing to the database. Cost Policy previews
                        therefore see earlier periods' corrections in the same
                        dry run too, matching what --execute would actually
                        produce. This default is deliberate: review the
                        printed plan first, then re-run with --execute once it
                        looks right.
  --offering OFFERING_UUID
                        Only process resources belonging to the offering with
                        this UUID.
  --resource RESOURCE_UUID
                        Only process the resource with this UUID.
  --start-date START_DATE
                        Only billing periods on or after this date (format:
                        YYYY-MM-DD).
  --end-date END_DATE   Only billing periods on or before this date (format:
                        YYYY-MM-DD).
  --allow-aggregated-discount-recompute
                        Allow recomputing volume discounts for offering
                        components that use the aggregated (non-per-resource)
                        discount scope. This also rewrites discount amounts
                        for OTHER resources sharing that offering component on
                        the same invoice. Review the printed sibling-impact
                        report (from a plain dry-run invocation) before using
                        this.

```

## rebuild_billing

Create or update price estimates based on invoices.

## reconcile_autoprovisioned_roles

Re-apply auto-provisioning rules, granting and revoking roles.

```bash

usage: waldur reconcile_autoprovisioned_roles (--username USERNAME | --all)
                                              [--dry-run] [--rate RATE]

options:
  --username USERNAME  Reconcile a single user identified by their Waldur
                       username.
  --all                Reconcile every active user.
  --dry-run            Report what would change without writing anything.
  --rate RATE          Users per second when using --all. 0 (default) means no
                       limit.

```

## reencrypt_fields

Re-encrypt stored secrets under the current FIELD_ENCRYPTION_KEY. Run this after promoting a new key (with the previous one in FIELD_ENCRYPTION_KEY_FALLBACKS) so the old key can then be retired; rows are otherwise only re-encrypted when they happen to be rewritten. Use --dry-run to audit which rows the configured keys can still decrypt.

```bash

usage: waldur reencrypt_fields [--dry-run] [--encrypt-plaintext-settings]

options:
  --dry-run             Report what would be re-encrypted without writing
                        anything
  --encrypt-plaintext-settings
                        Also encrypt secret settings stored in clear, e.g.
                        saved by a pod of an older release during a rolling
                        upgrade

```

## refresh_vat_rates

Fetch standard EU VAT rates from the European Commission TEDB service for a billing month, the current one by default.

```bash

usage: waldur refresh_vat_rates [--year YEAR]
                                [--month {1,2,3,4,5,6,7,8,9,10,11,12}]

options:
  --year YEAR
  --month {1,2,3,4,5,6,7,8,9,10,11,12}

```

## register_matrix_appservice

Register Waldur's appservice on a Conduit-family homeserver (Tuwunel) via its admin-room command, so no operator has to paste the registration YAML into a Matrix client. Synapse is not supported — it loads appservices from app_service_config_files at startup instead. It acts as the bootstrap admin, @waldur-bootstrap. The first run creates it through the homeserver's shared-secret registration, keyed with MATRIX_USER_REGISTRATION_SECRET, which must also be the homeserver's registration_shared_secret; later runs sign in as it. Set MATRIX_BOOTSTRAP_PASSWORD in the environment and keep it: it is the bootstrap admin's password, and without it no bootstrap admin is created. Set MATRIX_ADMIN_TOKEN to an admin's access token to act as that admin instead, which later runs need when password login is off on the homeserver. The bootstrap admin is signed out when the command ends; an admin token is not.

```bash

usage: waldur register_matrix_appservice --url URL
                                         [--homeserver-url HOMESERVER_URL]
                                         [--registration-token REGISTRATION_TOKEN]
                                         [--admin-token ADMIN_TOKEN]
                                         [--admin-room ADMIN_ROOM]
                                         [--bootstrap-localpart BOOTSTRAP_LOCALPART]
                                         [--as-token AS_TOKEN]
                                         [--hs-token HS_TOKEN]

options:
  --url URL             Base URL of the Waldur instance, as reachable from the
                        homeserver.
  --homeserver-url HOMESERVER_URL
                        Homeserver client-server API URL (default:
                        MATRIX_HOMESERVER_URL).
  --registration-token REGISTRATION_TOKEN
                        Homeserver registration token, which must also be its
                        registration_shared_secret: the bootstrap admin is
                        created through the shared-secret registration keyed
                        with it (default: the MATRIX_USER_REGISTRATION_SECRET
                        setting). Whoever holds it can create homeserver
                        admins. Prefer setting it there, from the environment
                        through the deployment: an argument shows up in
                        process listings.
  --admin-token ADMIN_TOKEN
                        Access token of an existing homeserver admin, used
                        instead of registering a bootstrap user. Prefer the
                        MATRIX_ADMIN_TOKEN environment variable: an argument
                        shows up in process listings.
  --admin-room ADMIN_ROOM
                        Admin room ID, if it cannot be discovered
                        automatically.
  --bootstrap-localpart BOOTSTRAP_LOCALPART
                        Localpart of the bootstrap admin user to create.
  --as-token AS_TOKEN   Override as_token (default: the
                        MATRIX_APPSERVICE_AS_TOKEN setting). Prefer setting it
                        there, from the environment through the deployment: an
                        argument shows up in process listings.
  --hs-token HS_TOKEN   Override hs_token (default: the
                        MATRIX_APPSERVICE_HS_TOKEN setting). Prefer setting it
                        there, from the environment through the deployment: an
                        argument shows up in process listings.

```

## removestalect

Remove Django event log records with stale content types.

## reprovision_matrix_rooms

Reset every active Matrix room and provisioned user profile so the homeserver rebuilds them. Use after moving to a new homeserver, whose room ids and user accounts are different from the old one's. Do not run it against the homeserver the rooms already live on: old rooms are not deleted, so each one keeps its history while Waldur replaces it with an empty room. Equivalent to POST /api/admin/matrix/reprovision/, for deployments where reaching the API as staff is harder than reaching a shell.

```bash

usage: waldur reprovision_matrix_rooms [--dry-run] [-y]

options:
  --dry-run  Report what would be reset without writing anything
  -y, --yes  Do not prompt for confirmation

```

## resource_access_subnets

Dumps consumer access subnets for consumption by external firewalls, merging adjacent or overlapping networks. Subnets are defined per (customer, offering) pair and apply to all of that customer's resources of the offering. Only offerings that opt in via the enable_resource_access_subnets plugin option have subnets.

```bash

usage: waldur resource_access_subnets [-r OFFERING]
                                      [--include-organization-subnets]
                                      [-o OUTPUT]

options:
  -r, --offering OFFERING
                        Limit the dump to resources of the offering with the
                        given UUID. May be given multiple times.
  --include-organization-subnets
                        Also merge in the organization-level access subnets of
                        customers owning non-terminated resources of the
                        selected offerings.
  -o, --output OUTPUT   Specifies file to which the merged subnets will be
                        written. The output will be printed to stdout by
                        default.

```

## retry_failed_routing

Retry routing for issues that failed to be routed to a provider.

```bash

usage: waldur retry_failed_routing [--dry-run]

options:
  --dry-run  Only list issues that would be retried, without actually
             retrying.

```

## revoke_unverified_staff_tokens

Delete API tokens held by staff and support accounts that were not issued behind a passkey, and report the personal access tokens that predate enforcement. Part of turning on PASSKEY_ENFORCED_FOR_STAFF.

```bash

usage: waldur revoke_unverified_staff_tokens [--dry-run]
                                             [--revoke-personal-access-tokens]

options:
  --dry-run             Report what would be deleted without deleting
                        anything.
  --revoke-personal-access-tokens
                        Also revoke personal access tokens held by staff and
                        support accounts. Off by default: these typically
                        drive CI and automation, so revoking them without
                        warning breaks pipelines rather than merely logging
                        somebody out.

```

## scim_pull_user

Pull user attributes from a remote SCIM 2.0 directory.

```bash

usage: waldur scim_pull_user (--username USERNAME | --all) [--rate RATE]
                             [--source SOURCE]

options:
  --username USERNAME  Pull a single user identified by their Waldur username.
  --all                Pull every active user. Rate-limited (see --rate).
  --rate RATE          Maximum requests per second when using --all (default:
                       5).
  --source SOURCE      Override the source label written to attribute_sources.
                       Defaults to the SCIM_PULL_SOURCE_NAME setting.

```

## set_constance_image

A custom command to set Constance image configs with CLI

```bash

usage: waldur set_constance_image KEY PATH

positional arguments:
  KEY   Constance settings key
  PATH  Path to a logo

```

## set_login_logo_language

Set or remove language-specific login logos

```bash

usage: waldur set_login_logo_language -l LANGUAGE [-f FILE] [-r]

options:
  -l, --language LANGUAGE
                        ISO 639-1 language code (e.g., 'de', 'et', 'fr')
  -f, --file FILE       Path to the logo image file
  -r, --remove          Remove the language-specific logo

```

## slurm_policy_status

Display status of SLURM periodic usage policies: current resource states, recent evaluation logs, and command history.

```bash

usage: waldur slurm_policy_status [-p POLICY_UUID] [-r RESOURCE_UUID]
                                  [--logs LOGS] [--commands COMMANDS]

options:
  -p, --policy POLICY_UUID
                        UUID of a specific policy. If omitted, shows all SLURM
                        policies.
  -r, --resource RESOURCE_UUID
                        Filter output to a specific resource UUID.
  --logs LOGS           Number of recent evaluation logs to display (default:
                        10).
  --commands COMMANDS   Number of recent command history entries to display
                        (default: 5).

```

## sram_resync

Re-apply the last SCIM payload SRAM pushed for every group, e.g. after upgrading or changing SRAM settings. SRAM itself only re-sends changed groups.

## status

Check status of Waldur MasterMind configured services

## sync_arrow_resources

Sync Arrow IAAS subscriptions to Waldur Resources

```bash

usage: waldur sync_arrow_resources [--period-from PERIOD_FROM]
                                   [--period-to PERIOD_TO]
                                   [--customer-uuid CUSTOMER_UUID]
                                   [--project-uuid PROJECT_UUID] [--dry-run]
                                   [--create-offering] [--force-import]

options:
  --period-from PERIOD_FROM
                        Start period in YYYY-MM format (default: 6 months ago,
                        Arrow max)
  --period-to PERIOD_TO
                        End period in YYYY-MM format (default: current month)
  --customer-uuid CUSTOMER_UUID
                        Waldur Customer UUID to create resources under
  --project-uuid PROJECT_UUID
                        Waldur Project UUID to create resources under
  --dry-run             Show what would be done without making changes
  --create-offering     Create Arrow Azure offering if it doesn't exist
  --force-import        Auto-create Waldur Customers and Projects from Arrow
                        data. Each Arrow customer becomes a Waldur Customer
                        with an 'Arrow Azure Subscriptions' project.

```

## sync_saml2_providers

Synchronize SAML2 identity providers.

## update_openstack_external_addresses

Recompute the mapped public IPs of all floating IPs and the
  addresses by which global search finds tenants and VMs. Run once after an
  upgrade, and whenever mapped addresses look out of date.

## validate_openstack_billing

Audit OpenStack instance flavor-derived billing against Placement allocations. Read-only: reports drift, changes nothing.

```bash

usage: waldur validate_openstack_billing [--month MONTH]
                                         [--service-settings SERVICE_SETTINGS]
                                         [--flag-untracked] [--quiet]

options:
  --month MONTH         Reporting period as YYYY-MM. Defaults to the current
                        month. Instances created after the end of the month
                        are excluded.
  --service-settings SERVICE_SETTINGS
                        Limit the audit to a single OpenStack ServiceSettings
                        UUID.
  --flag-untracked      Also report Placement resource classes (e.g. VGPU)
                        that have no matching OfferingComponent on the plan —
                        i.e. silent under-billing.
  --quiet               Only print drift rows and the summary, suppress
                        progress output.

```

## validate_openstack_services

Validate access to all OpenStack services used in Waldur for configured offerings

```bash

usage: waldur validate_openstack_services [--service-uuid SERVICE_UUID]
                                          [--dry-run] [--verbose]
                                          [--test-writes]
                                          [--tenant-uuid TENANT_UUID]
                                          [--offering-uuid OFFERING_UUID]
                                          [--quiet]

options:
  --service-uuid SERVICE_UUID
                        UUID of specific OpenStack service to validate
                        (optional)
  --dry-run             Show what would be validated without actual connection
                        attempts
  --verbose             Enable verbose output
  --test-writes         Test write operations (create/update/delete) -
                        WARNING: Creates and deletes test resources
  --tenant-uuid TENANT_UUID
                        UUID of specific tenant to use for write tests
                        (mutually exclusive with --offering-uuid)
  --offering-uuid OFFERING_UUID
                        UUID of OpenStack offering to test against (creates
                        temporary tenant)
  --quiet               Suppress SSL warnings and other verbose output

```

## web_shell

Serve `waldur shell` to staff in the browser. Development only: needs DEBUG, WALDUR_CORE['WEB_SHELL_ENABLED'] and WALDUR_CORE['WEB_SHELL_URL'].

```bash

usage: waldur web_shell [--host HOST] [--port PORT] [--fetch-assets]
                        [--mint USERNAME]

options:
  --host HOST
  --port PORT      Port to listen on. Defaults to the port of WEB_SHELL_URL.
  --fetch-assets   Download ghostty-web 0.4.0-waldur.2 and exit.
  --mint USERNAME  Print a single-use link for a staff user and exit.

```
