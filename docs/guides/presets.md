# Demo Presets

Demo presets provide pre-configured data sets for demonstrations, testing, and development.
Each preset contains users, organizations, projects, offerings, resources, and usage data.

## Available Presets

`waldur demo_presets list` is the authoritative list; `waldur demo_presets info <name>`
shows a preset's scenarios and entity counts.

| Preset | Description |
|--------|-------------|
| `minimal_quickstart` | Basic setup for quick demos and testing (default for the dev stack) |
| `government_cloud` | Multi-agency public-sector cloud with compliance-focused offerings |
| `public_sector_accounting` | Public-sector accounting and oversight: 2 public providers, 10 public bodies, service layers as category groups, GPU-hours per chip model, per-hour PaaS plans, 18 months of usage and invoices, offering users in screening states, a `governance` user with the global support role |
| `research_institution` | HPC and research computing environment |
| `hpc_ai_platform` | GPU clusters, AI/ML workloads, SLURM periodic policies |
| `ai_factory` | Multi-provider AI value chain with user demographics and 12 months of invoices |
| `efp` | EuroHPC federation: 10 hosting entities, maintenance announcements |
| `openstack_cloud` | OpenStack tenants, instances and volumes with backend scopes |
| `call_management` | The EuroHPC JU access calls, one per JU call template: peer review, conflict-of-interest detection, allocation |
| `reporting` | Small dataset for proposal reporting dashboards |
| `credit_management` | Organization and project credits with cost policies |
| `credit_realistic` | Production-shaped credit usage over six months |
| `credit_scenarios` | One project per credit-dashboard state |
| `discounts_and_affiliates` | Provider volume discounts and the affiliate programme |
| `usage_periods_demo` | Every component limit period (month, quarter, year, total) |
| `resource_renewal` | Resource renewal notification workflow |
| `e2e_testing` | Minimal data for Playwright end-to-end tests |
| `glauth` | LDAP (GLAuth) export testing |

Presets whose `_metadata.rebase_billing_history` is `true` (`credit_realistic`,
`public_sector_accounting`) have their invoices and usages moved on load so the newest month
is the current one; the others keep the dates they were generated with.

A resource may give `end_date_in_days` instead of `end_date`: the loader sets its end date to
that many days after the load date (negative for one already past its end). `resource_renewal`
uses it to keep one resource expired and the others inside its reminder windows. Both shifts
apply only through `demo_presets load` and the presets API, not `import_structure`.

To regenerate `public_sector_accounting`:

```bash
python scripts/generate_public_sector_preset.py
```

## Management Commands

### List Available Presets

```bash
waldur demo_presets list
waldur demo_presets list --quiet  # Names only
```

### View Preset Details

```bash
waldur demo_presets info minimal_quickstart
```

### Load a Preset

```bash
# Load with confirmation prompt
waldur demo_presets load minimal_quickstart

# Skip confirmation
waldur demo_presets load minimal_quickstart --yes

# Preview without applying changes
waldur demo_presets load minimal_quickstart --dry-run

# Keep existing data (no cleanup)
waldur demo_presets load minimal_quickstart --no-cleanup

# Skip user import
waldur demo_presets load minimal_quickstart --skip-users
```

### Settings and Features

A load with cleanup (the default) returns every setting and every feature
flag to its default, then applies the preset's `constance_settings` and
`features`. Loading preset A and then preset B leaves the same settings as
loading B alone.

Settings the deployment owns survive the load unchanged, and a preset cannot
set them; the load reports each one it skips. A setting is owned when it is:

- locked, or re-applied on every deploy (`managed_by`)
- written by the deployment's configuration (`source=deployment`, such as
  values from `override_settings`)
- a secret
- one Waldur changes while it runs, such as `TELEMETRY_DEPLOYMENT_ID`

A load with `--no-cleanup` leaves settings and features as they are and only
applies what the preset sets.

### Matrix Accounts and Rooms

A load with cleanup deletes Waldur's records of Matrix accounts, rooms and
room memberships with the users, while the homeserver keeps the accounts and
rooms. The load copies those records first and puts them back for what the new
data has again: a user's account by username, a room by its project's UUID,
which presets keep fixed. So a user who had chat before the load has it after,
and a project keeps its room and its history, instead of Waldur refusing the
account as one it did not create and making the project a new, empty room. A user of the same
username in the new preset gets the account, as single sign-on would give it
to them anyway.

A membership comes back only for a user who still belongs in the room, by the
rule the member sync uses (an active role on the project, or a customer role
that may create chat rooms). Once the load is done it queues a member sync for
each room it kept, which invites whoever the new data adds. A room the import
has only started to create, with `MATRIX_AUTO_CREATE_PROJECT_ROOMS`, gives way
to the kept one; a room of the project's own on the homeserver is kept instead.

The account of a user, or the room of a project, that the new data does not
have is parked until a later load brings that username or project back; accounts
are stored encrypted. So after switching to another preset and back, the demo
users have their accounts, rooms and messages again.

While Matrix chat is enabled, a load with cleanup then creates a room for every
project that has none, as `waldur provision_matrix_rooms` does, and the room
invites the project's members. To show how a room is created, create a project
first: with `MATRIX_AUTO_CREATE_PROJECT_ROOMS` off, it has no room. A load with
`--no-cleanup` creates no rooms, as the database may hold projects that are not
the demo's.

A demo account is in a chat only through a role on a project, or as the owner
of an organization that has one; `ShippedPresetsTest` checks that every account
of a built-in preset has either. For accounts that should not see any of the
preset's projects, such as call reviewers,
`python scripts/add_demo_chat_project.py <preset>.json` adds an empty "Demo
chat" project with them as members.

With Matrix single sign-on, a demo user who had no Matrix account before the
load joins their projects' rooms when they first sign in through the identity
provider, as Waldur gives nobody an account before that.

A load sends no notifications, publishes no messages to site agents and
queues no billing tasks; the only things it queues, once it is done, are the
member sync of the Matrix rooms it kept and the creation of the missing ones.
It fails if the cleanup cannot delete everything,
rather than importing over a half-cleaned database.

After loading, the command displays user credentials:

```text
============================================================
Demo User Credentials
============================================================
  staff: demo [staff]
  support: demo [support]
  owner: demo
  manager: demo
  member: demo
============================================================
```

Where the deployment sets a staff password (see
[Deployment Presets](#deployment-presets)), staff and support users show
`(the deployment's staff password)` in place of the published one.

### Export Current State

```bash
waldur demo_presets export my_preset --title "My Custom Setup"
```

## REST API

### List Presets

```http
GET /api/marketplace-demo-presets/list/
Authorization: Token <staff_token>
```

### Preview a Preset

```http
GET /api/marketplace-demo-presets/info/{name}/
Authorization: Token <staff_token>
```

Shows what loading the preset would do, before anything is deleted. Besides
the metadata and entity counts that `list` returns, it carries:

| Field | Content |
|---|---|
| `users` | Username, email, name, staff, support and active flags, roles with the name of their scope, and the password for active users who are neither staff nor support |
| `organizations` | Organizations, their projects, and each project's resources |
| `offerings` | Offering names grouped by type and category |
| `settings_changes` | Settings the load changes, and every setting the preset sets |
| `feature_changes` | Features the load changes, and every feature the preset sets |
| `overlay`, `overlay_contents` | The deployment's overlay preset imported after this one, if any, and what it adds |
| `warnings` | What would not work after the load |

Setting and feature changes describe a load with cleanup, the default:

- **Values after the load.** Each change has the current value and the value
  after the load.
- **`source`.** Where the new value comes from: `preset`, `overlay`,
  `default` (the load resets it), or `deployment` (the deployment owns the
  setting, so the preset's value is skipped and `skipped` is true).
- **Secrets.** A secret's values are always null.

Warnings name unknown settings or features in the preset, setting values
the load would reject (those keep their default), and an overlay that is
missing or cannot be read. They also name features turned on without the
configuration they need: the AI assistant without `AI_ASSISTANT_API_URL` and
`AI_ASSISTANT_API_TOKEN`, or Matrix chat without `MATRIX_ENABLED`,
`MATRIX_HOMESERVER_URL` and `MATRIX_APPSERVICE_AS_TOKEN`. This is checked
against the values after the load: what the deployment owns, plus what the
preset and overlay set. Anything else set today is reset by the load and
does not count.

`overlay_contents` lists the users, organizations and offerings the overlay
adds, never with passwords. Users marked inactive in a preset are listed with
`is_active: false` and no password.

### Load Preset

```http
POST /api/marketplace-demo-presets/load/{name}/
Authorization: Token <staff_token>
Content-Type: application/json

{
  "dry_run": false,
  "cleanup_first": true,
  "skip_users": false,
  "skip_roles": false
}
```

A load runs in the background. The request answers `202` with the load, or
`409` while another load is pending or running:

```json
{
  "uuid": "4f1c...",
  "preset": "minimal_quickstart",
  "state": "pending",
  "created": "2026-11-09T12:00:00Z",
  "started_at": null,
  "finished_at": null,
  "error_message": ""
}
```

A dry run is answered directly with `200`, its output and the preset's users.

A load with cleanup first (the default) drops every task queued for the
workers before it queues itself. Presets reuse fixed UUIDs, so a task queued
before the reset would otherwise act on the object of the same UUID that the
load creates. Tasks a worker has already taken still finish. The load's output
records how many tasks it dropped. If the task queue cannot be reached, the
request answers `503` (without `demo_reset`) and the load is recorded as
`erred`.

While a load is pending or running, every other `/api/` request answers `503`
with `{"demo_reset": true, "preset": "<name>"}` and a `Retry-After` header.
`/api/demo-preset-status/`, `/api/configuration/` and `/api-auth/` keep
answering, so a browser can follow the load and log in again. A load deletes
every user and token, the caller's included.

A load that is still active an hour after it started (the task's time limit)
was abandoned, typically by a deploy restarting the worker. It is reported as
`erred` and no longer blocks the API or new loads.

### Load Status

```http
GET /api/demo-preset-status/
```

Public, with no authentication, because the load deletes the caller's session.
It answers `404` unless the deployment enables demo presets.

```json
{
  "loading": false,
  "load": {"uuid": "4f1c...", "preset": "minimal_quickstart", "state": "done", "...": "..."},
  "users": [
    {"username": "owner", "password": "demo", "email": "owner@example.com", "is_staff": false, "is_support": false}
  ]
}
```

`users` lists the loaded preset's users with their passwords for quick login,
once the latest load is done. Users with a staff or support role are never
listed: their passwords would give anyone portal-wide access.

## Deployment Presets

A deployment can add presets of its own, keep what it needs across every
load, and stop the published staff and support passwords from working. All three are set
in the environment only, and apply to the API and the `waldur demo_presets`
command alike.

| Variable | `WALDUR_CORE` setting | Effect |
|---|---|---|
| `WALDUR_DEMO_PRESETS_EXTRA_DIRS` | `DEMO_PRESETS_EXTRA_DIRS` | Comma-separated directories with more preset files |
| `WALDUR_DEMO_PRESETS_OVERLAY` | `DEMO_PRESETS_OVERLAY` | Preset imported after every load that cleans up first |
| `WALDUR_DEMO_PRESETS_STAFF_PASSWORD` | `DEMO_PRESETS_STAFF_PASSWORD` | Password the preset's staff and support users get |

### Extra Directories

Each `*.json` file in an extra directory is a preset named after the file.
The directories are searched in the order given, before the built-in one, so
a deployment's preset replaces a built-in preset of the same name. A missing
directory is logged and skipped.

### Overlay

The overlay holds what the deployment needs whatever the demo: offerings
backed by its own services, the users and API tokens of its agents, the
features it turns on. After a load that cleans up first, the overlay is
imported without cleanup, before orders, billing and credit history are
generated, so it is billed once with the rest. It is imported last, so its
settings and features win over the preset's.

- The API never lists, describes or loads the overlay.
- A load with `--no-cleanup` imports no overlay.
- If the overlay is set but its file is missing, the load fails before
  anything is deleted.

To keep an agent's token from expiring, give its user `"token_lifetime": null`;
without the key, a new user gets the deployment's default lifetime.

### Offering Catalog

A deployment that declares offerings in an
[offering catalog file](../admin/offering-catalog.md), which `initdb` loads on
every start, gets them back after a load that cleans up first: the file
(`WALDUR_OFFERINGS_FILE`, else `/etc/waldur/offerings.yaml`) is loaded after the
preset and before the overlay, so the overlay can build on its offerings (an
agent user's role on one, say). Offerings that should follow a file on every
start belong there rather than in the overlay: the overlay skips an offering
that already exists, and leaves its components' `unit_factor` at 1.

- A load with `--no-cleanup` loads no catalog.
- A file that cannot be read fails the load before anything is deleted.
- An entry that cannot be loaded fails the load, as a failed import does.

### Staff Password

When set, every staff and support user of the loaded preset and overlay
gets this password in place of the one in the preset file, which is public:
support reads every organisation, project, user and ticket. The API never
shows it, and the status endpoint never lists staff or support users. A load
with `skip_users` leaves passwords alone.

## Preset Contents

Each preset JSON file includes:

- `_metadata` - Title, description, version, scenarios
- `users` - User accounts with passwords
- `customers` - Organizations
- `projects` - Projects within organizations
- `offerings` - Service offerings with components
- `plans` - Pricing plans
- `resources` - Provisioned resources
- `component_usages` - Usage data per billing period
- `component_user_usages` - Per-user usage breakdown
- `user_roles` - Role assignments
- `constance_settings` - Site configuration
- `features` - Feature flags, as `{"key": "<section>.<feature>", "value": true}`

## Creating Custom Presets

1. Export current state or copy an existing preset
2. Place JSON file in `src/waldur_mastermind/demo_presets/presets/`,
   or in one of the deployment's extra directories
3. Add `_metadata` section with title, description, version
4. Ensure all UUIDs are unique 32-character hex strings

### UUID Format

UUIDs must be exactly 32 hexadecimal characters (0-9, a-f):

```json
"uuid": "00000000000000000000000000000001"
```

### User Passwords

Include plaintext passwords in the `users` array:

```json
{
  "username": "demo_user",
  "password": "demo",
  "email": "demo@example.com"
}
```

## File Location

Presets are stored in:

```text
src/waldur_mastermind/demo_presets/presets/
```
