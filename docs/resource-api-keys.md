# Resource API Keys

How a site-agent resource's API keys are generated, applied, revealed and
rotated — and, where the backend supports it, requested, assigned, limited,
paused, resumed and deleted one by one. The motivating case is inference resources (Envoy AI Gateway keys),
but nothing here is Envoy-specific: the croit-s3 plugin uses the same lifecycle
for S3 access/secret pairs, which is what surfaced the mutable-`client_id` case
below. The agent-side mechanics build on the
[event pub/sub architecture](design/pubsub-architecture.md) and the
[agent queue guide](guides/agent-pubsub.md).

## Overview

- A resource can own **multiple** API keys, each independently revealed and
  rotated from the portal.
- **Zero-downtime rotation**: rotating one key never disturbs the others, so
  consumers on a different key keep working.
- **The stored key is always a working key.** Waldur never hands a member a key
  the gateway would reject — as long as one site agent serves the offering. An
  acknowledgement does not name the command it answers, so two agents racing on
  the same key can settle a newer rotation with an older value.
- **Safe visibility**: members read the keys on demand, but they are never
  plaintext where a database dump or a broad API response could leak them.
- **Per-key governance**, where the backend supports it: a key can be requested,
  assigned to a person, given per-component limits, restricted to some models, paused,
  resumed and deleted — each without touching the resource or its other keys.

## Design rationale

**The site agent generates the key, not Waldur.** Generation (and any
backend-specific format, e.g. the `sk-` prefix) lives in the site-agent plugin.
Waldur is a management layer, not the source of provider secrets. Crucially, the
agent **applies the key to the gateway first, then reports it to Waldur** — so
Waldur only ever stores a key that is already live. Minting in Waldur instead
produces phantom keys: generate → store → the apply fails → Waldur holds a key
the gateway never accepted. Requesting a key keeps this: the request creates a
row and a command, never a value.

**Waldur stores the key, encrypted, for reveal.** For multiple members to read a
key later, something durable and member-reachable must hold it. The agent has no
inbound server (it dials out only), so a live per-reveal round-trip to the agent
would be slow and fail whenever the agent is offline. Waldur holding an
**encrypted** copy keeps reveal a fast, reliable read; the agent remains the
source.

**Every change is a command the agent acknowledges.** Pause, resume, delete, a
settings update and a request all follow rotation's shape: Waldur moves the key
into a transitional state, records the command as `pending_action`, publishes
it, and settles the key only when the agent reports back. A key that has not been
acknowledged refuses a second command, so two commands can never race at the
agent.

**Keys are shared by default, personal when assigned.** Two keys are provisioned
by default — two independent keys are what make rotation zero-downtime, and they
model the operator reality of primary/standby credentials. The agent's
`api_keys_per_resource` backend setting changes the number for new and restored
resources. On a team-shared inference offering that is not enough: usage cannot
be attributed to a person, a single key cannot be limited, and a leaked key can
only be rotated. So a key may carry an **assignee**, and then only that person
can reveal it. Staff and support are no exception: a revealed key is a working
credential that spends against its holder's limit, so neither reads one
directly, and a reveal while impersonating a user is refused. Signed in with the
API token or a session, a reveal also needs step-up re-authentication (see
[Revealing a key needs
re-authentication](#revealing-a-key-needs-re-authentication)).

**A resource under per-key management starts with no keys.** Where the offering
manages keys one by one (`enable_api_key_provisioning`, below) and the agent's
backend can mint a key on request, the agent provisions none. A key can be
requested at any time there, so a replacement is created, clients move to it,
and the old key is deleted. The default pair would only be two shared keys with
no assignee and no limits, which everyone holding `RESOURCE.REVEAL_API_KEY` on
the resource's project or organization can reveal. Its users request their own
keys instead. A restored resource follows the same rule. Its key rows were
deleted when it terminated, so it comes back with none. Existing resources keep
the keys they have when the option is turned on or off. Wherever either
condition does not hold, the agent provisions its configured number, as on a
backend without per-key commands such as ceph-s3. The agent decides this, so
Waldur's API and models are unchanged.

**A key is requested once the resource exists at the backend.** The agent mints
a key under the resource's `backend_id`, so a request, or a retry of a failed
one, is refused with `409` until the resource has one, which it gets when the
agent creates it. The agent cannot act on such a command and would leave the
key `Creating` until its sweep replayed it, long after the resource was ready.

**The assignee can rotate their own key.** Whoever is trusted with a key's value
is trusted to replace it, so a person who suspects their key has leaked does not
have to find a manager while it stays live. Nothing else follows from being the
assignee: pausing, resuming, deleting and editing the key stay with whoever
manages the resource's API keys. A separate permission for this was considered and
dropped — it would be one more thing for a project to grant, to the one person
who already holds the secret.

**One key per person.** A person is the assignee of at most one key on a
resource; a request that would hand them a second is refused with 400, naming
the key they hold. A backend ties a person's own use of the
resource to the key assigned to them — LiteLLM's chat follows it and bills it —
and two keys would leave that two answers. A key holds its assignee until it is
`Deleted`: one still `Deleting` may yet fail and stay in service. Keys on other
resources do not count, so someone can hold one key on each of several
resources. The check runs with the resource row locked, so two concurrent
requests cannot both pass; there is no database constraint, so keys assigned
before the rule keep their assignees.

**A key's assignee is fixed when the key is requested.** It stays until the key
is deleted, and no edit sets, changes or clears it. A key changes hands by
requesting a key for the new holder and deleting the old one, and someone who
left the project is cut off by deleting their key. The key's limits and its usage
so far this month belong to the key, not to whoever holds it, so a key that
changed hands would charge one person's spending to another's allowance and
report it as theirs. Unassigning would also hand a still-working secret to
everyone who can reveal the resource's unassigned keys. An unassigned key stays
shared: to give someone a personal key, request one for them. Without key
management a key can be neither requested nor deleted, so an assignee set while
it was on stays, and a manager can still rotate the key. An edit could change
the assignee in 8.1.3, so one that still names `user` is refused with 400 rather
than silently dropped.

Deleting a user's account would clear the assignee of their keys, so the keys
are withdrawn first (`revoke_api_keys_of_deleted_user`, on the user's
`pre_delete`), audited as automatic: "Its assignee's account was deleted."
Where the offering manages keys, each is deleted — a requested key not created
yet is dropped, and a command in flight gives way to the deletion, so its late
acknowledgement is refused. Without key management, where a key cannot be
deleted, it is rotated, so the departed person's copy stops working. A key that
can take neither has its stored value dropped, so nobody reveals it, and is
marked `rotation_due`. A key that is paused, whose last command failed, or
that has a command in flight cannot be rotated at once; it is rotated as soon as
it next settles `OK`, so a manager resuming it, or retrying its failed resume,
does not bring the departed person's copy back. The mark clears only when the
key gets a new value (`set_key`, or `report_created` settling a rotation), so a
rotation that fails keeps it. A key of a
resource being terminated goes with the resource; if the termination fails, the
key is left settled with no acknowledgement to come, and an hourly sweep rotates
it, as it does any settled key still marked. Deactivating an account changes nothing.

**Limits are enforced by Waldur, not the gateway.** The Envoy backend's
`set_resource_limits` is a no-op by design: limits are enforced by Waldur (report
→ pause → block). A per-key limit works the same way — reported per-key usage that
reaches the limit issues a `pause` for that key. Nothing new is pushed to the
gateway to enforce a limit, and a limit never affects billing.

**Limits are per calendar period.** A key takes the same per-period limits as
its resource's [spending limits](spending-limits.md) — day, week, month, quarter
and year, calendar periods in UTC, and a total that never resets — so a
research group can give each member a daily and a monthly share of the group's
budget, or a one-off allowance. A key Waldur paused for a limit comes back on
its own once that period resets, and so it does when the limit is raised; a
key a person paused stays paused. A total never resets, so a key it paused
comes back only when the limit is raised or removed.

**Which limits a key is offered is the provider's call.** Only a key's usage
per day can reach a day or week limit, and only the usage of every month can
reach a quarter or year one, so periods other than month and total need an
agent that reports each key's usage per day. Waldur cannot tell what the agent reports,
so the offering declares it, next to `enable_api_key_provisioning`:

- `plugin_options.api_key_limits` — consumers may set limits on keys. On unless
  set to `false`; off, no new key limit is accepted.
- `plugin_options.api_key_daily_usage` — the agent reports each key's usage per
  day (`daily_usages` in `report_usage`). Off unless set; without it a key is
  offered `month`, and `total` where the component offers it.

Turning either on needs `enable_api_key_provisioning`. Like that option, the
claim is not checked: turned on for an agent that reports keys monthly, day
and week limits are accepted and never reached. Upgrading set
`api_key_daily_usage` on every offering whose keys already had usage per day.

**Deletion is soft.** A deleted key keeps its row and the usage it reported, so
the resource's per-component totals for the month do not move when a key goes
away. Hard deletion would lose usage that belongs in the resource's total.

**Governance is a backend capability.** Not every key-carrying backend can honour
a per-key command: ceph-s3's `pause_resource` is a no-op and its `client_id`
rotates with the secret. The offering declares support with
`plugin_options.enable_api_key_provisioning`; without it the governance fields
read as null and the governance actions are refused, while reveal and rotation
work as before.

The option is a claim the operator makes about the agent's backend, and nothing
checks it: the agent does not yet report what its backend supports. Turned on
for a backend without per-key commands (ceph-s3, for one), every request, pause,
resume, update or delete errs at the agent and leaves the key `Erred`. Turn it
on only for a backend whose agent sets `supports_resource_api_key_lifecycle`.

## Model

`ResourceApiKey` (`marketplace/models.py`) — many per resource:

| Field | Purpose |
| --- | --- |
| `resource` | `ForeignKey` — a resource owns a collection of keys |
| `client_id` | the backend's **public** identifier, e.g. `<resource_backend_id>-<n>` (one gateway Secret entry) or an S3 access key; unique per resource, and may move on rotation. Blank on a requested key until the agent creates it |
| `description` | the portal's own note telling the key apart from the resource's other keys (`DescribableMixin`); carried by no command, so editing it issues none; the agent and the provider still read it when they list the key |
| `key_ciphertext` | the agent-generated value, Fernet-encrypted ([field encryption](#encryption-at-rest)); dropped when the key is deleted |
| `issued_at` | when the agent last stored a value: the key's creation or its latest rotation. Unlike `modified`, a pause, resume or edit leaves it alone, so it is the age of the value in use |
| `state` | FSM, aligned to resource states (below) |
| `pending_action` | the command in flight (`ResourceApiKeyActions`: `create`, `rotate`, `pause`, `resume`, `delete`, `update`); blank once settled, kept on `Erred` to show which command failed |
| `user` | optional assignee, set when the key is requested and never changed; only they can reveal the key, and they can rotate it. A person is the assignee of at most one key per resource that is not `Deleted` |
| `spending_limits` | optional limits per component type and period, `{component_type: {period: amount}}` (see [Limits](#limits)) |
| `allowed_models` | the models the key may call, never null: `["*"]` for every model, `[]` for none, or a list of names ([below](#model-lists)) |
| `current_usages` | per-component usage in `usage_period`, the highest figure the agent reported for the month, which never drops; for a component reported per day, the sum of its days |
| `usage_period` | the month `current_usages` covers (its first day); usage of an earlier month counts against no month limit |
| `usage_history` | each earlier month's usage per component, `{"2026-09": {"token_cost": 12.5}}`: kept when the next month's usage comes in, and raised, never lowered, by usage reported late for that month; never pruned, as a total limit counts it. Not in the API |
| `estimated_cost` | what `current_usages` costs at the unit prices of the resource's plan, without discounts, credits or carried-over usage ([below](#estimated-cost)); recomputed on every usage report |
| `paused_by_limit` | Waldur paused the key because its usage reached a limit; such a key is resumed automatically once under its limits again |
| `limit_resumes_at` | when every limit that paused the key resets, so that it resumes without a usage report; empty while a reached total holds the key, which then resumes only when that limit is raised or cleared |
| `models_outdated` | the resource's model selection changed while the key could not take an `update`; Waldur sends one once the key settles ([below](#resource-selection)) |
| `rotation_due` | the key's assignee's account was deleted while the key could not be rotated; Waldur rotates it once it settles `OK`, and a settled rotation clears it ([above](#design-rationale)). Not in the API |
| `error_message` | agent-reported failure detail when `Erred` |
| `modified` | `TimeStampedModel`; the time the key last changed state or settings — the agent's sweep reads it as "in this state since". Usage reports do not touch it |

The key value is deliberately **not** on `Resource`: it never touches the broad
`ResourceSerializer`, gets its own permission-gated endpoints, and stays out of
admin and reversion history. Of the keys, `ResourceSerializer` carries only `has_api_keys`, a
boolean (an `Exists` annotation on the consumer and provider resource viewsets,
with a per-instance fallback) so the portal can offer key management without
knowing the backend —
`offering_type` cannot tell these backends apart, they are all site-agent offerings —
and `api_key_counts`, the number of keys per state with `Deleted` keys left out
(`{"OK": 4, "Paused": 1}`; a state with no keys is absent). A list loads the
counts for the whole page in one grouped query (`ResourceSerializer.load_page`,
through `ResourceApiKeyQuerySet.state_counts`), and a single resource counts its own.

**`client_id` is the backend's public identifier, and it is not always stable.**
Envoy uses a slot, `<resource_backend_id>-<n>`, that survives rotation: only the
value behind it changes. The croit-s3 plugin puts the S3 **access key** there,
which a rotation replaces along with the secret. `set_key` therefore accepts
an optional `client_id`; a backend with a stable identifier omits it. A value
already held by another key of the same resource — a deleted one included — is
rejected: usage is attributed by `client_id`, so a deleted key's identifier is
never handed out again.

### Model lists {#model-lists}

A key's `allowed_models` has three forms, and so has its resource's selection
([below](#resource-selection)):

| Value | Meaning on a key | Meaning on a resource |
| --- | --- | --- |
| `["*"]` | every model its resource allows | every model of the offering, including ones it adds later |
| `[]` | no model: the key cannot call anything | no model: none of its keys can call anything |
| `["a", "b"]` | those models | those models |

"Every model" has a value of its own so that an empty list can mean what it
looks like. With null or an empty list standing for every model, the selection
that looked most restrictive was the least restrictive one, and a key limited to
a model the provider later retired could be widened to all of them by saving it
with nothing ticked.

- `*` means every model only as the sole entry; next to another entry it is
  refused. It is not a pattern: `provider/*` is just a model name.
- A key's names must be among those its resource allows: the resource's own
  names, or the offering's `resource_options.options.models.choices` when the
  resource is on every model (any name, when the offering lists none). A name
  the offering no longer lists is allowed by no resource.
- A request that leaves `allowed_models` out creates a key with `[]`; an edit that
  leaves it out does not change it. Null is refused.
- A key the agent reports on its own (`report_created`) was never restricted at
  the backend, so it is stored as `["*"]`. Keys that existed before the list
  became non-null were migrated from null to `["*"]`.
- On an offering without `enable_api_key_provisioning` the field reads as null,
  like every governance field.

A backend that cannot restrict a key's models has to refuse every list but
`["*"]`, the empty one included, so that Waldur never shows "No models" for a
key that can call all of them. The Envoy AI Gateway plugin does, so on Envoy a
resource has to stay on every model: any narrower effective list errs the key.
Removing a model from the offering's choices drops it from every effective
list that names it, but `["*"]` names nothing: a key whose effective list is
`["*"]`, and every key on Envoy, can call a retired model for as long as the
backend serves it. The provider has to remove it from the backend too.

#### The resource's selection {#resource-selection}

A resource option named `models` of type `select_string_multi` is the resource's
model selection, on any offering: it takes `["*"]`, a new resource starts on it,
and an empty one means none. Under `enable_api_key_provisioning` it narrows
every key of the resource; without it, it narrows nothing, but an offering that
turns key management on later finds its resources already on every model. When
selections start or stop narrowing — key management is turned on, or the option
becomes or stops being a multiple choice — or the provider adds or removes a
model in the option's choices, every key whose effective list changes with it
is sent an `update`. Turning key management off sends nothing:
its keys take no governed command. A single-choice `models` option has no room
for `*` and narrows nothing.

- **Effective list.** Waldur stores a key's list as chosen and sends the agent
  the effective one: the resource's selection, then the key's, less any model
  the offering no longer lists. Every model stays `["*"]`.

  | Resource | Key | Sent |
  | --- | --- | --- |
  | `["*"]` | `["*"]` | `["*"]` |
  | `["a", "b"]` | `["*"]` | `["a", "b"]` |
  | `["a", "b"]` | `["b", "c"]` | `["b"]` |
  | `[]` | anything | `[]` |
  | `["*"]` | `["a", "c"]`, with `c` no longer listed | `["a"]` |

  The key listing carries both: `allowed_models` is the key's own list,
  `effective_models` the one a command carries. A sweep that replays a command
  from the listing sends `effective_models`. A key keeps names its resource has
  since stopped allowing, or the offering stopped listing, and an edit may send
  them back unchanged; it cannot add new ones. A model the provider lists again
  is sent again to the keys that kept it.
- **Values.** Resource-option validation (`update_options`,
  `update_options_direct`, and the provider's `new_options` at approval)
  accepts a lone `*` although it is not among the option's choices, and refuses
  it next to a name.
- **New resources** are on `["*"]` unless the order chose a selection. Resources
  that had no selection, or an empty one, were migrated to `["*"]`, since an
  empty selection used to leave their keys every model. An offering that lists
  an "All models" entry among its own choices should drop it; resources holding
  it have to be switched to every model by hand.
- **A key the agent reports** on its own (`report_created`) is stored as
  `["*"]`; when its resource allows fewer models, Waldur sends it an `update`
  with them at once.
- **A change** to the selection, by any path that saves the resource's options,
  sends an `update` for every key whose effective list it changes. Requesting
  and reporting a key lock the resource row, so a key created while the
  selection changes is either seen by the change or created with the new one.
  A paused key's `resume` carries the new list instead, and a deleted one needs
  none. A key that cannot take a command — one is in flight, or its last one
  failed — is marked `models_outdated`; once it settles `OK`, Waldur sends the
  `update`, unless a command carrying its settings (`create`, `update`,
  `resume`) went first. The hourly `send_outdated_api_key_models` task sends
  any settled key still marked.
- **Rollout.** A site agent that predates `effective_models` replays a stuck
  command with the key's own `allowed_models`, which is wider than what Waldur
  sent when the resource is narrowed. Upgrade agents before narrowing resources.
  Keys the upgrade finds applied wider than their resource now allows — until
  then a selection narrowed only the portal's dialogs, and a model the offering
  stopped listing was still sent — are marked
  `models_outdated` by a migration and sent their effective list by the hourly
  task. On Envoy those keys then err, within the hour: put such resources on
  every model before upgrading, by clearing their selection, which the
  migration then turns into `["*"]`.
  The migration rewrites resources, not pending orders: an option order placed
  before it with an empty `models` meant every model, and now means none. Check
  pending option orders of such offerings when upgrading.

**An offering's change is sent asynchronously.** Saving the offering only
schedules the `send_offering_api_key_models` task, which runs once the save
commits. It compares the offering's settings from before the save with the
offering as it is when the task runs, and goes through the offering's
resources one at a time, each locked in its own transaction, so the save
neither waits for the keys nor holds their rows locked. Because the task reads
the offering as it is by then, key management turned off before it runs sends
nothing, even for a change saved while it was on. A resource whose keys fail is
logged and its keys are marked `models_outdated`, so the hourly
`send_outdated_api_key_models` sweep sends them their models; the other
resources are still compared. The task is acknowledged only once it finishes,
so a worker restarted mid-run has it delivered again; running it twice repeats
work but sends nothing different.

### States

The FSM reuses the **resource state vocabulary** so the portal renders it with
the standard `StateIndicator` (`@/core/StateIndicator`) — no bespoke badge:

| State | Meaning | Indicator |
| --- | --- | --- |
| `Creating` | agent is generating + applying the initial key | spinner |
| `OK` | applied and live at the gateway | green |
| `Updating` | a rotate, pause, resume or update is in flight; `pending_action` says which | spinner |
| `Paused` | the gateway refuses the key; it keeps its value | — |
| `Deleting` | the agent is revoking the key | spinner |
| `Deleted` | revoked; the row stays for its usage, hidden from default listings | — |
| `Erred` | the agent could not apply the change | red |

```mermaid
stateDiagram-v2
    [*] --> Creating: provision / request
    Creating --> OK: report_created / set_key
    OK --> Updating: rotate / update / pause
    Paused --> Updating: resume
    Updating --> OK: set_key (rotate) / set_ok (resume, update)
    Updating --> Paused: set_paused
    OK --> Deleting: delete
    Paused --> Deleting: delete
    Deleting --> Deleted: set_deleted
    Creating --> Erred: set_erred
    Updating --> Erred: set_erred
    Deleting --> Erred: set_erred
    Erred --> Updating: retry rotate / update / pause / resume
    Erred --> Creating: retry create
    Erred --> Deleting: delete
    Creating --> Deleted: delete (no client_id yet)
    Erred --> Deleted: delete (no client_id yet)
    Erred --> OK: set_key / set_ok
    Erred --> Paused: set_paused
    Erred --> Deleted: set_deleted
    OK --> [*]: resource terminated (rows deleted)
```

Every acknowledgement names the commands it settles, and is refused otherwise:
`set_key` settles `create` and `rotate`, `set_ok` settles `resume` and `update`,
`set_paused` settles `pause`, `set_deleted` settles `delete`. So a late or
duplicated report can neither resurrect a paused or deleted key nor settle a
command it does not answer — a rotation report cannot un-pause a key.
`set_erred` is accepted from any transitional state but never from `OK`, `Paused`
or `Deleted`: a stale failure report must not flip a key that has since settled.

Erred is always recoverable, but only by the command that failed or by a
delete. `pending_action` stays set on an Erred key, and `POST /{uuid}/retry/`
sends that command again, with the limits and models the key has now; posting the
same command directly (a `pause` after a failed pause, a `PATCH` of limits or
models after a failed update) is a retry too. Any other command is refused with
`409`: a rotation standing in for a failed pause would leave the key `OK` and
live, and one standing in for a failed update would show limits and models the
backend never received. A requested key that erred before it had a `client_id`
never reached the backend, so it can only be requested again (`retry`) or
deleted. A key that erred before commands were recorded retries a rotation.

A requested key without a `client_id` — still `Creating`, or `Erred` on its
`create` — holds nothing at the backend, so deleting it publishes no command:
it is `Deleted` at once, even while its `create` is still pending. That is the
way out of a request whose command was lost. Should the agent still create the
key afterwards, its `set_key` is refused with `409`, and the agent withdraws the
key it minted from the backend, so nothing is left live that Waldur does not
track.

Once governance is switched off, a failed governed command (`pause`, `update`,
`delete`, `create`) cannot be retried; an ungoverned one (`rotate`, `resume`)
may then take its place, so the key is not stranded.

## Flows

```mermaid
sequenceDiagram
    participant M as Member portal
    participant W as Waldur
    participant Q as RabbitMQ
    participant A as Site agent
    participant B as Backend Secret

    Note over M,B: Create (2 keys by default)
    W->>Q: provision event
    Q->>A: event
    A->>A: generate key-1, key-2
    A->>B: write 2 Secret entries
    A->>W: POST report_created (per key)  -- state OK
    Note over M,B: Rotate one key
    M->>W: POST keys/{id}/rotate  -- Updating (rotate)
    W->>Q: command (key id, slim)
    Q->>A: command
    A->>A: generate new value
    A->>B: overwrite that client_id only
    A->>W: POST set_key (new value)  -- state OK
    Note over M,B: Request a key
    M->>W: POST keys/ {resource, user, spending_limits}  -- Creating (create)
    W->>Q: command (key id, spending_limits, limits, models)
    A->>B: write a new Secret entry
    A->>W: POST set_key (value, client_id)  -- state OK
    Note over M,B: Pause a key
    M->>W: POST keys/{id}/pause  -- Updating (pause)
    W->>Q: command
    A->>B: block that client_id
    A->>W: POST set_paused  -- state Paused
    Note over M,B: Reveal
    M->>W: POST keys/{id}/reveal (audited)
    W-->>M: {api_key}  (decrypted)
```

Rotation never touches the other keys, so a consumer authenticating with a
sibling key keeps working throughout — that is what makes it zero-downtime, and
why two keys are provisioned by default where keys are not managed one by one.
With `api_keys_per_resource` set to 1 there is no sibling key, so a rotation
interrupts consumers.

Commands (observable type `resource_api_key_rotation` — the name predates the
other commands and agents subscribe to it by name) carry a **slim** payload:
resource/key identifiers, `client_id`, and `action`, never key material.
`create`, `update` and `resume` also carry the key's
`spending_limits`, its `limits` (the month limits alone, `{component_type:
amount}`, the shape an agent that knows only monthly limits reads) and its
effective `allowed_models` ([the resource's selection](#resource-selection)), so
settings edited while a key was paused are applied when it resumes. `rotate`
carries them too under key management, so a rotated key keeps the settings
Waldur has for it. Without key management Waldur neither shows nor applies a
key's settings, so a `rotate` there carries none. Agents
from before `rotate` carried them ignore them and keep the backend's. The key only ever
travels agent → Waldur, in the `report_created` / `set_key` request body (TLS),
and is encrypted on receipt. When a resource is
terminated, its remaining key rows — deleted ones included — are deleted by the
termination callback.

### Limits {#limits}

A key's limit for a component is one amount per period:

```json
{"spending_limits": {"token_cost": {"day": 5, "month": 50}}}
```

- No period is offered where the offering turns `api_key_limits` off.
- `month` is available on every component of the offering, as key limits
  were monthly before they had periods, whatever the resource's plan charges
  for it: a LiteLLM cost cap is priced at 0, yet it is what a key's spend is
  capped on. With `api_key_daily_usage` on, the
  other periods are available where the component offers them to resources
  (`OfferingComponent.spending_limit_periods`, see
  [spending limits](spending-limits.md)); without it, only `total` is, where
  the component offers it: a total needs no usage per day.
- A key's limit may not exceed the resource's spending limit for the same
  period or any longer one — the lowest of them, when the resource has any:
  a key of a resource capped at 40 a month takes no day limit above 40. The
  provider's per-period `maximum` bounds only the resource's limits. A shorter
  period's limit may not exceed a longer one's.
- A limit is reached when usage is equal to it or above it. It must be above
  0, unlike a resource's: in the flat `limits` shape agents and older clients
  read, 0 means no limit. A key is stopped with a pause instead.
- An amount the key already holds is accepted again unchanged, even once its
  period is no longer offered or the resource's limit has dropped below it, so
  that editing one period never forces a change to another.
- Requesting or editing a key validates its limits again with the resource and
  the key locked, against what they hold then: an edit that sends back a held
  amount another edit has since lowered, or a cap lowered meanwhile, is
  refused with `400`.

**Usage.** The agent reports a key's usage with `report_usage`: its usage so far
in a month (`usages`), per day (`daily_usages`), or both. The month figure of a
component reported per day is the sum of its days. Month limits compare that
figure; day and week sum the days; quarter and year add the month figure to the
days of the earlier months in the period. A key reported only monthly therefore
enforces month limits, and counts no earlier month towards a quarter or a year.
A month figure never drops: a month total lower than the key holds for the
month leaves the higher one, and so does a day corrected downwards (below), so a
limit it reached does not reopen within the month.
A total adds the month figure to `usage_history`: when a report moves the key on
to a later month, the month it held is kept there, so a total counts every
month the key reported in, monthly or daily, after the daily rows are pruned.
A closed month still takes the usage the agent sends for it once the next month
has started — the minutes after its last report before midnight, or the days of
an outage over the month end: a month total with `billing_period` set to that
month, or days dated in it, raise its figure in `usage_history`, and never lower
it. As in the current month, a component with days in that month takes days
only. A late month total counts for a total alone — month limits read the
current month, and quarter and year read days — while late days also count
for the day, week, quarter and year they fall in. Either may pause the key at
once, when it brings a limit to its amount. The agent should therefore send one last report for a month
after it ends; without one, a total misses the usage after the month's last
report. Closed months are accepted as far back as daily usage is: from the
start of the current year, or of the previous month when that is earlier;
an older one is refused with `409`.
Keys from before totals start with the history their stored daily rows give:
the months before the one they hold, back to the start of the previous year at
most, and none for a key reported only monthly. A total is the key's own: a key
requested again starts from zero, and a rotated one keeps its usage.
An agent that switches to daily reporting mid-month must report every day of
the month so far, as for a resource's [daily usage](spending-limits.md): the
days replace the month total from then on, and a month total for that component
is refused for the rest of the month. The month figure never drops within a
month all the same: a month total reported before the first daily amounts stays
as a floor, so a limit it reached does not reopen before the days catch up, and
a day corrected downwards counts as reported until the month turns.

**Enforcement.** When a key is `OK`, has no command in flight and a report brings
its usage to a limit, Waldur issues a `pause` for that key alone, marks it
`paused_by_limit`, records in `limit_resumes_at` when every reached limit resets
(none, while a reached total holds it),
and audit-logs it as automatic, naming the limits ("Its usage reached the day
limit of token_cost."). The resource and its other keys keep serving. A key over a limit
while a command is in flight is checked again when the agent acknowledges that
command: if it settles `OK`, it is paused at once rather than serving until the
next report. A limit reached later while the key is paused moves `limit_resumes_at`.

A pause the agent reports as failed leaves the key `Erred` and still served at
the backend. The `retry_failed_api_key_limit_pauses` task, every five minutes,
issues that pause again, audited as automatic, for every such key that is
still over a limit, on an offering with key management and a resource that
is not terminating. It backs off while the pause keeps failing: the first
retry comes five minutes after the failure, and each one after waits twice as
long after the last failure — 10 minutes, 20, 40 — up to six hours. The key
counts its retries in `limit_pause_retries`, and a new automatic pause starts
the count again. A key under its limits again by then is left `Erred` for a
person to retry or delete. Any other `Erred` key is not paused automatically:
its failed command needs a person to retry it first.

Waldur resumes a key it paused for its limit, again audit-logged as automatic, as
soon as its usage is under every limit again:

- within five minutes of `limit_resumes_at`, by the
  `resume_api_keys_after_limit_reset` task, without a usage report;
- a usage report that brings it under every limit, such as the first of a new
  month;
- a limit raised above the usage, or removed — the `resume` carries the new limits;
- the hourly `resume_api_keys_under_limit` task, which checks every key paused
  for its limit, `limit_resumes_at` or not.

None of these resumes a key while its resource is paused or downscaled for
the resource's own spending limits (`usage_limit_restriction`): the
resource's usage is over its limit, so none of its keys may spend. The tasks
resume the key once the resource's restriction lifts.

A resume by hand clears the mark, but does not override the limit: if the key is
still over it, it is paused again once the agent acknowledges the resume. A key a person paused is never resumed automatically.

To keep a key that Waldur paused for its limit paused past the reset, a manager
pauses it: the pause becomes theirs. The key is already paused at the backend,
so nothing is sent to the agent; `paused_by_limit` and `limit_resumes_at` are
cleared and the change is audited ("It stays paused until someone resumes it.").
Pausing a key a person already paused is still refused (409). The same holds
when Waldur's pause failed and left the key `Erred`: a manager's pause is sent
again, but as theirs, so the key is not resumed at the reset. Retrying the
failed pause keeps it Waldur's.

**Daily usage rows.** A key's status reads only the daily rows its own limits
reach back to: from the start of the week for a day or week limit, of the
quarter or year for those. A key with month or total limits only, or none,
reads none. The daily `prune_api_key_daily_usage` task deletes the rows dated
before the previous year; a total reads `usage_history`, which is kept.

**Audit.** Requesting a key with limits, and every edit or command that changes
them, carries `old_spending_limits` and `new_spending_limits` in the event
context, as a resource's spending limits event does.

## API

All endpoints live under `/api/marketplace-resource-api-keys/`
(`ResourceApiKeyViewSet`); keys are addressed by their own UUID and filtered per
resource with `?resource_uuid=`, and further by `state`, `pending_action`,
`has_pending_action` (`false` for keys with no command in flight), `user_uuid`,
`offering_uuid`, `provider_uuid`, `customer_uuid` (the consuming organization),
`project_uuid`, `paused_by_limit` and `modified_before`. A listing leaves out
`Deleted` keys unless `?state=Deleted` asks for them. `?o=` orders by
`estimated_cost`, `created`, `issued_at` or `state` (prefix `-` to reverse);
the default is `created`.

`provider_uuid` (the service provider's organization) is not a plain field
filter: it lists the keys of that provider's offerings **as the provider
resource list shows their resources** (`filter_for_service_provider`) — to
staff, support, a global grant that sees all resources, and a role on the
provider organization, its service provider or the offering. A consumer of
those offerings with no provider role gets an empty list, and a provider who
also consumes other offerings gets none of those keys. It never reveals a
value: reveal stays consumer-side.

Each key carries the context a list across resources needs: `resource_name`,
`offering_uuid`, `offering_name`, `customer_uuid` and `customer_name` (the
consuming organization), `project_uuid` and `project_name`. It also carries
`resource_plan_uuid` and `resource_spending_limits`, so such a list can show a
key's usage against its limits as the resource's own *API keys* tab does: the
plan picks the components, and the resource's limits cap every key of it.

Consumer side. The actions marked *governance* need the offering's
`enable_api_key_provisioning`; without it they return 400.

- `GET /` and `GET /{uuid}/` — list/retrieve status (`client_id`, `description`, state,
  `pending_action`, `modified`, error message, assignee, limits, models as chosen
  and effective, usage — no secret). `spending_limit_status` lists each limit
  with `used`, `limit`, `resets_at` (`null` for a total) and `reached`, and
  `limits` the month limits alone. Visible to resource project/customer members and the provider
  organization.
- `POST /{uuid}/reveal/` — return the decrypted value (in the body, never the
  URL, with `Cache-Control: no-store`). A reveal is a `POST` because it is not a
  safe read: it writes an audit event and hands out a live secret. `GET` still
  works for one release and is marked deprecated in the schema. Restricted to **consumer-side** access.
  A key with an assignee is revealed **only to the assignee**, who needs no
  permission for it but must still be a member of the resource's project or its
  customer, and not a minimal-visibility viewer. Any other key is revealed to
  whoever holds `RESOURCE.REVEAL_API_KEY` through a role on the resource's
  project or its customer (see [Who reveals a key](#who-reveals-a-key)); a
  provider-org member, who can reach the write actions, holds no such role. Staff
  and support are held to the same rules: `is_staff` and a site-wide grant of
  the permission do not count, only a role on the project or its organization
  does, and a reveal while impersonating a user is refused with `403`. Signed in
  with the API token or a session, the request also needs a re-authentication
  grant (see [Revealing a key needs
  re-authentication](#revealing-a-key-needs-re-authentication)). A personal
  access token reveals a key only
  when it carries `RESOURCE.REVEAL_API_KEY` and is unbound or bound to the key's
  resource, project or organization (not its offering or service provider), and
  its user is then held to the rules above; any other token gets
  `403`, the assignee's own included. A token admitted needs no grant. An OIDC
  access token is admitted, without a grant: with `OIDC_ACCESS_TOKEN_ENABLED` it is what HomePort
  itself signs in with, and Waldur does not yet tell it from a token issued to
  another client of the identity provider. Only an `OK` key is revealed — a transitional
  or paused key's stored value may not match the gateway. **Audited** — each
  reveal emits the `marketplace_resource_api_key_revealed` event identifying
  the key. Staff and support still list every key and read its details,
  without the secret.
- `POST /{uuid}/rotate/` — the `rotate` command. Available on every backend,
  and to the key's assignee as well as to whoever holds
  `RESOURCE.MANAGE_CONSUMER_API_KEY`.
- `POST /{uuid}/resume/` — the `resume` command. Available on every backend
  too, so a key paused before the provider switched governance off can come
  back.
- `POST /{uuid}/retry/` — re-sends the command that left the key `Erred`
  (`pending_action`); governed unless that command is `rotate` or `resume`. The
  key's assignee can retry a failed `rotate`; a retry of any other command is
  refused to them with `403`.
- `POST /` *(governance)* — request a key: `{resource, description?, user?,
  spending_limits?, allowed_models?}`. Creates a `Creating` row and the `create` command; Waldur
  generates nothing. The assignee must be a member of the resource's project (an
  organization role alone is not enough) and must not already hold a key on the
  resource (see **One key per person** above), limits follow [Limits](#limits),
  and models must be among those the resource allows. `["*"]`, which stands for
  every model the resource allows, is always accepted, and a request without
  `allowed_models` creates a key with `[]`, no model
  ([model lists](#model-lists)).
- `PATCH /{uuid}/` *(governance)* — change `spending_limits`, `allowed_models`.
  `spending_limits` replaces every limit of the key, and a null amount clears its
  period. `limits`, the flat monthly shape (`{component_type: amount}`, zero
  meaning no limit), is still accepted in its place: it replaces the month limits
  and keeps the other periods. Its amounts are rounded up to the cent, where
  `spending_limits` refuses more than two decimal places; an amount the key
  already holds is kept as it is. A request that sends both is refused with 400.
  The change is the `update` command — or, on a
  paused key, is stored, audited as `marketplace_resource_api_key_updated` and
  sent with its `resume`. An edit that names `user`, `null` included, is refused
  with 400 on `user` on every offering, with or without key management: the key
  is left as it was, and nothing is published or audited (see **A key's assignee
  is fixed when the key is requested** above).
- `PATCH /{uuid}/` with `description` alone — on every offering, governed or
  not, and in every state but `Deleted`, a command in flight or a failed one
  included: the description is Waldur's own note, so it is saved at once
  without a command, and `state`, `pending_action` and `modified` stay as they
  were (`resource_api_keys.set_description`). Sent with `spending_limits` or
  `allowed_models`, it is saved in the same transaction as their `update`, and
  refused with it. Same permission as any edit; not audited, as it changes
  nothing at the backend.
- `POST /{uuid}/pause/` *(governance)* — the `pause` command.
- `DELETE /{uuid}/` *(governance)* — the `delete` command; `202`, since the key
  is gone only once the agent acknowledges. A requested key with no `client_id`
  yet is `Deleted` at once, with no command (see [States](#states)).
- `GET /usage_totals/?resource_uuid=` (or `offering_uuid=`, or `provider_uuid=`)
  — the reported key usage this month, summed per component, deleted keys
  included, and `estimated_cost`, the keys' estimated cost summed. One of the
  three is required, and the other list filters narrow the keys summed. The
  per-component sums only compare within one offering; `estimated_cost` adds
  up across offerings.

Every command is gated on `RESOURCE.MANAGE_CONSUMER_API_KEY` (project or customer
scope). `permissions.yaml` grants it to the organization owner, the project
manager and the project administrator: the two project roles differ on the
project's team and settings, not on its resources, and every key action is a
resource action. A project member manages no keys.
`rotate`, and a `retry` of a failed rotation, also admit the key's **assignee**
without that permission, under the conditions `reveal` holds them to: still a
member of the resource's project or its customer, and not a minimal-visibility
viewer. An assignee who no longer reaches the key at all — they left the
project and hold no role on its customer — gets `404`, since the key is not
listed for them; one who still lists it some other way (through the provider
organization, or as global support) gets `403`. Whether the caller is the
assignee, and which command a retry repeats, are checked with the key locked. An
unassigned key gives ordinary members nothing: it is rotated by a manager.

Three things stay closed to the assignee:

- Their rotation never stands in for another command that failed. Once
  governance is off a manager may rotate a key whose `pause` failed, but for
  the assignee that would undo a pause meant for them, so it is refused with
  `403`.
- They cannot rotate an `OK` key whose usage has reached any one of its
  limits, whatever its period — day, week, month, quarter, year or total (`409`). A
  usage report pauses only a settled key, so a rotation in flight would hold
  the limit pause off for the very person the limit is set for. A manager can
  still rotate it, and the key is paused once the agent acknowledges the
  rotation.
  This holds only where limits are enforced: not once governance is off, and
  not for a retry of a failed rotation, since an `Erred` key is not paused for
  its limit and the retry is what settles it.
- A [personal access token](personal-access-tokens.md) cannot act as the
  assignee: its scopes delegate role permissions, and being a key's assignee is
  not one, so a token limited to reading would otherwise be able to replace the
  key.

A rotation in flight also makes the key refuse a manager's `pause` or delete
until the agent acknowledges it. Each rotation is audited, and deleting the key
ends its assignee's rotations.

Every command is refused while the resource is terminating/terminated or while
the key already has an unacknowledged command, and emits an audit event naming
whoever issued it — a manager, the assignee, or Waldur itself for a limit pause
or resume:
`marketplace_resource_api_key_requested`, `_rotated`, `_paused`, `_resumed`,
`_updated` or `_deleted`. Those events read as requested ("Pause of API key … has
been requested by …"), since the agent has not carried the command out yet; an
agent's failure report emits `marketplace_resource_api_key_failed` naming the
command and the error.

Provider side (used by the site agent), gated on `RESOURCE.MANAGE_API_KEY` held
on any of the provider-side scopes the permission is granted at — the offering
itself (`OFFERING.MANAGER`, which is what a site agent runs as), the offering's
customer (`CUSTOMER.OWNER`), or that customer's `ServiceProvider`
(`CUSTOMER.MANAGER`). The list of keys is likewise visible to the provider
organization, but reading a value is not: `reveal` stays consumer-side only.

- `POST /report_created/` — the agent pushes a key it created on its own at
  provisioning; Waldur encrypts, stores, and the row lands `OK`. Idempotent per
  `(resource, client_id)`, but refused for a key that has since been paused or
  deleted or has another command in flight, and once the resource itself is
  terminating/terminated. **Not** for a requested key: that row has no
  `client_id` to match on, so `report_created` would add a second row and leave
  the requested one `Creating`. A requested key is reported with `set_key` on
  its own UUID.
- `POST /{uuid}/set_key/` — the agent pushes a created or rotated value; Waldur
  encrypts, stores, transitions to `OK`. Takes an optional `client_id` for
  backends whose public identifier rotates with the secret; a requested key must
  send the one it was given.
- `POST /{uuid}/set_ok/` — acknowledges `resume` or `update`.
- `POST /{uuid}/set_paused/` — acknowledges `pause`.
- `POST /{uuid}/set_deleted/` — acknowledges `delete`; the value is dropped, the
  row and usage kept.

- `POST /{uuid}/set_erred/` — the agent reports that a command failed → `Erred`,
  audited as `marketplace_resource_api_key_failed`.
- `POST /{uuid}/report_usage/` *(governance)* — `{usages?: {component_type:
  value}, billing_period?, daily_usages?: [{type, date, amount}]}`. `usages` is
  the key's usage so far in that month (any day of it; the current month when
  omitted). A report for the month the key holds is merged into
  `current_usages`, each component taking the higher of the figure it held and
  the one reported; one for a later month replaces it. One for an earlier month
  raises that month's figures in `usage_history` the same way, for a total
  limit, and leaves `current_usages` alone; a month before the start of the
  current year — or of the previous month, when that is earlier — is refused
  with `409`, and a future month with `400`. `daily_usages` are amounts per UTC date with at most
  two decimal places, as for a resource's daily usage (`usages` takes any
  number), so an agent must round sub-cent amounts to the cent before sending
  them. A date reported again replaces its amount, a future date or the same
  component and date twice is refused with `400`, and days of a month before
  the one the key holds count for the limits of the periods they fall in, not
  for its month figure. A report holds at most 1000 daily items, and a date
  before the start of the current year — or of the previous month, when that
  is earlier, so that the last days of December can still be sent in January —
  is refused with `400`: no limit reads it. Once a component has daily amounts in a month, a month
  total for it is refused with `400`. A report is accepted or refused whole: one
  bad daily item refuses the `usages` sent with it too. May trigger a limit
  pause, or the resume of a key paused for its limit. Accepted for a deleted
  key, so usage up to the deletion still counts.

The acknowledgements (`set_key`, `set_ok`, `set_paused`, `set_deleted`,
`set_erred`) are not gated on `enable_api_key_provisioning`: a command already in
flight still settles if the provider switches governance off.

**Reconciliation sweep contract.** A command is published once; if the agent
misses it, the key waits in its transitional state. An agent that re-drives keys
stuck in `Updating` (listing `state=Updating&modified_before=…`) must replay the
command named by `pending_action` with the key's `effective_models`, not assume
a rotation: `Updating` also covers `pause`, `resume` and `update`, and a
rotation replayed over a lost pause would install a new secret that `set_key`
then refuses. Keys stuck in `Creating` and
`Deleting` are found the same way; a replayed `create` that lands after the
original one is refused by `set_key` and withdrawn by the agent. A sweep written
before this change must be updated before an offering turns on
`enable_api_key_provisioning`.

### Who reveals a key {#who-reveals-a-key}

Reading a key's value is its own permission, `RESOURCE.REVEAL_API_KEY`, apart
from managing keys: a revealed key is a live credential that spends against the
resource. `permissions.yaml` grants it to the organization owner, the project
administrator and manager, the project member, the principal investigator and
the co-investigator. Organization support and organization reader, the project
collaborator and a custom role without it reveal no unassigned key, though they
still list the keys and read their details. A deployment withholds it from a
role with `drop_permissions: [RESOURCE.REVEAL_API_KEY]` in
`permissions-override.yaml`. That edits the named system role only: an
organization's clone of it (`PROJECT.<slug>.MEMBER`, …) keeps the copy it has,
and is edited on its own.

Before this permission, reveal needed any role on the project or organization. A data
migration grants the permission to the six system roles above and to their
organization clones (`CUSTOMER.<slug>.OWNER`, …), so nobody holding those loses
a key they could reveal. Roles in `custom-roles.yaml` get what that file lists.

The permission governs unassigned keys only. An assigned key is its assignee's,
and assigning it is the grant: a collaborator a manager requested a key for
reveals it without the permission. A personal access token reveals a key only
when it is issued with `RESOURCE.REVEAL_API_KEY` among its scopes and is
unbound or bound to the key's resource, project or organization. The migration adds the permission to no
token, so no existing token gains it.

A token bound to organizations, projects, offerings or resources lists only the
keys of resources its bindings reach, as it does resources themselves.

### Revealing a key needs re-authentication {#revealing-a-key-needs-re-authentication}

A key works outside Waldur, and the API token is what every sign-in returns, so
holding the token or a session proves nothing about who is asking. A reveal
made with either needs a re-authentication grant for the `reveal_api_key`
action in the `X-Reauthentication-Grant` header, as creating a personal access
token does (see [Re-authentication](personal-access-tokens.md#re-authentication)).
Without a valid one the request gets the `401` `reauthentication_required`
challenge and nothing is revealed. HomePort shows its "Confirm it's you"
dialog on the challenge and retries with the grant.

Unlike the grants for account changes, a `reveal_api_key` grant is not used up
by its first reveal. From that first use it reveals the user's keys, any of
them and nothing else, until `REAUTHENTICATION_REVEAL_REUSE_SECONDS` (default
600) have passed. The window is fixed: reusing the grant does not extend it.
So a user who reloads the inference playground, or reveals a second key, is
not asked again within ten minutes, and each reveal is still logged with the
grant's `reauthentication_grant_used` event. A grant for `reveal_initial_password`
never reveals a key, nor the other way round. Set the window to `0` to make
reveal grants single-use, so each reveal asks again.

| Caller | Grant needed |
| --- | --- |
| API token or session | Yes |
| Personal access token issued with `RESOURCE.REVEAL_API_KEY` | No: creating it needed one |
| OIDC access token (`OIDC_ACCESS_TOKEN_ENABLED`) | No: it cannot obtain one |
| Staff impersonating a user | Refused with `403`, with or without one |

A user who signs in only through an identity provider, and so has no password
or passkey to confirm with, reveals without a grant, and each such reveal is
recorded as `reauthentication_waived`. The rules are those of the token
actions (see
[Re-authentication](personal-access-tokens.md#re-authentication)):

- the account was registered through the provider and has no passkey;
- a password counts only while local sign-in (`LOCAL_SIGNIN`) is enabled, so
  with local sign-in disabled such a user is waived even if a password is set;
- an account that had a local credential and lost it is not waived, nor is a
  service account, which single sign-on may still sign someone in to.

The deprecated `GET` is guarded as `POST` is.

A reveal sent with no grant gets the challenge without a
`reauthentication_refused` event. HomePort sends a kept grant only once the
first request is challenged, so each reuse begins with such a request, and
recording it would fill the user's log with refusals that never happened. A
grant that is not valid for the reveal is recorded as refused, and so is a
reveal by a user with no method to confirm with who is not waived.

The S3 bucket browser signs its requests with the key's stored secret and asks
for no grant: it never returns the secret, but it uses it on the caller's
behalf.

### Upgrading from `RESOURCE.MANAGE_USERS`

Until it had its own permission, key management was gated on
`RESOURCE.MANAGE_USERS`, held by the organization owner alone. A data migration
gives the new permission to every role that held the old one, and adds it to
every personal access token scoped to the old one, so a custom role or an
existing token keeps managing keys. Roles listed in `custom-roles.yaml` are the
exception: `import_roles` replaces their whole permission set on every
deployment, so the migration's addition is dropped again. A deployment that
grants `RESOURCE.MANAGE_USERS` for this purpose, in `custom-roles.yaml` or
through `permissions-override.yaml`, has to grant
`RESOURCE.MANAGE_CONSUMER_API_KEY` there instead. Likewise, an override that
keeps key management from a role with `drop_permissions: [RESOURCE.MANAGE_USERS]`
has to drop `RESOURCE.MANAGE_CONSUMER_API_KEY` instead, or the role gains it.

## Encryption at rest {#encryption-at-rest}

This is one of several encrypted columns; see [Field encryption](field-encryption.md)
for the general feature (what is encrypted, key configuration, rotation, backups).

Keys are encrypted with Fernet via `waldur_core.core.encryption`
(`encrypt_value` / `decrypt_value` / `is_encrypted`), keyed by
`settings.FIELD_ENCRYPTION_KEY`. `FIELD_ENCRYPTION_KEY` is a separate setting
from `SECRET_KEY`: leaking Django settings must not, by itself, unlock encrypted
DB fields.

**Rotating the encryption key.** `FIELD_ENCRYPTION_KEY_FALLBACKS` (a
comma-separated list) holds previous keys so the app can be re-keyed without
downtime, using `MultiFernet`: encryption always uses the primary
`FIELD_ENCRYPTION_KEY`, but decryption is attempted against the primary *and*
every fallback. To rotate:

1. Generate a new Fernet key, set it as `FIELD_ENCRYPTION_KEY`, and move the
   previous key into `FIELD_ENCRYPTION_KEY_FALLBACKS`. Existing rows still
   decrypt (via the fallback); new writes use the new primary.
2. Run `waldur reencrypt_fields`, which rewrites every stored token under the new
   primary. Waiting for rows to be re-saved on their own does not work here: a key
   is only rewritten when it happens to be rotated, so there is no point at which
   you could tell the old key had become unnecessary.
3. Drop the old key from `FIELD_ENCRYPTION_KEY_FALLBACKS`.

`waldur reencrypt_fields --dry-run` reports the same counts without writing, and in
particular how many rows **no** configured key can decrypt. That is worth checking
on its own: such rows are invisible until someone calls `reveal` and gets a 409, and
the only fix is to restore the key that wrote them.

When no dedicated key is configured, the key is derived from `SECRET_KEY` (with
a startup warning). That derived key always remains an **implicit last-resort
decrypt fallback**, so a deployment that starts without a dedicated key can
introduce `FIELD_ENCRYPTION_KEY` later without losing the rows written before
the switch — no manual fallback entry or re-encrypt migration needed. (This
costs nothing at rest: an attacker holding `SECRET_KEY` and a dump can decrypt
those pre-switch rows regardless of the server's fallback list.)

| Threat | Protection |
| --- | --- |
| Database dump / backup theft | Values are opaque Fernet tokens |
| Casual `SELECT` / SQL-injection read | Ciphertext, not plaintext |
| Over-broad API serialization | Keys live off `ResourceSerializer`, behind gated endpoints |
| Application-server compromise | **Not** protected — the process can decrypt |

Defense-in-depth against at-rest exposure, not a secrets manager.

## Usage and billing

Billing stays **per resource**: a resource's usage is what the agent reports for
the resource, and rotating, adding, pausing or deleting a key does not change it.
A key limit never affects an invoice.

Per-key usage (`current_usages`, reported with `report_usage`) is a breakdown of
that total for one month — it is what limits are enforced against and what lets
usage be attributed to an assignee. Summed over all of a resource's keys, deleted
ones included, it should add up to the resource's usage in that month
(`usage_totals`), which is why deletion is soft. Only a key's latest month is
kept: the resource's own usage history stays in its component usages.

How each backend gets there is plugin-specific and documented with the plugin.
The Envoy AI Gateway tags requests with a per-key `x-client-id`; per-key numbers
depend on the usage shipper emitting them per `client_id`. croit-s3 meters the S3
user directly, so keys never enter usage at all — and it does not declare
`enable_api_key_provisioning`.

### Estimated cost {#estimated-cost}

Offerings meter different components — `token_cost` in USD, input and output
tokens, storage — so raw usage cannot rank keys of different offerings. A key's
`estimated_cost` can: the sum over its `current_usages` of the converted
quantity times the unit price of that component in the resource's plan
(`marketplace/api_key_cost.py`), the price and `convert_quantity` that
`billing_usage` uses for invoice items. It ignores discounts, credits and
carried-over usage, so it is not an invoice amount. A component the plan does
not price counts as 0 — a LiteLLM cost cap priced at 0 adds nothing.

It is stored on the key, so a list can sort on it, and recomputed whenever a
usage report writes `current_usages`; a plan price change therefore shows at
the key's next report, and keys that existed before the field read 0 until
then. The API reports it for the current month: a key whose last report is for
an earlier month reads 0, and sorts as 0, until usage for this month comes in.
On an offering that no longer has `enable_api_key_provisioning` the field is
null, like the key's usage, and the key sorts and totals as 0.

The estimate is only shown, so it never puts a usage report at stake. It is
written last, after the usage and any limit pause, and in a savepoint of its own:
a cost the field cannot hold, or a price that cannot be read, is logged, while
the report and the pause still go through. The key keeps the last estimate
stored if it is for the same month; a report that moved the key to a new month
stores 0 instead, so the last month's cost is never shown as this month's.
