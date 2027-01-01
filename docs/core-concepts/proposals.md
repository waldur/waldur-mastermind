# Waldur Proposal Module

The Waldur proposal module provides a comprehensive research proposal management system that enables institutions to manage competitive resource allocation through structured calls for proposals, peer review processes, and automated resource provisioning.

## Architecture Overview

The proposal system follows a **Call → Round → Proposal → Review → Allocation** architecture that handles the complete lifecycle from call publication to resource delivery:

```mermaid
graph TB
    subgraph "Call Management"
        CMO[CallManagingOrganisation] --> C[Call]
        C --> RO[RequestedOffering]
        C --> CRT[CallResourceTemplate]
        CD[CallDocument] --> C
    end

    subgraph "Submission Process"
        C --> R[Round]
        R --> P[Proposal]
        P --> RR[RequestedResource]
        P --> AR[AwardedResource]
        RR --> AR
        P --> PD[ProposalDocumentation]
        P --> MP[Waldur Project]
    end

    subgraph "Review System"
        P --> REV[Review]
        REV --> RC[ReviewComment]
        U[User/Reviewer] --> REV
    end

    subgraph "Resource Allocation"
        P --> RA[ResourceAllocator]
        AR --> MR[Marketplace Resource]
        RA --> MR
        PPRM[ProposalProjectRoleMapping] --> MP
    end
```

### Core Models

- **`CallManagingOrganisation`**: Organizations that create and manage calls for proposals
- **`Call`**: Main entity representing calls with configuration for review settings and duration
- **`Round`**: Time-bounded submission periods, with a lifecycle after the cut-off (evaluating → deciding → results published → closed)
- **`CallWorkflowStep`**: A step of a call's evaluation workflow — ordered, named, of a code-defined kind, and how it is gated
- **`Proposal`**: Individual proposals with project details and resource requests
- **`RequestedResource`**: Specific resource requests within proposals linked to marketplace
- **`AwardedResource`**: What the allocation decision grants; starts as a copy of the requests and is what allocation provisions
- **`Review`**: Peer review system with scoring, comments, and field-specific feedback

## Call Lifecycle and State Management

### Call States

Calls progress through a simple but effective state machine:

```mermaid
stateDiagram-v2
    [*] --> DRAFT : Call created

    DRAFT --> ACTIVE : Call published
    DRAFT --> ARCHIVED : Call canceled

    ACTIVE --> ARCHIVED : Call completed

    ARCHIVED --> [*]
```

#### Call State Descriptions

| State | Description | Operations Allowed |
|-------|-------------|-------------------|
| **DRAFT** | Call being prepared by organization | Edit call details, add rounds, configure offerings |
| **ACTIVE** | Call open for submissions | Submit proposals, manage reviews, allocate resources |
| **ARCHIVED** | Call completed or canceled | View historical data, generate reports |

### Proposal States

Proposals follow a comprehensive lifecycle with review integration:

```mermaid
stateDiagram-v2
    [*] --> DRAFT : Proposal created

    DRAFT --> SUBMITTED : Submitter ready
    DRAFT --> CANCELED : Submitter cancels

    SUBMITTED --> IN_REVIEW : Review process starts
    SUBMITTED --> CANCELED : Admin cancels

    IN_REVIEW --> ACCEPTED : Positive review outcome
    IN_REVIEW --> REJECTED : Negative review outcome
    IN_REVIEW --> CANCELED : Process canceled

    ACCEPTED --> [*] : Resources allocated
    REJECTED --> [*] : Process complete
    CANCELED --> [*] : Process terminated
```

A decision held for its round's publication (see
[Held decisions](#publishing-results-and-held-decisions)) does not change the
state: the proposal stays `IN_REVIEW` with `decision_held=True` until the round's
results are published, and only then moves on as the decision says.

#### Proposal State Descriptions

| State | Description | Triggers | Actions Available |
|-------|-------------|----------|-------------------|
| **DRAFT** | Proposal being prepared | User creation | Edit, add resources, upload docs |
| **SUBMITTED** | Proposal submitted for review | User submission | View, withdraw |
| **IN_REVIEW** | Under review by experts | System/admin trigger | Review, comment, score |
| **ACCEPTED** | Approved for resource allocation | Review completion | Allocate resources, create project |
| **REJECTED** | Declined after review | Review completion | View feedback, appeal |
| **CANCELED** | Withdrawn or administratively canceled | User/admin action | Archive |

#### The applicant team

The applicant is the proposal's team as it stands: everyone holding an active
role on the proposal (`PROPOSAL.MANAGER`, `PROPOSAL.ADMIN`, `PROPOSAL.MEMBER`).
Nothing is granted through `created_by`: the author is on the team only while
they still hold one of those roles, and once removed reads, edits and submits
nothing of it.

- **Who acts for the applicant.** A step the applicant completes -- the
  response to reviews, the award response -- is completed by any current
  proposal manager. The other members read it. Nobody on the team rejects the
  proposal at such a step; a rejection is the call's.
- **The team is frozen once the award is accepted.** Adding, removing or
  changing a team role, and inviting to the team, are refused from then on,
  staff included: the people are managed on the awarded project.
- **An invitation rests on whoever sent it last.** Those who oversee the call
  see, resend and cancel the invitations to its proposals' teams. One the
  applicant made on the draft is refused once the team is frozen, until a call
  manager or staff resends it; the role is then granted in their name. An
  invitation edited by the applicant rests on the applicant again. While the
  team is frozen for the applicant, they cannot edit, cancel or delete an
  invitation that rests on a call manager or staff; their own they can still
  withdraw.
- **Joining the team ends evaluating.** Whoever joins the team of a proposal
  they evaluate is treated as for a recorded conflict of interest: their
  evaluator role on it is revoked ("Joined the applicant team."), a review in
  progress is rejected, assignments not yet answered are blocked and their open
  contributions are withdrawn. The access checks refuse team members on their
  own as well, so an offering manager on the team no longer fills their
  offering's technical assessment, and a panel member on the team reads the
  proposal as an applicant.

##### One proposal manager per proposal

`Call.single_proposal_manager`, off by default, keeps one proposal manager on
every proposal of the call. Granting `PROPOSAL.MANAGER` then hands the proposal
over, however the role is granted -- directly, by an accepted invitation, by an
approved request or by restoring a role:

- the new manager becomes the applicant (`created_by`), whom the organisation's
  limits on active proposals and projects count;
- a conflict of interest is recorded for the previous applicant, so that they do
  not rank or evaluate the proposal once off its team either;
- the previous manager stays on the team as `PROPOSAL.ADMIN`, for at least as
  long as they were to manage it;
- other open invitations to the manager role are canceled, as each would hand
  the proposal over again;
- the new and the previous manager are mailed (`proposal_manager_changed`), and
  so is the previous applicant when they managed the proposal no longer; the
  `proposal_manager_changed` event names all of them.

Who may grant the role, and until when, is as on any proposal: the team rules
above. The new manager has to meet the call's restrictions on who may apply.
While a proposal is under evaluation, a hand-over to somebody at the
organisation's limit is refused, and once the award is accepted any is. The grant and the hand-over are one
transaction: refused or failed, neither happens.

The team reads the applicant's name, email and organisation, but none of their
other personal details, as a teammate may have made them the applicant.

The setting cannot be switched on while undecided proposals have several
managers; the refusal says how many. It is locked on the call row, as a grant is,
so a grant made at the same moment is either counted or hands over. Proposals
show it as `call_single_proposal_manager`.

#### Project details the call asks for

Each call has a field configuration (`CallProposalFieldConfig`, exposed as
`proposal_field_config` on the call) that marks the project summary,
description, science fields and supporting documentation as required,
optional or hidden. Submission, and resubmission of changes that unlock a
field, refuse a proposal whose required fields are empty.

- **Science fields.** A proposal names up to 20 research fields
  (`science_fields`), each a science sub-domain with a share in whole percent,
  in the applicant's order. A draft may be saved with shares totalling less
  than 100, never more; submission refuses fields that do not total exactly
  100, whether the field is required or optional. The field with the largest
  share, the first listed on a tie, is the primary one (`is_primary`): its
  sub-domain routes the proposal to a panel. Proposals are filtered by any of
  their fields with `science_domain_uuid` and `science_sub_domain_uuid`.

- **Minimum number of supporting documents.** While supporting documentation
  is required, `minimum_supporting_documents` (1 by default, never below 1)
  says how many documents the proposal needs. A proposal with fewer is refused
  with a message naming both numbers, and its `can_submit` reports the same
  message, so the form can show what is missing. The minimum is ignored while
  the field is optional or hidden.
- **Accepted document formats.** `supporting_documentation_types` restricts
  supporting documents to some of the formats accepted everywhere (`pdf`,
  `png`, `jpeg`, `doc`, `docx`, `odt`); empty, the default, accepts them all.
  An upload in another format is refused, and so is submitting a proposal that
  holds one, with `can_submit` naming the files to remove. Whatever the
  setting, a supporting document's content must be the format its extension
  names: a DOCX renamed `.pdf` is refused even where both are accepted, and a
  `.doc` must be a Word document, not another Office compound file.
- **Labels.** `labels` gives the call its own words for the fields: `name`,
  `project_summary`, `description`, `science_fields`,
  `supporting_documentation`, `contact_emails`, and `panel` for the panel
  evaluating the proposal, each of at most 60 characters. Only the labels a
  call set are reported; clients show their own, translated default for the
  rest. An update changes only the labels it names, and a blank label returns
  the field to the default. Labels may change at any time, proposals or not.
  The call's exports, the proposal PDF, the mail about requested changes, the
  submission messages and the panel events use them. Where a label repeats
  another column of an export, the later column is numbered: `Proposal ID (2)`.
- **Tightening is locked once the call has proposals.** A field cannot be made
  required, the minimum cannot be raised, and the accepted formats cannot
  narrow, while the call has proposals:
  drafts that were complete would stop being submittable without anyone
  telling their applicants. Loosening is always allowed. Duplicate the call to
  run a stricter round; duplication and call export and import both carry the
  field configuration, minimum, formats and labels included.

### Review States

Reviews maintain independent state for tracking progress:

```mermaid
stateDiagram-v2
    [*] --> IN_REVIEW : Review assigned

    IN_REVIEW --> SUBMITTED : Review completed
    IN_REVIEW --> REJECTED : Closed unsubmitted (see below)

    SUBMITTED --> [*] : Review processed
    REJECTED --> [*] : Assignment ended
```

A review still being written is closed (rejected) when:

| `rejection_cause` | Why |
| --- | --- |
| `declined` | The reviewer, or staff for them, declined it. |
| `expired` | Its deadline passed. |
| `withdrawn` | The reviewer joined the proposal's applicant team. |
| `proposal_decided` | The proposal was accepted, rejected or canceled, by whichever path. |

Closing on a decision happens when the proposal's state changes, so a decision
held until its round publishes closes the reviews only once it is released; a
proposal sent back to its applicant stays in review, and so do its reviews. Its
review assignments not yet answered lapse (`expired`) at the same time. Submitted
reviews are left as they are, and reviewers are not emailed: the closure is logged
on the review's history, naming no actor, and the review's open contribution is
withdrawn, on whichever step it sits. A proposal withdrawn by its applicant closes its reviews
and assignments too, as it always did.

## Rounds and Evaluation Policy

### What a round holds

A round is a submission window. Its scheduling fields are:

| Field | Meaning |
| --- | --- |
| `start_time` | Submissions open |
| `cutoff_time` | Submissions close |
| `review_duration_in_days` | How long an individual review may stay open before it expires |
| `allocation_date` | The date granted projects start when the allocation decision uses a fixed date |

A round's status (`scheduled`, `open`, `ended`) is derived from `start_time` and
`cutoff_time`; it is not stored. Proposals can be created and submitted only while
their round is open. After the cut-off the round has a stored lifecycle, described
in [Round lifecycle after the cut-off](#round-lifecycle-after-the-cut-off).

When evaluation starts is the call's `evaluation_start`:

- `on_submission` (default) — submitting creates the proposal's workflow step
  instances and activates the first enabled step at once.
- `at_cutoff` — every proposal stays `submitted` until its round's cut-off; an
  hourly task (`start_evaluation_for_closed_rounds`) then starts them together,
  so a round is evaluated as one batch. It cannot be changed while the call has
  proposals that are submitted or in review.

A round can be deleted only while it has **no proposals at all**, in any state.
Rejected and cancelled proposals are outcomes of the round and keep it; deleting
the round would delete them with it. `ProtectedRoundSerializer.has_proposals`
tells clients whether deletion is possible; it counts every proposal, including
those the viewer cannot see.

### Call team: per call or per round

A call names its panel members and reviewers in one of two places, set by the
call's `team_scope`:

- `call` (default): on the call, the same people for every round
  (`CALL.PANEL_MEMBER`, `CALL.REVIEWER`).
- `round`: on each round, its own (`ROUND.PANEL_MEMBER`, `ROUND.REVIEWER`),
  granted at `/api/call-rounds/{uuid}/add_user/` and listed at
  `/api/call-rounds/{uuid}/list_users/`. Each round also has its own panel
  chair and vice-chair (`/api/call-rounds/{uuid}/set_panel_chairs/`) and its
  own reviewer pool: an invitation names the round (`round`), and the pool is
  listed per round with `round_uuid`. `/api/call-rounds/{uuid}/copy_team/`
  copies another round's team.

Call managers are named on the call in both cases and run every round. Who
may change a round's team is whoever may change the call's: the call's
`CALL.CREATE_PERMISSION` and friends, held on the call, its managing
organisation or the organisation.

Access does not depend on the setting. What a panel member or a reviewer is
for is a permission their role carries -- `PROPOSAL.EVALUATE` for the panel,
`PROPOSAL.REVIEW` for the reviewer pool -- checked on the proposal's round and
on its call, as an organisation owner's and a project admin's permissions are
checked on a project and its organisation. A panel member granted on one round
reads that round's submitted proposals and no others; one granted on the call
reads every round's. A custom call role carrying one of these permissions
counts the same way. A site-wide grant puts nobody on a call's team.

The setting decides only where the roles may be granted: a panel member's or a
reviewer's role on the call is refused while the team is per round, and one on
a round while it is the call's. `team_scope` can be changed only before any
round of the call has begun evaluation (past its cut-off, or with a proposal
whose workflow has started), and set to per round only once the call has a
round to take its team. Changing it moves the team: to per round, only the
rounds named in `team_rounds` get the call's panel members, reviewers, panel
chair seats and accepted reviewer pool, and no round does when none is named.
Being on a call's team is not a reason to read a round's proposals: a round's
team is given round by round, once its members may read them (on EuroHPC
calls, once their contract for that cut-off is signed). Back to the call, the
call gets everyone any round had, and the seats of the first round that named
them. A moved role keeps its expiry: the
latest of the person's grants, none if any of them was permanent. A change
that would give someone a role they could not be given directly -- a
suspended reviewer, a deactivated user, someone the round's restrictions turn
away -- is refused with who and why, and nothing moves: fix those first, or
switch to per round naming no round, which grants nothing, and give each
round its team as it is ready. Unanswered
pool invitations at the level left behind expire, to be sent again where the
team now is. Moving the team to the rounds also cancels the call's open
invitations to a panel member's or a reviewer's role: accepting one would be
refused.

A call's panels stay defined on the call. On a call whose team is per round,
a panel's members for a proposal are those who also sit on the panel of the
proposal's round. Its rosters are kept when someone's round role ends: they
sit on their panel again once given the next round, and count for no round
they were not given. On a call whose team is named on the call, revoking the
panel member role still takes its holder off the call's panels.

A panel's chair follows the same rule. On a call whose team is named on the
call, the panel names one chair for every round (`CallPanel.chair`). On a
call whose team is per round, each round names its own
(`CallPanelRoundChair`, set with
`/api/call-rounds/{uuid}/set_domain_panel_chair/` and listed as the panel's
`round_chairs`), and the panel's own chair stays empty: one person may chair
a panel in one cut-off and another the same panel in the next, and a chair
of one round chairs nothing in another. A round's chair is one of the
panel's members holding the panel member role on that round and, on a call
requiring expert contracts, a contract signed for it. The seat is cleared
when the round role is revoked or the member leaves the panel, and a chair
replaced or cleared loses the evaluator roles held as the panel's chair on
that round's proposals. Switching the team to per round seats each panel's
chair in the rounds named where they hold the role (and, where required,
a contract for the round); switching back makes the chair of the panel's
first round its chair for every round, which widens that person's reach to
all rounds; copying a round's team copies its chairs where the target names
none, under the same role and contract rules. Upgrading a call that is
already per round seats each panel's chair in every round where they hold
the panel member role, so access does not change.

### Expert contracts

An office that may give experts access to a round's proposals only once
their contract is fully signed keeps the contracts in the call:
`/api/proposal-expert-contracts/`, written by those who may change the
call's configuration (`CALL.UPDATE` on the call or its managing
organisation). A contract names the expert, the call and a round (null for
the whole call), and carries each party's signature date,
`expert_signed_on` and `ju_signed_on` (the call's managing side), the
derived `signed_on` -- the later of the two once both are recorded, empty
until then -- `reference` and `notes`. Writing `signed_on` alone, as older
clients do, records both signatures on that date; clearing it clears both. Each expert has one per round, and one for the whole
call; each round's are separate, since an expert of one cut-off may apply in
the next.

- `is_signed` and `has_access` (the expert holds a panel member's or a
  reviewer's role where the contract covers) are filterable, so
  `is_signed=true&has_access=false` lists who may now be given access.
- `uncontracted/?call_uuid=…[&round_uuid=…]` lists the panel members' and
  reviewers' roles held without a signed contract covering them: given ahead
  of the contract, granted before the call asked for contracts, or whose
  contract was unsigned since. Nothing is revoked on its own, but such a
  role opens nothing (below).
- `experts/?call_uuid=…[&round_uuid=…]` lists, one row per expert and round,
  what each expert was named for there (`assignments`: panel member,
  reviewer, panel chair or vice-chair seat, evaluator role on a proposal),
  the contract covering it with both signature dates, `contract_state`
  (`not_required`, `none`, `sent`, `signed`) and `pending`: the
  assignments wait for a signed contract.

With `requires_expert_contract` on the call (off by default):

- Experts may be pre-assigned: a panel member's or a reviewer's role on a
  round or on the call, a panel chair or vice-chair seat, and an evaluator
  role on a proposal, such as a rapporteur's, are given before the expert's
  contract is signed. Such an assignment is pending: it is kept and listed,
  but opens nothing, counts for no step and is told of nothing (below). A
  role on the call waits for a contract for the whole call; on a round, for
  one for that round or for the whole call. Copying a round's team and
  moving the call's team copy and move pending roles too. Call managers and
  offering managers (technical reviewers) need no contract.
- Recording the second signature activates every pending assignment of the
  expert the contract covers, on its own: another expert's contract is not
  waited for. The expert gets one mail (`expert_assignments_activated`)
  listing what opened, and the call's feed logs
  `expert_assignments_activated`, naming who recorded the signature
  (`recorded_by_uuid`). A contract signed again after another already
  covered the round activates nothing new.
- A pending reviewer is in the reviewer pool, accepted, but given no review
  work in a round until a signed contract covers it:
  `CallReviewerPool.objects.eligible()` leaves them out of generated,
  manual, imported and reassigned assignments and of the pool counted for
  staffing; a batch made for them is not sent; and an assignment sent
  anyway opens nothing (`get_assigned_proposals`). Nor is a review created
  for them by hand. An accepted reviewer pool invitation gives its reviewer
  role once the contract is recorded as signed.
- A pending evaluator role is not told of when given (no
  `proposal_role_assigned` mail) and does not count toward the assignment
  step's `min_holders`; the candidates of an evaluator role carry
  `awaits_expert_contract` for whoever picks them -- null, for a role
  anyone may hold, to those who do not oversee the call's evaluators.
- A signature date cannot lie ahead. Two signatures recorded at once are
  both kept, and only the request recording the second activates; rounds
  already closed are left out of what it reports.
- A pending panel member or reviewer is left out of the recipients of the
  call's notification rules and of the round-start mail, of a step's
  contributors and completers, of the call's panels list, and of the
  holders counted when the call checks it can staff a role or a step.
- The contract is also checked whenever a role is used, not only when it is
  granted. A panel member, or the holder of an evaluator role, with no signed
  contract covering the proposal's round -- one for that round or for the
  whole call -- reads none of the round's proposals through the role: not as
  the panel, not from a panel chair seat, not through a step of the panel or
  of the evaluator role, not in its discussions, and is not told of them as
  such. Anyone the call lets in only through a role on it or its rounds --
  a panel member, an evaluator, a pool reviewer -- is listed in a round no
  contract of theirs covers only the proposals they may open (a reviewer:
  those they review); in a round one covers, every proposal, as on a call
  requiring no contract. Staff, support, the call's managers and whoever
  the call's customer, its call managing organisation or a site-wide grant
  lets see the call are listed every proposal, even if they also hold an
  expert role on it. The role is kept and listed for the call's managers,
  but a round whose panel members all lack a contract is shown to them as
  not yet staffed. Recording the signature gives the
  access at once; unsigning or deleting the contract takes it away again.
- The slots such an expert already has on the round's steps -- the
  completer's form of a step their evaluator role completes included --
  lapse while no signed contract covers the round, and reopen once one
  does, shortly after the change is saved, through a background job that is
  retried should it fail. Switching `requires_expert_contract` on or off
  settles the call's slots and discussions the same way. A form a call
  manager filled in is theirs, and stays open. The completer's form of a
  step the panel or its chair completes is not settled: it is left as it
  is, but its holder may not answer or submit it without a contract.
- A contract change never completes a step, even when the slot it ends was
  the last open one. The call's managers see the lapsed ("paused")
  contributions and the evaluators' missing-contract badge, and complete the
  step when they choose, as with any other missing work. The step's
  deadline still applies.
- An expert who had no slot when the step started -- they had no contract
  then -- opens one on demand once their contract is signed, as anyone
  assigned mid-step does.
- Should the background job give up after its retries, an error is logged,
  and the slots it left unsettled stay so until the contract changes again
  or a manager switches the setting off and on again.
- Such an evaluator role still lists under
  `/api/proposal-role-assignments/` with `awaits_expert_contract: true`; its
  `conflict_check` is null, and `confirm_no_conflict` is refused until the
  contract is signed. Reporting a conflict stays possible.
- A reviewer reads through their own reviews and assignments, which a
  pending reviewer is not given.

Contracts travel with exports and imports; duplicating a call keeps the
setting but not the contracts, which are for the source call's rounds.

### What a panel member reads

A call's `panel_reads` says which proposals a panel member reads as the panel:

- `all` (default): every submitted proposal of the rounds they sit for.
- `own_panel`: only the submitted proposals routed to a panel they sit on or
  chair (`Proposal.panel`). Whoever holds the panel chair or vice-chair seat
  of the round, or of the call on a call whose team is the call's, still reads
  every proposal of the round: the panel of panels, such as the Super Panel of
  Regular Access. A proposal not routed to any panel is read by the seats and
  the call's managers only, as is the round's ranking and its meeting notes.

Sitting on a panel opens nothing by itself: only someone holding the panel
member role for the proposal's round counts. The same rule decides who acts
on a step through the panel member role, who is mailed about it, and who
sees the proposal's applicant team.

### Panels

A call may route its proposals to panels (`CallPanel`: `key`, `name`,
`description`, `order`, `chair`, `members`, `science_domains`,
`science_sub_domains`), such as the Domain Panels of Regular Access. They are
managed at `/api/proposal-protected-calls/{uuid}/panels/` by whoever may update
the call, and read by them and by the call's panel members; not by its
reviewers.

- Members must hold the call's panel member role, and the chair must be a
  member. Losing the panel member role takes the user off the call's panels
  and clears them as chair.
- Within a call no science domain, and no sub-domain, is mapped to two panels.
- When a proposal's evaluation starts (on submission or at the cut-off) it
  goes to the panel mapping the sub-domain of its primary science field (the
  largest share, the first listed on a tie), else the panel mapping that
  sub-domain's domain, else to none. The fields read are those last saved, so
  an applicant's edits before submission decide the panel. The routing is logged as
  `proposal_panel_changed`.
- A proposal no panel covers, or one without science fields, is logged as
  `proposal_panel_changed` too, naming the sub-domain, when the call has
  panels. While it is evaluated without a panel, those who manage the call
  have a `set_panel` task for it in `/api/proposal-my-tasks/`, due with the
  running step that is due first; it goes once a panel is set or the
  allocation is decided. A submitted proposal waiting for the cut-off has none
  yet: it is routed when its evaluation starts.
- `POST /api/proposal-proposals/{uuid}/set_panel/` moves a submitted proposal.
  Allowed to those who manage the call and to the completer of the
  proposal's running assignment step that assigns a panel-based role (the
  call's panel chair in Regular Access); never to the applicant team. The
  panel chair the workflow assigned, while they have done nothing on the
  proposal yet, is revoked with the move ("Moved to panel X.") and told so,
  and a running assignment step assigns the new panel's chair. Any other
  holder of a panel-based role -- assigned by hand, or a chair who has
  contributed, completed a step, assigned someone or requested changes --
  refuses the move with the reason: revoke them first. Logged as
  `proposal_panel_changed`.
- Two evaluator role eligibilities follow the panel: `panel:chair` (the chair
  of the proposal's panel) and `panel:member` (its members). Staffing warnings
  on the role count the call's smallest panel.
- When an assignment step starts, each of its roles with `panel:chair` and at
  most one holder is given to the proposal's panel chair, who confirms having
  no conflict of interest when the step asks for it. A chair who cannot take
  the proposal is not assigned, and the step says why.
- `panel_uuid` and `panel_name` on a proposal are shown to whoever sees who
  evaluates it, never to the applicant team. Proposals and rankings filter by
  `panel_uuid`.
- A panel with proposals cannot be deleted. Panels travel with exports,
  imports and duplicates of the call by the code and name of each domain,
  without their chair and members. On import a domain is matched by both: one
  whose code this portal gives another name is skipped with a warning, so a
  portal with another taxonomy never routes a panel to the wrong domains.
  Older documents that give codes alone are matched by code, with a warning.

### Where evaluation policy lives

Review and allocation policy is configured per call, on its workflow steps
(`CallWorkflowStep`). The call manager composes the workflow from ordered,
named steps, each of one of four code-defined kinds, and a kind may appear any
number of times:

| Kind | Behaviour | Outcome sets |
| --- | --- | --- |
| `applicant_action` | The applicant fills in a form or answers, e.g. accepts the award | `submitted`, `acceptance`, `done` |
| `assignment` | Someone picks the people who act later | `done` |
| `assessment` | Assigned people assess, e.g. technical assessment, peer review | `reviewed`, `feasibility`, `done` |
| `decision` | One completer picks an outcome, e.g. eligibility, panel, allocation | `approval`, `eligibility` |

`GET /api/proposal-protected-calls/workflow_step_kinds/` lists the kinds with
their outcome sets, default completer and the step fields that apply to them.
A proposal walks its call's enabled steps by `order`; a negative outcome
(`ineligible`, `infeasible`, `declined`) rejects it, or cancels it on a step
with `on_negative=cancel`, and passing the last step allocates it.

| Setting | Meaning |
| --- | --- |
| `key`, `name`, `description` | Identifier within the call (fixed once created), and what the call manager calls the step |
| `kind`, `outcome_set` | Behaviour of the step, and which of its kind's outcome sets it is completed with |
| `order` | Position in the workflow; inserting at a taken position moves the later steps down |
| `on_negative` | `reject` (default) or `cancel` the proposal on a negative outcome |
| `is_allocation_decision` | The decision step that settles the award; a call is activated with exactly one enabled |
| `is_enabled` | Whether the step runs; the allocation decision cannot be disabled |
| `duration_in_days` | Step deadline, counted from when the step starts |
| `completer` | Who acts on the step (call manager, offering manager, reviewer, panel member, applicant) |
| `checklist`, `checklist_required` | Evaluation form for the step, and whether it must be answered |
| `min_reviewers`, `min_score_threshold` | Completion gates: the step cannot be completed until enough reviews are in and their average reaches the threshold. They never decide on their own |
| `passing_score_total`, `passing_score_per_criterion` | On an assessment step only: the passing line, below which a proposal is marked for the call team. It blocks and rejects nothing |
| `blind_review`, `requires_coi_confirmation` | Evaluator isolation and conflict-of-interest attestation |
| `applicant_visible` | Whether the applicant sees the step |
| `transition_mode` | `automatic_on_completion` advances to the next step when this one is completed; `manual` waits for a separate advance |
| `include_award_response`, `allocation_time` | On the allocation decision only: whether the applicant must accept the award (an `award_response` step right after it), and whether allocation happens `on_decision` or on the round's `allocation_date` (`fixed_date`) |
| `decides_automatically`, `automatic_decision_guard` | On the allocation decision only: approve as the system, with the award as requested, when a proposal reaches the step; a refused approval (score threshold, budget, missing amounts, award limits the offering cannot order, nothing guarding it) is left to the call managers. The guard says what stops an unsuitable proposal: `earlier_step` (default) needs an enabled earlier step that can reject it, decided on the proposal's path; `provider_fulfilment` needs a person at the provider to act on every order the award places on each accepted offering — the provider reviews it (Basic, site agent, Script with `auto_approve_marketplace_script` off) or a helpdesk ticket fulfils it (Support). Remote offerings never qualify: the system robot approving the orders is let through the provider review |

A new call is seeded with the steps that were once a fixed catalogue, in order:
`administrative_check`, `technical_assessment`, `expert_review`,
`panel_review`, `allocation_decision`; `award_response` is added by
`include_award_response`. For one release the API keeps the old names as
aliases: `step` for `key` (read and write), `responsible_role` for
`completer`, and `?step=<key>` next to `?step_uuid=` on the step checklist
actions.

A duplicated call uses the source call's step forms and application form
(`compliance_checklist`). With `copy_forms` on the duplicate request it gets
its own copies instead, named `<form> (<new call>)`, of the call's
organization and the new call's own ([A call's own forms](#a-calls-own-forms)):
the application form always, the step forms when
`copy_workflow_steps` is set. A form two steps use is copied once and both
steps use the copy. Answers are never copied.

Each step also carries notification rules (`CallWorkflowStepNotificationRule`):
on a trigger (`step_started`, `step_completed`, `step_rejected`,
`step_expired`, `deadline_approaching`) mail an audience. A rule addressed to
the applicant (or to the responsible role of a step the applicant
completes) lists in `notified_proposal_roles` the proposal roles whose
holders are told, for example only `PROPOSAL.MANAGER`. Left empty, it reaches
the proposal's whole team as it stands. The applicant side gets one message
with every recipient in To; other audiences get a private copy each.

A call may word the mail it sends itself (`CallNotificationOverride`,
`proposal/notification_overrides.py`): a subject, a text body and an HTML body
per mail type (`MAIL_TYPES`) and audience (`variant`: the step mail has one for
the applicant and one for the call team). The step mail may also be worded for
one step (`workflow_step`), for example a response step that tells the
applicant how many days they have to rebut. A mail is sent in the first
enabled wording of:

1. the step's own wording, for the step mail of that step;
2. the call's wording;
3. the portal's (a staff override, `NotificationTemplate`);
4. the template shipped with Waldur.

The deployment's notification switch still decides whether the mail is sent at
all. A wording is rendered in a sandbox with the very context the recipient's
mail has (already masked for them) and only the variables documented for its
mail type, which `notification_mail_types` lists. Saving a wording renders it
against an example context and refuses any name that is not a variable of its
mail type, including names inside a branch the example never takes, names a
`for` or `with` binds used outside its block, and keys a mapping variable or a
loop's item lacks. A variable another audience of the same mail has (the call
team's `outcome`, in the applicant's wording) is accepted and renders empty.
Import does not check names, so a call's wording travels as it is; saving and
draft previews check only the fields that differ from the stored wording of the
same scope, so such a wording can still be switched off and previewed.

`notification_preview` renders a mail on the synthetic proposal of a dry run,
`notification_preview_draft` a draft of the wording, and
`notification_preview_send` mails either to the requesting user only, with a
`[Preview] ` subject. Duplication, export and import carry the wording. A step's
wording names its step by key, and is copied only together with the steps.

`contribution_submitted` fires once per contribution handed in (an offering's
assessment, a review, a report, again after it was reopened). Its mail never
names who handed it in; recipients who read the step's dashboard labels are
told how many contributions are in, the applicant is not.

`contribution_declined` fires once per contribution its contributor declines;
a contribution the call's managers withdraw, or a slot its delegate hands back,
is not announced. Its mail never names who declined. A new step whose
contributors are named people tells the call managers by default, and on a
panel step the panel chair too. A step of assigned reviewers does not: a
reviewer sends back the review itself, which `review_rejected` announces. The
bundled call templates carry the same rule on each such step; the EuroHPC
templates also tell whoever assigns that step's contributors, so the one who
has to find a replacement hears of it.

On a step assessed per requested offering, each offering has one contribution
of its own, filled by its team. An offering may hold further assessments, one
per person, marked `is_additional`. They are shown and exported beside the
offering's own, under the name of whoever wrote them where the viewer may know
it, and belong to their author alone. They arrive by import
(`import_structure` reads `is_additional` on a contribution, together with its
offering and contributor), or, on a step with `allows_additional_assessments`
(off by default), from any member of the offering's team while the step is
active and its deadline has not passed, unless the offering's own contribution
was withdrawn (`add_assessment`; the author takes an open one back with
`decline_contribution`). An open additional assessment does not hold the step,
unless it was reopened to be revised. The additional assessments of someone
found to have a conflict of interest, or who joins the applicant team, are
withdrawn from the active steps, submitted ones too, and from a completed step
once it is active again. Where one of them, or one its author takes back, stood
in for an offering whose own contribution was withdrawn, that own contribution
is open again: the step does not complete with the offering unassessed. The
applicant cannot add anyone on a requested offering's team to the proposal's
team once it is submitted; the call's managers can.

One submitted assessment of an offering stands on its own. Of several, whoever
completes the step picks the one that stands (`pick_assessment`): a call
manager for any offering, an offering manager for their own, and any other
completer unless they are on the team of a rival offering. The step's
outcome, the contributions it requires, recommended amounts and conditions come
from the assessment that stands; the others stay on record. Until each such
offering has its pick, the step does not complete, on its contributions either;
it can still be declined. Submitting another assessment of the offering, or
reopening the picked one, clears the pick while the step is active. A step
already completed when it was imported keeps its outcome without a pick. Each
pick is logged as `proposal_assessment_picked`, with who made it and when. Each
contribution says whether it stands (`stands`), so that a team that may not
read the one picked still learns that its own was not.

A call copies the holders of the proposal roles in `Call.applicant_cc_roles`
(for example `PROPOSAL.MANAGER`, the principal investigator, and
`PROPOSAL.ADMIN`) on every mail to the applicant: state changes, step mails to
the applicant, requests for changes, cancellation and deadline reminders. Only
the proposal's current team is copied, each address once, and never on mail
to any other audience.

A step's `status_labels` name it per audience: `applicant`, `evaluators`,
`call_team` (call managers, staff and support) and `offering_team` (the
offering teams, on the steps they work on). The call team's and the offering
teams' labels fall back, state by state, to the evaluators'. Labels other than
the applicant's may show counts of the step's work: `{invited}`, `{accepted}`,
`{declined}`, `{submitted}`, `{expected}`, `{reports_submitted}`,
`{reports_expected}`; any other placeholder is refused.

```mermaid
graph LR
    subgraph "Round (scheduling)"
        ST[Start Time] --> CT[Cutoff Time]
        RD[Review Duration]
        AD[Allocation Date]
    end

    subgraph "CallWorkflowStep (policy, per call)"
        EN[Enabled / Duration] --> GT[Min Reviewers / Min Score]
        GT --> TM[Transition Mode]
        TM --> AT[Allocation Time:<br/>on_decision / fixed_date]
    end
```

### How long a granted project runs

When a proposal is allocated, the project's end date is decided in this order:

1. **The call's fixed duration** (`Call.fixed_duration_in_days`), whenever it is set.
   Prepaid subscription lengths requested under the call are capped to fit inside
   it, and resource end dates are clamped to the project's.
2. **The longest awarded prepaid subscription**, when the call sets no fixed
   duration — measured over the proposal's `AwardedResource` rows once the award
   exists (see [Awarded resources](#awarded-resources)), and over its requests
   before that.
3. **No end date**, when neither applies: the project runs until someone sets one.

## Round Lifecycle and Results Publication

### Round lifecycle after the cut-off

Before its cut-off a round has no stored state. Once the cut-off has passed,
`Round.lifecycle_state` (`RoundLifecycleStates`) records where the round stands:

```mermaid
stateDiagram-v2
    [*] --> evaluating : cutoff passed
    evaluating --> deciding : start_deciding
    evaluating --> results_published : publish_results
    deciding --> results_published : publish_results
    results_published --> results_published : publish_results again
    results_published --> closed : complete
    closed --> [*]
```

`evaluating` is entered by `utils.start_round_evaluation`, a conditional update
that exactly one caller wins: the hourly tasks
`proposals_for_ended_rounds_should_be_cancelled` and
`start_evaluation_for_closed_rounds`, closing a round early (`close_round`), and
the first lifecycle action on an ended round that the sweep has not reached yet.
The other transitions are call-manager actions in `round_lifecycle.py`, exposed
on `ProtectedCallViewSet`:

| Action | Endpoint (POST) | Transition |
| --- | --- | --- |
| Start deciding | `/api/proposal-protected-calls/{uuid}/rounds/{round_uuid}/start_deciding/` | `evaluating` → `deciding` |
| Publish results | `/api/proposal-protected-calls/{uuid}/rounds/{round_uuid}/publish_results/` | `evaluating`/`deciding` → `results_published`; retries held decisions in `results_published` |
| Complete | `/api/proposal-protected-calls/{uuid}/rounds/{round_uuid}/complete/` | `results_published` → `closed` |
| Record adoption | `/api/proposal-protected-calls/{uuid}/rounds/{round_uuid}/record_adoption/` | No transition; any time after the cut-off, or only in `deciding` when the call requires adoption |

All four take the permissions of `close_round` (`CLOSE_ROUNDS` on the call or
its managing organisation) and require an active call. Each transition records
its timestamp (`evaluation_started_at`, `deciding_started_at`,
`results_published_at` with `results_published_by`, `closed_at`) and emits an
event (`round_evaluation_started`, `round_decision_started`,
`round_results_published`, `round_closed`) against the managing organisation.
These fields are the round's own history: duplicating, exporting or importing a
call starts its rounds without them (`Round.LIFECYCLE_FIELDS`).

### Publishing results and held decisions

`Call.publish_results` (`ResultsPublication`) decides when an applicant learns
the allocation decision:

- `immediately` (default) — each decision is announced and carried out as it is
  made.
- `with_round` — a decision on `allocation_decision` (completion, rejection or
  expiry) is recorded on its step instance, but `Proposal.decision_held` is set
  and nothing else happens: no step notification, no state change, no award
  response step, no allocation. `Round.withholds_results` is true while the call
  is `with_round` and the round is neither `results_published` nor `closed`.
  The decision locks the round row, so a decision and the round's publication
  serialise.

`publish_results` releases every held decision of the round through
`workflow_service.release_held_decision`, as if it had just been made:
negative outcomes reject the proposal, a lapse goes where an unheld lapse goes,
an approval continues to `award_response` or, at the end of the workflow,
accepts and provisions. The applicant gets the notification an immediate
decision would have sent. A manual `transition_mode` does not park a released
decision again: publication is the call manager's confirmation.

- **Undecided proposals.** On a `with_round` call, publishing is refused with
  `400` and `undecided_count` while a proposal of the round is under evaluation
  with neither a held nor a taken decision. Sending `force: true` with a
  non-empty `reason` publishes anyway; the reason is stored as
  `Round.results_forced_reason`, and the undecided proposals are announced as
  they are decided.
- **Partial failure.** Each decision is released in its own savepoint. One that
  fails (an allocation that cannot be provisioned, say) is rolled back, stays
  held and is listed in `failed_proposals`; publishing again retries it.
- On an `immediately` call nothing is held, so publishing only records the
  lifecycle.

`publish_results` cannot change while the call holds decisions
(`Call.has_held_decisions()`); switching would not release them.

**Reopening.** `POST /api/proposal-proposals/{uuid}/reopen_decision/` with a
required `reason` and an optional future `deadline` takes a held decision back
(`workflow_service.reopen_held_decision`). The decision step becomes active
again with its outcome cleared, `decision_held` is unset, and the proposal
counts as undecided when the round publishes. Without a `deadline`, one that
has passed is cleared and one still ahead is kept. It is refused with `409` once
the round's results are published or when there is no held decision. Allowed
for staff and holders of `UPDATE_CALL` on the call or its managing organisation,
but never for the proposal's own applicant (`user_can_manage_held_decision`).
Nothing is sent. A `proposal_decision_reopened` event is filed on the
proposal's feed only, carrying the actor and the deadline but neither the
reason nor the outcome taken back; those go to the server log.

**Who sees a held decision.** `user_can_view_held_decision`: staff, support,
and holders of `UPDATE_CALL` on the call or its managing organisation who are
not the proposal's applicant. For everyone else:

- `ProposalSerializer.decision_held` and `ProtectedRoundSerializer.held_decisions_count` are `null`;
- the decision step instance is serialised as still `active`, without outcome,
  reason or completer;
- the `proposal_decision_reopened` event is hidden, through an event-type guard
  (`logging.utils.register_event_type_guard`) that applies to event listings and
  hook delivery alike, until the round's results are published. Evaluators never
  read the proposal feed at all.

`held_decisions_count` counts the round's held decisions; after publication it
counts only those whose release failed.

### Reopening a contribution

`POST /api/proposal-proposals/{uuid}/reopen_contribution/` hands a submitted
contribution -- a report, one offering's technical assessment -- back to its
contributor with a `message` and an optional future `due_at`
(`workflow_service.reopen_contribution`). For staff and those overseeing the
call; the applicant team is never told. It is recorded as a
`ProposalChangeRequest` naming the contribution. Its answers are kept, while its
outcome, conditions and recommended amounts are cleared.

What happens to the step depends on where the proposal stands:

- **The step is active**: it stays so, and the contribution is due with it
  unless `due_at` says otherwise.
- **The step is completed and the proposal still in its stage** (parked for a
  manual advance, or another step of the stage running): the step becomes active
  again.
- **The proposal has moved on**: the step stays completed with its outcome and
  the proposal stays where it is. The contribution is due after the step's
  duration, counted from now, unless `due_at` says otherwise.

In the last case the contribution is *being revised*
(`contributions.being_revised_q`). A later step that reads it as an input lists
it with `reopening.is_being_revised` and the message, without its comment and
answers, until it is submitted again. Once every contribution of the step being
revised is in, the step's outcome is recomputed; a change of it or of the step's
score is logged as `proposal_step_revised`. No step starts, ends or reopens
because of it, whatever the new outcome.

It is refused once the allocation decision is made or held, and for applicant
steps and steps without contributions. A contribution still being
revised when the proposal is decided goes back to what was submitted, and its
request is closed as `cancelled` (`contribution_versions.end_revisions`): the
decision is made on that version.

**The submitted version is kept.** Every reopening first saves a
`StepContributionVersion`: the answers, outcome, conditions, recommended amounts
and comment, who submitted them and when. It is never changed afterwards, and the
files its answers name are kept. No endpoint shows it yet.

**A scientific review** is reopened by the same endpoint, named by `review_uuid`
in place of `contribution_uuid`. Only that review is reopened. It goes back to
`in_review` with its scores and comments kept, and its reviewer submits it with
`POST /api/proposal-reviews/{uuid}/submit/` as before. Unlike other contributions
it is always due after the step's duration, counted from now, unless `due_at`
says otherwise, and it is not canceled when that passes. The reviewer and the
call team read the message, who reopened it and whether it is in again in the
review's `reopening`; the review keeps its anonymous label. A review without a
contribution, made outside a review step, is refused.

### Completing a round

`complete` closes a `results_published` round. It is refused with `400` and
`held_decisions_count` while a decision of the round is still held (its release
failed; publish again). Proposals still without a decision follow
`Round.undecided_at_completion_rule` — the round's own
`undecided_at_round_completion`, or else the call's (`UndecidedAtRoundCompletion`):

- `refuse` (default) — completing is refused with `400` and `undecided_count`.
- `reject` — `workflow_service.reject_undecided` rejects each at the step it
  stands in, with the reason "Not decided when the round was completed." and the
  step's rejection notifications. A proposal parked on a completed step waiting
  for a manual advance is rejected on the step it was waiting to enter; one whose
  workflow has not started is rejected outright. Each rejection emits
  `proposal_rejected_at_round_completion`, and the batch emits
  `round_undecided_proposals_rejected`. The response lists `rejected_proposals`;
  a rejection that fails is listed in `failed_proposals`, and the round stays
  open until completing again rejects what is left.

### Adoption record

`record_adoption` (multipart) stores `adopted_at` (required), `adoption_note`
and an optional `adoption_document` — for results that a board or another body
must adopt. While the round withholds its results, `adoption_note`,
`adoption_document` and `results_forced_reason` serialise as `null` for anyone
who may not see held decisions (`user_can_view_round_adoption`), and the media
endpoint applies the same rule to the document. Writing the record follows the
same rule: while the round withholds its results, a holder of `CLOSE_ROUNDS`
who may not read the record gets `403`, so no one saves over a note they were
never shown.

`Call.adoption_required` makes the adoption a gate between the decision body
and the applicants, as when a governing board adopts the allocation list:

- `record_adoption` is accepted only while the round is `deciding`.
- `publish_results` is refused with `400` until `adopted_at` is set. `force`
  does not bypass it: it answers for undecided proposals only.
- Once adopted, a held decision can no longer be reopened (`409`).
- The first recording emits `round_results_adopted` against the managing
  organisation and mails the call managers (`proposal.round_results_adopted`):
  the date and who recorded it, never the note. Correcting the record later
  does neither.

### Evaluation tracks

A decision step may give each proposal an evaluation track
(`CallWorkflowStep.evaluation_tracks`, a list of
`{key, name, is_default, for_resubmissions, priority}`), and
later steps may run on some tracks only:

```json
{"step": "administrative_check", "tracks": ["standard", "resubmission"]}
```

- One enabled step of a call assigns tracks. It is not the allocation decision,
  not run once per round, and not after the award.
- `complete_workflow_step` and `decide_workflow_steps` take `evaluation_track`,
  the key of the track; the default applies when it is left out, or when the step
  lapses or is skipped. The key is stored on `Proposal.evaluation_track`. An
  outcome that ends the evaluation gives no track.
- The tracks are fixed with the proposal's path when it is submitted, as the run
  conditions are: a track added to the step later is for later proposals only. A
  track that a proposal takes, or can still be given, cannot be removed.
- `POST /api/proposal-proposals/{uuid}/set_evaluation_track/` moves a proposal to
  another track, with a reason, for staff and the call's managers. It works while
  the stage after the assigning step runs, or while the proposal waits to be moved
  on to it. Steps the new track leaves out are skipped, their open reviews
  closed and unanswered review assignments lapsed; it is refused once work on one
  of them was submitted, even if it was reopened since.
- A track may have a `priority`, a whole number, 1 first. Its proposals come before
  those of tracks with a higher number or none in the allocation in submission
  order, so they draw on the budget first, and in the round's ranking and its CSV
  export. The ranks do not change, an order asked for with `o` is kept, and an
  import takes the rows in any order. A reader of the ranking who is not shown a
  proposal's track finds it among those without a priority. The priority is read from
  the step's current setting, so changing it also reorders proposals already
  submitted. A proposal not given a track yet has none.
- A minimum score on the allocation decision is waived when the track skipped
  every evaluation of the whole proposal (`score_gate.waived`).
- When the reviews were skipped, an evaluator role whose holders come from the
  proposal's reviewers is open to any reviewer of the round.
- The applicant sees neither the track nor the conditions, and filtering
  proposals by `evaluation_track` finds only those whose track the user may read.
  A step the track leaves out reads as skipped, as one the call does not run: turn
  off `applicant_visible` on a step whose absence would tell the track.

### Resubmissions

An assessment step with a single report may start from the report on an earlier
proposal (`CallWorkflowStep.starts_from_resubmission`). On a call with such a step:

- The applicant names the earlier proposal on the draft:
  `GET resubmission_candidates`, `POST set_resubmission`. Offered are the
  proposals they may edit, of the same call or of one it names in
  `predecessor_calls`, that were rejected and whose result is out. A decision
  held for publication is never offered, and naming it is refused like a proposal
  that does not exist. `resubmissions.eligible_q` is the one place that says which
  proposals qualify.
- Staff and the call's managers confirm the link or clear it
  (`POST review_resubmission`), until a report that starts from it is submitted,
  handed back since or not. A link is not confirmed once the earlier call is off
  `predecessor_calls`, and not cleared while the proposal is on the track for
  resubmissions: it skipped the evaluation the earlier report stands in for.
  Both are logged (`proposal_resubmission_reviewed`). Until the link is confirmed,
  nothing reads the earlier evaluation.
- A confirmed resubmission takes the track marked `for_resubmissions` when
  nobody picks one, if the earlier proposal has a report to start from. One turned
  down before its report was written is evaluated as any other proposal. The step
  that assigns the track says which it would be (`suggested_evaluation_track`).
- The step's form is pre-filled with the answers the step of the same key gave the
  earlier proposal, when that step also wrote a single report. Questions match by
  identity, else by a text and type that only one question of each form has. A
  score on another scale is left out, and so is an answer hidden from the
  applicant to a question they read. Nothing is stored until the expert saves, and a `prefill_from`
  answer goes first.
- `GET earlier_reports?step_uuid=` returns that report with the earlier decision's
  outcome and feedback, to whoever reads the step's inputs. It names neither the
  earlier proposal nor its evaluators, leaves files out, and gives nothing to the
  earlier proposal's team or author, nor to someone with a conflict of interest
  on it.

Only a user who may update the earlier call can add it to `predecessor_calls`: the
evaluators of this call come to read its reports. The list is not copied with the
call, nor exported.

### Steps run once per round

A step with `round_scoped` -- a panel meeting, a committee's ranking, the
adoption of a ranking list -- runs once for the round's proposals rather than
on each. It is an assessment or a decision, never the allocation decision,
not per requested offering, without minimum or maximum contributions, score
threshold, delegation, reviewer suggestions or change requests, and its
contributors are nobody, the holders of an evaluator role
(`proposal_role:<id>`) or of a call role (`call_role:<role>`, such as the
panel chair and vice-chair). The call evaluates at the cut-off.

- A proposal reaching it stands at it with nothing to do: no contribution,
  no per-proposal start mail, no expiry one by one, and it is not completed
  on its own (`400`). A call manager can still reject it there.
- `rounds/{uuid}/open_workflow_step` (`UPDATE_CALL`) opens it for the round.
  It is refused while a proposal of the round has not reached the step
  (`lagging_count`), unless forced with a reason. The proposals parked just
  before it are moved in, each committed on its own, and each contributor
  gets one round report -- a `RoundMeetingNote` with the step -- covering
  the proposals they hold the step for, and one mail
  (`proposal.round_report_requested`); the call managers get one
  (`proposal.round_step_opened`). A proposal arriving later joins its
  author's draft.
- A round report is written by its author: notes, documents, the step's
  form (`checklist` / `submit_answers` on the note) and a ranking within the
  report (`ProposalRanking.meeting_note`, ranks unique per report). `submit`
  fixes it; `reopen` (call managers) hands it back so a late proposal joins.
  Once every report covering a proposal is in, an assessment step is
  completed for it with `done`. A decision step is completed for the round
  with `complete_workflow_step`, which the step's completer -- the panel
  chair, say -- may use too.
- A report and its ranking are read by staff, support, the call's managers,
  the author and those working on a later step that reads the round step on
  a covered proposal; never by anyone on the team of, or in conflict with,
  any proposal it covers. The round's overall ranking stays as it was, and
  the call's panel chair and vice-chair may write it as well.

`RoundStep.due_at` (`rounds/{uuid}/set_workflow_step_due_date`) sets when any
step is due in a round, for every proposal; the proposals at the step get the
new deadline and their reminders again. `rounds/{uuid}/advance_workflow_step`
moves on every proposal of the round parked on a completed manual step, such
as a technical assessment the call managers check before it moves on. The
round's `round_steps` field lists each step's due date, proposals before, at
and after it, and the state of its reports.

### Step discussions

A call manager can give a step a tracked discussion (`has_discussion`): an
end-to-end encrypted Matrix room for the people working on it, kept with the
step's record (`StepDiscussion`). It is off by default and in every shipped
template, can be switched on only while Matrix chat is enabled, and never on
a `blind_review` step or an applicant step. A step keeps it when chat is
disabled later; a call imported while chat is disabled loses it, with a
warning, and the workflow check warns about it.

- **Scope.** One discussion per proposal on a proposal's step. On a round
  step one per round, and one per panel on a call with panels.
- **Participants.** The holders of an open or submitted contribution to the
  step who still hold the standing it came through (the evaluator or call
  role, a role on the offering, a delegation they may still take over), its
  completers, the call's managers as observers when
  `discussion_call_managers` (default on), and the panel's members when
  `discussion_panel_members` (the proposal's panel, the discussion's panel on
  a round step, the call's panel members on a call without panels).
  Never anyone on the applicant team of, author of, or with a conflict of
  interest recorded with the proposal; for a round discussion, with any
  proposal of the round on its panel (of the round, on a call without
  panels), whatever that proposal's state -- the rule that keeps them from
  the round's ranking and notes. A round discussion records every proposal
  it has covered and never forgets one: a proposal moved to another panel
  keeps its people out of the old panel's room and record, and moving it
  back admits nobody. Completers and the panel chair moderate.
  Membership is synced again when contributions, evaluator roles, conflicts,
  panels, the proposal's panel, or roles on the call or a requested
  offering change.
- **Opening.** `POST /api/proposal-step-discussions/open/` with
  `proposal_step_uuid` (on a round step, the round's discussion of the
  proposal's panel) or `round_step_uuid` and `panel_uuid`. The first open
  creates the room (`201`), later ones return the same discussion (`200`).
  One is open at a time: a step that runs again after its discussion closed
  -- reactivated, or a round step whose proposals came back to it -- opens a
  new one with a new room (`201`), and the closed ones stay on record with
  their exports. The step shows its latest (`discussion.uuid`); `closed`
  with `can_open` means opening starts the new one.
  Anyone not taking part is refused with `403` first, whatever the step's
  state -- also for a round step with a panel of another call, or none on
  a call with panels. Participants are refused with `400` when the step has none or chat
  is disabled, `409` when the step is not active or the discussion has
  closed. Step instances (`discussion`) and round steps (`discussions`)
  tell their viewer whether they may open it.
- **A closed room still active** (closed while chat was off, or its export
  failed) keeps those who took part and are still in it, but no one who
  has since joined a covered proposal's team or been found in conflict
  with one; nobody is brought in.
- **Closing.** When the proposal's step ends (completed, expired, withdrawn,
  skipped, or the proposal rejected or withdrawn), or the round's last
  proposal of the panel is done with the round step, the discussion records
  who took part and closes. Its room's history is exported -- whatever the
  periodic export setting says -- before anyone is removed, and the room
  archived. If the export cannot be made (the bot is down), the room stays
  open with its members and the nightly export closes it again. A
  discussion deleted with its step, proposal or round has its room closed
  and exported the same way. The export is on
  the record (`export_uuid`) for the call's managers, staff and support.
- **Reading.** Participants (in the room now, or who took part once closed)
  and those who may update the call read a discussion -- with a personal
  access token, as a participant only with `PROPOSAL.LIST` and within its
  bindings to calls and proposals, as a manager only where its scopes allow
  `CALL.UPDATE` -- never one they are kept out of as a participant by the
  rule above. Staff read all; support read all but those they are kept out
  of, and neither read their exports nor join their rooms.
  Opening one gives no read of its own. `mine=true` lists one's own.
- **Switching it off.** Switching `has_discussion` off closes the step's open
  discussions as if the step ended, so a step made blind keeps no room.

## Checking a Workflow and Its History

### Workflow check before activation

`GET /api/proposal-protected-calls/{uuid}/workflow-check/` runs a registry of
rules (`proposal/workflow_checks.py`) over the call's workflow description.
Each finding has a stable `code`, a `severity`, the `step` it concerns (null
for the call) and the `field` that fixes it, so the UI can open that setting.

- **Errors** mean the call cannot run as configured: no round, no enabled step,
  no or several allocation decisions, an award response before the decision,
  an unguarded automatic decision (or, relying on the provider fulfilment, an
  accepted offering whose orders nobody at the provider acts on), an applicant
  step without a form, no accepted offering or an offering without a plan (the
  checks activation always made, with the same messages), and a completer,
  contributor or delegation target nobody can hold, a run condition naming a
  missing or later step or an outcome that ends the proposal first, an input
  read from the same or a later stage, a decision or applicant step inside a
  parallel stage, and a notification rule that can never reach anyone.
- **Warnings** never block: a decision due after the round's decision date
  (its allocation date, else the call's `target_decision_days` or the review
  duration counted from the cut-off), steps without a duration,
  a negative outcome that changes nothing, blind review released with reviewer
  identities shown, an empty reviewer pool, notification gaps, and the
  domain-panel and round-step rules once those features are configured.
- **Info**: roles the call managers assign by hand, and each step that differs
  from the template the call was created from.

The decision's due date comes from each round's own step schedule: its
durations and fixed dates on the call's working calendar. A template, or a call
without rounds, has no schedule, so its durations are added up as calendar days.

The form rules read the questions of the call's forms: a file question that
accepts every file type, a multi-select offering only Yes and No, two questions
with the same text (questions shown on a condition, including those in a
conditional section, and those of different repeating groups, aside) and a form
or section with no question to answer are warnings; a step that requires its
form while no question in it must always be answered, and questions outside a
form's sections, are info. A form finding also carries `form`, `form_uuid`,
`question` and `question_uuid`. On a call they cover the application form and
the step forms that the call owns and no other call uses; on a template, the
step forms its document carries, without uuids. Activation skips the form
rules, since none of them is an error.

`activate` runs the same check and refuses the call with every error at once,
as `{"detail": ..., "workflow_check": [...]}`. There is no override.
`GET /api/call-templates/{uuid}/workflow-check/` runs the document-only rules on
a template. Both endpoints have the workflow description's audience: the call's
team, staff and support; panel members, reviewers and applicants get 404.

### Template link and version history

A call created from a template keeps `template` and `template_version`.
`CallTemplate.version` increases whenever the template's document changes;
name, description and publication leave it alone.

Every write that changes what the call exports as its settings and workflow
(call settings, steps, evaluator roles, notification rules, role
mappings, review configuration, activation) records a `WorkflowVersion` once it
commits, only when the document changed. While the call is a draft, one user's
versions within 15 minutes merge into one; after activation every version is
kept. A call created from a template starts with the template's document as
version 1 and its own export as version 2, so import normalisation shows once.
Applying a template to a call later records the same pair, the template's
document with the reason `applied_template`, and `from=template` then means the
template last applied.
Calls created before versions were kept get their current state as version 1
the first time they are written to or their history is read.

- `GET .../workflow-versions/` and `.../workflow-versions/{number}/`;
- `GET .../workflow-diff/?from=<n|template|template_latest|current>&to=<...>`:
  changes keyed by step key, field by field, each `behaviour` or `cosmetic`
  (names, descriptions, help texts); a step counts as moved only when its place
  relative to the other steps changed.

The same pair exists on `call-templates/{uuid}/` for staff.

### Applying a template to an existing call

`POST /api/proposal-protected-calls/{uuid}/apply_template/` with `template`
replaces the call's evaluator roles, steps, notification rules, criteria,
per-step mail wording and step forms with the template's, as `import_call`
creates them. It needs the permission to update the call.

- **Stays**: the call's settings, its call-wide mail wording, panels, rounds,
  offerings, documents, application form and team. `settings` and `panels` in
  the response list what differs from the template's (`old` is the template's
  value, `new` the call's).
- **Round dates**: a round's own due dates and durations stay for steps whose
  key the template has too; the others are removed, each with a warning.
- **Forms**: a replaced step form is deleted when it was the call's own,
  nothing else uses it and it holds no answers.
- **Evaluation start**: a template with steps run once per round needs the call
  to start evaluation at the cut-off. A call that starts it on submission gets a
  400 on `set_evaluation_start`, unless the request sends it as `true`: the call
  is then changed, and `evaluation_start_changed` is true. A call with a round
  without a cut-off cannot take such a template.
- **Refused** with a 400 on an archived call, once the call has any proposal
  (drafts included), and on an active call when the result would fail the
  workflow check.

## Resource Template System

### Template Architecture

Call resource templates standardize resource requests across proposals:

```mermaid
graph TB
    subgraph "Template Definition"
        C[Call] --> CRT[CallResourceTemplate]
        RO[RequestedOffering] --> CRT
        CRT --> A[Attributes JSON]
        CRT --> L[Limits JSON]
        CRT --> REQ[Is Required]
    end

    subgraph "Proposal Usage"
        P[Proposal] --> RR[RequestedResource]
        CRT --> RR
        RR --> PA[Proposal Attributes]
        RR --> PL[Proposal Limits]
    end

    subgraph "Validation"
        CRT --> V[Template Validation]
        RR --> V
        V --> MR[Marketplace Resource]
    end
```

### Template Configuration Example

```python
# Template for HPC compute allocation
{
    "name": "Standard HPC Allocation",
    "attributes": {
        "cluster": "hpc-production",
        "partition": "general",
        "max_walltime": "72:00:00"
    },
    "limits": {
        "cpu_hours": {"max": 100000, "default": 10000},
        "gpu_hours": {"max": 5000, "default": 0},
        "storage_gb": {"max": 1000, "default": 100}
    },
    "is_required": True
}
```

### Template Rules

Once a call has at least one resource template, templates are the only way to
request resources in it. `RequestedResourceSerializer` enforces this when a
request is created or changed:

- A direct request (`requested_offering_uuid`) is refused.
- A request made from a template (`call_resource_template_uuid`) takes the
  template's `limits` and `attributes`; different values are refused on create,
  and changing them later is refused. The template's offering must be accepted
  by the provider.
- A template can be requested at most once per proposal.
- A request made from a template keeps it: another template or offering is refused.

Without templates, a request is moved to another offering of the call by sending a
different `requested_offering_uuid`. The new offering is held to the rules for a new
request, and the amounts, sent or already stored, have to suit it. What belonged to the
previous offering is dropped: its options and purchase order, unless new ones are sent
along, and the answers to its questions. The same goes for the purchase order and
answers of draft requests whose template a call manager points at another offering.

Requests are added, moved and removed while the proposal is a draft, and afterwards while
a request for changes unlocks the resources. Once a per-offering step has opened its
slots, the offerings stay as they are, and only the amounts and attributes may change.

`Call.resource_template_selection_mode` sets how many templates a proposal may
hold:

| Mode | Rule |
|------|------|
| `multiple` (default) | any combination of the call's templates |
| `single` | exactly one: a second request is refused, and a proposal cannot be submitted without one |

Switching a call to `single` is refused while a draft proposal holds several
requests. Requests are created under a lock on the call row, which the switch
takes too, so neither can slip in between the other's check and its write.

`RequestedOffering.single_request_per_proposal` limits one call offering instead,
on calls with and without templates: a proposal holds at most one request for it.

- A second request is refused, also one made from another template of the same
  offering or moved there from another offering, under the same lock on the call
  row. `can_submit`, the submit action and the submission of requested changes
  refuse a proposal that holds several.
- The award holds at most one item on the offering: adding a second one, or moving
  one there, is refused.
- It is set when the offering is added, or later in any state of the offering with
  `POST /api/proposal-protected-calls/{uuid}/offerings/{obj_uuid}/single_request_per_proposal/`.
  Switching it on is refused while a draft holds several requests for the offering.
- Proposals submitted before it was switched on keep their requests, which are
  copied to the award and can be approved.

Saving a template validates its attributes against the offering's options and
its prepaid duration against the offering's terms. Editing a template updates
the requests made from it on **draft** proposals; submitted proposals keep the
values they were submitted with. `utils.template_request_values()` defines the
values a template request carries, for creation, this sync and the submit check.

`Proposal.resource_template_error()` reports what breaks these rules, and both
`can_submit` and the submit action use it (submit checks again under the
proposal lock): requests not made from a template, templates whose offering is
no longer accepted, duplicates, the `single` mode count, and requests whose
values no longer match their template. This catches drafts from before the
rules, requests whose template was deleted, and calls that gained templates
after a draft was started.

`is_required` is stored on a template but not enforced: a proposal can be
submitted without a template marked as required.

## Review System Architecture

### Reviewer registry and standing

The platform operator decides who may review, through the staff-only
reviewer registry (`/api/reviewer-registry/`, Administration → Call
management → Reviewers in the UI).

Each reviewer profile has a **standing**:

| Standing | Meaning |
|---|---|
| `active` | The default. Selected for, invited to and offered review work as usual. |
| `suspended` | Temporarily kept from new review work; meant to be lifted. |
| `blocked` | Kept from new review work until staff decide otherwise. |

Staff set the standing with `POST /api/reviewer-registry/{uuid}/set-standing/`
(`{"standing": ..., "reason": ...}`; a reason is required unless the standing
is `active`). The profile records who changed it, when and why, and a
`reviewer_standing_changed` event is logged with the same details.

A reviewer who is not `active`, or whose account is deactivated:

- is left out of reviewer suggestions, affinity scores and matrices,
  generated and manual assignments, bids, and the reviewer counts a workflow
  check makes;
- cannot be invited to a call's pool (by profile or by e-mail), cannot accept
  a pending pool invitation or assignment, cannot be force-accepted by a call
  manager, and is given no review directly or through the call's reviewer
  role or an evaluator role;
- keeps everything already accepted: pool memberships, reviews in progress,
  conflicts of interest, disclosures and submitted reviews. The pool shows
  the reviewer's standing so the call's managers can reassign.

A reviewer whose profile is suspended or blocked cannot delete it; staff can.
The reviewer sees their standing on their profile; the reason is visible to
staff only.

#### Publication approval

With `REVIEWER_PUBLICATION_REQUIRES_APPROVAL` on (off by default), publishing a
profile creates a request instead, and the profile stays undiscoverable until
staff approve it (`approve-publication` / `reject-publication` on the
registry, with an optional comment the reviewer reads). Profiles already
published when the setting is turned on stay published. Turning it off leaves
pending requests resolvable by staff, and the reviewer's next publish goes
through at once.

#### Reviewer eligibility per call

A call may restrict who reviews for it (`reviewer_eligibility` on the call:
e-mail patterns, affiliations, identity sources and AAI requirements, read
like the applicant restrictions). These are kept apart from the restrictions
on applicants and are checked when a reviewer is invited, accepts, is
suggested, or is given the call's reviewer role.

#### Reviewer record

A reviewer profile's `stats` give the reviewer's record across every call. Nothing
is stored: each figure is worked out from the reviews and assignments when the
profile is read.

| Figure | Counts |
|---|---|
| `total_reviews_completed` | Reviews submitted. |
| `total_reviews_declined` | Assignments declined, and reviews the reviewer (or staff for them) rejected. |
| `total_reviews_timeout` | Assignments left unanswered until they expired, and reviews rejected at their deadline. |
| `average_score_given` | Mean overall score of the submitted reviews, in points; null across different scales. |
| `average_score_given_max` | The highest that mean could be. |
| `average_review_time_days` | Mean days from a review's creation to its submission. |
| `last_review_date` | When the reviewer last submitted a review. |

A review records why it was rejected (`rejection_cause`: `declined`, `expired`,
`withdrawn` when the reviewer joined the proposal team, or `proposal_decided`
when the proposal was decided before it was submitted). A withdrawn review, or
one closed on the decision, counts as none of these; a review rejected before the
cause was recorded counts as declined.

#### Reviewer settings

| Setting | Default | Effect |
|---|---|---|
| `REVIEWER_PROFILES_ENABLED` | on | Off: no new profile is created or published, and no reviewer is discovered from published profiles. Existing profiles stay. |
| `REVIEWER_PUBLICATION_REQUIRES_APPROVAL` | off | See above. |
| `COI_DETECTION_ENABLED` | on | Off: call managers cannot run automated conflict detection. |
| `COI_DISCLOSURE_REQUIRED` | off | On: a reviewer takes on a call's reviews only with a certified, current disclosure for that call. |
| `AUTOMATED_MATCHING_ENABLED` | on | Off: reviewer suggestions, affinity scores and generated assignments are refused. |

### Conflict of Interest Detection

Before assigning reviewers, the system can automatically detect potential conflicts of interest between reviewers and proposals. This ensures fair and unbiased peer review processes.

The COI detection system identifies:

- **Named personnel conflicts**: Reviewer appears in proposal team
- **Institutional conflicts**: Same or former institutional affiliation
- **Co-authorship conflicts**: Shared publications with proposal team

For complete documentation on COI detection, including configuration options, detection algorithms, and management workflows, see [Conflict of Interest Detection](proposals-coi.md).

### Reviewer-Proposal Matching

The system includes an automated matching system that computes expertise affinity scores between reviewers and proposals. This ensures qualified reviewers are matched with proposals in their area of expertise.

Key features:

- **Affinity scoring**: Keyword-based and TF-IDF text similarity algorithms
- **Reviewer discovery**: Algorithm-based suggestions from published profiles
- **Assignment**: Greedy per proposal by stored affinity, skipping pending or recused conflicts
- **Bids**: Reviewers can record preferences; assignment does not use them yet

For complete documentation on the matching system, including configuration options, scoring algorithms, and API endpoints, see [Reviewer-Proposal Matching](proposals-matching.md).

### Review Assignment

Reviewers are assigned while a proposal's `expert_review` step is active. The
step starts when the proposal reaches it in its workflow, which begins at
submission; the call manager then assigns reviewers manually or generates
assignment batches from the reviewer pool:

```mermaid
sequenceDiagram
    participant P as Proposal
    participant WF as Workflow steps
    participant CM as Call manager
    participant Rev as Reviewer
    participant N as NotificationSystem

    P->>WF: Submitted, first enabled step starts
    WF->>WF: Earlier steps completed, expert_review starts
    CM->>Rev: Assign reviewers (manual or assignment batch)
    WF->>N: Notify assigned reviewers
    Rev->>Rev: Complete reviews
    CM->>WF: Complete step once min reviewers and min score are met
```

### Review Scoring System

Reviews include comprehensive scoring and feedback:

```python
class Review:
    # Overall assessment
    summary_score: Decimal  # on the call's scale, or a sum; null until rated
    criteria_scores: dict  # criterion UUID -> score, when the step has criteria
    summary_public_comment: str  # Visible to submitters
    summary_private_comment: str  # Internal use only

    # Field-specific feedback
    comment_project_title: str
    comment_project_summary: str
    comment_project_description: str
    comment_resource_requests: str
    comment_team: str

    # Confidentiality assessments
    comment_project_is_confidential: str
    comment_project_has_civilian_purpose: str
    comment_project_supporting_documentation: str
```

Every review of a call is scored on the call's scale (`review_score_min`,
`review_score_max`, `review_score_step`; 1-5 in whole points by default). Score gates (`min_score_threshold`),
score-spread run conditions and the averages across a call compare reviews of
different steps, so the scale is not configurable per step.

An assessment step can name **criteria** (for example *Excellence*, *Impact*,
*Quality of implementation*). The reviewer then rates each criterion on the scale, and
`summary_score` is derived from them: their average weighted by each
criterion's `weight` (1-100, relative to the step's other criteria), rounded
half up to a score of the scale. A review cannot be submitted until every criterion is rated. Without
criteria the reviewer gives `summary_score` directly.

#### Summing the criteria

`Call.review_score_aggregation` says how criteria make a score: `mean` (the
default, as above) or `sum`. On a `sum` call:

- a review's `summary_score` is the weighted sum: the number of criteria times
  the weighted average. With equal weights that is the plain sum. Its maximum is
  the highest score of the scale times the number of criteria, whatever the
  weights, so three criteria on 0-5 make a score out of 15. It is kept to two
  decimals, not rounded to the scale's steps.
- a review of a step without criteria is given directly, as its single
  criterion: a score of the scale, up to the scale's maximum.
- a step scored by the `rating` questions of its form has their sum, averaged
  over the forms submitted. A sum question on the form only shows the total.
- `step_score`, score gates, score spreads, reports, reviewer figures, exports
  and mails read the sum. Percentages place it between the lowest and the
  highest sum its criteria allow. Reviews summing different numbers of criteria
  have no common mean in points, only in percent.

The setting is part of the scale: it is locked once the call has a score. The
workflow checks warn when a form adds rating questions up on a `mean` call.

#### Passing line

An assessment step may set `passing_score_total`, the lowest score it may give,
and `passing_score_per_criterion`, the lowest score each criterion (or rating
question) may have. Several reviews are averaged, per criterion too. A proposal
below either is marked, naming what failed: as `step_score` on the proposal's
workflow step, as `step_scores` in the round's ranking and its CSV, and in the
proposal export and the panel sheet. The mark is read by whoever reads step
scores (`user_can_view_step_scores`): never the applicant, nor an evaluator.
Nothing is blocked or rejected; `min_score_threshold` remains the gate.

#### Changing criteria

Once a reviewer has scored a step's criteria, or submitted a review in it, the
criteria and their weights are fixed: they can be reordered, not renamed,
removed, added or reweighted (the step reports this as `criteria_locked`).
Duplicating a call, exporting it and importing it carry the criteria and
their weights over.

The proposals and reviews CSV exports carry a column per criterion, and the
review e-mails to call managers list each criterion's score.

### Review Visibility Configuration

Calls can configure review transparency:

| Setting | Description | Impact |
|---------|-------------|--------|
| **`reviewer_identity_visible_to_submitters`** | Whether submitters see reviewer names | `False`: Shows "Reviewer 1", "Reviewer 2" |
| **`reviews_visible_to_submitters`** | Whether submitters see review details | `False`: Only final decision visible |

## Exports for Call Managers

Panel meetings, funding-body reporting and archiving work from a spreadsheet of
proposals plus one document per application. Three exports cover that.

### Proposal and review CSV

Two actions on the protected call stream a CSV:

| Endpoint | Rows |
|----------|------|
| `GET /api/proposal-protected-calls/<uuid>/export-proposals/` | One per proposal |
| `GET /api/proposal-protected-calls/<uuid>/export-reviews/` | One per review |

They take the same filters as the matching lists, so a filtered table exports
the rows it shows:

| Parameter | Proposals | Reviews | Limits the export to |
|-----------|:---------:|:-------:|----------------------|
| `round_uuid` | ✓ | ✓ | One round |
| `proposal_state` (repeatable) | ✓ | | Proposals in these states |
| `review_state` (repeatable) | | ✓ | Reviews in these states |
| `created_by_uuid` | ✓ | | One applicant |
| `reviewer_uuid` | | ✓ | One reviewer |
| `proposal_uuid` | | ✓ | One proposal |
| `proposal_name` | ✓ | ✓ | Proposals whose name contains the text |

The state and name filters are prefixed rather than bare `state` / `name`
because the call's own list filterset still runs when the endpoint resolves the
call, and reads a bare `state` or `name` as the *call's*.

An unknown state is refused with a 400 rather than ignored: a silently
unfiltered file is worse than an error.

The proposal export carries the proposal's identity, its created and submitted
dates, its applicant and organisation, its state and current workflow step, the
primary science sub-domain, every science field with its share, and the
requested duration, **one column per requested
offering component** with the amount asked for, and the review counts, average
score and individual scores. On a call that sums its criteria, or with a passing
line, it adds the score of each assessment step with its maximum, and what is
below the passing line. Rejected reviews — declined, expired or dropped
for a conflict of interest — are left out of the counts, so "assigned" minus
"submitted" is the number still outstanding. The column set is derived from the call, not from
the proposals that matched the filters, so every row has the same shape and two
exports of one call line up. An offering gets columns once it is accepted, or
when proposals already asked for it before it was cancelled; a pending offering
cannot carry amounts yet and is left out.

The duration is what the proposal asks for, not what was granted: reading the
grant back costs a query per proposal.

`Proposal.submitted_at` is recorded when the proposal leaves draft. It is empty
for proposals submitted before that field existed: their submission was never
stored, and the only proxy — the first workflow step instance — was backfilled
by migration for the oldest of them, so it would read as the upgrade date. The
column is left empty rather than filled with a date that reads as fact.

The review export carries the proposal, the round, the proposal's step, the
reviewer, the state, the score, the public comment and the review deadline.

### Permissions and what is left out

Both exports require `UPDATE_CALL` on the call or its managing organisation —
staff, support (read-only) and call managers. Reviewers and panel members hold a
role on the call but not that permission, so they get a 403; an applicant cannot
see the protected call at all and gets a 404.

- `summary_private_comment` is **never** exported. The review API keeps it from
  call managers, and the export is open to them.
- Reviewer identity needs no such treatment: it is already visible to exactly
  the roles that may run an export (see `ProposalReviewSerializer.get_fields`),
  so no export can widen it.
- A step's `blind_review` does not apply. It hides evaluators' assessments from
  *each other*, not from the people running the call.
- Text that would start a spreadsheet formula (`=`, `+`, `-`, `@`, tab or
  carriage return) is written with a leading apostrophe. Proposal names,
  applicant profiles and review comments come from applicants and reviewers,
  and the file is opened by call managers. Numbers, negative ones included, are
  left as they are.

### Scale

The response is streamed row by row, and the queryset costs a fixed number of
queries regardless of how many proposals a call holds — the per-component
columns are resolved once from the call, and reviews and requested resources are
prefetched. A call with several thousand proposals starts sending bytes
immediately instead of waiting behind a proxy's read timeout.

### Per-proposal PDF

The application as the applicant filled it — fields, requested resources, team
and the *names* of its attachments — is rendered in the browser from the
proposal detail page (Homeport's `DownloadProposalPdfAction`). Rendering it
client-side keeps a PDF toolchain and its system packages out of the image for
the sake of one document, and the attachment files themselves stay behind the
media endpoint, which applies its own access rules.

## Call Dashboard Statistics

`GET /api/proposal-protected-calls/<uuid>/stats/` answers "where is each round?"
for one call. It returns a `call` block and a `rounds` list (one block per
round, with `uuid`, `slug`, `start_time` and `cutoff_time`). The round blocks
add up to the call block; a call with a single continuously open round has one
round block equal to the call block.

Each block holds:

| Field | Counts |
|-------|--------|
| `proposals` | Proposals by state: `draft`, `submitted`, `in_review`, `accepted` (awarded), `rejected` and `canceled` (not awarded), plus `total` |
| `admin_approved` | Proposals whose administrative check completed as `eligible` |
| `missing_admin_checks` | Proposals whose administrative check is active or expired |
| `reviews` | Reviews by state (`in_review`, `submitted`, `rejected`), plus `total` |
| `missing_reviews` | Proposals in expert review with fewer submitted reviews than the step's `min_reviewers`; 0 when the step sets no minimum |
| `overdue_reviews` | Reviews still in review past their deadline |
| `steps` | A list of `{step, label, count}`: proposals per current workflow step, over the call's enabled steps in catalogue order |

Steps disabled on the call do not appear in `steps`. Draft proposals have no
current step, so the step counts add up to the submitted proposals only.

The state and step counts can be opened in the proposal list: `round_uuid`,
`state` and `workflow_step` filter `GET /api/proposal-proposals/` to the same
set.

The endpoint takes the same permission as the call's exports — staff, support
(read-only), call managers and call organisers. Reviewers, panel members and
managers of other calls get a 403 or 404. All counts are grouped aggregates, so
the number of queries does not grow with the number of rounds or proposals.

## Integration with Waldur Marketplace

### Resource Provisioning Flow

Accepted proposals automatically trigger marketplace resource creation. What is
provisioned is the proposal's award (`AwardedResource`), not its requests:

```mermaid
sequenceDiagram
    participant P as Proposal
    participant RA as ResourceAllocator
    participant MP as Marketplace
    participant R as Resource
    participant Proj as Project

    P->>P: State changed to ACCEPTED
    P->>RA: Create allocator
    RA->>MP: Create marketplace order
    MP->>R: Provision resources
    R->>Proj: Link to proposal project

    Note over Proj: Automatic role mapping
    RA->>Proj: Apply ProposalProjectRoleMapping
```

### Names of allocated projects and resources

The project is named by the call's `project_name_template`
(`proposal/allocation_names.py`). Without one it is
`<call reference code or slug> - <round start date> - <proposal name>`.
Placeholders: `{proposal_name}`, `{proposal_slug}`, `{call_prefix}`,
`{call_slug}`, `{call_name}`, `{round_start}` (YYYY-MM-DD), `{round_slug}`,
`{org_slug}`, `{year}`. The call serializer refuses any other placeholder,
positional fields, lookups, conversions and format specs, and holds the
template's literal text to `PROJECT_NAME_REGEX`. Only the template is
formatted: a brace in a proposal name stays a brace. The template is public
on the call, so the applicant's form previews the project name.

The project's description comes from the call's
`project_description_template`. Without one the project has no description.
It takes the same placeholders plus `{proposal_summary}` and
`{proposal_description}`, under the same rules, but not `PROJECT_NAME_REGEX`:
a description is free text. The result is cut to 4096 characters. A stored
template that does not render leaves the description empty and logs a
warning; allocation goes ahead. The template is visible to those who manage
the call only, and a change applies to proposals allocated after it.

The description reaches more people than the proposal does. A proposal is
read by its team, the call's managers and its reviewers. The project
description is shown to every project member and organization owner, to the
service providers of the project's resources (as `project_description` on
orders and resources), and is shared with external portals the project is
connected to. `{proposal_description}` copies the
full proposal text into it, so use it only when that text may be shared that
widely; `{proposal_summary}` is the short abstract meant for this. The copy
is made once, at allocation: later edits to the proposal do not reach it.

A resource is named by its offering's `plugin_options.resource_name_pattern`,
as an ordinary order is. A pattern without `{counter}` gets `-2`, `-3`, … on
further items of the award on the same offering. Without a pattern the
resource is `<project name> - <offering name>`, with `(n)` on repeated
offerings. Re-ordering an awarded item names it the same way.

### Awarded resources

`AwardedResource` is what the allocation decision grants, which may differ from
the request. `utils.prefill_awarded_resources` copies each `RequestedResource`
(offering, limits, attributes, description; not the plan) when the
`allocation_decision` step is activated, once per proposal:
`Proposal.awarded_resources_prefilled_at` records it, so an award the call
manager emptied is not refilled. Allocation prefills it too if the proposal
reached allocation without one, which provisions exactly what was requested.

| Field | Meaning |
| --- | --- |
| `requested_resource` | The request the item was copied from; empty for an item the call manager added |
| `requested_offering` | The call offering the item is awarded on |
| `plan` | A plan the call manager chose; empty follows the call offering's plan at allocation (`effective_plan`) |
| `limits`, `attributes`, `description` | What is ordered |
| `created_by` | Who added the item |
| `resource` | The marketplace resource allocation provisioned |

Endpoints: `GET`/`POST /api/proposal-proposals/{uuid}/awarded_resources/` and
`GET`/`PATCH`/`PUT`/`DELETE /api/proposal-proposals/{uuid}/awarded_resources/{obj_uuid}/`.

- **Editing** is for staff and users with the `CALL.MANAGER` role on the call,
  and only while the `allocation_decision` step is active. Otherwise the view
  answers `409`; a decision held for publication is not active, so it must be
  reopened first.
- **Validation.** `requested_offering_uuid` must be an offering of the call that
  its provider has accepted (required when adding). The plan must belong to that
  offering and not be archived; moving an item to another offering without
  naming a plan resets it to the call offering's plan. Limits must name an
  amount for an offering sold by amount (`names_an_amount`) and pass the
  component bounds and precision checks an order would. Prepaid duration
  attributes are validated as for a request.
- **Approval gate.** Completing `allocation_decision` with a positive outcome is
  refused while an awarded item on an accepted offering names no amount.
  Declining is never blocked.
- **Allocation** orders each awarded item on an accepted offering, in creation
  order, on its `effective_plan`, and links the resource to the item and to its
  request. A purchase order on the request is carried only while the item stays
  on the requested offering. The managers of an offering that was only awarded,
  never requested, see the proposal like those of a requested one.

**Who reads the award** (`user_can_view_awarded_resources`):

- staff and support, the call's managers and the managing organisation's call
  organisers, and managers of the offerings requested or awarded — at any time
  (an offering manager who is the applicant waits like an applicant);
- the applicant team (the proposal's team, members of the granted project)
  once the award is released (`awarded_resources_released`): the proposal is
  accepted, or the decision is an approval and the award response step has
  started or the allocation step is `applicant_visible` — never while the
  decision is held for the round's publication;
- nobody else; reviewers and panel members judge the proposal, not the award.

### What a call depends on in the marketplace

A call takes in an offering, has applicants request its components on one of
its plans, and orders the award on them later. The provider stays in charge of
the offering, so the marketplace asks before a change would pull any of that
from under a call (`marketplace.dependents`, answered by
`proposal.offering_impact`):

| Change | While a proposal still needs the offering | While only a call depends on it |
| --- | --- | --- |
| Archive, pause, send to draft or make unavailable the offering | Refused, except for staff | Allowed, with the calls named |
| Move it to another organisation without its team | Refused, except for staff | Allowed, with the calls named |
| Delete the offering or the call's plan | Refused for everyone | Refused for everyone |
| Archive the call's plan | Refused, except for staff | Allowed, with the calls named |
| Remove a component the call names, or stop billing it by limit | Refused for everyone | Refused for everyone |
| Lower a component's maximum below what the call allows or grants | Refused for everyone | Refused for everyone |

A proposal *needs* the offering while it is in evaluation with a request on
it, accepted with an item on it that allocation could not order, or has an
extension under way on it. `GET /api/marketplace-provider-offerings/{uuid}/dependents/?change=…`
returns the same answer before the change, for the confirmation dialog.

Renaming a component carries the new type into the call's limits, pools,
requests, awards, resource templates and extension requests. A component rule
keeps the limit period it had when the call took it in (`limit_period`), and
the pools count awards by it.

A resource request, a resource template and an award item are each held, when
their limits are written, to what the order will need
(`utils.validate_orderable_limits`): limits only on the plan's limit
components, inside their bounds and precision. Submission refuses requests on
accepted offerings that no longer fit, such as a draft saved before the
offering changed its components, naming each offering and what is wrong. An
automatic decision whose award carries limits the offering cannot order is
left to the call managers; a paused offering or blocked provider does not stop
it, as either may be back by allocation. Allocation still checks each item as
the order endpoint would: the offering takes orders, its provider is not
blocked, the plan is not archived and the limits fit the components. An item
that fails is not ordered: it records
`provision_error`, the call's managers are mailed, and once the provider has
fixed it a call manager orders it again with
`POST /api/proposal-proposals/{uuid}/provision_awarded_item/`. An item whose
order the provider refused hands its share back to the call's pools and is
left out of the proposal's extension and closing steps.

### The provider's side

The provider sees each call its offering is requested by, and acts on it:

- **The request.** Accepting shows what the provider commits to: the plan, the
  call's limits per proposal (`component_rules`) and its pools. Declining
  takes a reason, which the call's managers are told.
- **The team.** `team/` names the offering's managers, who do the team's part
  of each step, and everyone else with a role on the offering, whom a slot may
  be handed to. Only active users count: a deactivated sole manager leaves the
  call's managers standing in.
- **The open work.** `team_step_slots/` lists, per proposal, the team's open
  slots and who holds them; `team_slots/` does so across the provider's calls.
  `delegate_slots/` hands several slots to one person at once, and
  `set_default_delegate/` names who new slots go to as they open.
- **The orders.** An order an award places carries `award`: the call, the
  proposal and what was awarded against what was asked.

The offering's managers are mailed when a round of a call that took the
offering in opens (`offering_round_opened`), when the call changes its limits
or pools after they accepted (`call_offering_terms_changed`), and once a day
when their teams' slots opened or fell overdue (`offering_team_digest`).

### Role Mapping System

The `ProposalProjectRoleMapping` enables automatic role assignment. A new
call starts with these mappings, which its call manager can change:

| Proposal role | Project role |
| --- | --- |
| `PROPOSAL.MANAGER` | `PROJECT.MANAGER` |
| `PROPOSAL.ADMIN` | `PROJECT.ADMIN` |
| `PROPOSAL.MEMBER` | `PROJECT.MEMBER` |

A duplicated or imported call takes the source's mappings instead, when they
are copied.

When proposals are accepted:

1. System identifies users with proposal roles
2. Automatically assigns corresponding project roles
3. Users gain appropriate project permissions
4. Resources become accessible immediately

### Order Author

When a call grants resources it places a marketplace order per granted
resource. Those orders need a name on them. It is not a formality: for an
offering fulfilled by raising a helpdesk ticket, the order's `created_by` is
who the request is opened on behalf of and who the service desk replies to,
and it is who Waldur addresses its own order mail to. A robot has no email
address and cannot be either.

`Call.order_author` decides whose name they carry:

| Value | Orders are attributed to |
|-------|--------------------------|
| `applicant` (default) | The person who submitted the proposal |
| `project_manager` | The allocated project's manager |
| `call_manager` | A call manager on this call |
| `specific_user` | `Call.order_author_user` — e.g. a shared grants-office account |

Only someone holding a role on the call, on the organisation managing it, or on
that organisation's customer may be named. Whoever is named starts receiving
the call's order mail — project name, order description, limits — and, for a
helpdesk-backed offering, gets an account created for them on the service desk,
so the choice is kept to people already attached to the call.

```python
# Attribute every order this call places to the grants office
call.order_author = Call.OrderAuthor.SPECIFIC_USER
call.order_author_user = grants_office_user
call.save()
```

If the configured role is held by nobody, allocation falls back to the
applicant, and then to the system robot, rather than refusing to allocate.

#### Being named does not grant anything

The author is a name on the order, not an authorisation.

- **The spend was authorised by the call review.** Accepting the proposal is
  the consumer-side decision on the order: the granted project belongs to the
  call's managing organisation, so whoever accepted is deciding on that
  organisation's behalf, and they are recorded as the order's
  `consumer_reviewed_by`. An automatic acceptance records the system robot.
- **The order is carried out with system authority.** Provisioning replays the
  offering plugin's own API as a user, and the person named may hold no role on
  the granted project at all — a grants office typically does not. Allocated
  orders are therefore processed as the system robot, and the order is flagged
  `placed_automatically` to say so.
- **Reading a ticket in Waldur still needs a project role.**

!!! warning "Being the order's author does not grant access to its ticket in Waldur"
    Helpdesk tickets raised for these orders are scoped to the allocated
    project and its organization, and that scope is what decides who can read
    and answer them in the customer portal. An author with no role on the
    project still receives Waldur's ticket emails, but the
    `support/issue/<uuid>/` link in them will not open for them and they cannot
    comment in Waldur — only the helpdesk side works. This is worth weighing
    before pointing `call_manager` or `specific_user` at someone outside the
    project, such as a grants office.

#### What the ticket says about people

The creation ticket for an allocated order names the order's author as its
requester, and adds the applicant and a link to the proposal — they differ when
the call attributes its orders to a call manager or a named contact.

The proposal team is only listed when the offering tracks team changes
(`enable_issues_for_membership_changes`). Such an offering normally hears about
each member through a separate membership ticket, but those are raised only
once the project holds one of its resources, and allocation adds the team
before creating any. The creation ticket therefore carries a snapshot of the
project's active members with their roles; later changes raise membership
tickets as usual. Who the team is depends on the call's
[role mappings](#role-mapping-system): a call with none allocates an empty project.

#### When the author cannot receive a ticket

A helpdesk ticket needs an address. If the order's author has none — an SSO
account provisioned without an email claim, or an order left to the system
robot to place — the caller falls back through the project's manager,
administrator and member roles to the organization owner, taking the first
active user with an address. Only when nobody on the project can be reached
does the order fail, naming the project.

Because the name is on the order itself, this keeps working after allocation.
When the scheduled end-date sweep or a cost policy terminates a granted
resource months later, the termination order it places is attributed to the
author of the resource's own creation order — the contact the call named — so
its ticket reaches the same desk. The end-date sweep prefers a more specific
name where there is one: whoever requested the end date, on the resource and
then on the project. A candidate deactivated since is skipped. Only a creation
order placed on somebody's behalf — as allocation places them — passes its name
on: a resource somebody ordered themselves, an imported one, or one reconciled
from a backend orphan is left to the robot and the fallback above.

Such a termination order is flagged `placed_automatically` and carried out with
system authority, for the same reason an allocated order is: the contact named
on it need hold no role on the project.

## Realistic Usage Examples

### 1. Academic HPC Resource Allocation

**Use Case**: University research computing center allocating CPU hours

```python
# Call configuration
call = Call.objects.create(
    name="2024 Spring HPC Allocation",
    manager=university_hpc_center,
    state=CallStates.ACTIVE,
    reviewer_identity_visible_to_submitters=False,
    reviews_visible_to_submitters=True,
    fixed_duration_in_days=365  # 1-year allocations
)

# Round: scheduling fields; the lifecycle after the cut-off is not set here
round = Round.objects.create(
    call=call,
    start_time=datetime(2024, 1, 1),
    cutoff_time=datetime(2024, 2, 15),
)

# Evaluation policy: expert review with three reviewers and a 7.0 average
CallWorkflowStep.objects.filter(call=call, key="expert_review").update(
    is_enabled=True,
    min_reviewers=3,
    min_score_threshold=7.0,
)

# Resource template
template = CallResourceTemplate.objects.create(
    call=call,
    name="Standard Compute Allocation",
    requested_offering=hpc_offering,
    attributes={
        "cluster": "frontera",
        "partition": "normal",
        "max_walltime": "48:00:00"
    },
    limits={
        "cpu_hours": {"max": 1000000, "default": 50000},
        "storage_gb": {"max": 10000, "default": 1000}
    },
    is_required=True
)
```

**Workflow**:

1. Researchers submit proposals with resource requests
2. Expert reviewers evaluate scientific merit
3. Once three reviews averaging at least 7.0 are in, the call manager completes the review step and decides the allocation
4. HPC accounts created with specified limits
5. Usage tracked through marketplace billing

### 2. Cloud Infrastructure Grant Program

**Use Case**: Government agency providing cloud resources for research

```python
# Multi-round competitive program
call = Call.objects.create(
    name="National Cloud Research Initiative",
    manager=government_agency,
    reviewer_identity_visible_to_submitters=True,  # Transparent process
    reviews_visible_to_submitters=True
)

# Quarterly rounds; granted projects start on the round's allocation date
round_q1 = Round.objects.create(
    call=call,
    start_time=datetime(2024, 1, 1),
    cutoff_time=datetime(2024, 3, 15),
    allocation_date=datetime(2024, 4, 1)
)

CallWorkflowStep.objects.filter(call=call, key="panel_review").update(
    is_enabled=True
)
CallWorkflowStep.objects.filter(call=call, key="allocation_decision").update(
    allocation_time=AllocationTimes.FIXED_DATE
)

# Multiple resource options
compute_template = CallResourceTemplate.objects.create(
    call=call,
    name="Compute Instance Package",
    requested_offering=aws_compute_offering,
    limits={
        "vcpu": {"max": 100, "default": 8},
        "memory_gb": {"max": 500, "default": 32},
        "storage_gb": {"max": 1000, "default": 100}
    }
)

storage_template = CallResourceTemplate.objects.create(
    call=call,
    name="Data Storage Package",
    requested_offering=aws_storage_offering,
    limits={
        "storage_gb": {"max": 10000, "default": 1000},
        "backup_retention_days": {"max": 90, "default": 30}
    }
)
```

**Workflow**:

1. Research teams submit project proposals
2. Panel review with domain experts
3. Program managers manually select winning proposals
4. Resources allocated on fixed quarterly dates
5. Multi-year projects supported with renewal process

### 3. Startup Incubator Resource Program

**Use Case**: Accelerator providing development resources to startups

```python
# Rolling admission program
call = Call.objects.create(
    name="TechHub Startup Resources 2024",
    manager=tech_incubator,
    reviewer_identity_visible_to_submitters=False,
    reviews_visible_to_submitters=False  # Confidential evaluation
)

# One year-long round; each proposal is reviewed as soon as it is submitted
rolling_round = Round.objects.create(
    call=call,
    start_time=datetime(2024, 1, 1),
    cutoff_time=datetime(2024, 12, 31),
    review_duration_in_days=14  # Fast turnaround
)

CallWorkflowStep.objects.filter(call=call, key="expert_review").update(
    is_enabled=True, duration_in_days=14
)

# Startup development package
dev_template = CallResourceTemplate.objects.create(
    call=call,
    name="Startup Development Kit",
    requested_offering=development_platform_offering,
    attributes={
        "environment": "production_ready",
        "monitoring": "basic",
        "backup": "daily"
    },
    limits={
        "developer_seats": {"max": 10, "default": 3},
        "deployment_environments": {"max": 3, "default": 2},
        "monthly_compute_hours": {"max": 1000, "default": 200}
    },
    is_required=True
)
```

**Workflow**:

1. Startups apply continuously throughout year
2. Industry mentors review applications within 14 days
3. Incubator staff make acceptance decisions
4. Resources provisioned immediately upon acceptance
5. 6-month duration with renewal option

## Compliance Checklist Integration

### Optional Compliance Requirements

Calls can optionally include compliance checklists that proposals must complete before submission. This feature integrates with the marketplace checklist system to ensure regulatory or institutional compliance requirements are met.

```mermaid
graph TB
    subgraph "Compliance Flow"
        C[Call] --> CC[Compliance Checklist]
        CC --> P[Proposal]
        P --> PCC[ProposalChecklistCompletion]
        PCC --> PCA[ProposalChecklistAnswer]
        PCA --> VS[Validation & Submission]
    end

    subgraph "Question Types"
        CC --> BQ[Boolean Questions]
        CC --> TQ[Text Questions]
        CC --> SQ[Select Questions]
        CC --> DQ[Date Questions]
    end

    subgraph "Review Triggers"
        PCA --> RT[Review Triggers]
        RT --> CMR[Call Manager Review]
        CMR --> A[Approval/Comments]
    end
```

### Compliance Checklist Configuration

Call managers can assign compliance checklists when creating or editing calls:

```python
# Call with compliance requirements
call = Call.objects.create(
    name="Ethical Research Initiative 2024",
    manager=research_office,
    compliance_checklist=ethics_checklist,  # Optional compliance checklist
    state=CallStates.ACTIVE
)

# Compliance checklist example
ethics_checklist = Checklist.objects.create(
    name="Research Ethics Compliance",
    checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE,
    description="Mandatory ethics review for all research proposals"
)

# Compliance questions
Question.objects.create(
    checklist=ethics_checklist,
    description="Does your research involve human subjects?",
    question_type=QuestionTypes.BOOLEAN,
    required=True,
    review_answer_value=True,  # 'Yes' triggers call manager review
    operator="equals",
    order=1
)

Question.objects.create(
    checklist=ethics_checklist,
    description="Describe your data protection measures",
    question_type=QuestionTypes.TEXT_AREA,
    required=True,
    order=2
)
```

### A call's own forms

A form (checklist) belongs to the whole portal, to an organization, or to one
call (`CallOwnedForm`). Whoever may update a call (`CALL.UPDATE`: its call
managers, and the call organizers of its organization) edits and copies the
questions, and edits the options and dependencies, of the call's own forms
through the checklist administration (`/api/checklists-admin*`). There they also
read, without changing them, the other forms the call uses as its application
form or a step's, archived calls included, and the form templates its forms
can start from (see below). They see no other form.

- A form that an imported call document defines is the imported call's own,
  and so are the copies a call duplicated with `copy_forms` gets. On upgrade,
  a form became a call's own where that call alone used it and the form
  belonged to the call's organization.
- No other call can take up a call's own form. `step_checklists` and
  `available_compliance_checklists` leave out other calls' own forms when
  given `call_uuid`, the call being configured; without it, they leave out
  those of the calls the caller does not configure.
- An archived call keeps its forms but no longer keeps other calls from them:
  any call may take them up again. Activated again, the call edits them as
  long as no other call has taken them up.
- A call duplicated without `copy_forms` keeps using its source's forms.
  While two calls use a form, only staff edit it.
- A call's `compliance_checklist_shared` says whether its application form is
  shared: not the call's own, or used by another call too. Only staff edit a
  shared form.
- The forms of an archived call stay with staff. So do changing a form's type
  or organization, moving a question to another form, and, templates aside
  (see below), creating, copying and deleting forms.
- Once someone has answered a form, its editors change it only in ways that
  keep the answers valid. A refusal is a 400 naming the question. Staff are
  not limited, except that nobody deletes an answered question.

  | Change | Once the form has answers |
  |---|---|
  | Wording, help text, guidance, titles, instructions, sections, order | Allowed |
  | Add an optional question, or an option to a question | Allowed |
  | Any change to an optional question nobody has answered | Allowed |
  | Add or copy a required question, or make a question required | Refused |
  | Answer type, limits or repeating group of an answered question | Refused |
  | Conditions or condition logic of an answered or required question, or of a section holding one | Refused |
  | Move an answered or required question into or out of a section with conditions | Refused |
  | Delete an answered question, one of its options, or a question such conditions use | Refused |

  A question of a repeating group counts as answered once the group has
  answers. A required question keeps its conditions because showing it,
  unanswered, would leave forms already sent incomplete. The checklist's `answered_completions_count` and each admin
  question's `has_answers` tell the editor what is locked.

### Reading what an earlier step answered

A question of a step's form can read an answer given before that step
(`proposal/earlier_answers.py`):

- A condition (`QuestionDependency`) may name a question of the application form
  or of an earlier step's form. When that step answers once per requested
  offering, any offering's answer can meet it; a question on another per-offering
  form reads the same offering's only.
- `Question.prefill_from` names a question of one of the step's input steps.
  Whoever fills in the form gets that answer as `prefill`, with the step's name,
  while the question has none. It is stored only when they save the form.

Only submitted answers that count are read, and only of questions their form
shows. A later step, a step several people answer, two earlier steps sharing one
form and, for a pre-fill, a step that is not an input are refused. The call
checks report a source that stops being readable
(`form_reads_unreadable_answer`), and warn when an applicant's question follows
an evaluator's answer (`applicant_question_shows_evaluation`).

Nothing is read before the reading step has started. An applicant step also
reads nothing still kept from the applicant, such as a step shown at results
publication: its question stays hidden until then. While changes are requested
from the applicant, their edits to a submitted form count at once.

When a form is replaced by a copy of itself, the questions that read it read the
copy. A form that other forms still read is otherwise kept, and the call checks
name the questions left without a source.

For a condition on another form the API gives `is_met` and the question's UUID,
without its text, the operator or the expected value.

### Form templates

An application or step form that no call owns is a form template: calls start
their own forms from a copy of it. A template belongs to an organization, whose
calls it is offered to, or to the whole portal.

Whoever may create calls in an organization (`CALL.CREATE`, such as its call
organizers) keeps its templates through `/api/checklists-admin/`:

- They create, edit and delete the templates of their organization, and read
  those of the whole portal, which stay with staff.
- `duplicate` copies a form they read, a call's own form included, into a
  template of their organization. It takes an optional `name` and `customer`;
  without `customer` the copy belongs to the organization of the original. A
  form with a condition or a pre-fill on another form's question is copied by
  staff only, because the copy would keep depending on that other form.
- Templates keep different names, because importing a call finds its forms by
  name. A new template whose name the organization or the portal already uses
  gets the organization's name added, and renaming one to such a name is
  refused.
- A template that a call or a step uses itself, instead of a copy, stays with
  staff, because changing it would change that call. It can still be copied.

Whoever may update a call (`CALL.UPDATE`), such as its call managers, reads the
templates of its organization and those of the whole portal, without changing
or duplicating them.

`?is_form_template=true` lists only templates. Deleting a call deletes its own
forms too, so they do not turn into templates; one that another call uses or
that holds answers is kept.

### Automatic Checklist Assignment

When proposals are created for calls with compliance checklists, completion tracking is automatically initialized:

```mermaid
sequenceDiagram
    participant U as User
    participant P as Proposal
    participant S as Signal Handler
    participant PCC as ProposalChecklistCompletion

    U->>P: Create proposal
    P->>P: Save to database
    P->>S: Trigger post_save signal

    alt Call has compliance checklist
        S->>PCC: Create completion tracking
        PCC->>PCC: Initialize incomplete state
    else No compliance checklist
        S->>S: No action needed
    end
```

### Proposal Compliance Workflow

#### 1. Compliance Checklist Access

Proposal managers can access compliance checklists through dedicated endpoints:

```python
# API endpoint: GET /api/proposal-proposals/{uuid}/checklist/
{
    "checklist": {
        "uuid": "...",
        "name": "Research Ethics Compliance",
        "checklist_type": "proposal_compliance"
    },
    "completion": {
        "is_completed": false,
        "completion_percentage": 0.0,
        "requires_review": false,
        "unanswered_required_count": 3
    },
    "questions": [
        {
            "uuid": "...",
            "description": "Does your research involve human subjects?",
            "question_type": "boolean",
            "required": true,
            "existing_answer": null
        }
    ]
}
```

#### 2. Answer Submission

Proposal managers submit compliance answers:

```python
# API endpoint: POST /api/proposal-proposals/{uuid}/submit_answers/
[
    {
        "question_uuid": "...",
        "answer_data": true
    },
    {
        "question_uuid": "...",
        "answer_data": "We follow GDPR guidelines with encrypted storage..."
    }
]
```

#### 3. Automatic Review Triggering

Certain answers can trigger call manager review requirements:

```python
# Question configuration with review trigger
question = Question.objects.create(
    description="Does your research involve vulnerable populations?",
    question_type=QuestionTypes.BOOLEAN,
    review_answer_value=True,  # 'Yes' triggers review
    operator="equals"
)

# When answered 'True', completion is flagged for review
completion.requires_review = True
completion.save()
```

#### 4. Submission Validation

Proposals cannot be submitted while required questions of the call's
compliance checklist are unanswered. `Proposal.can_submit()` reports it, so the
form says what is missing before the applicant presses Submit, and the submit
action refuses it with the same message:

```python
def unanswered_compliance_questions(self) -> int:
    checklist = self.round.call.compliance_checklist
    if not checklist:
        return 0
    completion = self.get_checklist_completion_for(checklist)
    if completion is None:
        # Nothing answered yet: every required question is open.
        return checklist.questions.filter(required=True).count()
    return completion.get_unanswered_required_questions().count()
```

Optional questions never block submission, and answers that call for review
are reviewed after submission rather than holding it back.

### Call Manager Oversight

Call managers have comprehensive oversight capabilities for compliance management:

#### 1. Compliance Overview

View compliance status across all proposals in a call:

```python
# API endpoint: GET /api/proposal-protected-calls/{uuid}/compliance_overview/
{
    "checklist": {
        "name": "Research Ethics Compliance",
        "total_questions": 5,
        "required_questions": 3
    },
    "proposals": [
        {
            "uuid": "...",
            "name": "AI Ethics Study",
            "state": "draft",
            "compliance": {
                "is_completed": true,
                "requires_review": true,
                "completion_percentage": 100.0,
                "reviewed_by": null,
                "review_triggers": [
                    {
                        "question": "Does your research involve human subjects?",
                        "answer": true,
                        "trigger_value": true
                    }
                ]
            }
        }
    ]
}
```

#### 2. Detailed Answer Review

Access detailed compliance answers for specific proposals:

```python
# API endpoint: GET /api/proposal-protected-calls/{uuid}/proposals/{proposal_uuid}/compliance-answers/
{
    "proposal": {
        "uuid": "...",
        "name": "AI Ethics Study",
        "created_by": "Dr. Jane Smith"
    },
    "completion": {
        "is_completed": true,
        "requires_review": true,
        "completion_percentage": 100.0
    },
    "answers": [
        {
            "question_description": "Does your research involve human subjects?",
            "question_type": "boolean",
            "answer_data": true,
            "requires_review": true,
            "user_name": "Dr. Jane Smith"
        }
    ]
}
```

#### 3. Compliance Review and Approval

Call managers can review and approve compliance requirements:

```python
# API endpoint: POST /api/proposal-protected-calls/{uuid}/review_proposal_compliance/
{
    "proposal_uuid": "...",
    "review_notes": "Ethics approval obtained from IRB. Data protection measures adequate."
}

# Response includes review confirmation
{
    "detail": "Compliance review completed successfully",
    "reviewed_by": "Prof. Ethics Chair",
    "reviewed_at": "2024-08-01T10:30:00Z"
}
```

### Integration with Proposal Serializers

Proposal serializers automatically include compliance status information:

```python
class ProposalSerializer:
    def get_compliance_status(self, obj):
        """Get compliance checklist status."""
        if not obj.round.call.compliance_checklist:
            return None

        if not hasattr(obj, 'checklist_completion'):
            return {
                "error": "Compliance checklist not initialized",
                "has_checklist": True,
                "is_completed": False
            }

        completion = obj.checklist_completion
        return {
            "has_checklist": True,
            "is_completed": completion.is_completed,
            "requires_review": completion.requires_review,
            "completion_percentage": completion.get_completion_percentage(),
            "reviewed_by": completion.reviewed_by.full_name if completion.reviewed_by else None,
            "checklist_name": completion.checklist.name,
            "unanswered_required_count": completion.get_unanswered_required_questions().count()
        }

    def get_can_submit(self, obj):
        """Get whether proposal can be submitted."""
        can_submit, error = obj.can_submit()
        return {"can_submit": can_submit, "error": error}
```

### Real-World Use Cases

#### 1. University Ethics Compliance

```python
# Research ethics checklist for academic proposals
ethics_call = Call.objects.create(
    name="Faculty Research Grant Program",
    manager=university_research_office,
    compliance_checklist=research_ethics_checklist
)

# Sample ethics questions
questions = [
    {
        "description": "Does your research involve human subjects?",
        "type": "boolean",
        "triggers_review": True  # Requires IRB oversight
    },
    {
        "description": "Have you obtained IRB approval?",
        "type": "boolean",
        "required": True
    },
    {
        "description": "Upload IRB approval documentation",
        "type": "file_upload",
        "required_if": "previous_answer_yes"
    }
]
```

#### 2. Industry Safety Compliance

```python
# Industrial research safety checklist
safety_call = Call.objects.create(
    name="Industrial Innovation Grants",
    manager=industrial_research_center,
    compliance_checklist=safety_checklist
)

# Safety compliance questions
safety_questions = [
    {
        "description": "Does your research involve hazardous materials?",
        "type": "boolean",
        "triggers_review": True
    },
    {
        "description": "Select applicable safety categories",
        "type": "multi_select",
        "options": ["Chemical", "Biological", "Radiological", "Physical"]
    },
    {
        "description": "Describe safety protocols and risk mitigation",
        "type": "text_area",
        "required": True
    }
]
```

#### 3. Government Security Clearance

```python
# Security clearance for government research
security_call = Call.objects.create(
    name="Defense Research Initiative",
    manager=defense_agency,
    compliance_checklist=security_clearance_checklist
)

# Security questions with automatic review triggers
security_questions = [
    {
        "description": "Does your research involve classified information?",
        "type": "boolean",
        "triggers_review": True  # Automatic security review
    },
    {
        "description": "List team members requiring security clearance",
        "type": "text_area",
        "required_if": "classified_research"
    },
    {
        "description": "Facility security clearance level",
        "type": "single_select",
        "options": ["Unclassified", "Confidential", "Secret", "Top Secret"]
    }
]
```

### Benefits of Compliance Integration

1. **Automated Compliance Tracking**: Ensures all proposals meet regulatory requirements before submission
2. **Flexible Question Types**: Supports various question formats (boolean, text, select, date) for comprehensive compliance assessment
3. **Review Triggering**: Automatically flags proposals requiring additional oversight based on specific answers
4. **Call Manager Oversight**: Provides administrators with comprehensive compliance monitoring and approval capabilities
5. **Audit Trail**: Maintains complete records of compliance answers and review decisions
6. **Integration with Submission**: Prevents non-compliant proposals from being submitted to review process

The compliance checklist system seamlessly integrates with the existing proposal workflow while providing the flexibility needed for various regulatory and institutional requirements.

## Advanced Features

### Project Integration

Accepted proposals create Waldur projects with automatic configuration:

```mermaid
graph LR
    subgraph "Proposal Acceptance"
        P[Proposal ACCEPTED] --> PC[Project Creation]
        PC --> RM[Role Mapping]
        RM --> RA[Resource Allocation]
    end

    subgraph "Project Setup"
        PPRM[ProposalProjectRoleMapping] --> AR[Assign Roles]
        AR --> UP[User Permissions]
        UP --> RS[Resource Access]
    end
```

### Notification System

Comprehensive notification system keeps stakeholders informed:

| Event | Recipients | Content |
|-------|-----------|---------|
| **Proposal Submitted** | Call managers, reviewers | New proposal requiring review |
| **Review Assigned** | Individual reviewers | Review assignment with deadline |
| **Review Completed** | Call managers | Review submitted notification |
| **Proposal Accepted** | Proposal team, call managers | Acceptance with resource details |
| **Proposal Rejected** | Proposal team | Rejection with feedback |
| **Round Closing** | All stakeholders | Deadline reminder |

### Audit Trail

Complete audit logging for compliance and transparency:

```python
# All state changes logged
proposal.tracker.has_changed('state')  # Tracks state transitions
review.tracker.has_changed('summary_score')  # Tracks review updates

# Event logging integration
event_logger.proposal.info(
    'Proposal {proposal_name} has been accepted.',
    event_type=EventType.PROPOSAL_ACCEPTED,
    event_context={'proposal': proposal}
)
```

## Error Handling and Data Integrity

### Validation Framework

Comprehensive validation ensures data consistency:

```python
class ProposalProjectRoleMapping:
    def clean(self):
        # Ensure project role is actually for projects
        if (self.project_role and
            self.project_role.content_type.model_class().__name__ != "Project"):
            raise ValidationError("Role should belong to the project type.")

        # Ensure proposal role is for proposals
        if self.proposal_role.content_type.model_class().__name__ != "Proposal":
            raise ValidationError("Role should belong to the proposal type.")
```

### State Transition Guards

Prevent invalid state changes:

```python
def submit_proposal(proposal):
    if proposal.state != ProposalStates.DRAFT:
        raise IncorrectStateException("Can only submit draft proposals")

    if not proposal.requestedresource_set.exists():
        raise ValidationError("Proposal must include resource requests")

    proposal.state = ProposalStates.SUBMITTED
    proposal.save()
```

### Submission checks from other apps

The rules a draft must meet before submission are the proposal app's own:
`ProposalViewSet.submit_validators`, the re-checks `submit` runs under the
proposal's row lock, and `Proposal.can_submit()`, which the API exposes as
`can_submit` so the form can say what is missing. Another app adds a rule of
its own through `waldur_mastermind.proposal.submission_checks`, from its
`AppConfig.ready()`. It does not append to `submit_validators`: that depends
on import order, is not re-checked under the lock and is invisible to
`can_submit`.

```python
from django.apps import AppConfig


class ProposalFormsConfig(AppConfig):
    name = "my_project.proposal_forms"

    def ready(self):
        from waldur_mastermind.proposal import submission_checks

        from . import responses

        def forms_answered(proposal):
            missing = responses.missing_forms(proposal)
            if missing:
                return f"Fill in these forms before submitting: {', '.join(missing)}."
            return None

        submission_checks.register_submission_check("forms", forms_answered)
```

A check takes the proposal and returns the reason to show the applicant, or
`None` when the proposal passes. A registered check is consulted:

- by `Proposal.can_submit()`, after the built-in rules, so `can_submit` in the
  API is `false` with the check's reason as `error`;
- by the submit validators (last), and again in `submit` under the row lock,
  so a change made between the two is caught. A failure is a 400 with
  `{"<key>": ["<reason>"]}`;
- while changes are requested of the applicant, by
  `Proposal.can_submit_changes(parts)` and `submit_changes`, but only when it
  was registered with `parts` and one of them is unlocked:

```python
submission_checks.register_submission_check(
    "forms",
    forms_answered,
    parts=[ChangeRequestParts.DOCUMENTS, ChangeRequestParts.field("description")],
)
```

Without `parts`, a check applies to the first submission only. `parts` must
be parts a request for changes to the proposal can unlock
(`submission_checks.CHECKABLE_PARTS`); anything else -- a typo, or a
post-award run's part -- is a `ValueError` at registration rather than a check
that silently never applies. Changes to a post-award run (an extension
request, a final report) leave the accepted proposal as it was and consult no
registered check. Checks run in registration order and the first failure is
reported. Keys are unique: registering a key again replaces its check and
keeps its place, so a module loaded twice in tests registers it once;
`unregister_submission_check(key)` removes it.

The reason is visible to anyone who can retrieve the proposal, as
`can_submit.error`, and is the body of the 400: say what the applicant has to
do, and never embed internal data in it -- other proposals or users,
configuration, an exception's text.

A check runs for every proposal whose `can_submit` is serialised, list views
included, so it must be cheap. It should not raise: one that does is logged
with its key and the proposal's UUID and counts as a failure with a generic
reason, so the proposal cannot be submitted but can still be read. The
workflow dry run submits a synthetic proposal and does not consult registered
checks.

### Resource Cleanup

Automatic cleanup for canceled or rejected proposals:

```python
def cleanup_proposal_resources(proposal):
    if proposal.state in [ProposalStates.CANCELED, ProposalStates.REJECTED]:
        # Clean up any provisional resources
        proposal.requestedresource_set.filter(
            resource__state=ResourceStates.CREATING
        ).update(resource__state=ResourceStates.TERMINATED)
```

## Performance Considerations

### Query Optimization

- Eager loading for nested relationships
- Database indexes on frequently queried fields
- Efficient permission filtering

### Scalability Patterns

- Asynchronous review assignment for large calls
- Batch processing for resource allocation
- Cached statistics for dashboard views

### Monitoring Integration

- Review progress tracking
- Resource utilization monitoring

## Related Documentation

- [Call Eligibility and Applicant Attributes](./proposals-eligibility.md) - AAI-based eligibility restrictions and GDPR-compliant attribute exposure
- [Conflict of Interest Detection](./proposals-coi.md) - COI management and detection workflows
- [Reviewer Matching](./proposals-matching.md) - Affinity scoring, reviewer suggestions and assignment
- [User Profile Attributes](../user-profile-attributes.md) - User attribute reference for AAI integration
