# Matrix chat setup and operations

## Overview

Waldur integrates with the [Matrix](https://matrix.org/) open communication protocol as an Application Service (appservice). This enables:

- **Project chat rooms** — each project can have a dedicated Matrix room
- **Automatic member sync** — project members are invited to rooms based on their roles
- **Bot commands** — operational queries (resource status, orders, members) and support ticket drafts from within the chat
- **History export** — manual, scheduled, or on-deletion export of chat messages and media
- **Web chat sessions** — Waldur's chat drawer gets short-lived Matrix tokens that live only in the browser's memory
- **External clients** — optionally, users can sign in to Element or another Matrix client
- **Room lifecycle** — disable, reactivate, and reprovision rooms

Rooms, member sync, bot commands, exports and the chat drawer need a homeserver with the Application Service API, and short-lived drawer sessions also need refresh tokens. Locking the accounts of deactivated and deleted users, generated passwords, resetting a locked encryption identity and the refusal of homeserver-admin accounts also need the Synapse admin API (`/_synapse/admin`), with the bot as a homeserver admin; Synapse and Tuwunel have it. The Helm chart and docker-compose ship Tuwunel.

## Prerequisites

- A running Matrix homeserver with Application Service support
- Waldur reachable from the homeserver over HTTP/HTTPS
- A staff account in Waldur — the Setup appservice wizard, Diagnostics, and the **Settings** tab are staff-only
- The `project.show_matrix_chat` feature flag turned on (see [Feature Flag](#feature-flag)). It is off by default, and it hides the whole chat UI, the Matrix chat admin page included
- `MATRIX_ENABLED` switched on in the **Settings** tab. Setup does not switch it on, and its button stays disabled until it is on
- One `waldur matrix_bot` process running next to the Celery workers. It is the encrypted member of every room: without it there are no notifications, no command answers and no exports, and a room being disabled goes to `error`. Run exactly one; a second refuses to start

The Helm chart and docker-compose do all three for you, except the feature flag on docker-compose, whose Matrix add-on guide shows the command.

Waldur's calls to the homeserver carry the appservice token, which can act as any user, and the passwords and tokens Waldur sets or mints for users; the homeserver's calls to Waldur carry the `hs_token`. The Helm chart and docker-compose send both over plain HTTP inside the cluster or the Compose network, and Waldur's calls to the bundled LiveKit's room API too. Elsewhere, use HTTPS, or a network only Waldur and the homeserver share.

The Setup appservice wizard collects everything else it needs. If the homeserver URL, homeserver domain, or user registration secret (`MATRIX_HOMESERVER_URL`, `MATRIX_HOMESERVER_DOMAIN`, `MATRIX_USER_REGISTRATION_SECRET`) are still empty in Waldur's settings, the wizard shows a prerequisites step that prompts for them and persists them. You can also set them in the settings beforehand to skip that step.

## Before enabling in production

- **The homeserver domain is permanent.** The homeserver's `server_name`
  (`MATRIX_HOMESERVER_DOMAIN`; `matrixChat.homeserver.serverName` in
  waldur-helm, `WALDUR_DOMAIN` in waldur-docker-compose) is part of every
  Matrix user and room ID. Tuwunel stamps it into its database on the first
  start and refuses to start under another name:

  ```text
  Critical error starting server: Database belongs to old.example; configured server name is new.example. Cannot reuse.
  ```

  Changing it means a new, empty homeserver. Wiping the old one's data to get
  past the error discards every room and message.
- **Choose a supported login method.** `MATRIX_EXTERNAL_LOGIN_METHOD` decides
  how users reach their rooms from Element or another Matrix client. `none`
  and `oidc` are supported. `password` is for testing and for sites without an
  identity provider. See [External Clients](#external-clients) and
  [Single sign-on for Matrix clients](matrix-sso.md). With `oidc`, the
  drawer's encryption reset is untested once password login is off on the
  homeserver, as single sign-on recommends; see its
  [Homeserver configuration](matrix-sso.md#homeserver-configuration).
- **Backup, monitoring and capacity.** waldur-helm's `docs/matrix-chat.md` and
  the waldur-docker-compose Matrix add-on guide (`docs/matrix-chat-add-on.md`)
  cover them in their "Backup and restore", "Monitoring" and "Capacity"
  sections. Back up the homeserver and Waldur's database together, and keep
  `FIELD_ENCRYPTION_KEY` safe: without it no escrowed recovery key can be read
  (see [Locked identities](#locked-identities)), and no history export can be
  downloaded. A history export is not a backup; see
  [Backup and restore](#backup-and-restore).
- **Chat history is kept for the room's lifetime.** Waldur deletes no messages,
  and the operator holds the history for each project's organization. See
  [Chat history retention and ownership](#chat-history-retention-and-ownership).

## Appservice Setup

### Via the UI

The page lives at **Administration → Configuration → Matrix chat** and is split into a **Rooms** tab, and staff-only **Calls** and **Settings** tabs. Support users see only the Rooms tab; the Setup appservice and Diagnostics actions are staff-only. Setup is hidden while `MATRIX_TOKENS_MANAGED_BY` is set (see [Token rotation](#token-rotation)).

1. Navigate to **Administration → Configuration → Matrix chat**
2. Click **Setup appservice** to open the wizard
3. **Prerequisites step** (shown only when these are missing): enter the homeserver URL, homeserver domain, and user registration secret, and the public homeserver URL if browsers reach the homeserver at another address
4. **Main step**: optionally adjust the Waldur URL (defaults to the current browser origin; this is the base URL the homeserver uses to reach Waldur) and the bot localpart (default `waldur-bot`)
5. On the result step, copy the generated registration YAML
6. Save the YAML to a file on your homeserver (e.g., `/etc/matrix/waldur-appservice.yaml`)
7. Register the file in your homeserver configuration (e.g., `app_service_config_files` in Synapse, or the equivalent directive for your homeserver)
8. Restart the homeserver
9. Make the bot a homeserver admin; see [Making the bot a homeserver admin](#making-the-bot-a-homeserver-admin)

> **Warning:** If AS and HS tokens are already configured, the wizard warns that running setup again will generate new tokens and overwrite the existing ones. You will need to update your homeserver configuration with the new registration YAML.

### Registering on Tuwunel from the command line

On Tuwunel, Waldur registers its appservice through the homeserver's admin room; Tuwunel can also read registrations from its config file, which Waldur does not use. `waldur register_matrix_appservice` does steps 5–8 for you: it builds the registration from Waldur's settings, sends `!admin appservices register` to the admin room, and reads the admin bot's reply.

That message is the whole registration, both tokens included, sent as a plain message, and nothing removes it afterwards: the tokens stay in the admin room's history, and so in the homeserver's database and its backups. The `show-config` replies that re-runs read carry them too. A rotation stops the old ones from working, but does not end sessions already signed in with them; see [Token rotation](#token-rotation).

```bash
waldur register_matrix_appservice --url https://waldur.example.com
```

- It acts as a bootstrap admin, `@waldur-bootstrap`, with `MATRIX_BOOTSTRAP_PASSWORD` as its password. The first run creates it through the homeserver's shared-secret registration API, `/_synapse/admin/v1/register`, which Tuwunel serves too. That makes it an admin however many users the homeserver already has. The API is keyed with `MATRIX_USER_REGISTRATION_SECRET`, so the homeserver's `registration_shared_secret` must have the same value; waldur-helm and waldur-docker-compose set both. The call goes to `MATRIX_HOMESERVER_URL`, which therefore has to reach the homeserver's admin API, not only its client API. When `@waldur-bootstrap` already exists, the command signs in as it.
- To act as another admin, set `MATRIX_ADMIN_TOKEN` in the command's environment to that admin's access token. It takes precedence, and nobody is created. `--admin-token` still works, but an argument shows up in process listings.
- It signs the bootstrap admin out when it finishes, whether it succeeded or not, so no admin session outlives the run. A token from `MATRIX_ADMIN_TOKEN` is left signed in.
- It finds the admin room through its `#admins` alias. Pass `--admin-room` only when the alias does not resolve and the admin is in more than one room.
- Set `MATRIX_BOOTSTRAP_PASSWORD` in the command's environment and keep it. Later runs sign in with it. Without it no bootstrap admin is created, because nobody could sign in as it again, so registering needs `MATRIX_ADMIN_TOKEN`. An empty value counts as unset. With password login off on the homeserver, later runs need `MATRIX_ADMIN_TOKEN` too; see [Token rotation](#token-rotation).
- `MATRIX_BOOTSTRAP_PASSWORD` is a homeserver admin's permanent password. While password login is on, anyone who holds it can sign in as `@waldur-bootstrap` through the homeserver's public `/login` and administer the whole homeserver. Treat it like the `as_token` and the registration secret (see [Registration secret](#registration-secret)). Keep it only in the deployment's Secret or `secrets.env`, and out of command lines, shell history and logs. The command reads it from the environment only, and never stores it in Waldur's settings. Changing it in the deployment alone breaks later runs, because the homeserver still holds the old one: reset the bootstrap admin's password on the homeserver first.
- Turning password login off (`login_with_password = false` in `tuwunel.toml`) closes that door. It suits a homeserver where users sign in to Element with single sign-on (`MATRIX_EXTERNAL_LOGIN_METHOD = oidc`) or not at all (`none`). It does not suit `password`, where users sign in to Element with passwords Waldur generates for them. A first install works either way, because creating the bootstrap admin returns a session. Once it is off, a rotation, or a ping Waldur turns away, needs `MATRIX_ADMIN_TOKEN`, and so does anything an admin has to do in a client.
- If `@waldur-bootstrap` exists but is not a homeserver admin, for example because it was created some other way, the command fails with "is not in the admin room". Make it an admin from `#admins` with `!admin users make-user-admin @waldur-bootstrap:<your domain>`, or set `MATRIX_ADMIN_TOKEN`.
- It is safe to re-run. When the homeserver already accepts the appservice token, the command signs in without creating anyone, with `MATRIX_ADMIN_TOKEN` or as the bootstrap admin with `MATRIX_BOOTSTRAP_PASSWORD`. It reads the homeserver's copy of the registration with `!admin appservices show-config waldur` and replaces it when the URL, a token or a namespace differs. When it cannot sign in or read the copy, it leaves the registration alone, prints a warning and succeeds.
- When `waldur` is registered with other tokens, another URL or other namespaces, it unregisters that registration and registers Waldur's. Registering the same id again is not enough, because Tuwunel answers `Duplicate id` and keeps the old registration.
- When the homeserver accepts the `as_token` but Waldur turns away its ping with a 4xx, and the homeserver's copy already matches, registering it again cannot help. The command fails without changing anything: the URL does not lead to this Waldur, or Waldur checks another `hs_token`. When it cannot read the copy, it replaces the registration on the strength of the ping. A 5xx is Waldur or its ingress being down, which a new registration cannot fix, so that is only a warning.
- It unregisters only when the homeserver definitely rejects the token. When it gets no clear answer, such as a timeout or a 5xx from a proxy, it stops without changing anything.
- It succeeds only when the homeserver accepts Waldur's `as_token` afterwards, and after replacing a live registration, only when Waldur does not turn the next ping away. A failure after the old registration was removed says so: the homeserver delivers no events until a re-run registers the appservice again.
- It makes the bot a homeserver admin through the admin API (`PUT /_synapse/admin/v2/users/@waldur-bot:<your domain>` with `"admin": true`, sent with this run's admin token), unless that API already answers the bot. Waldur calls that API as its bot, and this command is the one place that holds an admin session. Re-runs check it too. When it cannot sign in, or the grant fails, it prints a warning with the command to run by hand and succeeds. The bot then sits in the admin room too. The `as_token` could act as any account of the homeserver, admins included, before that grant (see [Making the bot a homeserver admin](#making-the-bot-a-homeserver-admin)), so treat it as an admin credential and keep it as secret as `MATRIX_ADMIN_TOKEN`.
- It ends with a ping. A failed ping is a warning, because on a fresh install the API may still be starting.

Synapse loads appservices from its config file only, so use the YAML from the wizard there. `waldur generate_appservice_registration --url <Waldur URL>` prints the same YAML from the tokens already in Waldur's settings, without rotating them.

### Via the API

#### POST /api/admin/matrix-appservice/setup/

Generates fresh appservice tokens (rotating any existing ones) and returns registration YAML. It does not switch chat on: that is `MATRIX_ENABLED`. The status endpoint's `enabled` only means both tokens are set.

**Authentication:** Staff only (`is_staff = True`). Non-staff users receive `403 Forbidden`.

**Conflict:** Returns `409 Conflict` while `MATRIX_TOKENS_MANAGED_BY` is set. The
deployment writes its own tokens back on every deploy, so a rotation made here
would be reverted while the homeserver kept the old registration. See
[Token rotation](#token-rotation).

**Request body (all fields optional):**

| Field | Type | Description |
| --- | --- | --- |
| `url` | string | Waldur base URL reachable by the homeserver (e.g., `https://waldur.example.com`) |
| `sender_localpart` | string | Bot user localpart (default: `waldur-bot`) |
| `homeserver_url` | string | Homeserver URL. Persisted only when `MATRIX_HOMESERVER_URL` is still empty |
| `homeserver_domain` | string | Homeserver domain. Persisted only when `MATRIX_HOMESERVER_DOMAIN` is still empty |
| `user_registration_secret` | string | The homeserver's registration token (write-only). Persisted only when `MATRIX_USER_REGISTRATION_SECRET` is still empty |
| `homeserver_public_url` | string | Homeserver URL browsers use, when it differs from `homeserver_url`. Persisted only when `MATRIX_HOMESERVER_PUBLIC_URL` is still empty |

The last four fields back the wizard's prerequisites step. Each is written only while its setting is empty, so an existing configuration is never overwritten by them. A value that differs from a stored one (a trailing slash aside) is refused with `400` and `Already configured with a different value: <KEY>. Change it in the Settings tab first, then run Setup again.`, and no tokens are rotated. `user_registration_secret` is the exception: a different value is ignored, not refused, since the answer would tell a caller whether they guessed the stored secret. Change it in the Settings tab.

**Example request:**

```bash
curl -X POST https://waldur.example.com/api/admin/matrix-appservice/setup/ \
  -H "Authorization: Token YOUR_STAFF_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://waldur.example.com",
    "sender_localpart": "waldur-bot"
  }'
```

**Example response (200):**

```json
{
  "registration_yaml": "as_token: abc123...\nhs_token: def456...\nid: waldur\n...",
  "as_token": "abc123...",
  "hs_token": "def456...",
  "sender_localpart": "waldur-bot",
  "webhook_url": "https://waldur.example.com/_matrix/app/v1/transactions/{txnId}",
  "bot_provision_status": "ok"
}
```

#### GET /api/admin/matrix-appservice/status/

Returns the current appservice configuration state.

**Example response (200):**

```json
{
  "enabled": true,
  "as_token_configured": true,
  "hs_token_configured": true,
  "sender_localpart": "waldur-bot",
  "tokens_managed_by": "",
  "bot_user_id": "@waldur-bot:matrix.example.com",
  "webhook_path": "/_matrix/app/v1/transactions/{txnId}",
  "homeserver_url": "https://matrix.example.com",
  "homeserver_domain": "matrix.example.com",
  "transaction_count": 42
}
```

#### GET /api/admin/matrix/diagnostics/

Runs live connectivity checks against the configured Matrix homeserver. Staff and support users can call it, so monitoring can poll it with a support token; the Diagnostics action in the UI stays staff-only. The response holds no token or password, only fingerprints of the appservice tokens, and what it does on the homeserver acts for the caller alone.

Checks performed (the `checks` array in the response):

1. Homeserver URL configured (`homeserver_configured`)
2. Homeserver domain configured (`homeserver_domain_configured`)
3. Homeserver reachable (`homeserver_reachable`, via `/_matrix/client/versions`; also names the homeserver software and version, from `/_matrix/federation/v1/version` or, with federation off, Tuwunel's `/_tuwunel/server_version`)
4. Public homeserver URL configured (`public_homeserver_configured`: the URL browsers use, `MATRIX_HOMESERVER_PUBLIC_URL` or else `MATRIX_HOMESERVER_URL`)
5. Public homeserver reachable (`public_homeserver_reachable`, via `/_matrix/client/versions` from Waldur; only probed when the public URL differs from the internal one)
6. AS token configured (`as_token_configured`)
7. HS token configured (`hs_token_configured`)
8. Registration secret configured (`registration_secret_configured`)
9. Bot authentication (`bot_whoami`, via `/account/whoami`; also how many rooms the bot is in)
10. Appservice can act for users (`appservice_user_namespace`: `/account/whoami` as the caller's Matrix ID. It fails when the homeserver's appservice registration does not cover users, which breaks chat sessions and room joins; register the appservice again with Waldur's registration. When it fails, it also counts room members recorded as invited, not joined)
11. Chat drawer tokens expire (`web_token_lifetime`: signs the caller in on a test device, reads the access token's lifetime and signs the device out again; fails when it never expires or lives over an hour. It does not look at the refresh token's lifetime. Until the caller has opened the chat once it is skipped and counts as passed, so monitor it with an account that has)
12. Bot is a homeserver admin (`bot_homeserver_admin`; see [Making the bot a homeserver admin](#making-the-bot-a-homeserver-admin))
13. Homeserver can reach Waldur (`appservice_ping`): Waldur asks the homeserver to ping
    the appservice (MSC2659), and the homeserver calls `POST /_matrix/app/v1/ping` with
    the `hs_token`. The only check in this direction, so it is the one that fails for a
    wrong `hs_token` or an appservice URL the homeserver cannot reach. A timeout here
    usually means the homeserver is still trying to reach Waldur, so check that the
    appservice URL is reachable from the homeserver.
14. LiveKit configured (`livekit_configured`: a LiveKit focus in the homeserver's `/.well-known/matrix/client`; only calls need it)
15. Room statistics (`room_stats`: active, creating, errored counts)
16. User profile statistics (`user_stats`: provisioned count, plus the active users whose roles put them in an active project room but who have no Matrix profile, named up to ten. Provisioning refused or failed for those; the worker log says why, and [Existing Matrix accounts](#existing-matrix-accounts) says how to link one. Fails while any room member is unlinked)
17. Single sign-on reaches only its own accounts (`sso_id_collisions`: with `MATRIX_EXTERNAL_LOGIN_METHOD = oidc`, the provisioned Matrix IDs another identity provider subject could sign in to, counted and named up to ten: those whose localpart is not the user's lowercased ASCII username, whose user does not sign in to Waldur through `MATRIX_SSO_REGISTRATION_METHOD`, or whose user's username another user's differs from only in case. Fails while `MATRIX_SSO_REGISTRATION_METHOD` is blank. Passes with "Not using single sign-on" otherwise; see [Single sign-on for Matrix clients](matrix-sso.md))
18. Matrix bot running (`bot_running`: whether a `matrix_bot` process holds the bot's lease, plus how many messages wait for it to post them. Fails while none does)
19. History exports (`history_exports`: the exports that failed in the last 24 hours. A day covers the last nightly export run; a failed export is never retried, so without a window one failure would fail the check until retention deletes it. Fails while any did; their `error_message` is in [Listing exports](#listing-exports) with `state=failed`)
20. Appservice endpoint errors (`webhook_errors`: the calls to `/_matrix/app/v1/transactions` and `/_matrix/app/v1/ping` answered with a 4xx or a 5xx in the last hour. Fails on a 5xx only, which is Waldur failing. A 4xx is a call with a wrong token or a malformed body, or one over the `matrix_webhook` rate limit, which limits per address only the calls without the `hs_token`: the homeserver itself is never limited; anyone can send those calls, and a homeserver with the wrong `hs_token` also fails `appservice_ping`. A call refused before it reaches the endpoint, such as one whose `Host` is not in `ALLOWED_HOSTS`, is not counted. The counts are kept in the Django cache, so every API process adds to them; errors in several processes at the same moment can be undercounted, never to zero)

Three checks also carry `metrics`, their numbers as integers for monitoring: `appservice_ping` the round trip, `{"round_trip_ms": 12}`, when the ping succeeded; `history_exports` `{"failed": 1}`; `webhook_errors` `{"4xx": 2, "5xx": 0}`. Other checks have no `metrics`.

**Example response (200):**

```json
{
  "ok": true,
  "checks": [
    {"name": "homeserver_domain_configured", "label": "Homeserver domain configured", "ok": true, "detail": "matrix.example.com"},
    {"name": "homeserver_reachable", "label": "Homeserver reachable", "ok": true, "detail": "OK — Tuwunel 1.9.3, Matrix up to v1.19"},
    {"name": "bot_whoami", "label": "Bot authentication (whoami)", "ok": true, "detail": "OK — authenticated as @waldur-bot:matrix.example.com, in 3 room(s)"},
    {"name": "webhook_errors", "label": "Appservice endpoint errors", "ok": true, "detail": "Calls to the appservice endpoints in the last hour: 2 answered with 4xx, 0 answered with 5xx; see the API log", "metrics": {"4xx": 2, "5xx": 0}}
  ]
}
```

#### POST /api/admin/matrix/reprovision/

Resets all active rooms to `creating` state and re-queues them for provisioning on the homeserver. Also resets all user provisioning status. Use this when migrating to a new homeserver. Staff only.

Do not run it against the homeserver the rooms already live on. Old rooms are not
deleted, so each one stays behind with its history while Waldur replaces it with
an empty room.

Users keep their Matrix IDs: each one is provisioned again on the new homeserver
under the ID their profile already holds. The new homeserver therefore needs the
same `server_name` as the old one. Under another domain Waldur keeps acting for
the old IDs, and chat fails for every user. To move, point
`MATRIX_HOMESERVER_URL` at the new homeserver, register the appservice there,
make the bot a homeserver admin there (see
[Making the bot a homeserver admin](#making-the-bot-a-homeserver-admin);
on Tuwunel `register_matrix_appservice` does it), then reprovision.

Only active rooms are reprovisioned. Archived rooms keep the old homeserver's
room ID, and their history exports stay. Reactivating one after the move points
Waldur at a room the new homeserver does not have, so download its exports
before you change anything about it.

Reprovisioning takes over an account the new homeserver already has under a
user's ID, since the profile says the ID is theirs. With the bot an admin, it
refuses the homeserver's admins; it cannot tell a self-registered account, so
keep registration closed on the new homeserver until reprovisioning is done.

**Example response (202):**

```json
{
  "rooms_reprovisioned": 5,
  "users_reset": 42
}
```

#### From the command line

The same operation is available as a management command, for deployments where
opening a shell is easier than authenticating to the API as staff:

```bash
waldur reprovision_matrix_rooms --dry-run   # report the counts, change nothing
waldur reprovision_matrix_rooms             # prompts before writing
waldur reprovision_matrix_rooms -y          # no prompt, for scripts
```

It prompts by default because it discards every stored room id and room alias and
resets every user's provisioning state, and only a working homeserver can issue
replacements. With no
terminal attached, as in a Kubernetes Job or a cron run, it refuses and tells you
to pass `-y`. It refuses to run when Matrix chat is disabled or the homeserver is
unconfigured: the room-creation tasks it queues would have nothing to talk to,
leaving every room stuck in `creating`. `--dry-run` works either way, so the
counts can be checked before the new homeserver is switched on.

Room creation happens in the background, so the command returns before the
rooms exist. Watch the room states to confirm they leave `creating`.

### Creating project rooms

Anyone holding the `MATRIX_ROOM.CREATE` permission on a project or its
organization can create the project's room from its Chat tab. Organization
owners hold it by default. Staff can create any room from the Chat tab;
support can create one from the Matrix admin rooms page or through
`POST /api/matrix/rooms/`.
Disabling and deleting a room stay with staff.

To let project managers create rooms too, grant them the permission in
`permissions-override.yaml`:

```yaml
- role: PROJECT.MANAGER
  add_permissions:
    - MATRIX_ROOM.CREATE
```

The grant also lets them manage the room and download its history exports, see
[Room actions](#room-actions). Whoever may create a project's room is also an
admin in it (power level 50), so it makes project managers room admins as well.

If you replaced `CUSTOMER.OWNER` wholesale in `custom-roles.yaml`, add
`MATRIX_ROOM.CREATE` to that list yourself, or owners lose room creation.

The same permission on an organization also puts its holders in every room of
the organization's projects (see [Member Sync](#member-sync)). Taking it away
from organization owners therefore takes them out of those rooms as well, and
giving it to another organization role brings that role's holders in. Both
happen by themselves: three minutes after the role's permissions change, Waldur
syncs every active room the role has holders in, which also moves their power
level. The wait covers deployment, which loads the role files one after another
and so briefly takes away a permission that a later file gives back. Such a
role, for example the `PROJECT.MANAGER` override above, therefore has its rooms
synced once on every deployment, without changing anything in them. The room
list follows the new permissions at once. A grant on a single project only
changes the power level: project roles already put their holders in that
project's room.

To give every project a room without anyone asking for one:

- **New projects:** turn on `MATRIX_AUTO_CREATE_PROJECT_ROOMS` (off by default).
  It applies to every project created from then on, including projects
  created by loading a demo preset.
- **Existing projects:** run the backfill.

```bash
waldur provision_matrix_rooms --dry-run                 # list the projects, create nothing
waldur provision_matrix_rooms --customer <uuid>         # one organization only
waldur provision_matrix_rooms --limit 50                # at most 50 rooms this run
```

The backfill skips projects that already have a room, including an archived
one, so it is safe to re-run. Each room provisions a Matrix account for, and
invites, every member of its project and the holders of `MATRIX_ROOM.CREATE` on
its organization (the owners, by default; see [Member Sync](#member-sync)). `--limit` only caps how many rooms one
run queues; on a large deployment, wait for a batch to leave `creating` before
running the next.

### Room aliases

The registration claims an alias namespace of `#waldur-<project>:<your domain>`,
which is what the appservice needs in order to give each project room a readable
address. Without it the homeserver refuses every alias request with `M_EXCLUSIVE`,
room creation falls back to an alias-less room, and the "Open in Matrix client"
link never appears because it is only rendered when an alias exists.

The alias is requested only when a room is created. A room created without one
keeps working without it, and shows no "Open in Matrix client" link.
Reprovisioning does not add aliases: it is only for moving to a new homeserver.

### Token rotation

When the deployment seeds the tokens with `waldur init_matrix_settings`, the setup
endpoint answers `409` and the status endpoint reports
`"tokens_managed_by": "deployment"`. The deployment writes the tokens back on every
sync, so a rotation made here would be reverted at the next deploy. Rotate the
deployment's Matrix secret and redeploy instead. If the deployment no longer
manages Matrix, clear `MATRIX_TOKENS_MANAGED_BY` under
**Administration → Configuration → Matrix chat → Settings**.

Every call to the setup endpoint generates new AS and HS tokens, overwriting any
existing ones. Re-running setup therefore invalidates the previous registration
YAML: after each call you must update your homeserver configuration with the new
YAML and restart the homeserver.

Prerequisite fields are never overwritten, and a request that conflicts with a
stored one is refused; see [Via the API](#via-the-api).

On Tuwunel, run `waldur register_matrix_appservice` after changing the tokens instead.
It replaces the old registration, as described above, whether the `as_token`, the
`hs_token` or both changed. Transactions the homeserver sends during the few seconds
the registration is being replaced are not delivered to Waldur, which loses nothing:
the transaction endpoint only acknowledges them, and the bot reads its rooms,
commands included, through its own sync.

Rotating the appservice tokens does not end the bot's own session. The bot signs
in to its device with the appservice token and keeps the access token it gets,
encrypted in Waldur's database (`MatrixBotIdentity`). It asks for no refresh
token, so that access token never expires, and the bot goes on using it across
restarts and after a rotation, for as long as the homeserver accepts it.

Nor does a rotation end anyone else's session signed in with the old `as_token`.
The appservice can sign in as any local user, homeserver admins included, and
such a login that asks for no refresh token never expires. After a leak, also
sign out on the homeserver the devices nobody recognises.

Keep `MATRIX_BOOTSTRAP_PASSWORD` when you rotate the tokens, and do not regenerate it
along with them. Replacing the registration needs a homeserver admin, and the
command signs in as the bootstrap admin with that password. With a new password it
cannot sign in, and it cannot create the admin again, so the rotation would need
`MATRIX_ADMIN_TOKEN` instead. For a packaged deployment this means keeping the Secret
or `secrets.env` entry that holds the password, and the homeserver's data volume
that holds the admin.

With password login off on the homeserver (`login_with_password = false`, the
setting recommended with single sign-on), the bootstrap admin cannot sign in at
all. The first install still works, because creating the admin returns a session,
but rotations and other changes to the registration need `MATRIX_ADMIN_TOKEN`. The
command says so instead of blaming the password. Get a token from a
[temporary homeserver admin](#temporary-homeserver-admin).

#### Temporary homeserver admin

When a task needs a homeserver admin's access token and none is at hand, create
a temporary admin through the shared-secret registration API, use its token,
then have the admin deactivate itself. Run the commands where `waldur` runs, in
the deployment's own Waldur container if it has one. They read the homeserver
URL and the registration secret from Waldur's settings, and keep the admin's token in a
shell variable, handed on through the environment or standard input, so neither
secret appears on a command line or in shell history. `MATRIX_HOMESERVER_URL` has to reach the
homeserver's admin API, as it does for `register_matrix_appservice`.

Create the admin and keep its token in a shell variable. The snippet prints the
token after a `TOKEN ` marker, and `sed` keeps only that, whatever else
`waldur shell` and its logging print:

```bash
TOKEN=$(waldur shell -c '
import hashlib, hmac, secrets, httpx
from waldur_core.configuration import config
user, password = "temp-admin-" + secrets.token_hex(4), secrets.token_hex(32)
homeserver = httpx.Client(base_url=config.MATRIX_HOMESERVER_URL)
nonce = homeserver.get("/_synapse/admin/v1/register").raise_for_status().json()["nonce"]
mac = hmac.new(config.MATRIX_USER_REGISTRATION_SECRET.encode(),
               "\0".join([nonce, user, password, "admin"]).encode(), hashlib.sha1)
print("TOKEN " + homeserver.post("/_synapse/admin/v1/register", json={
    "nonce": nonce, "username": user, "password": password, "admin": True,
    "mac": mac.hexdigest()}).raise_for_status().json()["access_token"])
' | sed -n 's/^TOKEN //p')
```

Use it, for example to register the appservice:

```bash
MATRIX_ADMIN_TOKEN="$TOKEN" waldur register_matrix_appservice --url https://waldur.example.com
```

Then have the temporary admin deactivate itself in the admin room. That also
signs it out, and nobody can sign in to the account again, not even through
single sign-on. The command waits until the token stops working, and fails if it
does not, because until then a homeserver admin with a known token is left
behind:

```bash
printf '%s\n' "$TOKEN" | waldur shell -c '
import secrets, sys, time, httpx
from urllib.parse import quote
from waldur_core.configuration import config
homeserver = httpx.Client(base_url=config.MATRIX_HOMESERVER_URL, headers={
    "Authorization": "Bearer " + sys.stdin.readline().strip()})
me = homeserver.get("/_matrix/client/v3/account/whoami").raise_for_status().json()["user_id"]
try:
    alias = quote("#admins:" + me.split(":", 1)[1], safe="")
    room = homeserver.get("/_matrix/client/v3/directory/room/" + alias).raise_for_status().json()["room_id"]
    homeserver.put("/_matrix/client/v3/rooms/" + quote(room, safe="")
                   + "/send/m.room.message/" + secrets.token_hex(8),
                   json={"msgtype": "m.text", "body": "!admin users deactivate " + me}).raise_for_status()
except httpx.HTTPError as error:
    print("could not send the command:", error, file=sys.stderr)
for _ in range(20):
    time.sleep(0.5)
    # M_UNKNOWN_TOKEN or M_USER_DEACTIVATED
    if homeserver.get("/_matrix/client/v3/account/whoami").status_code == 401:
        print("deactivated", me)
        break
else:
    sys.exit(f"deactivation not confirmed; deactivate {me} from #admins by hand")
'
unset TOKEN
```

If the deployment keeps `MATRIX_ADMIN_TOKEN` for its setup runs, in a Secret for
example, remove it there too. Once the temporary admin is deactivated, the token
left behind still takes precedence over `MATRIX_BOOTSTRAP_PASSWORD`: every later
run warns that it could not compare the registration, and the next rotation
fails with "Could not identify the admin user".

### Seeding from the environment

waldur-helm and waldur-docker-compose configure Matrix by running
`waldur init_matrix_settings` on every deploy. The command reads each of these
settings from the environment variable of the same name, and leaves
those that are not in the environment alone:

- `MATRIX_ENABLED`, `MATRIX_AUTO_CREATE_PROJECT_ROOMS`
- `MATRIX_HOMESERVER_URL`, `MATRIX_HOMESERVER_PUBLIC_URL`, `MATRIX_HOMESERVER_DOMAIN`
- `MATRIX_APPSERVICE_AS_TOKEN`, `MATRIX_APPSERVICE_HS_TOKEN`,
  `MATRIX_APPSERVICE_SENDER_LOCALPART`
- `MATRIX_USER_REGISTRATION_SECRET`, `MATRIX_USER_ID_FORMAT`,
  `MATRIX_EXTERNAL_LOGIN_METHOD`, `MATRIX_SSO_REGISTRATION_METHOD`
- `MATRIX_HISTORY_EXPORT_ENABLED`, `MATRIX_EXPORT_MEDIA`,
  `MATRIX_HISTORY_EXPORT_RETENTION_DAYS`
- `MATRIX_LIVEKIT_KEY`, `MATRIX_LIVEKIT_SECRET`, `MATRIX_LIVEKIT_URL`,
  `MATRIX_LIVEKIT_PUBLIC_URL`

Any other `MATRIX_*` variable is ignored, including the homeserver credentials
the packagers' setup Jobs carry (`MATRIX_BOOTSTRAP_PASSWORD`, `MATRIX_ADMIN_TOKEN`),
so they never reach the database.

These variables are required. If any of them is unset or blank, the command fails
and writes nothing:

- `MATRIX_HOMESERVER_URL`
- `MATRIX_HOMESERVER_DOMAIN`
- `MATRIX_APPSERVICE_AS_TOKEN`
- `MATRIX_APPSERVICE_HS_TOKEN`
- `MATRIX_USER_REGISTRATION_SECRET`

Every value is checked before any is saved. A malformed URL, or a domain or bot
localpart the Setup wizard would refuse, fails the command and writes nothing.
Tokens and other secrets are never printed.

`MATRIX_ENABLED` is applied whenever the environment sets it. When it does not,
the command switches chat on at the first seeding, which is a run where neither
`MATRIX_TOKENS_MANAGED_BY` nor an appservice token is stored yet. It leaves the
flag alone after that, so an administrator who turns chat off (see
[Turning chat off](#turning-chat-off)) keeps it off across deploys, including
after clearing only `MATRIX_TOKENS_MANAGED_BY`. Clearing both
appservice tokens as well, as the refusal below asks, starts over: the next
deploy switches chat on again.

The command always sets `MATRIX_TOKENS_MANAGED_BY` to `deployment`, and the
environment cannot override it. While it is set, the setup endpoint answers `409`
(see [Token rotation](#token-rotation)). If the deployment stops seeding Matrix,
clear it under **Administration → Configuration → Matrix chat → Settings**.

If the Setup wizard already put other appservice tokens into Waldur's settings, the
command refuses and writes nothing, because the homeserver is registered with the
wizard's tokens. To hand the tokens to the deployment, clear
`MATRIX_APPSERVICE_AS_TOKEN` and `MATRIX_APPSERVICE_HS_TOKEN` there and deploy
again. The deploy then registers the appservice with the deployment's tokens.
Otherwise start from a fresh stack.

### Turning chat off

`MATRIX_ENABLED` switches chat off in Waldur, not on the homeserver. While it is
off:

- the chat UI is hidden from the next page load, except the Matrix chat admin
  page, where staff switch it back on;
- the chat endpoints (sessions, credentials, encryption, call tokens) answer
  `404`, and room actions answer `400`; the room list stays readable;
- Waldur applies no role changes to the rooms: project and organization roles
  granted or revoked, staff or support status lost, and roles gaining or losing
  `MATRIX_ROOM.CREATE` change nothing, and a deleted project's room is not
  disabled;
- notifications, command answers, daily exports and automatic room creation
  stop.

The homeserver and its rooms keep working, and so do Element and other clients,
and chat drawers that are already open until they next need a session. The bot
process stops syncing within 30 seconds and waits until chat is switched back
on; mentions sent meanwhile are never mailed. Deactivating, reactivating and
deleting users still end and restore Matrix access.

Nothing catches up when chat is switched back on, so a user whose role was
revoked meanwhile is still in the room and reads its new messages. After
switching chat on, sync every active room, and disable by hand the rooms of
projects deleted while it was off, which are still active:

```bash
waldur shell -c "from waldur_mastermind.matrix_chat import models, tasks; [tasks.sync_project_members_to_room.delay(str(room.uuid)) for room in models.MatrixRoom.objects.filter(state=models.RoomStates.ACTIVE)]"
```

On a large site, expect a burst of worker tasks and homeserver calls.

## Chat Rooms

### Creating a room

Holders of `MATRIX_ROOM.CREATE` on a project or its organization, and staff and support, create a chat room for a project; see [Creating project rooms](#creating-project-rooms). Each project can have at most one room.

**POST /api/matrix/rooms/**

| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `project` | UUID | Yes | Project UUID |

The room name is automatically set to the project name. Room creation is asynchronous — a Celery task creates the room on the homeserver and sets the state to `ACTIVE`. If creation fails, the state is set to `ERROR` with a message.

Rooms are created unfederated (`m.federate: false`): only accounts on this homeserver can join them, whatever its federation settings. The packaged homeservers ship with federation on, which does not open these rooms. Calls do not need it: Tuwunel answers the OpenID check Waldur makes for them with federation off too.

The room alias is automatically generated as `#waldur-<project UUID hex>:<homeserver domain>`, with the whole UUID.

A project that gets a new room, for example after a demo preset load or a restore from a backup, asks for the alias its earlier room still holds. When no Waldur room uses that earlier room any more, the new room takes the alias over: the earlier room keeps its history but can no longer be reached through the alias. When a Waldur room still uses it, including a room parked by a preset load, the new room is created without an alias.

### Room states

| State | Description |
| --- | --- |
| `creating` | Room creation task is in progress |
| `active` | Room is available for use |
| `disabling` | Room is being disabled (kicking members, exporting history) |
| `archived` | Room has been disabled and archived |
| `error` | Room creation or operation failed — see `error_message` for details |

State transitions:

- `creating` → `active` (on successful creation)
- any state → `error` (on failure)
- `active` / `error` → `disabling` (on disable action or project deletion)
- `disabling` → `archived` (after members kicked and history exported; see
  [Exports when a room is disabled](#exports-when-a-room-is-disabled))
- `archived` → `active` (on reactivate action)
- `error` → `creating` (on retry action); retry also re-queues a room stuck in `creating` or `disabling`, which keeps its state
- `active` → `creating` (on appservice reprovision)

### Listing rooms

**GET /api/matrix/rooms/**

Returns rooms accessible to the authenticated user based on their project and customer roles, and the rooms of other objects they are a member of (see [Rooms of other objects](#rooms-of-other-objects)). Staff and support users see all rooms.

**Query parameters:**

| Parameter | Type | Description |
| --- | --- | --- |
| `project_uuid` | UUID | Filter rooms by project |
| `state` | string | Filter by room state |
| `member` | boolean | When true, return only rooms the requesting user is a member of |

### Room actions

Permissions vary per action. Whoever may create a room keeps its members in sync and exports its
history; organization owners can by default, and support can for every room. That is as far as
either goes: retrying and re-enabling a room are staff's alone.

| Action | Required permission |
| --- | --- |
| `sync_members`, `export_history` | `MATRIX_ROOM.CREATE` on the project or its organization, or staff or support |
| `retry`, `reactivate` | Staff (`is_staff`) |
| `disable`, `DELETE` | Staff (`is_staff`) |
| `join`, `leave` | Staff or support (`is_staff_or_support`) |
| `open` | A current member of the room (`invited` or `joined`) |

**POST /api/matrix/rooms/{uuid}/sync_members/**

Triggers a member sync — invites all current project members to the room and sets power levels based on roles. Returns `202 Accepted`.

**POST /api/matrix/rooms/{uuid}/export_history/**

Triggers a manual history export. Returns `202 Accepted` with the export object.

**POST /api/matrix/rooms/{uuid}/retry/**

Re-queues provisioning for a room that is stuck. Accepts rooms in `error`, `creating`, or `disabling` state. For `disabling`, the disable task is re-queued with `delete_history=False`. Returns `202 Accepted`, or `409 Conflict` if the room is in another state.

A room in `error` is created again: Waldur makes a new, empty room on the homeserver and invites the members into it. For a room that went to `error` while being disabled, use `disable`, not `retry`: retry would replace the old room, members already removed and history intact, with a new one, and the old room would no longer be reachable through Waldur (see [Exports when a room is disabled](#exports-when-a-room-is-disabled)).

**POST /api/matrix/rooms/{uuid}/disable/**

Disables an active room, or a room in `error`, such as one whose earlier disable failed. The disable process kicks all members, optionally exports history, and archives the room.

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `delete_history` | boolean | `false` | Delete all history exports for this room |

Returns `202 Accepted`.

**POST /api/matrix/rooms/{uuid}/reactivate/**

Re-enables an archived room. Sets the room back to `active` state and triggers a member sync. Returns `202 Accepted`.

**POST /api/matrix/rooms/{uuid}/join/** and **POST /api/matrix/rooms/{uuid}/leave/**

Lets a staff or support user join or leave a room they are not a project member of (e.g. to moderate). On join, the user is added with a moderator power level (50). Returns `202 Accepted`.

**POST /api/matrix/rooms/{uuid}/open/**

Returns `{"room_id": ...}` to a member whose membership is `invited` or `joined`, and accepts a pending invite on the way; if accepting fails, the room ID is still returned and the invite stays pending. Everyone else who can see the room — staff, support, a customer owner who is not a project member — gets `403`: managing a room does not grant reading its conversation. Callers who cannot see the room get `404`, a room that is not active gets `409`, and with Matrix chat disabled the action answers `400`. The chat drawer calls this when it opens a room.

**DELETE /api/matrix/rooms/{uuid}/**

Deletes a room record. Only rooms in `error`, `creating`, or `archived` state can be deleted. Returns `204 No Content` or `409 Conflict`.

**GET /api/matrix/rooms/{uuid}/members/**

Lists room members with their user UUID, full name, Matrix user ID, power level, and membership state. Paginated.

## Member Sync

When a room is created or a manual sync is triggered:

1. Everyone with an active project role is enumerated, plus everyone whose customer role may create the customer's chat rooms (`MATRIX_ROOM.CREATE`, held by customer owners by default). Other customer roles, such as organization support and reader, are left out
2. Each user is provisioned on the homeserver if needed (via `MatrixUserProfile`). A user whose Matrix ID already belongs to an account Waldur did not create is skipped; see [Existing Matrix accounts](#existing-matrix-accounts)
3. Display names are set to the user's full name
4. Users are invited to the room, and the invite is accepted on their behalf
5. Power levels are set based on roles:
   - Project admin, or anyone who may create the project's room (`MATRIX_ROOM.CREATE` on the project or its organization, held by organization owners by default): power level 50, shown as Admin in the chat
   - Regular member: power level 0
   - The bot account: power level 100

   A level the user's roles no longer give is lowered again. Staff and support who joined with the Join action keep power level 50 whatever their roles.

Member records are stored in `MatrixRoomMember` with membership states: `invited`, `joined`, `left`, `banned`.

The same rule decides who else sees a room. A user sees a project's room in the room list, and reaches its members, media and history exports or answers to bot commands, only if a role would put them in it in step 1; each action may ask for more on top. Organization support and readers therefore do not see the rooms of the organization's projects. Staff and support users list every room.

Joins and leaves act as the user through the appservice token with `?user_id=`. They never log in as the user, so they create no Matrix device or access token.

### Rooms of other objects

A room belongs to one object, its scope, and most are a project's. Another Waldur app can give its own kind of object a room, such as a review panel's meeting. Who belongs in such a room is that app's rule, not a role on the object: the app registers it from its `AppConfig.ready()` in `waldur_mastermind.matrix_chat.scopes`, together with each member's power level and, optionally, the role a member added later is announced with. Projects are registered the same way, with the rule above.

Member sync works the same for these rooms: it invites and joins whoever the rule names now and is active, and kicks anyone else, except staff and support who joined with Join. The app asks for a sync whenever its rule's answer changes (`tasks.resync_scope_rooms`), and creates the room with `room_provisioning.ensure_room`. Role changes on the object itself do not sync such a room.

`ensure_room` refuses with `MatrixChatDisabled` while chat is switched off (`MATRIX_ENABLED`), which the app turns into a 400, as the room API does. A room whose creation never finished, in error before it got a homeserver room or still creating after ten minutes, is queued for creation again by the next `ensure_room`.

A reactivated user's rooms are synced again: the rooms they were in, and, when the app registers `scope_ids_for_user`, the rooms its rule put them in while they were deactivated.

Apps get the room's end for free: deleting a registered object closes its room the way deleting a project does. The members are told and removed, the history is exported first when history export is on, and the room is archived. While chat is switched off nothing can be done on the homeserver, so the room is left as it is with a warning in the log; disable it once chat is back.

Such a room is listed only to its current members, invited or joined. A kind of object with no API of its own is listed with a `null` `scope` URL. Bot commands answer only in project rooms. A room of an object no app registered, such as an organization room created before rooms had registered scopes, is never synced. Access checks still go by the earlier rule for it: whoever holds an active role on the object belongs in it, as a member.

### Existing Matrix accounts

Waldur only provisions Matrix accounts it creates. The appservice can act as any
account in its namespace, so taking over an existing one would sign the user in
as its owner. When a user without a Matrix profile derives an ID that already
has an account on the homeserver, such as a self-registered account or one made
by hand, provisioning refuses it: their chat answers "Chat is unavailable right
now", member sync skips them, and the API or worker log says the ID "already belongs to
an account this Waldur did not create". Diagnostics lists the room members left
without a profile in its "User profiles" row.

If the account belongs to the user, link it:

```bash
waldur link_matrix_account <username> @<localpart>:<homeserver domain>
```

After a database reset, or a restore of an older dump, against the same
homeserver, every user provisioned since has an account but no profile. Link
them in one go:

```bash
waldur link_matrix_account --all
```

`--all` links each user without a profile to the existing account with their
derived ID. It skips users with no account, homeserver admins, IDs another user
already holds, and IDs that several users without a profile derive, since
nothing tells whose that account is. It names each skipped user; link the owner
by hand. Run it only when every such account belongs to this Waldur's users.
Back up the homeserver together with Waldur's database, so a restore brings
both back to the same point.

Different users can derive the same ID: under `email_local` (`alice@a.org` and
`alice@b.org`), and when usernames differ only in case or in ASCII characters
Matrix does not allow, which become `_` (`a@b` and `a_b`). The first one provisioned
gets the account. The second gets no chat, and the log names the user who holds
it; linking cannot help, since an ID is linked to one user only. A user deleted
and recreated under the same username finds their old account, which outlives
the deletion, and needs `link_matrix_account`. Once the bot is a homeserver
admin, the deletion has also locked that account and replaced its password, so
after linking either deactivate and reactivate the user, or unlock the account
on the homeserver and run a member sync of their rooms (see
[Automatic member management](#automatic-member-management)).

No Waldur user may hold a homeserver admin's account, since its sessions could
run admin commands. The homeserver admins are the accounts you administer it
with, plus the bot once you make it one. Waldur can only tell who they are once
the bot is a homeserver admin itself: on Tuwunel, send
`!admin users make-user-admin @waldur-bot:<homeserver domain>` in `#admins`.
That also lets the appservice token use the admin API as the bot; it could
already act as the homeserver's admins (see
[Making the bot a homeserver admin](#making-the-bot-a-homeserver-admin)). From then on Waldur
refuses web chat sessions, reprovisioning and links for any user whose account
is an admin, sets no password on such an account and does not lock it. Until
then nothing is refused, and `link_matrix_account` warns that it could not
check.

### Automatic member management

The integration automatically responds to role changes:

- **Role granted** — a project role invites the user to the project's room and posts a notification; a customer role that passes the member sync rule above invites the user to every active room of the customer's projects, without a notification
- **Project role revoked** — a notification is posted, and the user is kicked from the room unless a remaining role still puts them in it (see [Member Sync](#member-sync))
- **Customer role revoked** — the user is kicked, without a notification, from each active room of the customer's projects that they are in and no remaining role puts them in
- **Staff or support status lost** — staff and support keep a room they joined with the Join action only while they are active staff or support; afterwards they are kicked from it, unless a role puts them in it
- **Role permissions changed** — when a role gains or loses `MATRIX_ROOM.CREATE`, through the role API or the role files loaded at deployment (`permissions.yaml`, `custom-roles.yaml`, `permissions-override.yaml`), every active room of the projects and organizations where the role has holders is synced three minutes later (see [Member Sync](#member-sync))
- **Project deleted** — the room is disabled (members kicked, history exported, room archived)
- **Order state changed** — notifications are posted when orders are approved, completed, rejected, canceled, or errored
- **User deactivated or deleted** — a background task signs out every Matrix device of the user, Element included, removes them from all their rooms, and then locks their Matrix account. A locked account refuses its tokens and every new sign-in, by password or single sign-on, so the user cannot return through an external client while the IdP still accepts them. An open chat drawer then asks Waldur for a new session, gets none, and the user is returned to the login page. This runs even while chat is switched off (`MATRIX_ENABLED`), because open drawers renew their tokens with the homeserver directly. A user reactivated before the task runs keeps access. Reactivation unlocks the account and then invites the user back to every room a role puts them in, and syncs the rooms of other objects they were in. A deleted user's account stays locked, and its password is replaced with one nobody knows. Locking needs the bot to be a homeserver admin (see [Making the bot a homeserver admin](#making-the-bot-a-homeserver-admin)). Until it is, the account stays usable: the user can still sign in to an external client but finds no rooms there, and with `oidc` has to be disabled at the IdP as well. Making the bot an admin later does not lock the accounts of users who were deactivated earlier

Losing roles, or staff or support status, only takes the user out of Waldur's rooms. Their Matrix account and its sessions stay, and so do their direct messages and rooms Waldur does not manage, and they can still start web chat sessions. Deactivate the user to end their Matrix access.

Kicks that fail are retried for several minutes, and each retry checks again whether the user still has access. A member whose kick never succeeds stays recorded as a member. Member sync's own kicks are not retried; the next sync tries again. A sign-out that fails is retried the same way while the account could not be locked. Once it is locked, the devices left signed in are refused like any other, but work again if the user is reactivated.

Only a reactivation unlocks an account, and it unlocks it whoever locked it. If its unlock fails for longer than the retries last, or the admin API is not usable then, the account stays locked: the user's chat answers "Your chat account is locked; ask your administrator." until staff deactivates and reactivates the user, or an admin unlocks the account on the homeserver (`PUT /_synapse/admin/v2/users/<Matrix ID>` with `{"locked": false}`) and then runs a member sync of the user's rooms, which only a reactivation starts by itself. A new user who gets the Matrix ID of a deleted one is refused before that, like anyone whose ID has an account Waldur did not create for them (see [Existing Matrix accounts](#existing-matrix-accounts)). Linked deliberately, it is still the deleted user's account, with their direct messages and other rooms, and it stays locked until staff or an admin does one of those two.

## Chat history retention and ownership

Waldur does not delete chat history. Messages and media stay on the homeserver
for as long as the room exists there. Rooms are created with their history
visible to members who join later (`history_visibility: shared`), and the bot
writes the room's earlier keys into a new member's key backup, so they read the
history the bot holds (see [History for new members](#history-for-new-members)).
Nothing from before the bot was in the room is covered.

Disabling a room keeps its history too. Whether it comes from the `disable`
action or from deleting the project, it posts a notice, removes every member,
ends a running call, has the bot export the history when
`MATRIX_HISTORY_EXPORT_ENABLED` is on (unless `delete_history` is set), and
archives the room only once that export is done; otherwise the room goes to
`error` (see [Exports when a room is disabled](#exports-when-a-room-is-disabled)).
The room and its messages stay on the homeserver, and `reactivate` brings the
members back to the same history. Deleting the room in Waldur removes Waldur's
record of it and its exports, not the room on the homeserver, which then stays
there unmanaged.

[History exports](#history-exports) are made by the bot and are unencrypted once
downloaded. At rest they are encrypted under a key of their own, which is kept
encrypted under `FIELD_ENCRYPTION_KEY`; losing that key makes them unreadable.
How long they are kept is described under [Retention](#retention).

The history of a project's room belongs to the organization the project belongs
to. The operator who runs Waldur and the homeserver holds it for that
organization, backups included. The homeserver holds the messages only as
ciphertext, but Waldur's database holds the users' recovery keys and the room
keys the bot has received, so the operator can decrypt them.

Where rules require deleting history, Waldur offers:

- deleting exports: retention, `disable` with `delete_history`, or deleting the
  room, which deletes its exports with their files;
- removing people: disabling a room removes its members, and deactivating or
  deleting a user removes them from their rooms and locks their Matrix account
  (see [Automatic member management](#automatic-member-management)). Their
  messages stay in the rooms, and so do the room keys: the bot's crypto store
  and members' key backups keep them. Deleting a Waldur user also
  deletes their Matrix profile, and with it the recovery key Waldur held for
  them.

Purging messages on the homeserver, old ones or a whole room's, is not built.
Doing it with the homeserver's own admin tools is outside Waldur.

## History Exports

### Export triggers

| Type | Trigger |
| --- | --- |
| `manual` | Someone who manages the room clicks "Export history" on it |
| `periodic` | Celery beat task runs for all active rooms (when `MATRIX_HISTORY_EXPORT_ENABLED` is on) |
| `on_deletion` | Automatic export before archiving a room |

### Export process

Rooms are end-to-end encrypted, and the Matrix bot process (`waldur matrix_bot`) is the one member
Waldur runs that holds their keys, so the bot makes every export. An export in `pending` is a request it takes
in turn: exports of rooms being disabled first, then manual ones, then the daily ones, the oldest
first within each.

The bot runs up to three exports side by side, so rooms disabled together are each exported within
the time disabling one waits. Rooms being disabled may take every slot; manual and daily exports
take one slot at most between them, one at a time, and one gives way, between two pages or two
attachments, when a room being disabled finds every slot taken: it goes back to `pending` and starts
over afterwards.

Messages are read and decrypted in parallel; attachments and saves are done one at a time, rooms
being disabled first. Time an export spends waiting for another's attachment or save does not
count toward its 10 minutes, though it does toward the 15 minutes disabling a room waits. An export
keeps little in memory whatever the size of its room, about 4 MiB: it writes the messages, as it
reads them, to working files encrypted under a key that exists only in the bot's memory, so nothing
decrypted reaches the disk either. What takes memory is an attachment in flight (up to 50 MB, twice) and a
save, which reads the stored files whole, and only one export at a time does either. That keeps the
bot within the Helm chart's default 600Mi limit with three exports running.

A room has at most one unfinished export of each type: asking for a manual export while one is
pending or running returns that one (with `200` rather than `202`), and the daily run skips a room
whose previous daily export the bot has not made yet. A room may have 10 manual exports in 24 hours;
beyond that the request is refused with `429`.

1. The bot pages through the room's history and decrypts each message with the room keys in its
   crypto store.
2. If `MATRIX_EXPORT_MEDIA` is enabled, it downloads each attachment, checks the SHA-256 its message
   records, decrypts it with the key the message carries, and packs it into a ZIP archive.
3. Output: a JSON file with the messages and metadata, and the media ZIP if any media was exported.

Besides its `event_id`, `sender`, `timestamp`, `type` and content, each message in the JSON carries:

- `encrypted` — whether the event was sent encrypted (stored by the homeserver as
  `m.room.encrypted`, including one since redacted). In an encrypted room, an event sent in clear
  comes from the homeserver or from a client that ignores the room's encryption: don't trust its
  sender.
- `verified`, `device_id`, `sender_key` — on every decrypted event: the device that sent it, and
  whether that device is one its sender's cross-signing identity vouches for, as the chat drawer
  shows it. The homeserver can put any sender on an event, but can't encrypt it with that sender's
  keys, so treat `"verified": false` like the drawer's warning: the message may not be from who it
  names. Keys the bot received from a backup or another device are never `verified`. Two limits:
  - it trusts the cross-signing identity the homeserver publishes for the sender **now**. A
    homeserver that replaced a user's identity with one of its own, and signed a device of its own
    with it, would have that device's messages exported as `verified`;
  - it is judged when the export is made, not when the message was sent: a device signed or
    unsigned since then is judged as it is now.

  `sender_identity` below checks the identity against what Waldur holds instead.
- `sender_identity` — on every decrypted event, how far Waldur itself can vouch for the sender's
  cross-signing identity, which `verified` takes from the homeserver. `escrowed`, `pinned` and `bot`
  hold only when the message came from a device that identity signs (its keys as the room key's
  Olm session vouches for them); a message from any other device is `changed`:
  - `escrowed`: the recovery key Waldur holds for the user unlocks the master key the homeserver
    publishes, so the homeserver cannot have replaced it;
  - `pinned`: Waldur holds no recovery key for the user, or none it can still decrypt, and the
    master key is the one the bot pinned when it first saw it (see
    [History for new members](#history-for-new-members));
  - `changed`: neither. The user reset their identity, or the homeserver replaced it; read
    `verified` on such messages with care. Devices are looked up as they are at export time, so a
    message from a device the user has since signed out or deleted is `changed` too, as is one
    whose room key reached the bot forwarded or from a backup: `changed` is a reason to look, not
    by itself a sign of an attack;
  - `bot`: the bot's own messages;
  - `unknown`: not a Waldur user, no master key published or pinned yet, or the check failed.
  It is judged when the export is made, like `verified`. Its limit: `escrowed` proves the master
  key is one the escrowed recovery key unlocks, not that it is the latest. A homeserver that keeps
  an older copy of the user's secret storage could serve an identity the user has since reset away
  from, as long as it is still stored under the same recovery key.
- `relation` — what a message relates to: `rel_type` and `event_id` for an edit (`m.replace`) or a
  thread, `in_reply_to` for a reply. An edit is exported as its own message; `relation` tells it
  apart from a new one.
- `media_encrypted: true` on encrypted media. The key that decrypts it is never written to the
  export.

Some entries say why something is missing instead of leaving it out:

- `"type": "m.room.encrypted", "undecryptable": true` — a message no room key the bot holds
  decrypts, with its `session_id` and `device_id`. Its sender's client never shared the key with the
  bot, or the bot's crypto store was reset.
- `"replay": true` — an encrypted event that reuses the message index of another event under the
  same room key: a copy of another message, not a new one. Its content is not exported.
- `"bad_event": true` — an event whose content, once decrypted if it was encrypted, is not a valid
  event of its type. Only its ID, sender, time and type are exported.
- `"media_error"` on a message whose attachment is not in the ZIP: `download failed`,
  `could not be decrypted` (the file does not match the hash its message records, or the message's
  key is malformed), `too large to export` (over 50 MB), or `export size limit reached` (the export's
  media passed 200 MB).

One export may run for 10 minutes, not counting waits for other exports' attachments and saves; a
manual or daily export ends after 30 minutes however long it waited. Past either, it fails. While no bot runs, exports stay `pending`
and are made once it starts. An export the bot was in the middle of when it stopped is put back to
`pending` on a normal stop, and fails if the bot crashed.

**Exports depend on the bot's crypto store.** It lives in Waldur's database (schema `matrix_bot`),
unlocked by a key stored encrypted under `FIELD_ENCRYPTION_KEY`, and holds every room key the bot
has received since it joined each room. Never reset or delete it, and restore it only together with
the rest of Waldur's database: a bot with a new store reads nothing that was sent before, and every
older message is exported as undecryptable.

### Export states

| State | Description |
| --- | --- |
| `pending` | Export has been requested and waits for the Matrix bot |
| `exporting` | The bot is reading and decrypting the room's history |
| `completed` | Export finished successfully |
| `failed` | Export failed — see `error_message` |

### Exports when a room is disabled

A room is archived only once its history has been exported (when `MATRIX_HISTORY_EXPORT_ENABLED` is
on and `delete_history` is not set). The disable task waits up to 15 minutes for the bot's export.
A room's export starts at once unless three other rooms are being disabled at the same time, and
then waits only for one of their exports to end. If the bot is not
running, the export fails, or it does not finish in time, the room goes to `error`
with the reason in `error_message` and is not archived; its members have already been removed.
Disable it again to finish, and do not use Retry, which would make a new, empty room in its place
(see [Room actions](#room-actions)). The task uses the export it already requested instead of asking for
another one, waiting for it if it is still pending or running, and archiving at once if the bot
has made it meanwhile. Only a failed export is requested again. Archiving clears the error. A room
reactivated and later disabled again gets a new export.

### Who can download exports

An export is the room's whole history, media included, **decrypted**: messages that are end-to-end
encrypted in the room are plain text once downloaded. An export therefore goes to whoever manages
the room and no further.

At rest, export files are encrypted. Each export gets a random 256-bit key; its message file and
media archive are encrypted under it with AES-256-GCM in 64 KiB chunks, each chunk bound to its
position and to which file it belongs, so a file altered, cut short or reassembled in storage is
refused. The export's key is kept in its row encrypted under `FIELD_ENCRYPTION_KEY` (see
`docs/field-encryption.md`):

- **Losing `FIELD_ENCRYPTION_KEY` makes every export unreadable**, as it does the escrowed recovery
  keys. Back it up with the database.
- **Rotating it** works as for every encrypted field: promote the new key, keep the old one in
  `FIELD_ENCRYPTION_KEY_FALLBACKS`, run `waldur reencrypt_fields`, then retire the old key. Only the
  per-export keys are rewritten; the files are not.
- The download endpoint below decrypts on the fly. It checks every chunk of the file before it sends
  the first, and answers `409` if the file cannot be decrypted (altered in storage, or written
  under a key no longer configured), or `404` if the file is gone from storage. A file changed in
  storage while it is being sent aborts the download at the first chunk that no longer checks out:
  nothing after it is sent, and the connection is dropped rather than ended as if complete. Downloads are limited to 120 an hour per user, and
  sent with `Cache-Control: no-store`. The generic media
  endpoint serves only the ciphertext.

Listing exports and downloading their files is open to the same people who can trigger an export:

- those holding `MATRIX_ROOM.CREATE` on the project or its organization, by default organization
  owners;
- staff and support.

Everyone else, room members included, sees none in the list and gets `404` on an export or its
files: they read the room itself. Access follows the
role, so it ends when the role does, and it stays with the same people after the room is archived.

A personal access token reaches only the exports within its bindings. It also has to carry
`MATRIX_ROOM.CREATE`, or for staff and support the staff or support scope, as it does to trigger
an export.

### Retention

A daily task deletes exports older than `MATRIX_HISTORY_EXPORT_RETENTION_DAYS` (default 90), files
included. The newest completed export of each room is kept whatever its age, so the final export of
an archived room survives. An export still pending or running after that long has stalled, and is
deleted with the rest.

Exports keep messages that were later redacted in the room; retention is what removes them from older
exports. Set it to `0` or less to keep exports forever. Deleting an export, by retention, `disable`
with `delete_history`, or with its room, also deletes its files.

There is no action to delete a single export. Besides retention, exports are deleted only when
staff disable a room with `delete_history` or delete the room.

### Listing exports

**GET /api/matrix/exports/**

Returns the exports the user can download (see above).

**Query parameters:**

| Parameter | Type | Description |
| --- | --- | --- |
| `room_uuid` | UUID | Filter exports by room |
| `state` | string | Filter by export state |
| `export_type` | string | Filter by type: `manual`, `periodic`, `on_deletion` |

## Web Chat Sessions

**POST /api/matrix/session/**

Starts a Matrix session for Waldur's chat drawer. Waldur signs the user in through the appservice on a new device, `WALDUR_WEB_` followed by 12 hexadecimal characters and named "<site name> web chat", asking for a refresh token. It returns the tokens without storing them:

| Field | Description |
| --- | --- |
| `homeserver_url` | Public homeserver URL (`MATRIX_HOMESERVER_PUBLIC_URL`, falling back to `MATRIX_HOMESERVER_URL`) |
| `matrix_user_id` | The user's Matrix ID |
| `device_id` | The session's device |
| `access_token` | Expires after the homeserver's `access_token_ttl` |
| `refresh_token` | Renews the access token through Matrix `/refresh`; idle-expires after `refresh_token_ttl`. `null` if the homeserver issues no refresh tokens, and then the access token does not expire |
| `expires_in_ms` | Lifetime of `access_token`; `null` without refresh tokens |
| `recovery_key` | The user's encryption recovery key (see [Encryption keys](#encryption-keys)); `null` until encryption is set up. Only ever returned to its owner |

| Status | When |
| --- | --- |
| `200` | Session started |
| `403` | The account was deactivated while the session was being started; the new device is signed out again |
| `404` | Matrix chat is disabled |
| `429` | The per-user `matrix_session` rate limit (default 120/hour) is exhausted |
| `503` | "Your chat account is locked; ask your administrator." when the user's Matrix account is locked (see [Automatic member management](#automatic-member-management)), otherwise the homeserver failed or Matrix is misconfigured; the details are logged, not returned |

The drawer keeps both tokens in memory only. It renews the access token through Matrix `/refresh`, and asks Waldur for a new session when a refresh is rejected or when the homeserver signs its device out, for example from Element's session list or through the device cleanup described below. Waldur is therefore consulted when the drawer connects, when a refresh is rejected and when the device is signed out, not while refreshes succeed: switching chat off or signing out of Waldur in another tab does not cut an open drawer, which keeps working until it next needs a new session. Whether the user may still chat is decided then: a deactivated, deleted or signed-out user gets no new session and is returned to the login page. The drawer shows that the chat session has ended when chat was switched off, or when the new session is signed out again within a minute. A rate-limited connect asks the user to try again later.

Signing out of Waldur in the same tab signs the drawer's device out, as a best effort. An open drawer has no maximum lifetime: while its tab stays open it keeps refreshing, so neither the cleanup below nor the expiry of the user's Waldur token ends it. It ends when its device is signed out, which deactivating or deleting the user does, or when the tab next finds the user signed out of Waldur.

Every session has its own device. Tuwunel keeps one refresh token per device, so two browser tabs sharing a device would invalidate each other's refresh token. A session starts on every page load for a room member, because the drawer connects in the background for unread counts, so each load is one device and one call against the rate limit. After each new session Waldur signs out the user's web devices not seen for 24 hours, a window fixed in Waldur that matches the `refresh_token_ttl` the Helm chart and docker-compose set. Beyond the 10 most recently seen devices it signs out the rest, except devices seen in the last ten minutes: those belong to open tabs. It never signs out the session that triggered the cleanup. A daily job at 03:45 UTC applies the same rules to every user who may still have a web device, so the devices of users who do not come back are signed out too.

The homeserver sets the lifetimes. The Helm chart and docker-compose configure Tuwunel with `access_token_ttl = 300` (5 minutes) and `refresh_token_ttl = 86400` (24 hours, idle); another homeserver needs its own equivalent settings. Tuwunel's own defaults are `access_token_ttl = 604800` (a week) and `refresh_token_ttl = 0`, a refresh token that never expires, so on a Tuwunel you configure yourself only Waldur's cleanup bounds an idle drawer's device. Tuwunel also treats a refresh token presented a second time as stolen and signs its device out, after a 15-second grace for a client that lost the response (`refresh_token_reuse_revoke`, `refresh_token_reuse_grace`; neither packaging changes them). A copied refresh token that gets used therefore ends the original session too.

Logins without a refresh token, such as Element with a password, keep non-expiring tokens and are unaffected. Waldur's cleanup signs out only its own `WALDUR_WEB_` devices, never the sessions of Element or another client, by password or single sign-on. Those end when the user signs them out, when Waldur deactivates or deletes the user, or, for a client that asked for a refresh token, after `refresh_token_ttl` without use.

## Encryption keys

Chat is end-to-end encrypted. Each user's encryption identity (cross-signing keys,
key backup and the device that receives messages while no drawer is open) is
unlocked by a **recovery key** that Waldur holds for them: the homeserver only ever
stores encrypted keys, and the recovery key that unlocks them is held by your
Waldur deployment. It is stored encrypted under `FIELD_ENCRYPTION_KEY` (see
`docs/field-encryption.md`) and returned only to the user: in their own web chat
session, and on request in the external client dialog (see
[Showing the recovery key](#showing-the-recovery-key)).

What is encrypted is the content of messages and files: text, edits, replies,
attachments and voice messages. Room names and topics, who is in a room, when
messages were sent, which event replies to, edits or reacts to which, and the
emoji of reactions stay in plaintext on the homeserver, as Matrix needs them to
route and order events.

**Calls** in encrypted rooms, which all of Waldur's rooms are, are end-to-end
encrypted too; see [Call encryption](#call-encryption).

The drawer sets encryption up on a user's first session. Only one browser may do
so at a time, and Waldur must hold the recovery key before any key is uploaded:

**POST /api/matrix/crypto/lease/** with `{"kind": "bootstrap"}` grants a lease
for ten minutes. **POST /api/matrix/crypto/escrow/** with `{"lease": ...,
"recovery_key": ...}` stores the key, from the lease holder only; the lease is
kept while the drawer uploads the keys that go with it. **POST
/api/matrix/crypto/lease/release/** with `{"lease": ...}` ends it when the setup
is done or has failed.

These endpoints, and the recovery key in the session response, accept only the
ways the web UI authenticates: the user's Waldur API token or a session.
Personal access tokens, OIDC access tokens and requests made while staff
impersonate a user are refused (`403`), and the session response carries
`recovery_key: null` for them. That does not keep the key
from staff: while impersonating, they can fetch the user's own API token, which
the endpoints accept. Operators are trusted with the keys anyway (Waldur escrows
them); binding key access to an interactive sign-in is planned. The user's API
token itself is not limited to the web UI (it can be copied into scripts), so
treat it as giving access to the user's chat encryption too. Escrowing a key and starting a reset are recorded in
the user's event log.

| Status | When |
| --- | --- |
| `200` / `204` | Lease granted / key stored |
| `400` | The recovery key is not a valid Matrix recovery key |
| `403` | Not the user's own sign-in: a personal access token, an OIDC access token, or a request made while impersonating the user |
| `404` | Matrix chat is disabled |
| `409` | `state` says why: `set_up` (already done), `locked` (the homeserver has an identity Waldur holds no key for), `in_progress` (another window holds the lease; see `Retry-After`), `no_lease` (the lease expired or another window took over), `not_locked` (a reset or import was asked for but isn't needed), `wrong_key` (an imported key does not unlock the user's secret storage) |
| `429` | The per-user `matrix_crypto` rate limit (default 30/hour) is exhausted |
| `503` | The homeserver could not be asked, or the bot is not a homeserver admin |

### Locked identities

Tuwunel accepts a user's first cross-signing keys without a password but refuses
to replace them unless the user answers a password prompt, which Waldur's users
can't. An identity is **locked** when the homeserver has cross-signing keys for
the user and the key Waldur holds is missing or no longer opens their secret
storage. That happens when:

- the Waldur database is restored to a point before the user's first setup while
  the homeserver keeps newer data, or Waldur's profiles are relinked with
  `link_matrix_account`;
- the user set encryption up in another client with a key Waldur never saw, or
  reset it there.

A lost `FIELD_ENCRYPTION_KEY`, or `SECRET_KEY` rotated while it is unset, leads
here as well. Nothing stored under the old key can be read: chat sessions fail
until the appservice tokens are set again (a packaged deployment seeds them on
its next deploy), and the bot refuses to start. The escrowed recovery keys are
still in the database but read back as their ciphertext, which Waldur treats as
no key: the session returns no `recovery_key`, so the drawer reports the
identity locked and offers the import and the reset below,
[Showing the recovery key](#showing-the-recovery-key) returns `null`, and the
bot treats the user as one whose key Waldur does not hold (see
[History for new members](#history-for-new-members)). Keep the key with your
backups: put back in `FIELD_ENCRYPTION_KEY_FALLBACKS`, next to the current one,
it makes the escrowed key of every user who has not reset meanwhile readable
again.

In the last case the user holds a recovery key that works, so the drawer asks
for it first. A lease with `{"kind": "import"}` lets the drawer escrow a key the
user enters: Waldur grants it only for a locked identity, and the escrow takes
the key only if it opens the user's secret storage and decrypts the private
cross-signing master key stored there to the master key the homeserver
publishes for the user (`409 wrong_key` otherwise). The escrow also ends the
lease, as an import uploads nothing. The drawer checks the key itself before
asking for the lease, then signs its session in with it. No password is involved
and nothing is replaced on the homeserver; from the next session on, the drawer
unlocks with the escrowed key as usual. The event log records the escrow as a
key from another client.

A user who has no working key resets instead. A lease with `{"kind": "reset"}`
recovers it. Waldur checks that the identity is
really locked, sets a temporary Matrix password through the admin API (the bot
must be a homeserver admin), and returns it once so the drawer can answer the
password prompt. The password is replaced with a discarded random one as soon as
the new recovery key is escrowed, or when the lease runs out, and a sweep every
ten minutes replaces any left behind. A reset replaces
the user's identity and deletes their old key backups (the bot then writes the
history it holds into the new one, see
[History for new members](#history-for-new-members)), and in password mode it
also replaces any Matrix password the user generated for an external client.

Back up the homeserver and the Waldur database **together**, and keep
`FIELD_ENCRYPTION_KEY` safe: without it, no escrowed recovery key can be read
(see [Backup and restore](#backup-and-restore)).

### Showing the recovery key

Element and other Matrix clients need the recovery key to unlock the user's
secret storage and key backup, and so their history. The external client dialog
shows it, hidden until the user reveals or copies it:

**POST /api/matrix/credentials/recovery-key/** returns `{"recovery_key": ...}`.
Waldur first checks the escrowed key against the user's secret storage on the
homeserver, and returns `null` when it holds none or one that no longer opens
it, for example after the user reset encryption in Element. The drawer then asks
the user for their new key on its next session (see
[Locked identities](#locked-identities)). It is a `POST` because every key shown
is recorded in the user's event log (`matrix_recovery_key_viewed`), without the
key; the response is sent with `Cache-Control: no-store`. As with the other
encryption endpoints, only the user's own sign-in gets the key, with the same
caveat about staff (see [Encryption keys](#encryption-keys)).

| Status | When |
| --- | --- |
| `200` | `recovery_key` is the key, or `null` |
| `403` | A personal access token, an OIDC access token, or a request made while impersonating the user. Answered before the rate limit, so refusals do not use it up |
| `404` | Matrix chat is disabled |
| `429` | The per-user `matrix_recovery_key` rate limit (default 30/hour) is exhausted |
| `503` | The homeserver could not be asked |

### History for new members

A member added to an encrypted room holds no keys for what was said before they
joined. The bot does, so it writes the room's keys into the member's key backup,
and the member's clients restore them from there. The drawer shows messages
read this way like any other, without a marker; how Element shows them has not
been checked. The bot fills a member's backup:

- when Waldur adds them to a room: a role, member sync, a staff Join, or opening
  a room they were invited to;
- when the drawer finishes setting encryption up or resetting it (a reset deletes
  the old backups, so the bot writes everything it holds into the new one);
- when it finds that the member's backup changed, for example after a reset in
  another client. A pass compares every member's backup every six hours,
  spread over the bot's rounds a batch at a time.

Staff and support who join a room with the Join button get its whole earlier
history, like any other new member, for as long as their Join counts (they are
still staff or support).

Only keys the bot holds are written: those of messages sent while it was in the
room and the members' devices shared keys with it. The bot never replaces a key
the backup already holds. History of rooms the bot isn't in is not covered.

Whoever holds the private key of a backup reads what the bot writes into it, so
the bot writes only into a backup it can tie to the member:

- **If Waldur holds the member's recovery key, the backup must match it.** The
  recovery key opens their secret storage, which holds the backup's private key,
  and the backup is used only if that key belongs to it. There is no fallback. A
  homeserver can't forge the match, because secret storage is encrypted and
  authenticated under the recovery key. It can hide the secret, and then the bot
  writes nothing. What this still trusts is Waldur's own database, which holds
  the recovery key anyway.
- **If Waldur holds no recovery key for the member** (they set encryption up in
  another client, or the key Waldur holds can no longer be decrypted, see
  [Locked identities](#locked-identities)), the backup must be signed by the
  member's master cross-signing key, or by a device that key vouches for. The
  bot pins that master key the first time it sees it, and refuses a different
  one until a recovery key is escrowed with Waldur, which clears the pin. Ending
  a setup that escrowed nothing (cancelled or failed) leaves the pin as it is.
  What this still trusts is the homeserver at the moment of first sight (for a
  key that can no longer be decrypted, the first fill after the loss): a
  homeserver already compromised then can have its own key pinned.

Only sessions sent by a device of a past or present room member, or by the bot,
are written: the bot accepts a room key for any room from any device, and a
stranger's key must not be passed off as the room's history. A backup refused as
untrusted is not checked again until it changes, or until the member sets up,
resets or hands over a key through Waldur.

Membership is checked again right before the keys are written, both in Waldur and
on the homeserver, so a member removed in the meantime gets nothing. A fill that
can't be written yet, because the join hasn't reached the homeserver or the
homeserver failed, is retried with backoff for about seven hours.

## Backup and restore

Chat comes back from a backup only if all of these are in it, taken at the same
moment:

| What | Holds |
| --- | --- |
| The homeserver's data (on Tuwunel, its database directory, media included) | Rooms, messages, accounts, devices, the keys users upload (cross-signing, key backups) and the appservice registration |
| Waldur's database | Rooms and Matrix profiles, the Matrix settings (tokens and secrets included), users' escrowed recovery keys and the master keys the bot pinned, the bot's identity (`MatrixBotIdentity`: its crypto store's key, its cross-signing seeds and its access token), the bot's crypto store and read position (schema `matrix_bot`), the outbox of messages the bot has yet to post, and history exports: each export's key (`data_key`) and, with Waldur's default storage, its encrypted files |
| `FIELD_ENCRYPTION_KEY`, or `SECRET_KEY` while it is unset, and `FIELD_ENCRYPTION_KEY_FALLBACKS` while a rotation is in progress | The key to the recovery keys, the bot's crypto-store key, cross-signing seeds and access token, every export's key, and the secret settings (`MATRIX_APPSERVICE_AS_TOKEN`, `MATRIX_APPSERVICE_HS_TOKEN`, `MATRIX_USER_REGISTRATION_SECRET`, `MATRIX_LIVEKIT_SECRET`). With a wrong key, secret settings read as an unguessable value, so the appservice stops working, and the bot refuses to start; see `docs/field-encryption.md` |
| The appservice tokens, the registration secret, the LiveKit API key and secret, and the bootstrap admin's password, wherever the deployment keeps them | What the deployment seeds into Waldur's settings and registers with. Lost, it generates new ones, and replacing the homeserver's registration then takes a homeserver admin's token |

The homeserver and Waldur's database each hold half of the same accounts, rooms
and keys, so a restore that brings them back from different moments leaves each
pointing at things the other does not have. Stop the bot, and the homeserver,
while the copies are taken: the bot's keys and read position in the database then
match the homeserver's. The
[Helm](https://docs.waldur.com/latest/admin-guide/deployment/helm/docs/matrix-chat/#backup-and-restore)
and
[Docker Compose](https://docs.waldur.com/latest/admin-guide/deployment/docker-compose/matrix-chat-add-on/#backup-and-restore)
guides show how to take the backup and restore it, and how to run the `waldur`
commands below there.

**A history export is not a backup.** Nothing imports an export back into a
homeserver.

### Restoring only the homeserver

Restored alone, for example after losing only its volume or to roll back a
Tuwunel upgrade, the homeserver is older than Waldur's database. Messages, rooms,
accounts and devices created after the backup are gone, and:

- **Revocations since the backup are undone.** The kicks, account locks, device
  sign-outs and password replacements Waldur made since then roll back with the
  homeserver. Users deactivated, deleted or removed from rooms since the backup
  are unlocked, back in their rooms and signed in on their old devices again,
  and other members' clients share new room keys with those devices. Calls stay
  refused, since Waldur checks its own records for those. The repair below does
  not undo this: member sync skips members Waldur already records as gone, and a
  deleted user's profile, which held their Matrix ID, went with them. Re-apply
  the revocations; see
  [Re-applying revocations after a restore](#re-applying-revocations-after-a-restore).
- **The bot skips events.** It stores how far it has read as a position in the
  homeserver's event count. A restored homeserver counts from an earlier point,
  and a bot still at the later position skips the events that arrive until the
  count catches up. Delete the position before the bot starts again:

  ```bash
  waldur shell -c "from django.db import connection; connection.cursor().execute('DELETE FROM matrix_bot.synctokens')"
  ```

  The bot then reads the homeserver afresh. As on its first start, it does not
  answer the commands it finds in that first read.
- **For a while, a new chat session may not reach the bot.** The restored
  homeserver still hands out the one-time keys the bot used up after the backup,
  one for each chat session that sent a message then, and the bot cannot read
  what a session given such a key sends. Once they are all claimed, it works
  again.
- **Users and rooms created after the backup are missing.** A user provisioned
  after it has a Matrix profile and no account, and their chat answers "Chat is
  unavailable right now". A room created after it is active in Waldur and does
  not exist on the homeserver. Diagnostics reports neither: its user and room
  counts come from Waldur's database. This repairs both. Set `BACKUP_TAKEN_AT`
  to when the restored backup was taken, in UTC. The profiles provisioned since
  then are marked unprovisioned, so the member sync creates their accounts
  again. Earlier profiles are left alone: provisioning checks an account against
  the single sign-on rules again, and would refuse accounts kept from before
  the switch to `oidc`. The snippet then recreates the rooms the bot is not in
  under their old aliases, and syncs the members of the others:

  ```bash
  waldur shell <<'EOF'
  import httpx
  from waldur_core.configuration import config
  from django.db import transaction
  from django.utils.dateparse import parse_datetime
  from waldur_mastermind.matrix_chat import models, tasks

  # When the restored backup was taken, in UTC, e.g. "2026-01-31T03:00:00Z".
  # A few minutes early is safe; late misses the accounts provisioned in between.
  BACKUP_TAKEN_AT = parse_datetime("YYYY-MM-DDTHH:MM:SSZ")
  assert BACKUP_TAKEN_AT, "Set BACKUP_TAKEN_AT first"

  homeserver = httpx.Client(
      base_url=config.MATRIX_HOMESERVER_URL,
      headers={"Authorization": f"Bearer {config.MATRIX_APPSERVICE_AS_TOKEN}"},
  )
  # The bot is a member of every active Waldur room
  joined = set(homeserver.get("/_matrix/client/v3/joined_rooms").raise_for_status().json()["joined_rooms"])
  models.MatrixUserProfile.objects.filter(
      provisioned=True, provisioned_at__gte=BACKUP_TAKEN_AT
  ).update(provisioned=False, provisioned_at=None)
  with transaction.atomic():
      for room in models.MatrixRoom.objects.select_for_update().filter(state=models.RoomStates.ACTIVE):
          uuid = str(room.uuid)
          if room.room_id in joined:
              transaction.on_commit(lambda uuid=uuid: tasks.sync_project_members_to_room.delay(uuid))
          else:
              print("Recreating the room of", room.room_name)
              room.begin_reprovisioning()
              room.room_id, room.room_alias = None, ""
              room.save(update_fields=["state", "error_message", "closing_export", "room_id", "room_alias"])
              transaction.on_commit(lambda uuid=uuid: tasks.create_room.delay(uuid))
  EOF
  ```

  That is a member sync of every active room at once, so on a large site expect
  a burst of worker tasks and homeserver calls.
- **Encryption.** A user who set encryption up after the backup sets it up again
  in their next chat, as the homeserver has no identity for them. A user who
  reset theirs after the backup is locked: the key Waldur holds opens nothing
  the restored homeserver has, and the reset this offers deletes their key
  backups (see [Locked identities](#locked-identities)).
- **Members' key backups and dehydrated devices roll back** to the backup, so
  the room keys the bot wrote into a backup after it are gone (see
  [History for new members](#history-for-new-members)). The bot fills a backup
  again by itself only when its version changes, the member is added to a room,
  or they set encryption up or reset it, not when its content goes back. Ask for a fill of every current
  membership; the bot skips the keys a backup already holds:

  ```bash
  waldur shell -c "from waldur_mastermind.matrix_chat import history_backfill, models; history_backfill.request(models.MatrixRoomMember.objects.all())"
  ```

The appservice registration comes back with the homeserver's data, so the
deployment's next registration run changes nothing, unless the tokens were
rotated after the backup. It then replaces the registration, as after a
[token rotation](#token-rotation).

### Restoring only Waldur's database

Restored alone to an older dump, Waldur's database is older than the homeserver:

- Users provisioned after the dump have an account and no profile. Link them
  with `waldur link_matrix_account --all` (see
  [Existing Matrix accounts](#existing-matrix-accounts)).
- Users who set encryption up after the dump are locked (see
  [Locked identities](#locked-identities)).
- The bot's keys go back to the dump, so the homeserver lists one-time keys of
  the bot that the restored bot never had, and a session given one cannot reach
  the bot, as above. Its Olm sessions with other devices roll back too.
- The bot loses every room key it received after the dump. The messages those
  keys open are exported as undecryptable, and are never written into a new
  member's key backup.
- Exports made after the dump are gone, and exports deleted after it, by
  retention or with their room, come back.
- Rooms created after the dump exist on the homeserver, and Waldur does not know
  them. Creating the project's room again makes a new room, which takes the
  alias over from the old one.
- Account locks no longer match. Users deactivated or deleted after the dump are
  active again in Waldur, but their Matrix account stays locked, and their chat
  answers "Your chat account is locked; ask your administrator." until you
  deactivate and reactivate them. Users reactivated after the dump are inactive
  again in Waldur, but unlocked and back in their rooms on the homeserver:
  re-apply the revocations (see
  [Re-applying revocations after a restore](#re-applying-revocations-after-a-restore)).

Where you can, restore the homeserver from the same backup set as well, and
accept losing the chat since then.

Not tested: restoring only Waldur's database, the encryption cases above, and
the refill of members' key backups.

### Re-applying revocations after a restore

After a restore of only the homeserver, or only Waldur's database, the
homeserver can let in users Waldur has removed. This re-applies what Waldur
records. It signs out and locks again the Matrix account of every deactivated
user, and removes from each room the members whom no role, or staff Join, puts
in it now. It changes nothing for a member who is no Waldur user's, and lists
them instead. Only the bot invites to Waldur's rooms, so after a restore of only
the homeserver such a member is most likely a user deleted since the backup,
whose Matrix profile went with them. After a restore of only Waldur's database,
link the accounts provisioned since the dump first (see above); a member still
listed then can also be a user created after the dump, whom the restored
database does not have.

```bash
waldur shell <<'EOF'
import httpx
from urllib.parse import quote
from waldur_core.configuration import config
from waldur_mastermind.matrix_chat import matrix_client, models, tasks

for profile in models.MatrixUserProfile.objects.filter(user__is_active=False).select_related("user"):
    tasks.end_matrix_access.delay(profile.user.uuid.hex)

# Asked as the bot, which stays in every room Waldur created, archived ones included
homeserver = httpx.Client(
    base_url=config.MATRIX_HOMESERVER_URL,
    headers={"Authorization": f"Bearer {config.MATRIX_APPSERVICE_AS_TOKEN}"},
)
bot = matrix_client.get_bot_user_id()
users = {profile.matrix_user_id: profile.user for profile in models.MatrixUserProfile.objects.select_related("user")}
for room in models.MatrixRoom.objects.filter(room_id__gt=""):
    response = homeserver.get(f"/_matrix/client/v3/rooms/{quote(room.room_id, safe='')}/joined_members")
    if response.status_code != 200:
        print("Could not read the members of", room.room_name, response.status_code)
        continue
    members = {member.matrix_user_id: member for member in room.members.select_related("user")}
    for matrix_user_id in sorted(set(response.json()["joined"]) - {bot}):
        member = members.get(matrix_user_id)
        if member and member.membership_state not in models.MembershipStates.GONE:
            continue
        user = member.user if member else users.get(matrix_user_id)
        if user is None:
            print("No Waldur user for", matrix_user_id, "in", room.room_id, room.room_name)
        elif not (room.state == models.RoomStates.ACTIVE and models.keeps_room_access(user, room)):
            print("Removing", matrix_user_id, "from", room.room_name)
            tasks.kick_from_room.delay(room.room_id, matrix_user_id, "Removed in Waldur")
EOF
```

For each listed account that you know is a deleted user's, do what the deletion
did: sign out every device, replace the password, lock the account and remove it
from the rooms it was listed in:

```bash
waldur shell -c "from waldur_mastermind.matrix_chat import tasks; tasks.end_deleted_user_access.delay('<Matrix ID>', ['<room ID>', '<room ID>'])"
```

Like the deletion, these need the bot to be a homeserver admin to lock accounts
(see [Making the bot a homeserver admin](#making-the-bot-a-homeserver-admin)).
Not tested against a live homeserver.

## External Clients

`MATRIX_EXTERNAL_LOGIN_METHOD` decides whether users can open their rooms in Element or another Matrix client:

| Method | What the user gets |
| --- | --- |
| `none` (default) | Waldur offers no external sign-in: "Open in external Matrix client" and "Connect to Matrix…" are hidden, and users cannot generate a password. It does not restrict the account: the tokens of a web chat session work from any Matrix client, and while password login is on, the homeserver still accepts a password generated earlier, or the temporary one an encryption reset sets while it lasts. `POST /api/matrix/credentials/recovery-key/` still returns the user's recovery key to their own sign-in (see [Showing the recovery key](#showing-the-recovery-key)) |
| `password` | The room, the homeserver, their Matrix user ID and a password they generate in Waldur; see [Generated passwords](#generated-passwords). For testing and sites without an identity provider; needs the bot to be a homeserver admin |
| `oidc` | The room, the homeserver and an instruction to sign in with single sign-on, which must be configured on the homeserver; see [Single sign-on for Matrix clients](matrix-sso.md) |

Switching away from `password` does not revoke passwords users have already seen or sign out their external clients; to refuse password logins, set `login_with_password = false` on the homeserver.

**GET /api/matrix/credentials/**

Returns what the external client dialog shows. If the user has not been provisioned on the homeserver yet, provisioning happens on demand.

| Method | Response fields |
| --- | --- |
| `none` | `method`, `matrix_user_id`, `homeserver_url` |
| `password` | `method`, `matrix_user_id`, `homeserver_url` |
| `oidc` | `method`, `matrix_user_id`, `homeserver_url` |

The endpoint never returns a password or an access token. Waldur's chat drawer gets its tokens from `POST /api/matrix/session/`.

| Status | When |
| --- | --- |
| `200` | The fields above |
| `400` | `MATRIX_EXTERNAL_LOGIN_METHOD` is not a method Waldur knows, or provisioning left the user without a Matrix profile; the reason is returned |
| `404` | Matrix chat is disabled |
| `429` | The per-user `matrix_credentials` rate limit (default 1000/hour) is exhausted |
| `503` | Provisioning the user on the homeserver failed; the details are logged, not returned |

### Generated passwords

Waldur registers every account with a random password that it does not keep, so nobody knows it; Tuwunel treats an account without a password as deactivated and refuses single sign-on into it. In `password` mode a user replaces it with one they can see:

**POST /api/matrix/credentials/password/**

It sets a random password on the user's Matrix account through the homeserver's admin API and returns it with `matrix_user_id` and `homeserver_url`. The password is not stored, so it is shown only in this response (sent with `Cache-Control: no-store`). Generating again replaces it; clients already signed in stay signed in. Each one is recorded in the event log (`matrix_password_generated`), without the password. Deactivating the user locks the account, which refuses the password too; after a reactivation it works again. Deleting the user also replaces the password with a random one and signs out every device through the admin API. A password generated while the account is locked is refused like any other until the account is unlocked.

| Status | When |
| --- | --- |
| `200` | Password set |
| `403` | The user was deactivated meanwhile; the account is locked |
| `404` | Matrix chat is disabled |
| `409` | The login method is not `password` |
| `429` | The per-user `matrix_password` rate limit (default 30/hour) is exhausted |
| `503` | "Matrix passwords are not available yet; ask your administrator." when the bot is not a homeserver admin, the admin API is not reachable or the account is a homeserver admin's, otherwise "Chat is unavailable right now. Please try again later."; the details are logged |

### Making the bot a homeserver admin

Locking the Matrix account of a deactivated or deleted user, generating passwords, resetting a locked encryption identity (see [Locked identities](#locked-identities)), and refusing Waldur users whose Matrix account is a homeserver admin (see [Existing Matrix accounts](#existing-matrix-accounts)) go through the homeserver's admin API (`/_synapse/admin`), which answers only homeserver admins. Every login method needs the first of these. Until the bot is an admin, or while the admin API is not reachable, a deactivated user's account stays unlocked, a deleted user's password is not replaced, generating a password and resetting encryption answer `503`, and admin accounts are not refused.

- **Tuwunel:** `register_matrix_appservice` does it on every run that can act as an admin; see [Registering on Tuwunel from the command line](#registering-on-tuwunel-from-the-command-line). By hand, as an admin, send `!admin users make-user-admin @waldur-bot:<homeserver domain>` in `#admins`.
- **Synapse:** set the bot's admin flag, for example with `PUT /_synapse/admin/v2/users/@waldur-bot:<homeserver domain>` and `{"admin": true}`, using an admin's access token.

Use your bot's localpart if it is not `waldur-bot`. The appservice token (`MATRIX_APPSERVICE_AS_TOKEN`) can act as any account of the homeserver, homeserver admins included: Waldur's registration claims every local user ID (`@.*:<homeserver domain>`), and Tuwunel lets an appservice act as any user its registration claims. Treat it as a homeserver admin credential from the moment the appservice is registered, whether or not the bot is an admin; making the bot one lets the token use the admin API as the bot too, such as setting any account's password. Waldur staff, and personal access tokens with the staff scope, can read it in clear through the settings API (`GET /api/override-settings/`), so every staff account can act as any Matrix account. End-to-end encryption does not stop all of that: whoever holds the token can sign in as a user on a new device, which then gets the keys of calls it joins, and new messages from clients that share room keys with devices nobody verified. Waldur's chat drawer and bot share room keys only with devices the user's encryption identity has signed. Signing one, like reading earlier history, takes the user's recovery key, which Waldur's database holds (see [Encryption keys](#encryption-keys)). Protect it accordingly. Waldur calls the admin API at `MATRIX_HOMESERVER_URL`; if a proxy blocks `/_synapse/admin` there, point it at an internal address. The diagnostics check "Bot is a homeserver admin" (`bot_homeserver_admin`) shows whether the bot is an admin.

### Registration secret

`MATRIX_USER_REGISTRATION_SECRET` is the homeserver's registration token: Waldur
registers each user's Matrix account with it, and with a random password nobody
knows. A user gets a password they can use only by generating one; see
[Generated passwords](#generated-passwords).

With zero-touch setup it is also the homeserver's `registration_shared_secret`,
which `register_matrix_appservice` uses to create its bootstrap admin. Whoever holds
it can create homeserver admins. It sits in Waldur's settings, in the homeserver's
configuration and in the deployment's Secret or `secrets.env`, so protect it like
the appservice tokens. Like them, Waldur staff can read it through the settings
API.

To rotate it, change it in Waldur's settings (or the deployment's secret) and in the
homeserver's `registration_token` and `registration_shared_secret` together, then
restart the homeserver, which reads them only at startup. Existing accounts are not
affected.

Staff can read `MATRIX_LIVEKIT_SECRET` through the settings API too. Whoever holds it can mint
LiveKit tokens and join any call. With call encryption that gives them only
the call's metadata and its encrypted frames (see [Call encryption](#call-encryption)).

## Calls

Calls run on LiveKit. Waldur issues the LiveKit tokens that Matrix clients (Waldur's chat drawer and Element Call) need to join a call, in place of lk-jwt-service. Point the homeserver's `.well-known/matrix/client` LiveKit focus at it: `livekit_service_url` is `https://<waldur-api>/api/matrix/livekit`.

| Endpoint | Request |
| --- | --- |
| `POST /api/matrix/livekit/get_token` | `{room_id, slot_id, openid_token, member: {id, claimed_user_id, claimed_device_id}}` |
| `POST /api/matrix/livekit/sfu/get` | `{room, openid_token, device_id}` (the older form; Element Call falls back to it) |

Both answer `{url, jwt}`. The Matrix OpenID token authenticates the caller, verified at the homeserver (`/_matrix/federation/v1/openid/userinfo` at `MATRIX_HOMESERVER_URL`, so its federation endpoints must be reachable there). Any origin may call these two paths, without credentials.

- **Who gets a token:** a user of this homeserver who is joined to the room at that moment, for one of their own devices. For a room Waldur manages, the room must also be active and the user a Waldur user who still has access to it (a role that puts them in the room, or staff or support who joined it), so a user whose role was revoked gets no token even before they are removed from the room on the homeserver. Rooms Waldur does not manage, such as direct messages and rooms created in Element, have no Waldur roles: there membership on the homeserver alone decides. Users of other homeservers are refused.
- **What it allows:** joining that room's call, for 3 minutes; LiveKit renews the token of a connected participant.
- **Removal:** when a user loses access to a Waldur room (role revoked, staff leave, deactivation, deletion, room disabled), Waldur also disconnects them from its call. A removed user can reconnect until the token LiveKit last gave them expires, up to about 10 minutes. Leaving or being removed from a room Waldur does not manage disconnects no one; the user cannot get a new token for it.
- **Client address:** the per-address limit keys on the address the proxy in front of Waldur saw: the `X-Forwarded-For` entry `WALDUR_CORE["TRUSTED_PROXY_COUNT"]` places from the right, as everywhere else in Waldur (a port, as Azure Application Gateway adds, is dropped). Behind a further load balancer or CDN that does not pass the real client address on (real-IP or PROXY protocol), every client appears as that balancer and all share one bucket: calls then fail with `429` under load rather than going unlimited.
- **OpenID tokens:** any Matrix OpenID token of a user lets its holder get call tokens for the rooms that user has joined, as with lk-jwt-service. A widget or integration the user hands an OpenID token to can therefore join their calls while the OpenID token is valid.
- **Limits:** `matrix_livekit_token` per client address (default 600/hour) and `matrix_livekit_token_user` per Matrix user (default 120/hour); `MATRIX_LIVEKIT_KEY`, `MATRIX_LIVEKIT_SECRET` and `MATRIX_LIVEKIT_PUBLIC_URL` (the signalling URL browsers connect to) must be set, or the endpoints answer `503`.

### Call encryption

A call is end-to-end encrypted when its room is encrypted (has `m.room.encryption`),
as Element Call decides it; all of Waldur's rooms are. In other rooms, such as a
direct message created unencrypted in Element, the call is encrypted only between
each browser and LiveKit.

- **Media:** camera, microphone, screen share and screen-share audio are encrypted
  in the browser with AES-GCM before they reach LiveKit, each participant with
  their own key. LiveKit forwards frames it cannot decode, and so does anyone who
  joins with a token minted from `MATRIX_LIVEKIT_SECRET` without a call membership
  in the Matrix room.
- **Keys:** each participant sends their key as an Olm-encrypted to-device message
  (`io.element.call.encryption_keys`) to every device that has a call membership
  in the room, verified or not, as Element Call does. The web chat accepts a key
  only from the Olm device that sent it. When a participant's membership ends or
  they leave the room, the others switch to new keys, so media sent after that
  cannot be decrypted with the keys they held.
- **Media in clear:** the web chat never plays media that arrives unencrypted in an
  encrypted call; it names the participants it comes from ("not end-to-end
  encrypted") instead.
- **Interoperability:** the web chat and Element Call exchange keys the same way,
  so each decrypts the other's media. A client without call encryption cannot
  decode an encrypted call.

What stays visible:

- **To LiveKit**, and whoever operates it: the call's metadata. Who takes part
  (identities are `@user:server:DEVICE`) and when, the kinds, sizes and mute
  state of their tracks, and who is speaking and how much (audio levels and packet
  sizes are not encrypted).
- **To Waldur**, and whoever operates it: Waldur can sign in as any of its users
  through the appservice (the web chat does so for every session) and holds their
  recovery keys, so it can add a device for a user, cross-sign it, give it a call
  membership and receive the call's keys. This is not passive: the device's call
  membership is a state event in the room, and it joins LiveKit as a participant
  that the others see. The same holds for chat, whose key backup the recovery key
  opens.
- **Recording:** a server-side recorder or transcriber (LiveKit egress) would
  record only encrypted frames. None is deployed with Waldur.

**Browser requirements.** Encrypting call media needs insertable streams
(Chromium-based browsers such as Chrome and Edge) or `RTCRtpScriptTransform`
(Firefox, Safari). In a browser with neither, the web chat refuses to join an
encrypted call and says so ("This browser can't take part in encrypted calls.").
The encryption runs in a Web Worker served from the web chat's own origin
(`/assets/e2eeWorker-*.js`), which a Content-Security-Policy with `script-src
'self'` and no `worker-src` already allows; a policy that sets `worker-src` must
include `'self'`.

**Checking it.** `GET /api/admin/matrix/livekit/participants/?room=<name>` (staff)
lists each participant's tracks with LiveKit's view of them. `encryption` is `GCM`
for a track encrypted end to end, `NONE` for one sent in clear (`CUSTOM` for
another scheme); `source` says which track it is (`CAMERA`, `MICROPHONE`,
`SCREEN_SHARE`, `SCREEN_SHARE_AUDIO`). In an encrypted room every track should be
`GCM`; a `NONE` track comes from a client that does not encrypt, and the other
participants' web chat does not play it. The Calls tab of the Matrix
administration shows the same per track, as *Encrypted* or *Not encrypted*.

## Webhook

**PUT /_matrix/app/v1/transactions/{txnId}**

The homeserver sends room events to this endpoint. Authentication is via the `hs_token` in the `Authorization: Bearer` header.

The endpoint only acknowledges transactions: it records each transaction ID, so duplicates are ignored, and answers `200`. It answers `200` to anything while Matrix chat is disabled, `403` without the `hs_token`, and `400` when the body has no `events` list. Nothing else happens there: the bot (`waldur matrix_bot`) reads the rooms' events, commands included, from its own sync, where it can decrypt them. Without the bot, commands go unanswered.

### Bot commands

The bot answers commands posted in an active project room, to senders whose role puts them in the room. Anyone else, staff and support who joined with the Join action included, is told they have no access to the room's project. While chat is switched off, commands go unanswered.

The bot reads commands through its own sync, decrypted, and answers each one beside its sync loop, so a slow command does not hold up the bot's syncing and posting. Quick commands run four at a time, and `!ticket` drafts, which wait for the model, two at a time in slots of their own, so drafts never hold up the quick commands; a member's second `!ticket` in a room is dropped while their first is being drafted. A command sent in a thread is answered in that thread. The bot answers at most 10 commands per room and minute, counted under a lock on the room so commands answered side by side cannot exceed it.

| Command | Description |
| --- | --- |
| `!help` | Show available commands |
| `!status` | Resource status summary for the linked project |
| `!orders` | Last 5 orders for the project |
| `!members` | List the room's joined members, each as admin (power level 50 or more) or member |
| `!ticket [description]` | Draft a support ticket from the conversation; see below |
| `!ticket send`, `!ticket cancel` | Send or drop the sender's draft: in its thread, or anywhere in the room while they have only one |

**Command menus.** The bot describes its commands in each active project room,
so clients can offer them in their composer: one state event per command, of
the unstable type `org.matrix.msc4391.command_description` (MSC4391,
"Simplified in-room bot commands"), with the state key MSC4391 derives from
the command and the bot's user ID. Each holds the command's name, description
and arguments, nothing else: state events are not encrypted. A command that
cannot work in the room is withdrawn by emptying its event: `!ticket` and its
subcommands while the helpdesk is off or has no active request type, and every
command in a room that is not a project's. The bot reads each room's events
once when it starts, writes only the ones that differ, and checks every minute
whether what a room should hold changed, so a new room, or the helpdesk being
switched on or off, reaches the menus within a minute. It also checks at once
when it joins or encrypts a room. The bot needs the power to send state events,
which it has as the rooms' administrator. Commands are typed as text
(`!ticket send`); the bot also takes the structured invocation MSC4391 defines
(an `org.matrix.msc4391.command` block that mentions the bot), which wins over
the message's text.

Room state is the same for every member. What one user can use is listed by
`GET /api/matrix/rooms/{uuid}/commands/`: every command, whether the caller can
use it there now, and if not why. The bot refuses commands with the same
checks: the room is active and a project's, the caller has a role that puts
them in it (staff and support without such a role are refused too), Matrix
chat is enabled and the bot is running; `!ticket` also needs the helpdesk, the
caller's email and full name, and a role the support API lets report issues
for the project (organization owner, or project manager, administrator or
member), and `!ticket send` and `!ticket cancel` an open draft of the caller's
in the room.

#### Drafting support tickets

A member sends `!ticket`, optionally with a short description
(`!ticket VM does not boot since the update`), in a thread or as a reply. The
bot drafts a ticket from the conversation, posts the draft in the thread, and
creates it as that member once they confirm.

- **When it answers.** The helpdesk is enabled (`WALDUR_SUPPORT_ENABLED`, and at
  least one active request type), the room is active and belongs to a project,
  the sender has a role that puts them in the room and lets them report issues
  for the project, and their Waldur profile has an email address and a full
  name. Otherwise the bot replies with the reason.
- **What it reads.** In a thread, the thread's root and its latest
  `MATRIX_TICKET_CONTEXT_MESSAGES` messages. As a reply, the replied-to message
  and the messages before it, as many in all; as a plain message, the messages
  before the command. Without a thread, that can include messages sent before
  the requester joined the room, as the room's history sharing already shows
  them. Commands, the bot's own messages
  and messages the bot has no key for are left out; an edit replaces what its
  sender wrote first. The bot reads and decrypts them itself, as it does for
  history exports: they never pass through Celery's broker or the outbox.
- **Project data.** Fetched by code, never by the model, and limited to what
  every member of the room can see: the project and organization names, the
  project's resources and their states, erred resources, recent erred or
  pending orders, and the resources the conversation names. No costs, invoices
  or credits.
- **Who writes it.** With the AI assistant enabled (`AI_ASSISTANT_ENABLED`, its
  API settings, and `AI_ASSISTANT_ENABLED_ROLES` admitting the requester), the
  configured model writes the title and description and suggests a request type,
  a priority and the affected resource. The model has no tools. The request
  counts against the requester's token quota and the site-wide budget, and the
  assistant's input guards apply: personal data the guards find is redacted
  before the conversation reaches the model, and a conversation that looks like
  an attempt to instruct it is not sent to it. When the assistant is off, not
  available to the requester, over quota or unreachable, or its answer has no
  description, the bot builds a plain draft from the quoted messages and the
  project facts instead. The guards'
  redaction applies to a plain draft too.
- **The preview.** Posted in the thread as an `m.notice`. Its HTML body shows
  the draft, states which helpdesk the ticket goes to and that a summary of the
  conversation will be sent there, and explains `!ticket send` and
  `!ticket cancel`. What the model wrote is shown as plain text, so its links are
  not links. Waldur's chat drawer renders the draft from blocks under the
  content key `com.waldur.assistant.blocks` as a card with **Create ticket**,
  **Edit** and **Cancel draft**; **Edit** opens the support request form with
  the draft filled in. Every member of the room reads the event, so it carries nothing
  that confirms a draft. The drawer trusts blocks only from the room's bot,
  whose Matrix ID the room API returns as `bot_user_id`, and shows the
  requester's card from `GET /api/matrix/ticket-drafts/{uuid}/`, which answers
  the requester only: the draft, and its state (pending, sent, cancelled or
  expired, with the issue once sent).
- **Confirming.** Only the member who asked can send, cancel or edit the draft:
  `!ticket send` or `!ticket cancel` in the thread, or anywhere in the room
  while it is their only open draft there (with several, the bot asks them to
  reply to the one they mean), or the drawer, which calls
  `POST /api/matrix/ticket-drafts/{uuid}/create_issue/` or `.../cancel/` as that
  member. A confirmation from anyone else, or for a draft already sent,
  cancelled or expired, creates nothing. The ticket is created through the support API's
  own serializer and create path, as if the member had filed it: they are its
  caller, the room's project is its project, the resource is set when exactly
  one was identified, and the active support backend and its description
  template apply as they do to any ticket. A priority the model suggested is a
  line of the description, as only staff and support set a ticket's priority.
  The bot then posts the ticket's key and link in the thread, with whatever the
  member changed in **Edit** (title, description, request type, resource), so
  the card shows the ticket as it went out: the draft's own text is erased once
  it is sent. Those changes are read by the room, like the draft was.
- **Storage.** The draft (`MatrixTicketDraft`) is stored encrypted under
  `FIELD_ENCRYPTION_KEY`. Its content is erased when it is sent or cancelled,
  and when it expires after `MATRIX_TICKET_DRAFT_TTL_MINUTES`; expiry is checked
  on use and every five minutes by a periodic task, which also tells the thread.
  The row, without content, records what became of the draft and is deleted
  seven days later. A new `!ticket` from the same member in the same thread
  replaces their earlier draft, and the bot posts that the earlier one was
  cancelled, so its card closes. Nothing of the conversation is logged.

What leaves Waldur: the conversation excerpt and project facts go to the AI
assistant's inference service when it writes the draft, and the ticket, with
its summary of the conversation, goes to the active support backend once the
member sends it.

## Configuration Reference

These settings control the integration. Those marked **Wiring** connect
Waldur to its homeserver and LiveKit. They are not choices: waldur-helm and
waldur-docker-compose set them on every deploy with `init_matrix_settings` (see
[Seeding from the environment](#seeding-from-the-environment)), which also sets
`MATRIX_TOKENS_MANAGED_BY`. Change them in the deployment, not here. Without a
packaged deployment, the Setup wizard sets most of them.

| Setting | Default | Description |
| --- | --- | --- |
| `MATRIX_ENABLED` | `False` | Enable Matrix chat integration; see [Turning chat off](#turning-chat-off) |
| `MATRIX_CHAT_NOTIFICATIONS_ENABLED` | `False` | Notify members of chat activity: in-app toasts, desktop notifications and the chat mail. The mail also needs the `matrix_chat.chat_digest` notification type enabled. While off, nothing is recorded for the mail, and the next mail run (every 5 minutes) drops what was waiting |
| `MATRIX_AUTO_CREATE_PROJECT_ROOMS` | `False` | Create a room for every project created from then on; see [Creating project rooms](#creating-project-rooms) |
| `MATRIX_HOMESERVER_URL` | `""` | **Wiring.** Homeserver URL (e.g., `https://matrix.example.com`) that Waldur calls, including the admin API under `/_synapse/admin` |
| `MATRIX_HOMESERVER_PUBLIC_URL` | `""` | **Wiring.** Homeserver URL browsers use, when it differs from `MATRIX_HOMESERVER_URL`; blank falls back to it |
| `MATRIX_HOMESERVER_DOMAIN` | `""` | **Wiring.** Homeserver domain for user IDs (e.g., `matrix.example.com`). Cannot change once the homeserver has started; see [Before enabling in production](#before-enabling-in-production) |
| `MATRIX_APPSERVICE_AS_TOKEN` | `""` | **Wiring.** Token Waldur uses to authenticate with the homeserver |
| `MATRIX_APPSERVICE_HS_TOKEN` | `""` | **Wiring.** Token the homeserver uses to authenticate with Waldur |
| `MATRIX_APPSERVICE_SENDER_LOCALPART` | `waldur-bot` | **Wiring.** Bot user localpart |
| `MATRIX_TOKENS_MANAGED_BY` | `""` | `deployment` when `init_matrix_settings` seeds the tokens; the setup endpoint then answers `409`. Clear it when the deployment stops seeding Matrix |
| `MATRIX_HISTORY_EXPORT_ENABLED` | `False` | Enable periodic and on-deletion exports |
| `MATRIX_EXPORT_MEDIA` | `False` | Download media files during export |
| `MATRIX_HISTORY_EXPORT_RETENTION_DAYS` | `90` | Days to keep history exports, files included; each room's newest completed export is kept; `0` or less keeps them forever |
| `MATRIX_TICKET_CONTEXT_MESSAGES` | `20` | Messages `!ticket` reads: the latest of its thread, or the replied-to message and those before it |
| `MATRIX_TICKET_DRAFT_TTL_MINUTES` | `15` | Minutes a `!ticket` draft can be sent before it expires; its content is then erased, and the row is kept 7 days |
| `MATRIX_CHAT_MAIL_MORNING_HOUR` | `8` | Hour of the day, 0 to 23 in UTC, of the daily chat mail check for members at email level All; unread messages alone are mailed then |
| `MATRIX_USER_REGISTRATION_SECRET` | `""` | **Wiring.** The homeserver's registration token, and with zero-touch setup also its `registration_shared_secret`. See [Registration secret](#registration-secret) |
| `MATRIX_LIVEKIT_KEY`, `MATRIX_LIVEKIT_SECRET` | `""` | **Wiring.** LiveKit API key and secret; see [Calls](#calls) |
| `MATRIX_LIVEKIT_URL` | `""` | **Wiring.** Internal LiveKit URL; blank falls back to `http://livekit:7880` |
| `MATRIX_LIVEKIT_PUBLIC_URL` | `""` | **Wiring.** LiveKit signalling URL browsers connect to for calls |
| `MATRIX_USER_ID_FORMAT` | `username` | Format for generating Matrix user IDs: `username`, `uuid`, or `email_local`. Applies only to users provisioned afterwards; existing users keep their Matrix ID. See [Existing Matrix accounts](#existing-matrix-accounts) for IDs two users share. Single sign-on needs `username` |
| `MATRIX_EXTERNAL_LOGIN_METHOD` | `none` | How users sign in to an external Matrix client: `none`, `password`, or `oidc`. See [External clients](#external-clients) and, for `oidc`, [Single sign-on for Matrix clients](matrix-sso.md) |
| `MATRIX_SSO_REGISTRATION_METHOD` | (empty) | With `oidc`: the registration method of the users who sign in to Waldur through the homeserver's identity provider, such as `keycloak`. Only they get a Matrix account; while blank, no user does. See [Single sign-on for Matrix clients](matrix-sso.md#waldur-configuration) |

## Feature Flag

The Matrix chat UI is gated on the project feature flag `project.show_matrix_chat`, which is off by default. Turn it on under **Administration → User interface → Features**, or with `waldur load_features`. When disabled, all Matrix-related UI elements are hidden — the admin route, the project **Communication** and **Chat** tabs, the **Team chat** tab of the header's support drawer, and background auto-connect. Note the flag only controls UI visibility; the API endpoints are guarded by `MATRIX_ENABLED` and their own permission checks.

## Data Model

| Model | Description |
| --- | --- |
| `MatrixUserProfile` | Links a Waldur user to their Matrix user ID and tracks provisioning state. It also holds the user's escrowed recovery key, encrypted under `FIELD_ENCRYPTION_KEY` (see [Encryption keys](#encryption-keys)), the lease for setting encryption up, when a reset's temporary password expires, and the master key the bot pinned. It stores no Matrix token. |
| `MatrixRoom` | A Matrix room linked to its scope, usually a project, via generic FK. One room per scope. Manages state via FSM transitions. |
| `MatrixRoomMember` | Tracks room membership, power levels, and membership state per user. `manually_joined` marks staff and support who joined with the Join action. |
| `MatrixHistoryExport` | A chat history export with state, message/media counts, and file references. |
| `MatrixAppserviceTransaction` | Idempotency record for processed webhook transactions. |
| `MatrixBotIdentity` | The bot's own device: its ID, the key its crypto store (schema `matrix_bot`) is pickled under, its cross-signing seeds and an access token that does not expire. The secrets are encrypted under `FIELD_ENCRYPTION_KEY`, or `SECRET_KEY` while it is unset; see `docs/field-encryption.md`. |
| `MatrixOutboxMessage` | A message queued for the bot to post, encrypted, into a room. Everything Waldur posts as the bot, notifications and command replies, goes through it, as only the bot holds the room keys. The one exception is a `!ticket` draft's preview, which the bot posts itself because it holds a summary of the conversation. |
| `MatrixTicketDraft` | A support ticket draft made by `!ticket`: its content encrypted while it waits for its requester to send or cancel it, its state, its expiry, and its issue once sent. The content is erased when it stops being pending. |

## Troubleshooting

The messages below appear in the API and worker logs; the user only sees "Chat is unavailable right now", unless the row says otherwise.

| Log message | Cause | Fix |
| --- | --- | --- |
| `<id> already belongs to an account this Waldur did not create` | The user's derived Matrix ID had an account before Waldur provisioned them | If it is theirs, `waldur link_matrix_account <username> <id>`; after a database reset or restore, `waldur link_matrix_account --all`. Otherwise create another account for the user on the homeserver and link that; deactivating the existing account does not free its ID. With `oidc`, single sign-on reaches only the account named after the user, never the linked one. See [Existing Matrix accounts](#existing-matrix-accounts) |
| `<id> is already linked to <user>; <username> cannot be linked to it too` | Two users derive the same Matrix ID | The second user gets no chat until what the ID is derived from (username, or email under `email_local`) changes. See [Existing Matrix accounts](#existing-matrix-accounts) |
| `<user> was linked to <id> meanwhile; try again` | `link_matrix_account` linked the user while their chat was being provisioned | None; the next attempt uses the linked account |
| `<id> is a homeserver admin; Waldur does not act as it for a user`, or `does not set the password of <id>`; `Not locking <id>, a homeserver admin`; `Matrix password of deleted <id> not replaced and its account not locked: it is a homeserver admin's` | The user's account is a homeserver admin's. They get no chat session, and generating a password answers "Matrix passwords are not available yet; ask your administrator." Deactivating or deleting the user still signs the account's devices out and removes it from the rooms Waldur manages, but does not lock it or replace its password | Remove the admin flag from the account on the homeserver, or keep the user off chat |
| `The Matrix account of <user> is locked` | A deactivation or deletion locked the account and no reactivation unlocked it: the unlock failed for longer than its retries, or the account is a deleted user's, linked to this one. The user sees "Your chat account is locked; ask your administrator." | Deactivate and reactivate the user, or unlock the account on the homeserver and run a member sync of their rooms. See [Automatic member management](#automatic-member-management) |
