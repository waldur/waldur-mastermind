# Conflict of Interest (COI) Detection System

The Waldur proposal module includes an automated Conflict of Interest detection system that identifies potential conflicts between reviewers and proposals. This ensures fair and unbiased peer review processes.

## Architecture Overview

```text
┌──────────────────────────────────────────────────────────────────────────────────────────────────┐
│                              COI Detection System - Architecture                                 │
└──────────────────────────────────────────────────────────────────────────────────────────────────┘

                                    ┌─────────────────────┐
                                    │    Call Manager     │
                                    │  triggers detection │
                                    └──────────┬──────────┘
                                               │
                                               ▼
┌─────────────────────────────────────────────────────────────────────────────────────────────────┐
│                                     API Endpoint                                                │
│                       POST /api/proposal-protected-calls/{uuid}/detect-conflicts/               │
└─────────────────────────────────────────────┬───────────────────────────────────────────────────┘
                                              │
                                              ▼
                               ┌──────────────────────────────┐
                               │     COIDetectionJob          │
                               │  (created with PENDING state)│
                               └──────────────┬───────────────┘
                                              │
                                              ▼
                               ┌──────────────────────────────┐
                               │     Celery Task Queue        │
                               │    run_coi_detection.delay() │
                               │      (Background Job)        │
                               └──────────────┬───────────────┘
                                              │
                                              ▼
┌─────────────────────────────────────────────────────────────────────────────────────────────────┐
│                                BACKGROUND COI DETECTION                                         │
│                                                                                                 │
│  ┌─────────────────┐      ┌─────────────────┐      ┌─────────────────────┐                     │
│  │ Get Reviewers   │─────▶│  Get Proposals  │─────▶│  For each pair:     │                     │
│  │ (Accepted pool) │      │  (in this call) │      │  Reviewer×Proposal  │                     │
│  └─────────────────┘      └─────────────────┘      └──────────┬──────────┘                     │
│                                                               │                                 │
│                           ┌───────────────────────────────────┼───────────────────────────┐     │
│                           │                                   │                           │     │
│                           ▼                                   ▼                           ▼     │
│            ┌──────────────────────────┐   ┌──────────────────────────┐   ┌────────────────────┐│
│            │ Named Personnel Check    │   │ Institutional Check      │   │ Co-authorship Check││
│            │                          │   │                          │   │                    ││
│            │ • User ID match          │   │ • Same organization      │   │ • Shared papers    ││
│            │ • ORCID match            │   │ • Same department        │   │ • ORCID coauthors  ││
│            │ • Email match            │   │ • Former affiliation     │   │ • Name fuzzy match ││
│            │ • Fuzzy name match       │   │   (within lookback)      │   │   (within lookback)││
│            └────────────┬─────────────┘   └────────────┬─────────────┘   └─────────┬──────────┘│
│                         │                              │                           │           │
│                         └──────────────────────────────┴───────────────────────────┘           │
│                                                        │                                        │
│                                                        ▼                                        │
│                                     ┌──────────────────────────────────────┐                   │
│                                     │  ConflictOfInterest Record Created   │                   │
│                                     │  (with evidence_data as JSON)        │                   │
│                                     └──────────────────────────────────────┘                   │
└─────────────────────────────────────────────────────────────────────────────────────────────────┘
```

## Detection Algorithms

The system runs three detection algorithms for each reviewer-proposal pair:

### 1. Named Personnel Detection

Checks if the reviewer is named in the proposal team. This is considered a **real conflict** that requires automatic recusal.

**Match criteria:**

- User ID match (most reliable)
- ORCID identifier match
- Email address match
- Fuzzy name match (threshold: 90% similarity)
- Alternative names match

### 2. Institutional Affiliation Detection

Identifies conflicts based on organizational affiliations between reviewers and applicant institutions.

**Detection rules:**

| Scenario | COI Type | Severity |
|----------|----------|----------|
| Current same institution | `INST_SAME` | Real |
| Former institution (within lookback) | `INST_FORMER` | Apparent |
| Same department | `INST_DEPT` | Apparent |

### 3. Co-authorship Detection

Analyzes shared publications between reviewers and proposal team members.

**Matching logic:**

1. Get reviewer's publications within the lookback period
2. Extract coauthors from each publication
3. Compare against proposal team members using:
   - ORCID matching (most reliable)
   - Fuzzy name matching (threshold: 85%)

**Severity determination:**

- Recent co-authorship (last year) + 3+ papers → Real conflict
- Older co-authorship or fewer papers → Apparent conflict

## COI Types

| Type Code | Description | Severity |
|-----------|-------------|----------|
| `ROLE_NAMED` | Reviewer is named in proposal personnel | Real |
| `INST_SAME` | Same current institution as applicant | Real |
| `INST_FORMER` | Former institution overlap within lookback | Apparent |
| `INST_DEPT` | Same department affiliation | Apparent |
| `COAUTH_RECENT` | Recent co-authored papers | Apparent |
| `COAUTH_OLD` | Older co-authored papers | Potential |
| `FIN_DIRECT` | Direct financial interest | Real |
| `REL_FAMILY` | Family relationship | Real |
| `REL_MENTOR` | Mentor/mentee relationship | Real |
| `REL_SUPERVISOR` | Supervisor/supervisee relationship | Real |
| `COLLAB_ACTIVE` | Active collaboration | Real |
| `COLLAB_GRANT` | Shared grant funding | Apparent |
| `REL_EDITORIAL` | Editorial relationship | Apparent |
| `COMPET` | Competitive relationship | Apparent |
| `ROLE_CONF` | Conference organizer relationship | Apparent |
| `INST_CONSORT` | Consortium membership | Potential |
| `CONF_ATTEND` | Conference participation | Potential |
| `SOC_MEMBER` | Professional society membership | Potential |

## Severity Levels

| Level | Description | Action Required |
|-------|-------------|-----------------|
| **Real** | Must recuse from review | Reviewer cannot participate |
| **Apparent** | Requires management | May proceed with management plan |
| **Potential** | Disclosure only | Document and monitor |

## Status Workflow

```text
   ┌─────────┐
   │ PENDING │◀──────────────── (initial state from detection)
   └────┬────┘
        │
        ├───────────────┬───────────────┐
        ▼               ▼               ▼
   ┌───────────┐   ┌──────────┐   ┌──────────┐
   │ DISMISSED │   │  WAIVED  │   │ RECUSED  │
   │(not valid)│   │(with mgmt│   │(reviewer │
   │           │   │  plan)   │   │ removed) │
   └───────────┘   └──────────┘   └──────────┘
```

### Status Descriptions

| Status | Description | Use Case |
|--------|-------------|----------|
| **PENDING** | Awaiting manager review | Initial state for all detected conflicts |
| **DISMISSED** | Not a valid conflict | False positive or outdated information |
| **WAIVED** | Allowed with management plan | Conflicts where reviewer may proceed with mitigation |
| **RECUSED** | Reviewer removed from assignment | Serious conflicts requiring removal |

## Configuration

Each call can have its own COI detection configuration via `CallCOIConfiguration`:

```python
CallCOIConfiguration:
├── coauthorship_lookback_years: 3      # How far back to check publications
├── coauthorship_threshold_papers: 1    # Min shared papers to flag
├── institutional_lookback_years: 2     # How far back for former affiliations
├── auto_detect_coauthorship: true      # Enable/disable coauthorship check
├── auto_detect_institutional: true     # Enable/disable institutional check
├── auto_detect_named_personnel: true   # Enable/disable named personnel check
├── include_same_institution: true      # Flag same-institution conflicts
├── recusal_required_types: [...]       # COI types requiring automatic recusal
├── management_allowed_types: [...]     # COI types that can be managed with plan
├── disclosure_only_types: [...]        # COI types requiring disclosure only
└── invitation_proposal_disclosure: str # Proposal info shown in invitations
```

### Invitation Proposal Disclosure Levels

The `invitation_proposal_disclosure` setting controls what proposal information reviewers see when receiving invitations:

| Level | Description | Use Case |
|-------|-------------|----------|
| `titles_only` | Only proposal titles shown | Maximum confidentiality |
| `titles_and_summaries` | Titles and project summaries | Balanced approach |
| `full_details` | Complete proposal details | Full transparency |

This helps reviewers identify potential conflicts before accepting invitations.

## Data Sources

The detection system uses data from multiple sources:

### Reviewer Data

```text
ReviewerProfile ─────────┬──── ReviewerPublication ──── coauthors (JSON)
     │                   │
     │                   └──── ReviewerAffiliation ──── organization, department
     │
     └── orcid_id, alternative_names
```

### Proposal Data

```text
Proposal ────────────────┬──── ProjectIndication ──── project_pi (User)
     │                   │
     │                   └──── team_members
     │
     └── project.customer (applicant organization)
```

## API Endpoints

### Trigger COI Detection

```http
POST /api/proposal-protected-calls/{uuid}/detect-conflicts/
{
    "job_type": "full_call"
}
```

Creates a `COIDetectionJob` and queues background processing. `job_type` is `full_call` (the default) or `incremental`.

### View Conflicts for a Call

```http
GET /api/proposal-protected-calls/{uuid}/conflicts/
```

Returns all detected conflicts for the call.

### Manage Individual Conflicts

```http
POST /api/conflicts-of-interest/{uuid}/dismiss/
POST /api/conflicts-of-interest/{uuid}/waive/
POST /api/conflicts-of-interest/{uuid}/recuse/
```

## Background Processing

COI detection runs as a Celery background task to handle large reviewer pools:

```python
@shared_task(name="waldur_mastermind.proposal.run_coi_detection")
def run_coi_detection(job_uuid: str):
    """
    Run automated COI detection for a call in the background.

    Processes all reviewer-proposal pairs and detects conflicts
    based on co-authorship, institutional affiliations, and named personnel.
    """
```

### Job States

| State | Description |
|-------|-------------|
| `PENDING` | Job created, waiting for worker |
| `RUNNING` | Detection in progress |
| `COMPLETED` | All pairs processed successfully |
| `FAILED` | Error occurred during processing |
| `CANCELLED` | Job cancelled by user |

### Progress Tracking

The job tracks progress during execution:

- `total_pairs`: Total reviewer-proposal pairs to check
- `processed_pairs`: Pairs checked so far
- `conflicts_found`: Number of conflicts detected

## Evidence Storage

Each detected conflict stores structured evidence:

```python
ConflictOfInterest:
├── evidence_description: str   # Human-readable description
├── evidence_data: JSON         # Structured evidence details
│   ├── shared_publications     # For co-authorship conflicts
│   ├── match_reason            # For named personnel conflicts
│   ├── affiliation_details     # For institutional conflicts
│   └── lookback_years          # Configuration used
├── detection_method: str       # automated/self_disclosed/reported
└── management_plan: str        # Required for waived conflicts
```

## Integration with Review Assignment

COI detection integrates with the review assignment workflow:

1. Before assigning reviewers, check for confirmed/recused conflicts
2. Reviewers with real conflicts are excluded from assignment pool
3. Reviewers with waived conflicts may be assigned with oversight

## Self-Disclosure

The system supports two types of self-disclosed conflicts:

### Periodic General Disclosures

Reviewers can submit periodic disclosure forms (annual, call-level) for general conflicts:

```http
POST /api/coi-disclosures/
{
    "call": "https://waldur.example.com/api/proposal-protected-calls/<call-uuid>/",
    "certified": true,
    "has_financial_interests": false,
    "has_personal_relationships": false,
    "has_other_conflicts": true,
    "other_conflicts_description": "I have consulting relationships with...",
    "valid_until": "2027-12-31"
}
```

Leave `call` out for a general annual disclosure.

These forms track general financial interests and relationships with `valid_until` expiry.

A filed disclosure is not edited or deleted. The reviewer who filed it can withdraw it:

```http
POST /api/coi-disclosures/<uuid>/withdraw/
```

The form stays on record, visible to the same people as before, with `is_current` false
and `withdrawn_at` set. With `COI_DISCLOSURE_REQUIRED` on, it no longer counts as the
call's disclosure: the check runs when a review is created and when an assignment offer
is accepted, so the reviewer files a new one before starting another review of that
call. Reviews already under way are not affected, just as when a disclosure expires.
Only the reviewer who filed it may withdraw it: call managers and staff cannot.
Recorded `ConflictOfInterest` records and assignments are not affected.

### Proposal-Specific Conflicts at Invitation Acceptance

When accepting a reviewer invitation, reviewers can optionally declare conflicts with specific proposals. This creates `ConflictOfInterest` records (not disclosure forms):

```http
POST /api/reviewer-invitations/{token}/accept/
{
    "declared_conflicts": [
        {
            "proposal_uuid": "<proposal-uuid>",
            "coi_type": "COAUTH_RECENT",
            "description": "I co-authored a paper with the PI in 2024"
        }
    ]
}
```

**Key differences from periodic disclosures:**

| Aspect | COIDisclosureForm | ConflictOfInterest (self-disclosed) |
|--------|-------------------|-------------------------------------|
| Scope | General/call-level | Specific proposal |
| Timing | Periodic/annual | At invitation acceptance |
| Fields | `valid_until`, `is_current` | `proposal`, `coi_type`, `severity` |
| Detection method | N/A | `self_disclosed` |

**Self-declared conflict workflow:**

1. Reviewer receives invitation with proposal list
2. Reviews proposals (based on `invitation_proposal_disclosure` setting)
3. Optionally declares conflicts with specific proposals
4. Accepts invitation (NOT blocked by declared conflicts)
5. Manager reviews self-declared conflicts via normal COI management

### Conflicts Reported by an Evaluator Role's Holder

A conflict is recorded against the person (`user`), and against their
reviewer profile (`reviewer`) when they have one: the holder of an evaluator
role on a proposal, such as a rapporteur, needs no profile to report one.

While an assignment waits for its holder to confirm having no conflict
(`awaits_coi_confirmation`), `GET /api/proposal-role-assignments/{uuid}/`
carries a `conflict_check` block, so the holder can decide before the
proposal opens to them: its name and summary, its applicant team with only
the attributes the call's applicant visibility config shows evaluators (full
name, organisation, affiliations), and the offerings it requests. Null once
confirmed, or while a conflict stands.

The holder confirms with `confirm_no_conflict`, or reports a conflict, before
or after confirming:

```http
POST /api/proposal-role-assignments/{uuid}/report_conflict/
{
    "coi_type": "REL_SUPERVISOR",
    "description": "The PI was my doctoral student until 2024."
}
```

The conflict is recorded as `pending` and `self_disclosed`, the severity from
the call's COI type handling unless given. From then on the role gives no
access to the proposal, and its contribution slots end. The call's managers
(those not on the applicant team) receive `proposal.conflict_reported`.
Recusing the holder revokes the role; dismissing or waiving the conflict
gives the access back, after the holder confirms if the step asks for it.

### Reviewers Declare on Accepting an Assignment

On a call where any enabled step has `requires_coi_confirmation`, a reviewer
confirms having no conflict when accepting the assignment:

```http
POST /api/assignment-items/{uuid}/accept/
{"coi_confirmed": true}
```

Without it, or while a conflict is on record between them and the proposal,
the request is refused and no review is created. The review keeps
`coi_confirmed`, `coi_confirmed_at` and `coi_declaration_text`; submitting it
does not ask again. A review without the confirmation still needs it on submit.
Only the reviewer can confirm: staff accepting for them get a 403.

Until then the proposal itself is closed to the reviewer.
`GET /api/my-assignment-batches/{uuid}/` carries, per item,
`coi_confirmation_required`, `coi_declaration_text` and a `conflict_check` as
above, with the summary only as far as `invitation_proposal_disclosure` allows.

A reviewer who has a conflict reports it instead of accepting. This works on
any call, and only for the reviewer themselves:

```http
POST /api/assignment-items/{uuid}/report-conflict/
{
    "coi_type": "INST_SAME",
    "description": "We work in the same department."
}
```

The conflict is recorded as above, next to any already standing, which is
settled on its own. The item becomes `coi_blocked`, and so does every other
assignment of the proposal the reviewer has yet to answer; the call's managers
receive `proposal.conflict_reported`. Dismissing or waiving the conflict, or
`force-unblock`, returns the item to `pending` with its original deadline and
sends its batch again; the reviewer still confirms on accepting. An item that
can no longer be answered (the proposal decided or no longer going through the
step, the reviewer out of the pool, on the applicant team or without the expert
contract the call requires) becomes `expired` instead, and `force-unblock` is
refused. Recusing keeps it blocked.

## Best Practices

1. **Run detection early**: Trigger COI detection as soon as the reviewer pool is finalized
2. **Review pending conflicts**: Don't leave conflicts in pending status
3. **Document waivers**: Always provide management plans for waived conflicts
4. **Update reviewer profiles**: Ensure reviewer publications and affiliations are current
5. **Configure appropriately**: Adjust lookback periods based on field norms

## Related Documentation

- [Proposals Overview](proposals.md) - Complete proposal module documentation
- [Reviewer-Proposal Matching](proposals-matching.md) - Affinity scoring and assignment algorithms
- [Review System](proposals.md#review-system-architecture) - Review assignment and scoring
