# Offering Catalog File

A deployment can declare its offerings in a YAML file, the way it declares its
roles in `custom-roles.yaml`. `initdb` loads `/etc/waldur/offerings.yaml`, or
the file `WALDUR_OFFERINGS_FILE` names, on every deployment when the file exists, so the offerings stay in step with the
file kept in Git: an offering is created when an entry is added, updated when
its entry changes, and reported — or withdrawn — when its entry is removed.

## The file

The file is a list of entries. Each entry pins one offering by UUID and holds
the document the offering export writes (**Export** on the offering's page, or
`waldur export_offerings`):

```yaml
- uuid: 5f1c0000000000000000000000000001  # stable identity: survives renames
  provider:                                # the organization offering it
    slug: hpc-centre                       # an existing one must be a service provider
    name: HPC Centre                       # creates it when no organization has the slug
  category: HPC                            # category title; needed to create
  state: active                            # draft | active | paused | unavailable | archived
                                           # absent: remove it; omitted: leave the state as is
  manage: [components, plans, plugin_options]
  document:
    offering:
      name: Batch compute
      type: Marketplace.Basic
      description: CPU hours on the cluster
    components:
      - type: cpu
        name: CPU
        billing_type: usage
        measured_unit: hours
    plans:
      - name: Default
        unit: month
        components:
          - component_type: cpu
            price: 0.05
```

| Key | Required | Meaning |
|-----|----------|---------|
| `uuid` | yes | The offering's UUID, 32 hexadecimal digits. An offering with that UUID is updated, whatever its name now; otherwise it is created with that UUID. |
| `provider` | yes | The organization's slug, or a mapping of `slug` and `name`, or of `uuid` (with `name`, and `slug`, to create it). An organization found by slug must already be a service provider: a slug follows the organization's name, so anyone who can have an organization created could otherwise claim the file's offerings. Without a match, the organization is created as a service provider when `name` is given. An organization pinned by `uuid` is made a service provider, and is created with that uuid when `name` is given; an existing one keeps its name. `service_provider_uuid` gives a service provider the load creates its uuid; an existing service provider keeps its own, with a warning. |
| `category` | to create | The title of an existing category, or a mapping of `uuid` and `title` (and `description`), created with that uuid when no category has it. A category pinned by uuid is used as it is, whatever its title now. A title that several categories have is refused: pin the category by uuid. Changing it moves the offering to that category. |
| `state` | no | The state the offering should be in, reached through the same state changes as in the UI (activating needs a plan). `absent` removes the offering, as deleting the entry does. |
| `manage` | no | The sections the file owns: `components`, `plans`, `plugin_options`, `screenshots`, `files`, `endpoints`, `organization_groups`, `terms_of_service`. A section not listed keeps the edits made in the UI. Without `manage` every section in the document is written. The offering's own fields (name, descriptions, attributes, options) are always written. |
| `document` | yes | The offering export document. |

**Secret options are never loaded from the file**, even when the document holds
them: set them in the UI or through the API.

A component or plan in the document may carry a `uuid`. A component or plan
the load creates gets it, so that a preset, a resource or an agent that names it
by uuid finds it on any database; one the offering has already, matched by type
or by name, keeps its own. A uuid another offering's component or plan has is
an error for the entry. An import through the API ignores these uuids.

### A site agent's offerings

Pinned by uuid, the provider, its service provider and the category are created
when absent, so a file loads on an empty database. That is what a
site agent that reads its configuration
from Waldur (`configuration_source: waldur`) names in its bootstrap file: the
service provider's uuid and the offerings' backend ID. The document holds the
rest: the components with their `unit_factor`, the plugin options, the agent
configuration without secrets, and the offering's SLURM periodic usage policy:

```yaml
- uuid: 5108a1fa000000000000000000300001
  provider:
    uuid: 5108a1fa0000000000000000000000c1
    name: Emulator Site
    service_provider_uuid: 5108a1fa000000000000000000100008
  category: {uuid: 5108a1fa000000000000000000100012, title: HPC}
  state: active
  document:
    offering:
      name: Beta node hours, monthly
      type: Marketplace.Slurm
      backend_id: beta
    components:
      - type: node
        name: Node hours
        billing_type: limit
        limit_period: month
        measured_unit: node-hours
        unit_factor: 60
    plans:
      - name: Standard
        unit: month
        components: [{component_type: node, price: 0}]
    agent_configuration:
      order_processing_backend: slurm
      membership_sync_backend: slurm
      reporting_backend: slurm
      backend_settings: {default_account: root, qos_default: normal}
      event_settings: {stomp_enabled: true, stomp_ws_host: waldur-queue}
    slurm_periodic_usage_policy:
      actions: notify_organization_owners,request_slurm_resource_pausing
      apply_to_all: true
      limit_type: GrpTRESMins
      grace_ratio: 0.3
      component_limits_set: [{type: node, limit: 1000}]
```

`slurm_periodic_usage_policy` is the section offering templates use: the
policy's settings, with left-out ones taking the policy's defaults
(`apply_to_all` must be given), and its component limits by component type.
It holds no organization groups and no action that names a person
(`notify_external_user`). It is checked against the offering's components, and
written whenever the document holds it, whatever `manage` says: an offering
without a policy gets one, and one with a policy has its settings and limits
replaced, as an edit through the policy API would replace them. Organization
groups, and an action that names a person with its options, stay as they are.
A document without the section leaves the policy alone. Policy changes are
logged under the `--user` the load runs as, and not logged without one.

## When the file is loaded

Each entry is loaded in its own transaction. An entry that cannot be loaded —
a value the API would refuse, a component change that resources or calls
built on it refuse — is reported and rolled back, and the others load. The
deployment goes on either way.

An entry that has not changed since the last load is not written again, so a
change made in the UI to a section the file owns is kept until the entry
changes. `--force` writes every entry again.

A demo preset load that deletes everything first (`waldur demo_presets load`,
or **Demo presets** in the administration) loads the file again after the
preset and before the deployment's overlay preset, so the offerings it declares
are there for the overlay to build on. It loads them as `initdb` does, recorded
under the file's name and without pruning. A file that cannot be read fails the
load before anything is deleted, and an entry that cannot be loaded fails the
load as a failed import does. A dry run only reports that it would load it.

A section the file owns is written, never pruned: a component, plan or
endpoint left out of the document stays as it is, and a renamed plan is a new
plan beside the old one. Archive a plan or remove a component in the UI.

An existing offering is changed only as the catalog API would change it:

- a plan's unit is not changed, and a plan is not archived, while what is built
  on it refuses that (resources using the plan refuse a new unit), and an
  archived plan stays archived;
- a new component price of a plan that resources use applies from the next
  billing period: it is stored as the plan's future price. A `future_price` in
  the document goes before its `price`;
- the type changes only between basic and site-agent offerings;
- terms of service of a version the offering has are updated rather than added
  again. Terms without a version are known by their text, so a new text is
  added and the text users accepted is kept. Give terms a new version to ask
  for consent again: `requires_reconsent` is not changed on existing terms;
- components and plans of a child offering are refused: they belong to its
  parent;
- an offering synchronized from another Waldur keeps what that Waldur sets:
  its name, descriptions, options, plugin options, components and plans. The
  load reports what it left alone, and writes the rest of the entry. Two plugin
  options are set here all the same, as they say what this portal's users may
  ask for: `enable_resource_end_date_change_requests` and
  `enable_resource_limit_change_requests`;
- plugin options are replaced as a whole, except `account_scope`: left out, it
  keeps its value, and another value is refused. Change it in the API, which
  checks the accounts people have already;
- removing a resource option that a live resource's limits are calculated from,
  because its value changed since ordering, is refused;
- a resource option that follows an order option (`component_formula`,
  `k8s_egress_rules`) is refused without it, for a new offering too.

A refused change is an error for its entry: nothing of the entry is written, and
the next load tries it again.

An entry of a blocked or archived organization is refused, for a new offering
too. The HTML of an offering's `description`, `full_description` and
`vendor_details`, and of a plan's `description`, is cleaned as the API cleans
it: scripts, images and other markup outside the allowed tags are dropped.

Unlike an import through the API, a load changes `billable` and `shared` of an
existing offering: the file says whether the offering is invoiced and whether
every organization may order it.

Changes are checked as for a provider, not as for staff: a change that what is
built on the offering refuses to anyone but staff (a pause while proposals
wait on it, say) is refused by the load too. `--user <staff username>` loads
as that user, who is also named on the revisions.

An offering that already exists and is not yet loaded from any file is taken
over by the file when an entry names its UUID. An offering loaded from one
file is refused by another (`--source` names the file).

## Removing an offering

Every offering the file loaded is recorded. An offering recorded for the file
that the file no longer lists, or lists with `state: absent`, is **removed**.
What happens to it is the prune mode, `WALDUR_OFFERINGS_PRUNE` for `initdb`:

| Mode | What happens |
|------|--------------|
| `none` (default) | The load reports it and changes nothing. |
| `archive` | The offering is archived: it takes no new orders. Its resources keep running and billing. |
| `delete` | The offering is deleted when no resource ever used it, and archived otherwise, or when what is built on it refuses the deletion. |

The loader never terminates resources; `waldur archive_offering terminate`
remains the tool for that. An archived offering is no longer recorded for the
file.

An archived offering is never loaded, whoever archived it: it is not edited,
as the offering API does not edit one, and it is not brought back, since an
offering merge archives the offerings it merged. A file that lists it in
another state gets a warning on each load; list it with `state: archived`, or
drop the entry, to stop the warning. To bring the offering back, move it to
draft in the UI; the next load writes it as the file says.

Three safeguards keep a mistake from withdrawing the catalog:

- an offering not loaded from the file is never removed by it, `absent` or not;
- an empty file removes nothing unless the load is run with `--allow-empty`;
- an entry without a readable `uuid` stops all removals for that load, since it
  may be one of the offerings that look missing.

## Commands

```bash
# What initdb runs
waldur load_offerings /etc/waldur/offerings.yaml

# Check a file in CI: report what would change, fail on a bad entry
waldur load_offerings offerings.yaml --dry-run --strict

# Withdraw what the file removed
waldur load_offerings offerings.yaml --prune archive

# Start a file from the offerings a portal has
waldur export_offerings --provider hpc-centre -o offerings.yaml
waldur export_offerings --source offerings.yaml -o offerings.yaml
```

`export_offerings` pins the provider and the category by uuid, with what
creates them on another database, writes the uuids of components and plans,
and writes the offering's SLURM periodic usage policy. It leaves out secret options, and screenshots and files unless
`--include-media` is given: they are written into the file in full, and a
Kubernetes ConfigMap holds at most 1 MiB.

A dry run rolls back the database, but screenshots and files it writes to
media storage stay there.
