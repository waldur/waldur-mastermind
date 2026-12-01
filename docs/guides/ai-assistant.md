# AI Assistant

## Overview

The AI Assistant is a streaming chat module that lets authenticated users
interact with a configurable LLM backend (vLLM, OpenAI, or Ollama) to query
Waldur data, plan or create resources, and follow proposal workflows. It
lives at `src/waldur_mastermind/chat/` and exposes itself as the
`MarketplaceChatExtension` plugin (see
`src/waldur_mastermind/chat/extension.py:4`).

The module is opinionated about three things developers and operators tend
to care about:

- **Agentic tool loop** with lazy-loaded, role-gated tools so the LLM can
  only see and call functions the caller is permitted to use.
- **Fail-closed input guards** that detect prompt injection and PII
  before any text reaches the LLM, and again on every tool argument.
- **Per-user token quotas** with daily/weekly/monthly budgets that the
  streaming worker decrements atomically after each turn.

Most of this guide is for **developers** extending the module (adding a
tool, changing the pipeline, debugging a stream). Sections marked
*"For operators"* explain how to configure a deployment.

## High-level architecture

The streaming endpoint runs an agentic loop: the worker thread asks the
LLM what to do, executes any tool calls it requests, feeds the results
back, and repeats up to `_MAX_TOOL_ROUNDS = 5` rounds before forcing a
final text-only call (`src/waldur_mastermind/chat/llm_streamer.py:60`).

```mermaid
graph TD
    A[Client POST /api/chat/stream/] --> B[ChatViewSet.stream]
    B --> C[LLMConfigurationMixin.initial<br/>enabled? role allowed? API set?]
    C --> D[_validate_quota<br/>daily/weekly/monthly]
    D --> E[_check_input<br/>injection + PII guards]
    E --> F[_resolve_thread<br/>get or create ThreadSession]
    F --> G[_build_llm_prompt<br/>build_context or rejection]
    G --> H[_persist_messages<br/>user msg + assistant placeholder]
    H --> I[LLMStreamer<br/>StreamingHttpResponse]
    I --> J[worker thread]
    J --> K{tool_calls<br/>this round?}
    K -->|yes| L[ToolExecutor.execute_tool<br/>+ injection check on args]
    L --> M[_extend_with_tool_results]
    M --> J
    K -->|no or cap hit| N[StreamParser.parse<br/>NDJSON blocks]
    N --> O[client]
    J --> P[finally:<br/>persist + record_usage<br/>+ generate_thread_name]
```

`ChatViewSet.stream` wires those steps together at
`src/waldur_mastermind/chat/views.py:393`. The HTTP response is an
`application/x-ndjson` stream — one compact JSON object per line, with
short keys (`k`, `c`, `t`, `m`, `w`, `e`) to keep the wire small. The
LLM call runs in a background thread so a client disconnect cannot
abort the upstream connection or interrupt persistence.

## Data model

Six models, all under `src/waldur_mastermind/chat/models.py`:

| Model | Purpose | Lifecycle |
| ----- | ------- | --------- |
| `ChatSession` | One per user (OneToOne). Container for threads. | Created lazily on first stream; deleted by retention cron. |
| `ThreadSession` | A single conversation. Holds `name`, `flags`, `cancel_requested_at`, title-gen token counts. | Created on first message; soft-deleted via `is_archived`. Cascades from session. |
| `Message` | A user or assistant turn, persisted as an ordered list of UI blocks. | Created in `_persist_messages`; replaced (not deleted) on edit/reload via `replaces` FK. |
| `TokenQuota` | One per user. Tracks `daily_usage`/`weekly_usage`/`monthly_usage` plus optional per-user limits. | `for_user(user)` get-or-creates; cron resets stale counters. |
| `SystemPrompt` | Admin-defined custom-instructions blob. At most one row may have `is_active=True`. | Standard CRUD; activation is atomic (`SystemPromptViewSet.activate`). |
| `PendingConfirmation` | An action a tool planned (a VM order) that the user has yet to confirm, with the digest of its token and the thread it was previewed in. | Created by a preview in a chat thread; withdrawn by a later turn's preview in the thread or beyond 20 outstanding; consumed once on confirmation; deleted a day after it expires. See [Confirmed actions](#confirmed-actions). |

Key relationships:

- `User → ChatSession → ThreadSession → Message`. Cascading deletes flow
  the same way, so the daily cleanup task only has to delete sessions.
- `Message.replaces` (self-FK, `SET_NULL`) implements the edit/reload
  history: superseded rows stay in the table for audit but are filtered
  out of API responses by default (`MessageFilter.qs` at
  `src/waldur_mastermind/chat/views.py:688`).
- `Message.blocks` is a JSONB list mirroring the wire NDJSON shape — see
  the [UIBlock rendering contract](#uiblock-rendering-contract) below.

```mermaid
erDiagram
    User ||--o| ChatSession : owns
    User ||--o| TokenQuota : has
    ChatSession ||--o{ ThreadSession : contains
    ThreadSession ||--o{ Message : contains
    Message ||--o| Message : replaces

    ChatSession {
        uuid uuid PK
        uuid user_id FK
        datetime created
    }
    ThreadSession {
        uuid uuid PK
        uuid chat_session_id FK
        string name
        json flags
        bool is_archived
        datetime cancel_requested_at
        int title_gen_input_tokens
        int title_gen_output_tokens
    }
    Message {
        uuid uuid PK
        uuid thread_id FK
        string role
        int sequence_index
        json blocks
        text warning
        uuid replaces_id FK
        int input_tokens
        int output_tokens
        bool is_flagged
        string severity
        json injection_categories
        json pii_categories
        string action_taken
        bool feedback_score
        text feedback_comment
        string feedback_category
    }
    TokenQuota {
        uuid uuid PK
        uuid user_id FK
        int daily_usage
        int weekly_usage
        int monthly_usage
        int daily_limit
        int weekly_limit
        int monthly_limit
        datetime daily_reset_last_at
        datetime weekly_reset_last_at
        datetime monthly_reset_last_at
    }
    SystemPrompt {
        uuid uuid PK
        string name
        text custom_instructions
        bool is_active
    }
```

`_persist_messages` (`src/waldur_mastermind/chat/views.py:304`) creates
both the user message and an assistant placeholder atomically before the
streaming worker starts. This reserves the next `sequence_index` so a
reconnecting client or rapid follow-up cannot claim the same slot.

## Streaming pipeline

When a user POSTs to `/api/chat/stream/`, the request goes through:

1. **Authorization** — `LLMConfigurationMixin.initial`
   (`src/waldur_mastermind/chat/views.py:62`) checks
   `AI_ASSISTANT_ENABLED`, the role allowlist
   (`AI_ASSISTANT_ENABLED_ROLES`: `disabled`, `staff`, `staff_and_support`,
   or `all`), and that the inference API URL/token are set.
2. **Quota validation** — `_validate_quota` blocks with HTTP 409 if the
   user is already at or above any of the three period limits
   (`src/waldur_mastermind/chat/views.py:161`).
3. **Input guard** — `_check_input` runs `InputDetectionService` and
   emits a `chat_injection_detected` / `chat_pii_detected` audit event
   for HIGH or CRITICAL findings. On guard *errors* it fails closed by
   synthesising a CRITICAL injection result
   (`src/waldur_mastermind/chat/views.py:118`).
4. **Thread resolution** — `_resolve_thread` looks up the existing thread
   (or creates a new one) and clears any stale `cancel_requested_at` flag
   from a previous interrupted stream.
5. **Prompt assembly** — `_build_llm_prompt` either builds the full
   context via `build_context` (allowed input) or a context-aware
   rejection prompt via `build_rejection_input` (blocked input).
6. **Message persistence** — pre-creates user + assistant placeholder rows
   inside `transaction.atomic()` with `select_for_update` on the thread.
7. **Streaming response** — `StreamingHttpResponse` wraps `LLMStreamer`,
   whose `__iter__` consumes from a queue fed by a daemon worker thread.

The worker runs `_run_llm_workflow`
(`src/waldur_mastermind/chat/llm_streamer.py:754`):

- Up to 5 rounds of `_stream_and_collect` → `_execute_tool_calls_worker`
  → `_extend_with_tool_results`.
- Exits early when the model emits plain text (no tool calls), when the
  user is anonymous, when cancellation is detected, or when a tool
  renders a *terminal* UI block (`ask_user_form`, or `vm_order` with
  status `preview`/`success`/`error`) that the user is expected to act
  on next.
- On the cap-hit path, forces one final text-only completion so the
  user always gets a narrated response.
- When the request carries a `confirmation_token`, it runs
  `_run_confirmation` instead: the confirmed tool, with no model call
  (see [Confirmed actions](#confirmed-actions)).

### Cancellation semantics

Cancellation is a **DB flag**, not in-memory state, because the worker
and the request that cancels it usually live in different gunicorn
processes:

- `POST /api/chat-threads/{uuid}/cancel/` sets
  `ThreadSession.cancel_requested_at` (`src/waldur_mastermind/chat/views.py:843`).
- The worker polls every `_CANCEL_CHECK_INTERVAL = 5` chunks via
  `_check_cancelled` (`src/waldur_mastermind/chat/llm_streamer.py:375`).
- The same poll detects *supersession*: a newer user message on the
  thread also cancels the in-flight stream.
- On cancel, `_persist_on_cancel` flushes whatever has streamed so far
  and persists it; the worker then drains the rest of the LLM stream
  to capture final usage numbers for accurate token accounting.
- The flag is cleared in `_finalize_thread` so the next request on the
  thread doesn't see a stale signal.

## Tool framework

Tools are the only way the LLM can read or change Waldur data. Each
tool is a `BaseTool` subclass (`src/waldur_mastermind/chat/tools/base.py`)
that:

- declares a `ToolDefinition` with a `ToolName` enum value, JSON-Schema
  `inputSchema`, short `description`, optional
  `usage_instructions` / `workflow_instructions`, and a `ToolCategory`
  (mandatory for non-meta tools);
- implements `execute(access, arguments) -> dict` returning at minimum
  `{"type": "success" | "error", "summary": "..."}` plus optional
  `data`, `ui_component`, `ui_data`. `access` is an `AccessContext`
  (`chat/tools/access.py`): the caller, their client address and their
  personal access token. A tool reads through `access.scope()` or the
  helpers built on it, so it sees what the REST views show from the same
  request, network rules included;
- self-registers on the `tool_registry` singleton at import time.

### Lazy-loading

The LLM does **not** see every tool's full schema in the system prompt.
Instead, the prompt ships a one-line catalog grouped by category, and
the LLM has exactly two tools available on turn 0:

- `search_tools(categories=[...])` — load full specs for a category.
- `ask_user(...)` — render an interactive question form to the user.

Once `search_tools` returns, `_absorb_search_tools_results` adds the
fetched names to `self._enabled_tool_names` so the next round exposes
them via `tools=...` in the OpenAI completion request
(`src/waldur_mastermind/chat/llm_streamer.py:843`). Across turns,
`_rehydrate_enabled_tools_from_history` re-populates the set from
prior `tool_calls` blocks so the LLM does not re-search for tools it
has already used (`src/waldur_mastermind/chat/llm_streamer.py:212`).

If the LLM hallucinates a direct call to an unloaded tool, the runtime
guard in `_execute_tool_calls_worker` rejects it and tells the LLM
exactly which `search_tools` call to make to recover
(`src/waldur_mastermind/chat/llm_streamer.py:982`).

### Role gating

`get_tool_set_for_user` (`src/waldur_mastermind/chat/tools/tool_sets.py:84`)
returns a list of `ToolName`s based on the caller's role:

- `STAFF_TOOLS` — VM, account, marketplace, both proposal sets, plus
  staff-only `get_user_overview` and `call_insights`.
- `SUPPORT_TOOLS` — same as staff minus `call_insights`.
- `END_USER_TOOLS` — VM, account, marketplace, proposal-researcher,
  proposal-reviewer (no `get_user_overview`).
- All three include the meta-tools (`search_tools`, `ask_user`) and
  `search_docs`.

Two tool groups also depend on the deployment rather than the role: the
HPC tools drop out where staff have allowed no FirecREST or cluster
monitor endpoint (or the session is delegated), and `search_docs` drops
out where no documentation corpus is loaded.

This filter is applied in two places:

1. The LLM-side filter (`_stream_completion` intersects
   `_enabled_tool_names` with the permitted set before sending the
   `tools` array).
2. The HTTP-side authorization boundary (`validate_tool_call` at
   `src/waldur_mastermind/chat/llm_streamer.py:77`) used by
   `ToolViewSet.execute_tool`. Without it, an authenticated end user
   could POST `/api/chat-tools/execute/` with `tool="get_user_overview"`
   and bypass the LLM-side restriction.

Tools must also re-check caller permissions internally — the framework
catches `PermissionDenied` and returns it as a structured error
(`src/waldur_mastermind/chat/tools/executor.py:62`), but the tool
itself owns the actual authorization check (e.g. raise
`PermissionDenied` if the user is not staff for staff-only data).

### Documentation search

`search_docs` (`chat/tools/docs/search_docs.py`) answers how-to questions
from the documentation of the deployed release instead of the model's
memory.

- **Corpus.** waldur-docs CI publishes `docs-corpus.jsonl.gz`: one line per
  section, with `path`, `anchor`, `title`, `breadcrumb`, `text`,
  `audience`, `requires` and an optional `boost`. `docker_build.sh`
  downloads it into `/usr/share/waldur/docs-corpus/`
  (`DOCS_CORPUS_VERSION` / `DOCS_CORPUS_URL` build args). A release build
  takes the corpus published under its own tag (waldur-docs tags the same
  version), other builds take `latest`. The package registry is private:
  CI passes `CI_JOB_TOKEN` as the `docs_corpus_token` build secret, so
  waldur-mastermind must be on waldur-docs' job token allowlist. A failed
  download leaves the image without it.
- **Loading.** `initdb` runs `waldur load_docs_corpus`. It writes
  `chat.DocSection` rows and only touches sections whose content hash
  changed. `$WALDUR_DOCS_CORPUS_PATH` overrides the path. It never fails a
  deployment: an invalid line (say, an audience this release does not
  know) is skipped with a warning, and a file that cannot be read or has
  no valid line leaves the loaded sections as they were. The tool is
  offered only while sections are loaded.
- **Search.** Postgres full-text search (weighted title > breadcrumb >
  text, multiplied by `boost`) returns the top five sections, each with an
  excerpt of about 800 characters and a link to the page on
  docs.waldur.com, under the version the corpus was built from: `/<release>/`
  on a release image, `/latest/` on any other build. `DOCS_URL` is not used:
  it is the header's link, and the bare docs.waldur.com path of a page is a
  404. Sections matching every word come first
  (`websearch_to_tsquery`); when there are fewer than five, the rest are
  sections matching any of the words. Questions rarely use the guide's own
  words: on the model's real queries in an evaluation, every-word matching
  alone put the right guide in the top five 40% of the time, the fallback
  75%.
- **Filtering.** `audience` is `all`, `staff_support` or `staff`. End users
  get `all`, support also gets `staff_support`, and staff get everything.
  `requires` lists the site configuration a section depends on. Those terms
  are evaluated by `chat/deployment_profile.py`:
  - `setting:<KEY>` and `feature:<key>` / `!feature:<key>` check a setting
    or feature flag;
  - `offering_type:<type>` holds when an active offering of that type
    exists and the type is not disabled;
  - `capability:<name>` checks a named capability (`hpc`).

  End users never get a section with an off or unknown term. Staff and
  support still get such sections, marked `enabled_here: false`: that
  value is true only when every term is known to be on. `waldur
  print_docs_requires_vocabulary` prints the valid keys, and docs CI
  validates the corpus against that list.
- **Saying "not enabled here".** Hiding a section leaves the model unable to
  tell a switched-off feature from one the portal does not have; in an
  evaluation it told users Waldur has no chat. So every result also carries
  `switched_off_here`: the features the query is about that are off on
  this portal, by name (`deployment_profile.TERM_NAMES`, falling back to
  the setting or flag description) and term. For end users they come from
  matching the query, every word, against the sections hidden from them;
  only the feature is named, never the section. For staff and support they
  come from the returned sections marked `enabled_here: false`. Terms that
  are unknown rather than off are not named. The tool tells the model to
  say such a feature is not enabled here and an administrator can turn it
  on, and to give no steps for it.
- **Without the assistant.** The search needs no LLM. `GET
  /api/docs-search/?query=…&limit=…` (`chat/docs/views.py`) runs the same
  search with the same filtering for any signed-in user, whether or not
  `AI_ASSISTANT_ENABLED` is on, and answers 503 when no corpus is
  loaded. With `MCP_ENABLED`, MCP clients also get `search_docs`
  regardless of the assistant switch.
- **Turning it off.** `DOCS_SEARCH_ENABLED` (on by default, public) removes
  the bundled documentation everywhere: no role is offered `search_docs`,
  in the assistant or over MCP, and the endpoint answers 424. Staff turn it
  off when the portal provides its own documentation to end users and the
  Waldur guides would contradict it.
- **Measuring it.** `waldur ai_assistant docs_evaluation --database NAME`
  (`chat/docs/evaluation.py`) puts the questions in
  `chat/docs/evaluation_questions.yaml` to the loaded corpus as staff,
  support, an organization owner and a project member, switching the
  settings and feature flags each question names and restoring them after.
  It scores the search through `/api/docs-search/` — where the page that
  answers ranks, and whether a role got a page it must not — and with
  `--assistant` the configured LLM's answers: did it search, is it empty,
  do its links come from the search, does it say a switched-off feature is
  not available. `--judge` adds an LLM verdict per answer, given the full
  text of every section the assistant's searches returned: are the steps
  grounded in them, is availability right, a 1–5 score. The run creates
  `docs-eval-*` users and switches settings, so it needs a database of its
  own, named on the command line. The workspace script
  `scripts/docs-search-eval.sh` builds or downloads a corpus, creates that
  database and holds the LLM token there for the run only.

### Quick prompts

`GET /api/chat/suggestions/` returns the ids of the quick prompts to offer
on an empty thread, most relevant first. The catalog is in
`chat/suggestions.py`; homeport holds the wording and icon for each id and
skips ids it does not know. An entry is offered only when all of these hold:

- **Its tools are in the caller's tool set**, computed as
  `get_tool_set_for_user(user, is_delegated(request))`, as the stream does.
  So a quick prompt never leads to a tool the caller lacks: no HPC prompts
  without an endpoint or in a delegated session, no "Search docs" without a
  loaded corpus or with `DOCS_SEARCH_ENABLED` off.
- **The portal has what it needs switched on**, written as
  `deployment_profile` terms, the vocabulary the documentation sections use:
  `offering_type:OpenStack.Instance` for creating a VM, `capability:hpc`,
  `feature:marketplace.display_software_catalog`,
  `!feature:marketplace.conceal_prices` for invoices and cost charts,
  `!feature:marketplace.catalogue_only` for creating a VM and pending orders,
  `!feature:marketplace.call_only` for proposal help and reviews, and
  `feature:marketplace.show_call_management_functionality` for call insights.
  `marketplace.hide_marketplace_from_end_users` hides "Find a service" from
  everyone but staff and support.
- **The caller has the data it is about**, for some: a paused resource, a
  pending review or a reviewer profile (`REVIEWER_PROFILES_ENABLED`), a
  draft proposal, a pending order, a credit, a resource with usage-based
  components, an HPC allocation, an open call. Pending orders are the ones
  `list_orders` shows, so also those waiting on the caller's approval. For
  staff and support, who can see the whole deployment, these checks look only
  at their own projects and organizations. Each check is one query, so the
  endpoint's cost does not grow with the caller's organizations.

Prompts about the caller's own state (a paused resource, pending reviews, a
draft proposal) come first. The endpoint sits behind the same switches as
the stream (`AI_ASSISTANT_ENABLED`, `AI_ASSISTANT_ENABLED_ROLES`).

### What the prompt says about the portal and the user

The system prompt ends with two blocks built in `chat/prompt_context.py`:

- **Platform context**, the same for every user of a deployment: the date,
  the currency, `SITE_DESCRIPTION`, the service categories with an offering
  anyone may see, what the portal offers (virtual machines, HPC, calls,
  reviewing) and the rules the model must keep: `marketplace.conceal_prices`
  (never state prices), `marketplace.catalogue_only` (nothing can be ordered)
  and `marketplace.call_only` (proposals run elsewhere).
- **Current user**, last: the user's organizations and the projects they can
  see (also through an organization role), with their role in each, at most
  10 of each with a total, terminated projects left out; and whether they
  review proposals, have a paused resource or an HPC allocation. Staff and
  support get counts only. Names are user-editable, so they sit in a block
  marked as data, one JSON-quoted entry per line, normalized, cut to 80
  characters, without angle brackets or `===` runs: a name can neither leave
  the block nor pose as another entry. No e-mail addresses or other people's
  data.

The categories and "virtual machines" come from offerings every user may see
(shared, not restricted to roles), whether or not anonymous visitors may
browse the catalogue. Calls and reviewing are named only where calls run in
Waldur, and reviewing only while a call is active.

Everything before the user block is the same for two users of the same tier,
so providers can cache it; the date sits in the platform block rather than the
persona so the cached prefix does not change every day.

## Security guards

Two detection layers, both enforced *before* any LLM call:

```mermaid
graph LR
    A[user input] --> B[InputDetectionService.check_user_input]
    B --> C{action?}
    C -->|block| D[canned/contextual rejection<br/>no LLM data call]
    C -->|redact| E[replace with redacted_text]
    C -->|warn or flag| F[add pii_warning to stream]
    C -->|allow| G[build_context]
    E --> G
    F --> G
    G --> H[LLM]
    H --> I[tool call]
    I --> J[ToolExecutor._check_injection<br/>scan tool arguments]
    J --> K{action?}
    K -- block --> L[error result<br/>fed back to LLM]
    K -- allow --> M[tool.execute]
```

### Input guard (user input)

`InputDetectionService` (`src/waldur_mastermind/chat/input_guards/service.py:28`)
runs two detectors in sequence:

- **`RegexDetector`** — pattern-match against `ALL_PATTERNS` after Unicode
  normalization (NFKC + Cyrillic/Greek/Armenian homoglyph mapping +
  invisible-character stripping + space-lookalike substitution). A
  per-deployment `AI_ASSISTANT_INJECTION_ALLOWLIST` lets specific
  phrases bypass detection if they cover ≥80% of the input.
- **`PIIDetector`** — credential and personal-data patterns with
  per-category checksums (Luhn, IBAN, national IDs) and a
  context-confidence score. Categories map to actions via
  `PII_CATEGORY_ACTION_MAP`: credentials → BLOCK, national IDs / IBAN /
  cards → REDACT, e-mail / JWT / EU VAT → WARN.

The composite `InputGuardResult.action` is the **strongest** of
injection and PII actions (`max(injection.action, pii.action)`). The
mapping into the pipeline (`_build_llm_prompt` at
`src/waldur_mastermind/chat/views.py:212`):

| Action | Effect |
| ------ | ------ |
| `BLOCK` | No LLM data call. Streams either a contextual rejection (`build_rejection_input`) or the static `build_canned_rejection`. PII-block surfaces a `w` (warning) frame to the client. |
| `REDACT` | LLM sees `pii.redacted_text` (PII spans replaced with `[<TYPE>_REDACTED]`); user sees a warning. |
| `WARN` | LLM sees the original input; user sees a warning frame. |
| `FLAG` / `ALLOW` | Pass through. `FLAG` still records the detection on `Message.is_flagged`. |

**Fail-closed**: any exception in the guard is caught in `_check_input`
and converted into a synthetic `CRITICAL` `BLOCK` result, so a misconfigured
allowlist or a bug in a detector cannot let unscanned text through.

History exclusion: messages with injection severity ≥ MEDIUM and at
least one injection category are stripped from later context windows
(`EXCLUDED_SEVERITIES` in
`src/waldur_mastermind/chat/context_assembler.py:34`). PII-only flagged
messages are kept because their stored content is already redacted.

### Tool-argument guard

Every tool call goes through `ToolExecutor._check_injection`
(`src/waldur_mastermind/chat/tools/executor.py:86`) before dispatch.
This is the second-layer defence against indirect injection (e.g. an
attacker-controlled string that the LLM passes verbatim into a tool
argument). Same detector, same fail-closed behaviour, same audit
events. A BLOCK action returns a structured error to the LLM rather
than executing the tool.

### Confirmed actions

A tool that acts for the user must not run because the model decided to:
a prompt injection or a model mistake would otherwise, say, place an
order nobody confirmed. Such a tool sets `requires_confirmation=True` on
its `ToolDefinition` and runs only on a confirmation from the user's own
request (`src/waldur_mastermind/chat/confirmations.py`). `create_vm`,
which places a marketplace order, is the one tool that does so today.

`submit_hpc_job` and `cancel_hpc_job` also act for the user but still
rely on their tool descriptions alone ("only after the user confirmed"),
so a model mistake or an injection can still submit or cancel a job;
they are to move onto this mechanism.

1. **Preview.** `plan_vm` resolves the complete order (project, offering,
   plan and its prices, flavor, image, subnet, SSH key, security groups,
   cloud-init script, attributes) and stores it with
   `confirmations.issue` as a `PendingConfirmation` for this user, this
   thread and `create_vm`. The preview card shows everything that gets
   ordered: one card field per order attribute (`PREVIEWED_ATTRIBUTES`,
   enforced by a test), plus the offering and the plan's price (unless
   the portal hides prices). A cloud-init script is flagged
   (`has_user_data`) and shown in full (`user_data`) with a folded start
   (`user_data_excerpt`). Every card field is always present, empty
   (`null`, `[]`, `false`) when unset, so a card is complete on its own;
   `preview_id` (the confirmation's UUID, not a secret) identifies the
   card in the live frame, in the stored message and on the success card
   of its order.
2. **Token.** The live `vm_order` preview frame carries
   `confirmation_token` (random, 256 bits; only its SHA-256 is stored)
   and `confirmation_expires_at` (15 minutes). The token is in `ui_data`,
   which the model never reads, and it is left out of the stored
   `Message.blocks` (`LLMStreamer._chunk_to_block`): neither the history
   replayed to the model nor the messages API contains it, and a preview
   loaded from history cannot be confirmed (the client shows it as
   expired). A preview from a later turn of the same thread withdraws the
   usable previews of the same tool from earlier turns there; the previews
   of one turn ("create web, db and cache VMs") all stay usable. A user
   keeps at most 20 usable previews: beyond that the oldest are withdrawn.
   A preview outside a chat thread (`POST /api/chat-tools/execute/`) gets
   no token, says it can be confirmed only in a chat conversation, and
   neither stores nor withdraws anything.
3. **Confirm.** The preview's Create button sends the token as the
   `confirmation_token` field of `POST /api/chat/stream/`, with the
   `thread_uuid` of the thread the preview was shown in. The view stores
   the fixed user message "Create" whatever `input` says, skips input
   screening, the token quota and the site budget (no model is called;
   the request throttle still applies), and the streamer runs the tool the
   token was
   issued for through `ToolExecutor.execute_tool(...,
   confirmation_token=...)`. It streams and persists the result as a tool
   block in that thread, so the next turn's model reads that the order
   was placed. `confirmation_token` is refused together with `mode` or
   without `thread_uuid`.
4. **Place.** `create_vm` takes no arguments. In one transaction it
   claims the confirmation with `select_for_update`, places exactly the
   stored order and marks the confirmation consumed. Before ordering it
   rechecks what may have changed since the preview: the user's access to
   the project and `ORDER.CREATE` there, that the offering is still
   available to the project, and that the plan exists with the same
   prices (an offering that gained a plan counts as changed); the order
   endpoint's own checks follow. A failed order rolls back, leaving the
   confirmation usable until it expires.

What is refused, with a `vm_order` error block and no order: no token,
a token nobody issued, another user's token (it reads as one nobody
issued), a used, withdrawn or expired token, a token for another tool or
from another thread, and a plan that changed. The same preview confirmed
twice, in two tabs or by a replayed request, orders once.

The model cannot confirm:

- Tools with `requires_confirmation` are left out of the tool catalog, of
  `search_tools` and of the function specs sent to the model.
- `ToolExecutor` refuses them without a `confirmation_token`, which only
  the stream view passes, from the request body. The model's tool calls
  go through `_execute_tool_calls_worker` without one, so a `create_vm`
  call the model makes, with whatever arguments (a token among them),
  creates nothing; nor does `POST /api/chat-tools/execute/`.
- A "yes" typed in the chat is an ordinary message: the model can only
  point the user to the Create button.
- `ToolDefinition` rejects `requires_confirmation` together with
  `mcp_exposed`, so MCP never serves such a tool.

A personal access token reaches `create_vm` only through the stream
endpoint, with a token issued to the same user in the same thread and the
PAT permissions the tool set requires. A new write tool reuses this: its
planning tool calls `confirmations.issue(..., thread=access.thread)` with
the resolved action and shows all of it, and the tool sets
`requires_confirmation`, overrides `refusal` to render its error card and
calls `confirmations.claim(..., thread=access.thread)` and
`confirmations.consume` around the action.

## Token quotas

Every authenticated user gets one `TokenQuota` row, lazy-created via
`TokenQuota.for_user(user)`. Three independent counters track usage
against three independent limits:

- `daily_usage` / `daily_limit` (resets at local midnight)
- `weekly_usage` / `weekly_limit` (resets Monday 00:00)
- `monthly_usage` / `monthly_limit` (resets on the 1st)

`get_effective_limit(period)` resolves the limit:

1. Per-user limit on the row (positive int / `-1` unlimited / `null`
   means "use system default").
2. System default setting
   (`AI_ASSISTANT_TOKEN_LIMIT_DAILY` / `_WEEKLY` / `_MONTHLY`).
3. `TokenLimit.UNLIMITED` (`-1`) if neither is set.

Two reset mechanisms run in parallel:

- **Lazy** — `ensure_periods_reset()` checks
  `<period>_reset_last_at < calculate_reset_period_start(period)` on
  every `_validate_quota` call. This is the user-facing path: a quota
  whose midnight has passed gets reset before the next request is
  allowed.
- **Cron** — three Celery tasks
  (`reset_daily_token_usage`, `reset_weekly_token_usage`,
  `reset_monthly_token_usage`) scheduled in
  `src/waldur_mastermind/chat/extension.py:23` walk the table and
  zero out stale counters even for users who haven't returned. The
  `_reset_period` helper in
  `src/waldur_mastermind/chat/tasks.py:13` is shared by all three.

Usage is recorded by the worker in `_record_usage`
(`src/waldur_mastermind/chat/llm_streamer.py:1313`). It opens
`transaction.atomic()`, takes a row-level lock via
`TokenQuota.for_user(user, lock=True)`, and calls
`add_usage(input_tokens + output_tokens)`. Title-generation tokens
(from the second LLM call that names a new thread) are accumulated
onto `self.input_tokens` / `self.output_tokens` *before*
`_record_usage` runs, so they count against the same quota.

A request that exceeds any of the three limits is rejected with
HTTP 409 and a localized message; nothing is persisted, no LLM call
is made.

### Operator notes

- Per-user overrides are managed through
  `POST /api/chat-quota/set_quota/` (staff/support only,
  `src/waldur_mastermind/chat/views.py:518`).
- Users can read their own current usage via
  `GET /api/chat-quota/usage/`. Staff/support may pass
  `?user_uuid=...` to read someone else's.
- Set the default settings to `-1` to disable a period entirely.

## System prompts

The system prompt is assembled at request time by
`build_context` (`src/waldur_mastermind/chat/context_assembler.py:109`)
from four pieces:

1. **Persona** — static, defined in
   `src/waldur_mastermind/chat/prompts/persona.py`.
2. **Generic tool instructions** — static, from
   `prompts/tool_instructions.py`.
3. **Custom instructions** — admin-supplied, see below.
4. **Scope boundary** — role-aware, built by `build_scope_boundary`.
5. **Tools section** — auto-assembled by
   `tool_registry.get_tools_prompt(tool_names)` from per-tool
   `description` and `workflow_instructions`, filtered by the caller's
   tool set.

The order is deliberate: static content first to maximize prefix-cache
hits at the LLM provider, then per-call dynamic content
(`prompts/assembly.py`).

### Custom instructions lifecycle

`_get_custom_instructions` (`src/waldur_mastermind/chat/context_assembler.py:86`)
resolves the instructions string by precedence:

1. Active `SystemPrompt.custom_instructions` (the row with
   `is_active=True`).
2. The fallback setting `AI_ASSISTANT_SYSTEM_PROMPT_CUSTOM_INSTRUCTIONS`.
3. Empty (no `=== ADDITIONAL INSTRUCTIONS ===` section is emitted).

The text is interpolated with `str.format_map(_SafeFormatDict(...))`
(`src/waldur_mastermind/chat/context_assembler.py:19`), which means:

- `{assistant_name}` → `config.AI_ASSISTANT_NAME`
- `{organization}` → `config.SITE_NAME`
- Any other `{placeholder}` is preserved literally — operators don't
  have to escape curly braces in FAQ snippets or example JSON.

### Single-active invariant

`SystemPrompt` enforces *at most one* active row via a partial
`UniqueConstraint` on `is_active=True`
(`src/waldur_mastermind/chat/models.py:515`). Activation is atomic
inside `SystemPromptViewSet.activate`
(`src/waldur_mastermind/chat/views.py:1012`): deactivate all others,
then activate the chosen row, all under `transaction.atomic()`. The
viewset is staff-only and intentionally bypasses
`LLMConfigurationMixin` so prompts can still be authored when the
assistant is disabled.

## UIBlock rendering contract

The chat doesn't stream raw markdown — it streams a sequence of typed
**UI blocks**. Each block is a JSON object with a discriminator (`k`)
plus a kind-specific payload. The stream parser, the persisted
`Message.blocks` field, and the frontend renderer all agree on the
same shape, so reloading thread history needs no conversion.

```mermaid
graph LR
    A[LLM token stream] --> B[StreamParser.parse<br/>chunk to UI block dicts]
    B --> C[ui_registry.create_content<br/>schema validate]
    C --> D[NDJSON line to client]
    C --> E[_absorb_block<br/>append to accumulated_blocks]
    E --> F[Message.blocks JSONB]
    F --> G[GET /api/chat-messages/<br/>frontend BlockRenderer]
    G --> H[per-key React component]
```

`StreamParser` (`src/waldur_mastermind/chat/parsers.py:31`) splits the
incoming token stream on triple-backtick fences, buffers ~50-char
chunks of plain markdown to reduce UI jitter, and dispatches fenced
blocks (`code`, `mermaid`) to the registry. Unknown fence tags fall
back to `code`.

Registered block kinds (see `src/waldur_mastermind/chat/components.py`):

| Key | Purpose | Has loading state |
| --- | ------- | ----------------- |
| `markdown` | Default text content (key `c`). | no |
| `code` | Fenced code block with language tag (`c`, `t`). | yes |
| `mermaid` | Mermaid diagram source. | yes |
| `load` | Skeleton placeholder while a block of kind `t` is in flight. | n/a |
| `vm_order` | VM-creation form / preview / success / error card. A live preview frame carries `confirmation_token` (never stored) and `confirmation_expires_at`. | no |
| `resource_list` | Signal to render a paginated marketplace resource table client-side. | yes |
| `homeport_nav` | Navigation links / call-to-action buttons. | no |
| `ask_user_form` | Multi-question interactive form emitted by the `ask_user` meta-tool. | no |
| `reasoning` | A thinking model's reasoning for one model call (`c`). Stored with `duration_ms`; see [Reasoning models](#reasoning-models). | no |
| `narration` | What the model said before a tool call (`c`); see [Reasoning models](#reasoning-models). | no |

Tools opt into a UI block by setting `ui_component` and `ui_data` in
their result dict; tools that omit `ui_component` rely on the LLM to
narrate the result in the next round (`StreamParser.parse_tool_result`
at `src/waldur_mastermind/chat/parsers.py:262`). Internal errors
(`type=error`) are deliberately hidden from the frontend.

The wire format uses single-character keys (`k`/`c`/`t`/...) but
`Message.blocks` stores the verbose form (`key`/`content`/`tag`/...)
so it is human-readable in the admin and queryable in JSONB. The
mapping is done by `_chunk_to_block`
(`src/waldur_mastermind/chat/llm_streamer.py:531`) and the inverse
by `blocks_to_llm_messages` (`context_assembler.py:207`) when
replaying history into the next LLM call.

## Configuration reference

*For operators.* All keys are runtime settings; see the full table in
[`docs/admin/configuration-guide.md`](../admin/configuration-guide.md)
sections "AI assistant general", "AI assistant model", "AI assistant
limits", "AI assistant conversations" and "AI assistant public chat".
Quick reference:

| Key | Type | Purpose |
| --- | ---- | ------- |
| `AI_ASSISTANT_ENABLED` | bool | Master on/off switch. |
| `AI_ASSISTANT_ENABLED_ROLES` | choice | `disabled` / `staff` / `staff_and_support` / `all`. |
| `AI_ASSISTANT_NAME` | str | Persona display name (interpolated into prompt and rejections). |
| `AI_ASSISTANT_BACKEND_TYPE` | str | `vllm`, `openai`, or `ollama`; selects defaults from `providers.py`. |
| `AI_ASSISTANT_API_URL` | url | Base URL of the inference service. |
| `AI_ASSISTANT_API_TOKEN` | secret | API token for the inference service. |
| `AI_ASSISTANT_MODEL` | str | Model name passed to the OpenAI-compatible client. |
| `AI_ASSISTANT_COMPLETION_KWARGS` | dict | Override completion params. Only the allowlist in `providers.py:ALLOWED_COMPLETION_KEYS` is honoured. |
| `AI_ASSISTANT_SYSTEM_PROMPT_CUSTOM_INSTRUCTIONS` | text | Fallback custom instructions when no `SystemPrompt` is active. |
| `AI_ASSISTANT_TOKEN_LIMIT_DAILY` / `_WEEKLY` / `_MONTHLY` | int | System-default per-user quotas. `-1` disables. |
| `AI_ASSISTANT_HISTORY_LIMIT` | int | Max past messages replayed into context. |
| `AI_ASSISTANT_SESSION_RETENTION_DAYS` | int | Cleanup cutoff for `cleanup_old_chat_sessions`. `-1` disables. |
| `AI_ASSISTANT_INJECTION_ALLOWLIST` | str | Comma-separated phrases that bypass injection detection (only when one phrase covers ≥80% of input). |
| `AI_ASSISTANT_STREAM_TIMEOUT_SECONDS` | int | Seconds a stream may go without receiving anything from the LLM or sending anything to the client before it times out. |
| `AI_ASSISTANT_SHOW_REASONING` | bool | Stream and store a thinking model's reasoning for logged-in users, and show what the model says before a tool call as narration. Off by default. Anonymous users get neither. |

## Reasoning models

*For operators.* A thinking model (for example Qwen3) reasons before it
answers, and one answer often takes several model calls. The streamer
reads the reasoning from the `reasoning` or `reasoning_content` field of
each streamed delta, whichever the server sends.

- **Logged-in users, with `AI_ASSISTANT_SHOW_REASONING` on** (it is off
  by default) get the reasoning as `{"k":"reasoning","c":"…"}`
  frames, grouped into frames of about 100 ms or 80 characters. When the
  thinking of a model call ends, `{"k":"reasoning","c":"","d":6200}` gives
  its duration in milliseconds, before any answer text or tool call. Each model
  call is saved as one `reasoning` block with its `duration_ms`, so a reloaded
  thread can show "Thought for Ns". At most 20,000 characters of reasoning are
  stored per reply.
- **Anonymous users, or `AI_ASSISTANT_SHOW_REASONING` off:** reasoning is
  neither streamed nor stored. While reasoning streams from the model, the
  client gets a `{"m":{"status":"thinking"}}` keepalive every 15 seconds. A
  model that thinks without streaming its reasoning gives nothing to send.
- `AI_ASSISTANT_STREAM_TIMEOUT_SECONDS` counts from the last chunk received
  from the model or the last frame sent to the client, so long thinking doesn't
  time out. Each request is stopped after five times that timeout overall, 10
  minutes by default, which also ends a model stuck in a reasoning loop.
- **Narration,** for logged-in users with `AI_ASSISTANT_SHOW_REASONING` on. The
  first 300 characters of each model call's text are held back. If a tool call
  comes first, the text was narration ("Let me check your
  projects…"): it is sent as `{"k":"narration","c":"…"}` and stored as a
  `narration` block, and clients show it as a status rather than as the start
  of the answer. Longer text, or text with a code block, streams as usual, and
  a short answer arrives when the call ends. Narration counts as text for the
  model history, search and the evaluators. This applies to every model, with
  or without reasoning. For anyone else, text streams as it arrives and text
  before a tool call stays in the answer.
- Reasoning is never sent back to the model, and it is left out of the
  message search text and the validation evaluators' answer text.
- Reasoning tokens are counted in `completion_tokens`, so they count
  against quotas.

Server setup:

- vLLM fills the reasoning field only when started with
  `--reasoning-parser qwen3`. Without it, thinking arrives inside the
  answer as `<think>…</think>` and is shown to logged-in users as part of
  the answer. For anonymous visitors the streamer strips the tags and
  their content. A chat template that opens the `<think>` tag in the
  prompt leaves only `</think>` in the output, which the streamer cannot
  recognise, so that setup needs the parser.
- Set the effort through `reasoning_effort` or
  `extra_body.chat_template_kwargs` in `AI_ASSISTANT_COMPLETION_KWARGS`.
  Qwen3.8 defaults to `xhigh`.
- Thinking mode needs different sampling from the vLLM defaults in
  `providers.py`:

  ```json
  {"temperature": 1.0, "top_p": 0.95, "presence_penalty": 0}
  ```

## Scheduled tasks

The Celery tasks register through `MarketplaceChatExtension.celery_tasks`
(`src/waldur_mastermind/chat/extension.py:20`). See
[`docs/admin/scheduled.md`](../admin/scheduled.md) lines 120-123 for the
generated entries. Briefly:

- `waldur-chat-reset-daily-token-usage` — daily at 00:00.
- `waldur-chat-reset-weekly-token-usage` — Monday at 00:00.
- `waldur-chat-reset-monthly-token-usage` — 1st of month at 00:00.
- `waldur-chat-cleanup-old-sessions` — daily at 02:00; deletes
  `ChatSession` rows older than `AI_ASSISTANT_SESSION_RETENTION_DAYS`,
  cascading to threads and messages.
- `waldur-chat-cleanup-pending-confirmations` — daily at 02:15; deletes
  `PendingConfirmation` rows that expired more than a day ago.

## Audit events

Defined in `EventType` and emitted from `views.py`,
`tools/executor.py` and `tools/account/explain_access.py`. Listed under
[`docs/events.md#chat`](../events.md):

- `chat_injection_detected` — HIGH/CRITICAL injection in user input or
  tool arguments.
- `chat_pii_detected` — HIGH/CRITICAL PII in user input or tool
  arguments.
- `chat_session_accessed` / `chat_thread_accessed` — emitted when
  staff/support read another user's session or thread (skipped when
  reader == owner).
- `chat_feedback_submitted` — thumbs up/down on an assistant message,
  with optional category and comment.
- `chat_access_explained` — every `explain_access` call, from the portal
  assistant and from MCP: the caller, the user asked about, the target and
  the action, never the free-text arguments.
