# Offering user initial password

Some backends create a person's account with a password of their own: the
LiteLLM plugin of the site agent, under `managed_password`, creates each
member's Open WebUI chat account with a password derived for that person.
Waldur keeps that password on the member's offering user, so the member reveals
it in Waldur instead of the operator sending it by email or ticket.

It is the **initial** password. Waldur never learns about a change made at the
backend, so once the member changes it there, the stored value no longer works.

## Storing it

The site agent stores it with
`POST /api/marketplace-offering-users/<uuid>/set_initial_password/`
(`{"password": "...", "username": "..."}`), which replaces any value stored
before. The caller needs `UPDATE_OFFERING_USER` on the offering or its customer,
the same check as `set_ok`. The agent lists the members still waiting for one
with `?has_initial_password=false` and stores a password only for OK offering
users.

`username` is optional: the offering user's username the password was created
for. When it is given and the offering user no longer has it (the username
changed between the agent's listing and its store), the store is refused with
`409`, and the agent stores the new account's password on a later pass. A store
for a `DELETED` offering user is refused with `409` too.

The value is encrypted at rest (see [Field encryption](field-encryption.md)). The
offering user exposes only `has_initial_password`, never the value. The Django
admin does not show the field.

## Clearing it

The provider removes a stored value, for example a wrong one, with
`POST /api/marketplace-offering-users/<uuid>/clear_initial_password/`. It needs
the same permission as storing one, succeeds when nothing is stored, and logs
`marketplace_offering_user_initial_password_cleared` when it removed a value.
If the agent still holds the account it created, it stores the password again on
its next pass.

Waldur also wipes the value by itself, without an event, when it no longer opens
the account it was created for:

- **The offering user reaches `DELETED`.** `DELETION_REQUESTED` and `DELETING`
  keep it, because both can still go back to OK. An offering user restored from
  `DELETED` has none until the agent stores one again.
- **The username changes** from one value to another, for example after an
  address change gave the member a new account, or is removed. A first username
  wipes nothing.
  The agent stores the new account's password on its next pass.

## Revealing it

`POST /api/marketplace-offering-users/<uuid>/reveal_initial_password/` returns
`{"password": "..."}` with `Cache-Control: no-store`, and logs
`marketplace_offering_user_initial_password_revealed`. It answers `409` when
nothing is stored or the value cannot be decrypted with the configured keys.

Only the offering user's own user reveals it, signed in as themselves:

| Caller | Result |
| --- | --- |
| The member, with their API token or session, and a re-authentication grant | `200` |
| The member, with their API token or session, and no grant | `401` challenge |
| The member, with an OIDC access token | `200`, no grant needed |
| The member, with a personal access token | `403`, whatever its scopes |
| Staff impersonating the member | `403` |
| Anyone else who can see the offering user: service provider, staff, support | `403` |
| Anyone who cannot see it | `404` |

- **Personal access tokens** are a script's credential and are not trusted with
  a live secret, as with an [API key's reveal](resource-api-keys.md).
- **Impersonation** is refused because the password is the member's own login at
  the backend. Whatever is done with it there is attributed to the member, and
  the backend keeps no record of the impersonator. The Matrix recovery key takes
  the same line. Staff who need to help a member ask the provider to reset the
  account instead.
- **OIDC access tokens** are admitted, as for an API key's reveal, because
  HomePort may sign in with one (`OIDC_ACCESS_TOKEN_ENABLED`). Such a token may
  also belong to another client of the identity provider, so a client trusted
  with the member's OIDC token can reveal the password. This is a deliberate
  choice, kept consistent with API keys.

- **Step-up re-authentication.** The API token is what every sign-in returns,
  so holding it or a session is not enough. The request needs a grant for the
  `reveal_initial_password` action in the `X-Reauthentication-Grant` header
  (see [Re-authentication](personal-access-tokens.md#re-authentication)), or
  gets the `401` `reauthentication_required` challenge. Once used, the grant
  keeps revealing initial passwords, and nothing else, until
  `REAUTHENTICATION_REVEAL_REUSE_SECONDS` (default 600) after that first use;
  every reveal is still logged, and `0` makes it single-use.
  A member who signs in only through an identity provider, with no password or
  passkey to confirm with, reveals without one, and the reveal is recorded as
  `reauthentication_waived`. A password counts only while local sign-in
  (`LOCAL_SIGNIN`) is enabled, so with it disabled such a member is waived even
  if a password is set. A member who had a local credential and lost it is not
  waived, nor is a service account. An OIDC access token cannot obtain a grant,
  so it reveals without one, as for an API key. A reveal sent with no grant
  gets the challenge without a `reauthentication_refused` event; a grant that
  is not valid for it is recorded as refused (see
  [Resource API keys](resource-api-keys.md#revealing-a-key-needs-re-authentication)).
- **`POST`, not `GET`**, because a reveal is not a safe read: it writes an audit
  event and hands out a live secret, which prefetchers, link scanners and
  cross-site requests must not be able to trigger.
