# Core Checklists

The core checklist module provides a flexible questionnaire system that enables organizations to manage various types of compliance and metadata requirements through customizable questionnaires with conditional logic and review workflows.

## Overview

The checklist system is designed as an extendable staff-configured metadata schema
to be used in different scenarios, for example:

- **Project Metadata**: Extendable schema for project metadata
- **Project Compliance**: Ensures projects meet organizational standards
- **Proposal Compliance**: Validates proposals before submission
- **Offering Compliance**: Verifies marketplace offerings meet requirements

## Core Models

### Category

Groups checklists by category with icon support for UI display. Categories provide organizational structure for managing different types of compliance checklists.

### Checklist

Main container for compliance questions. Each checklist has a type (project/proposal/offering compliance/project metadata) and contains an ordered set of questions that users must complete.

**Key features:**

- Type-based categorization (project_compliance, proposal_compliance, offering_compliance, project_metadata)
- Dynamic question visibility based on user context and dependencies
- Optional category grouping for UI organization
- Timestamped for audit trail

### Question

Individual questions with configurable types, ordering, conditional user guidance, and review trigger logic based on answer values.

**Question Types:**

- **Boolean**: Yes/No/N/A responses
- **Confirmation**: A statement to tick, such as a declaration before submission; only a ticked box counts as answered (see below)
- **Single Select**: Choose one option from a list
- **Multi Select**: Choose multiple options from a list
- **Text Input**: Short text responses
- **Text Area**: Long text responses
- **Number**: Numeric input with optional min/max validation constraints
- **Date**: Date selection
- **File**: Single file upload with validation
- **Multiple Files**: Multiple file uploads with validation
- **Phone Number**: Phone number input (string format)
- **Year**: Year selection with optional min/max validation
- **Email**: Email address input
- **URL**: Website URL input
- **Country**: Country selection (supports `in`/`not_in` operators for regional triggers)
- **Rating**: Rating scale input (e.g., 1-5, 1-10) with min/max validation
- **Datetime**: Combined date and time input (ISO 8601 format)
- **Likert**: Agreement scale of 3, 5 or 7 points with labelled ends and an optional N/A
- **Rich Text**: Formatted long text with an optional character limit
- **Repeating Group**: A block of questions (`Question.parent`) answered once per row; the group's answer holds the rows
- **Title**, **Instructions**, **Section**: Layout elements that take no answer (see below)

**Features:**

- Conditional visibility based on dependencies
- Review triggering based on answer values
- Conditional user guidance display
- Required/optional questions
- Ordered display

#### CONFIRMATION Question Type

A declaration the respondent ticks. Its text is the question's `description`, and its answer is `true` or `false`.

- Only `true` counts as answered. An unticked box may be saved with a draft, but a required confirmation then stays unanswered: a proposal cannot be submitted, and the question is listed among the unanswered ones. A required BOOLEAN question, by contrast, is answered by "No" too.
- Conditions, review triggers and guidance on it use the `equals` operator with the value `true` only.
- A workflow step whose form is required cannot be completed while no contributor has ticked it. A survey summary counts only ticks.
- It may be a question of a repeating group, ticked once per row.

#### TITLE, INSTRUCTIONS and SECTION Layout Elements

These types structure a form and are never answered. Their text is the question's `description`.

- **Title** is a heading; **Instructions** is a block of explanatory text.
- **Section** is a heading that questions join through `Question.section`. A question in a section is still answered and counted on its own; hiding the section (through its own dependencies) hides its questions.
- They are never required, never counted in completion progress, and take no review triggers or conditional guidance. An answer sent to one is refused.
- They may have dependencies, but no dependency may point at one. A section cannot depend on a question inside it.
- Only the forms of a call can have them: checklists of type `proposal_compliance`, `workflow_step` or `resource_request` (`ChecklistTypes.CALL_FORM_TYPES`). A checklist that holds them keeps to these types.
- Sections don't nest. A question inside a repeating group cannot set a section; the repeating group itself may sit in one.
- A question that already has answers or dependents cannot become a layout element, and a section that holds questions keeps its type.

#### Export Alias, Autofill Source and Hiding Answers from the Applicant

Three settings of a question in the forms of a call:

- **`export_alias`**: a slug of up to 100 characters that heads the question's column in the evaluations export and the proposals export's resource requests sheet, in place of its text. It is unique within a checklist when set, and is refused on a layout element and on a question inside a repeating group, whose answers are exported in the group's column. Answers expose it as `question_export_alias`.
- **`autofill_source`**: a profile field (`AutofillSources`) suggested as the answer while the question has none, for `text_input`, `text_area`, `email` and `phone_number` questions at the top level of a form. The checklist response carries it as `autofill_value`, only for the user the view's `checklist_autofill_user` hook names: the one filling in the form for themselves. Anyone else reading it gets none. User fields are read from the user; other sources register a resolver in `utils.AUTOFILL_RESOLVERS`, as proposal does for ORCID.
- **`hidden_from_applicant`**: keeps the question's answers from the applicant team, such as a confidential note in an evaluation form. It is offered on `workflow_step` checklists only, and not on a title, instructions or a question inside a repeating group; on a section it covers every question in it, and a group's questions follow the group. `hidden_answers.check_conditions` refuses a condition that would give a hidden answer away, `answered_changes` keeps the setting once such answers exist, and a scope's `hides_answers_kept_from_applicant(user)` decides who is kept from them, files included (`media_access`).

Changing a question's type resets the settings only the old type used (`utils.unused_type_fields`), clears `autofill_source` when the new type does not take it, and clears a review or guidance trigger no answer of the new type can match. It is refused while another question's condition on it could not match the new type.

#### NUMBER, YEAR, and RATING Question Type Validation

NUMBER, YEAR, and RATING type questions support optional validation constraints for form generation and server-side validation:

- **min_value**: Minimum allowed numeric value (decimal field with 4 decimal places)
- **max_value**: Maximum allowed numeric value (decimal field with 4 decimal places)
- **Validation**: Server-side validation rejects answers outside the specified range
- **UI Integration**: Min/max values are exposed through serializers for client-side form constraints
- **Format Support**: NUMBER accepts integer and floating-point; YEAR and RATING accept integers

**Example API Usage - NUMBER:**

```http
POST /api/checklists-admin-questions/
Content-Type: application/json

{
  "description": "Enter project budget (in thousands)",
  "question_type": "number",
  "checklist": "http://localhost:8000/api/checklists-admin/{checklist_uuid}/",
  "required": true,
  "min_value": "1.0",
  "max_value": "10000.0",
  "user_guidance": "Budget should be in thousands of dollars (e.g., 100 for $100,000)",
  "order": 1
}
```

**Example API Usage - YEAR:**

```http
POST /api/checklists-admin-questions/
Content-Type: application/json

{
  "description": "Year the organization was established",
  "question_type": "year",
  "checklist": "http://localhost:8000/api/checklists-admin/{checklist_uuid}/",
  "required": true,
  "min_value": "1900",
  "max_value": "2030",
  "order": 2
}
```

**Example API Usage - RATING:**

```http
POST /api/checklists-admin-questions/
Content-Type: application/json

{
  "description": "Rate your satisfaction (1-5 stars)",
  "question_type": "rating",
  "checklist": "http://localhost:8000/api/checklists-admin/{checklist_uuid}/",
  "required": true,
  "min_value": "1",
  "max_value": "5",
  "user_guidance": "1 = Very Dissatisfied, 5 = Very Satisfied",
  "order": 3
}
```

**Validation Scenarios:**

- Budget ranges (e.g., $1K - $10M) - NUMBER
- Percentages (0-100) - NUMBER
- Age ranges (18-100) - NUMBER
- Scientific measurements with decimal precision - NUMBER
- Year of establishment (1900-2030) - YEAR
- Satisfaction ratings (1-5 or 1-10 scale) - RATING
- Net Promoter Score (0-10) - RATING

#### FILE and MULTIPLE_FILES Question Type Validation

FILE and MULTIPLE_FILES type questions support comprehensive validation for secure file uploads with configurable restrictions:

- **allowed_file_types**: List of allowed file extensions (e.g., `['.pdf', '.doc', '.docx']`)
- **allowed_mime_types**: List of allowed MIME types for security (e.g., `['application/pdf', 'application/msword']`)
- **max_file_size_mb**: Maximum file size in megabytes per file
- **max_files_count**: Maximum number of files (MULTIPLE_FILES only)

**Security Features:**

- **Header-Based Validation**: Uses file content detection (via `python-magic`) rather than trusting extensions
- **Dual Validation**: When both extensions and MIME types are specified, files must match both criteria
- **Wildcard Support**: MIME types support wildcards like `image/*` for category-based validation
- **Spoofing Prevention**: Rejects files with mismatched extensions and MIME types (e.g., executable file renamed to `.pdf`)

**Example API Usage:**

```http
POST /api/checklists-admin-questions/
Content-Type: application/json

{
  "description": "Upload compliance documents",
  "question_type": "multiple_files",
  "checklist": "http://localhost:8000/api/checklists-admin/{checklist_uuid}/",
  "required": true,
  "allowed_file_types": [".pdf", ".docx"],
  "allowed_mime_types": ["application/pdf", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"],
  "max_file_size_mb": 25,
  "max_files_count": 5,
  "user_guidance": "Upload your compliance documentation. Accepted formats: PDF and Word documents.",
  "order": 1
}
```

**File Answer Format:**

Users submit files as base64 encoded content. The system automatically detects MIME types and stores files securely.

Single file (FILE type):

```json
{
  "name": "compliance_report.pdf",
  "content": "JVBERi0xLjQKMSAwIG9iago8PAovVHlwZSAvQ2F0YWxvZwo+PgplbmRvYmoKeHJlZgowIDEKMDAwMDAwMDAwMCA2NTUzNSBmIAp0cmFpbGVyCjw8Ci9TaXplIDEKL1Jvb3QgMSAwIFIKPj4Kc3RhcnR4cmVmCjkKJSVFT0Y="
}
```

Multiple files (MULTIPLE_FILES type):

```json
[
  {
    "name": "technical_spec.pdf",
    "content": "JVBERi0xLjQKMSAwIG9iago8PAovVHlwZSAvQ2F0YWxvZwo+PgplbmRvYmoKeHJlZgowIDEKMDAwMDAwMDAwMCA2NTUzNSBmIAp0cmFpbGVyCjw8Ci9TaXplIDEKL1Jvb3QgMSAwIFIKPj4Kc3RhcnR4cmVmCjkKJSVFT0Y="
  },
  {
    "name": "user_manual.docx",
    "content": "UEsDBBQABgAIAAAAIQAAAAAAAAAAAAAAAQAAABEAAABkb2NQcm9wcy9jb3JlLnhtbIFCwI9Z..."
  }
]
```

After submission, the system processes files and stores metadata:

Processed single file response:

```json
{
  "name": "compliance_report.pdf",
  "size": 1234,
  "mime_type": "application/pdf",
  "stored_file_id": "550e8400-e29b-41d4-a716-446655440000"
}
```

**Uploading a file apart from the answers:**

Base64 grows each file by a third, and every new file then travels in one
`submit_answers` request. A client can instead upload each file on its own,
as `multipart/form-data`, to `upload_answer_file`:

```http
POST /api/{app}/{uuid}/upload_answer_file/
Content-Type: multipart/form-data

question_uuid=<FILE or MULTIPLE_FILES question>
file=<the file>
```

The file is held to the question's allowed types, MIME types, size and PDF
page limits (400 naming the limit otherwise), under the same permissions as
`submit_answers`. The response (201) holds the entry to send in the answer
(`name`, `size`, `mime_type`, `stored_file_id`), the question's `limit` and
the earlier uploads this one `discarded`:

```json
{
  "name": "compliance_report.pdf",
  "size": 1234,
  "mime_type": "application/pdf",
  "stored_file_id": "550e8400e29b41d4a716446655440000",
  "limit": 1,
  "discarded": [
    {"stored_file_id": "6fa459eae29b41d4a716446655440001", "name": "draft.pdf"}
  ]
}
```

`submit_answers` accepts that `stored_file_id` only from the user who uploaded
it, for the same question of the same checklist completion. Of an
already-stored file entry it saves only `name`, `size`, `mime_type` and
`stored_file_id`: extra keys, such as `limit` and `discarded` when the whole
upload response is sent back, are ignored.

Of the files a user uploaded to a question that no saved answer names yet,
only as many as one answer may hold are kept, the newest: `limit` is 1 for
FILE, `max_files_count` for MULTIPLE_FILES, and null (nothing discarded) when
MULTIPLE_FILES sets no count. An upload that pushes earlier ones beyond the
limit deletes their files and lists them in `discarded`, so a client can tell
the user which files were replaced. Sending a discarded `stored_file_id` to
`submit_answers` afterwards is refused with 400: "“draft.pdf”: replaced by a
newer upload to the question '…', which keeps at most 1 unsaved file(s). Send
the newer upload, or upload this file again."

A file no answer names is deleted by the daily `cleanup-unclaimed-answer-files`
task once it is seven days old.

Base64 `{name, content}` entries keep working, alone or beside uploaded ones.

**Validation Scenarios:**

- **Document Management**: Restrict to office documents with `["application/pdf", "application/msword", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"]`
- **Image Upload**: Use `["image/*"]` to allow any image format while preventing executable files
- **Mixed Media**: Combine specific types like `["application/pdf", "image/jpeg", "image/png"]`
- **Size Control**: Set appropriate limits based on content type (e.g., 50MB for videos, 10MB for documents)

**Security Best Practices:**

1. **Always set MIME type restrictions** for security-critical uploads
2. **Use both extension and MIME type validation** for maximum security
3. **Set appropriate file size limits** to prevent resource abuse
4. **Limit file counts** for MULTIPLE_FILES to prevent overwhelming storage
5. **Use specific MIME types** rather than wildcards when possible for better security

#### PHONE_NUMBER, EMAIL, URL Question Types

These string-based question types provide semantic meaning for contact and web-related inputs:

**Example API Usage - Contact Information:**

```http
POST /api/checklists-admin-questions/
Content-Type: application/json

{
  "description": "Primary contact phone number",
  "question_type": "phone_number",
  "checklist": "http://localhost:8000/api/checklists-admin/{checklist_uuid}/",
  "required": true,
  "user_guidance": "Include country code (e.g., +1 555-555-5555)",
  "order": 1
}
```

```http
POST /api/checklists-admin-questions/
Content-Type: application/json

{
  "description": "Contact email address",
  "question_type": "email",
  "checklist": "http://localhost:8000/api/checklists-admin/{checklist_uuid}/",
  "required": true,
  "order": 2
}
```

```http
POST /api/checklists-admin-questions/
Content-Type: application/json

{
  "description": "Project website URL",
  "question_type": "url",
  "checklist": "http://localhost:8000/api/checklists-admin/{checklist_uuid}/",
  "required": false,
  "user_guidance": "Include the full URL with https://",
  "order": 3
}
```

**Operator Support:**

- `equals`/`not_equals`: Exact match comparison
- `contains`: Substring matching (e.g., check if email contains "@company.com")

#### COUNTRY Question Type

The COUNTRY question type is designed for country/region selection with support for regional triggers:

**Example API Usage:**

```http
POST /api/checklists-admin-questions/
Content-Type: application/json

{
  "description": "Country of operation",
  "question_type": "country",
  "checklist": "http://localhost:8000/api/checklists-admin/{checklist_uuid}/",
  "required": true,
  "user_guidance": "Select the primary country where your organization operates",
  "order": 1
}
```

**Regional Trigger Example - EU Countries:**

```http
POST /api/checklists-admin-questions/
Content-Type: application/json

{
  "description": "Country of operation",
  "question_type": "country",
  "required": true,

  // Trigger GDPR review for EU countries
  "review_answer_value": ["DE", "FR", "IT", "ES", "NL", "BE", "AT", "PL"],
  "operator": "in",
  "always_requires_review": false,

  // Show GDPR guidance for EU countries
  "user_guidance": "Since you operate in the EU, GDPR compliance is required.",
  "always_show_guidance": false,
  "guidance_answer_value": ["DE", "FR", "IT", "ES", "NL", "BE", "AT", "PL"],
  "guidance_operator": "in"
}
```

**Operator Support:**

- `equals`/`not_equals`: Exact country match
- `in`/`not_in`: Check if country is in a set of countries (ideal for regional triggers)

#### DATETIME Question Type

The DATETIME question type captures both date and time in ISO 8601 format:

**Example API Usage:**

```http
POST /api/checklists-admin-questions/
Content-Type: application/json

{
  "description": "Scheduled deployment date and time",
  "question_type": "datetime",
  "checklist": "http://localhost:8000/api/checklists-admin/{checklist_uuid}/",
  "required": true,
  "user_guidance": "Select the planned deployment date and time (timezone-aware)",
  "order": 1
}
```

**Answer Format:**

```json
{
  "question_uuid": "datetime-question-uuid",
  "answer_data": "2024-06-15T14:30:00+00:00"
}
```

**Operator Support:**

- `equals`/`not_equals`: Exact datetime match

### QuestionOption

Multiple choice options for select-type questions with ordering support. Provides the available choices for single-select and multi-select questions.

### QuestionDependency

Conditional visibility logic - questions can depend on other questions' answers with circular dependency prevention. This enables dynamic questionnaires that adapt based on user responses.

**Operators supported:**

- `equals`: Exact match
- `not_equals`: Not equal to
- `contains`: Text contains substring
- `in`: Value exists in list
- `not_in`: Value does not exist in list
- `not_empty`: Has any answer; takes no `required_answer_value`

**Questions of a repeating group:** a question inside a group may depend on a
top-level question of its checklist, which shows or hides it in every row, or
on another question of the same group, which is decided row by row from that
row's answer. `Question.hidden_cells(answers)` gives, for the checklist's
top-level answers, the group's questions hidden in every row, or a function of
the row when the group's own answers decide; `Question.row_hidden_ids(row)`
decides one row, and without `outside` counts a condition on a top-level
question as met. A top-level question cannot depend on a question inside a
group, and neither can a question of another group; a question cannot depend
on its own group. A hidden cell is kept in `answer_data`, but is held only to
its question's type, is not required, and is left out of column totals and
unique columns. It is also left out wherever a group's answer is read as text:
exports, `answer_display` of step contribution answers and the proposal PDF,
`request_answers`, and `utils.serialize_completion_answers`. Pass the hidden
cells to these (`utils.group_hidden_cells` caches the form's questions across
many answers). The raw `answer_data` the API returns still holds hidden cells.
Moving a question between groups re-checks its dependencies and those on it.

**Dependency Logic Operators:**

Questions with multiple dependencies can use different logic operators to determine visibility:

- `and` (default): **All conditions must be true** - Question is visible only when ALL dependencies are satisfied
- `or`: **Any condition must be true** - Question is visible when AT LEAST ONE dependency is satisfied

**Example**: A security question might be shown if the project handles personal data OR processes payments OR stores sensitive information.

### ChecklistCompletion

Generic completion tracking model that links checklists to any domain object (proposals, projects, etc.) using Django's generic foreign key system.

**Features:**

- Generic foreign key to any model (scope)
- Completion status tracking
- Review requirement detection
- Reviewer assignment and notes
- Completion percentage calculation

### Answer

User responses linked to ChecklistCompletion objects, stored as JSON with automatic review flagging and reviewer tracking.

**Features:**

- Flexible JSON storage for different answer types
- Automatic review requirement detection based on question configuration
- Review workflow with reviewer assignment and notes
- Audit trail with timestamps
- Answer validation based on question type
- Unique constraints per completion/question/user

## API Endpoints

### Admin Endpoints

Staff manage every checklist here. An app may let others edit some checklists
by registering a grant in `CHECKLIST_EDIT_GRANTS` (`waldur_core.checklist.utils`):
given the request, it returns the checklists that request may edit. A grant in
`CHECKLIST_READ_GRANTS` returns the checklists it may only read. Those users see
only those checklists, their questions, options and dependencies. In the ones
they may edit, they may rename a checklist, change and copy its questions, and
change its options and dependencies, a dependency only within one checklist.
Once someone has answered a checklist, they change it only in ways that keep
the answers valid (`waldur_core.checklist.answered_changes`; the rules are in
[Proposals](proposals.md#a-calls-own-forms)). Creating and
deleting a checklist, and changing its type or organization, stay with staff.
The proposal app grants whoever may update a call the forms the call owns to
edit, and the other forms it uses to read (see
[Proposals](proposals.md#a-calls-own-forms)).

- `GET /api/checklists-admin/` - List checklists
  - **Filter Parameters:**
    - `checklist_type` - Filter by single checklist type
      - Supported values: `project_compliance`, `proposal_compliance`, `offering_compliance`, `project_metadata`
      - Example: `?checklist_type=offering_compliance`
    - `checklist_type__in` - Filter by multiple checklist types
      - Accepts multiple values to filter by any of the specified types
      - Example: `?checklist_type__in=project_compliance&checklist_type__in=offering_compliance`
      - Returns checklists matching any of the provided types (OR logic)
- `POST /api/checklists-admin/` - Create checklist (staff only)
- `GET /api/checklists-admin/{uuid}/` - Checklist details
- `PUT/PATCH /api/checklists-admin/{uuid}/` - Update checklist
- `DELETE /api/checklists-admin/{uuid}/` - Delete checklist (staff only)
- `GET /api/checklists-admin/{uuid}/questions/` - List checklist questions
- `POST /api/checklists-admin/{uuid}/reorder/` - Put the top-level questions
  in a new order and sections, as `{"questions": [{"uuid", "section"}]}`
  listing each once (staff, and those who may edit the checklist). The section
  rules apply to each move; all of it is saved, or none. On an answered form,
  editors who are not staff cannot move an answered or required question into
  or out of a section with conditions.
- `POST /api/checklists-admin/{uuid}/duplicate/` - Copy the checklist as
  "<name> (copy)", of the same type and organization, with its questions, their
  options and their conditions (staff only). The copy's conditions, sections,
  repeating groups and option references point at its own questions and
  options. An onboarding checklist's copy maps its answers to the same
  organization and intent fields. Answers are not copied.
- `POST /api/checklists-admin-questions/{uuid}/duplicate/` - Copy a question
  right after it in its checklist as "<text> (copy)", with its options and its
  own conditions (staff, and those who may edit the checklist). It starts
  without the original's onboarding field mapping. A repeating group is copied
  with its questions; a section is
  copied without the questions shown under it. Conditions of other questions on
  it are not copied. Refused while the checklist is locked.

#### Filtering Examples

**Get all offering compliance checklists:**

```http
GET /api/checklists-admin/?checklist_type=offering_compliance
```

**Get all project and proposal compliance checklists:**

```http
GET /api/checklists-admin/?checklist_type__in=project_compliance&checklist_type__in=proposal_compliance
```

**Combine with other filters, such as the checklists the whole portal shares:**

```http
GET /api/checklists-admin/?checklist_type=offering_compliance&is_shared=true
```

- `GET /api/checklists-admin-questions/` - List all questions
- `POST /api/checklists-admin-questions/` - Create question
- `GET /api/checklists-admin-questions/{uuid}/` - Question details
- `PUT/PATCH /api/checklists-admin-questions/{uuid}/` - Update question
- `DELETE /api/checklists-admin-questions/{uuid}/` - Delete question

- `GET /api/checklists-admin-question-options/` - List question options
- `POST /api/checklists-admin-question-options/` - Create option
- `GET /api/checklists-admin-question-dependencies/` - List question dependencies
- `POST /api/checklists-admin-question-dependencies/` - Create question dependency
- Full CRUD operations on question options and dependencies

### Integration via ViewSet Mixins

The core checklist module provides ViewSet mixins for integration into other apps:

**UserChecklistMixin** - For end users filling checklists:

- `GET /{app}/{uuid}/checklist/` - Get checklist questions with user's answers
- `GET /{app}/{uuid}/completion_status/` - Get completion status
- `POST /{app}/{uuid}/submit_answers/` - Submit answers (including answer removal)
- `POST /{app}/{uuid}/upload_answer_file/` - Upload one file for a file question (multipart), for `submit_answers` to name
- `GET /{app}/checklist-template/?parent_uuid={parent_uuid}` - Get checklist template for creating new objects

**ReviewerChecklistMixin** - For reviewers (with sensitive review logic):

- `GET /{app}/{uuid}/checklist_review/` - Get full checklist with review triggers
- `GET /{app}/{uuid}/completion_review_status/` - Get completion with review details

Examples:

- `GET /api/proposal-proposals/{uuid}/checklist/` - Get proposal checklist
- `POST /api/proposal-proposals/{uuid}/submit_answers/` - Submit proposal answers
- `GET /api/proposal-proposals/{uuid}/checklist_review/` - Review proposal checklist (reviewers only)
- `GET /api/projects/checklist-template/?parent_uuid={customer_uuid}` - Get project checklist template

## Checklist Templates for New Object Creation

The checklist system provides a template endpoint that enables frontend applications to retrieve checklist questions and visibility rules for creating new objects (e.g., projects) within a specific context (e.g., customer). This functionality allows for dynamic form generation where questions can be shown or hidden based on dependencies without requiring an existing object.

### Template Endpoint Usage

**Endpoint**: `GET /{app}/checklist-template/?parent_uuid={parent_uuid}`

**Parameters**:

- `parent_uuid` (required): UUID of the parent object that determines which checklist to use

**Example for Projects**:

```http
GET /api/projects/checklist-template/?parent_uuid=123e4567-e89b-12d3-a456-426614174000
```

**Response Structure**:

```json
{
  "checklist": {
    "uuid": "550e8400-e29b-41d4-a716-446655440000",
    "name": "Project Metadata Checklist",
    "description": "Required metadata for new projects",
    "checklist_type": "project_metadata"
  },
  "questions": [
    {
      "uuid": "q1-uuid",
      "description": "What is the project purpose?",
      "user_guidance": "Please describe the main goals and objectives",
      "question_options": []
    },
    {
      "uuid": "q2-uuid",
      "description": "Project category",
      "user_guidance": null,
      "question_options": [
        {"uuid": "opt1", "label": "Research", "order": 1},
        {"uuid": "opt2", "label": "Development", "order": 2},
        {"uuid": "opt3", "label": "Production", "order": 3}
      ]
    }
  ],
  "initial_visible_questions": [
    // Subset of questions that are visible initially (not dependent on other answers)
  ]
}
```

### Frontend Implementation Flow

1. **Form Initialization**: When users initiate object creation (e.g., "Create New Project"), call the template endpoint
2. **Dynamic Form Building**: Use the returned questions to build a dynamic form, initially showing only `initial_visible_questions`
3. **Answer-Based Visibility**: As users answer questions, use question dependencies to show/hide additional questions
4. **Object Creation**: After users complete the form, create the object via the standard creation endpoint
5. **Answer Submission**: Submit checklist answers using the existing `submit_answers` endpoint

### Implementation for Different Apps

Apps that use `UserChecklistMixin` can implement template support by overriding two methods:

```python
class ProjectViewSet(UserChecklistMixin, ActionsViewSet):
    def get_checklist_for_new_object(self, parent_obj):
        """Return the checklist that will be used for new objects."""
        # For projects, get checklist from customer configuration
        if hasattr(parent_obj, "project_metadata_checklist"):
            return parent_obj.project_metadata_checklist
        return None

    def get_parent_object_for_checklist(self, parent_uuid):
        """Return parent object for template lookup."""
        # For projects, parent is customer
        try:
            return Customer.objects.get(uuid=parent_uuid)
        except Customer.DoesNotExist:
            return None
```

### Benefits

- **Single Request**: Get all necessary form information in one API call
- **Dynamic Forms**: Build responsive forms that adapt based on user input
- **Consistency**: Ensure all objects follow the same metadata requirements
- **Validation**: Frontend can validate required fields before object creation
- **Performance**: Avoid multiple API calls for form setup

### Error Responses

- **400 Bad Request**: Missing `parent_uuid` parameter or no checklist configured
- **404 Not Found**: Parent object not found
- **403 Forbidden**: User lacks permission to create objects in the specified context

## Question Dependencies

The system supports sophisticated conditional logic through question dependencies:

1. **Simple Dependencies**: Show Question B only if Question A equals specific value
2. **Complex Dependencies**: Multiple conditions with different operators and logic
3. **Circular Prevention**: Automatic detection and prevention of circular dependencies
4. **Dynamic Visibility**: Real-time question showing/hiding based on current answers

### Multiple Dependency Logic

Questions can have multiple dependencies evaluated using different logic operators:

#### AND Logic (Default)

Question visible only when **ALL** dependencies are satisfied:

```http
# Create question with AND logic (default)
POST /api/checklists-admin-questions/
{
  "description": "Cloud security configuration details",
  "question_type": "text_area",
  "dependency_logic_operator": "and"
}

# Question visible only when user selects "cloud" AND "production"
POST /api/checklists-admin-question-dependencies/
{
  "question": "http://localhost:8000/api/checklists-admin-questions/{security_question_uuid}/",
  "depends_on_question": "http://localhost:8000/api/checklists-admin-questions/{environment_question_uuid}/",
  "required_answer_value": "production",
  "operator": "equals"
}

POST /api/checklists-admin-question-dependencies/
{
  "question": "http://localhost:8000/api/checklists-admin-questions/{security_question_uuid}/",
  "depends_on_question": "http://localhost:8000/api/checklists-admin-questions/{deployment_question_uuid}/",
  "required_answer_value": "cloud",
  "operator": "equals"
}
```

#### OR Logic

Question visible when **ANY** dependency is satisfied:

```http
# Create question with OR logic
POST /api/checklists-admin-questions/
{
  "description": "Data protection measures",
  "question_type": "multi_select",
  "dependency_logic_operator": "or"
}

# Question visible when user handles personal data OR financial data OR health data
POST /api/checklists-admin-question-dependencies/
{
  "question": "http://localhost:8000/api/checklists-admin-questions/{protection_question_uuid}/",
  "depends_on_question": "http://localhost:8000/api/checklists-admin-questions/{data_type_question_uuid}/",
  "required_answer_value": ["personal", "financial", "health"],
  "operator": "in"
}

POST /api/checklists-admin-question-dependencies/
{
  "question": "http://localhost:8000/api/checklists-admin-questions/{protection_question_uuid}/",
  "depends_on_question": "http://localhost:8000/api/checklists-admin-questions/{compliance_question_uuid}/",
  "required_answer_value": true,
  "operator": "equals"
}
```

Example: A security questionnaire might show cloud-specific questions if the user indicates they use cloud services, and data protection questions if they handle sensitive data OR require compliance.

## Answer Management

### Answer Submission and Updates

Users can submit, update, and remove answers through the `submit_answers` endpoint:

```http
POST /api/{app}/{uuid}/submit_answers/
Content-Type: application/json

[
  {
    "question_uuid": "123e4567-e89b-12d3-a456-426614174000",
    "answer_data": "New answer value"
  },
  {
    "question_uuid": "456e7890-e12b-34c5-d678-901234567890",
    "answer_data": null  // Remove existing answer
  }
]
```

### Answer Removal

Users can remove their answers by submitting `null` as the `answer_data` value. This performs a hard deletion of the answer record and automatically recalculates what depends on it (below).

Answers are stored per user, and the latest one stands for the question. By default `null` deletes only the sender's own answer, so one another user gave earlier stands again. The forms people fill in together are shared: a proposal's application form, the questions of its resource requests, and the form of a contribution to a workflow step. There `null` deletes the answer whoever gave it. Another contribution to the same step has answers of its own, which stay. A view opts in with `answers_are_shared` on `UserChecklistMixin`.

Removing an answer:

- **Recalculates completion percentage** - Removed answers no longer count toward completion
- **Updates completion status** - Required questions with removed answers mark checklist as incomplete
- **Updates review requirements** - Removing answers that triggered reviews clears the review flag
- **Maintains audit trail** - Through Answer model timestamps before deletion

**Key Features:**

- **Safe operations**: Attempting to remove non-existent answers succeeds without errors
- **Mixed operations**: Single request can create, update, and remove answers simultaneously
- **Validation bypass**: Null values skip validation since they indicate removal intent
- **Status synchronization**: Completion and review status automatically updated after changes

**Example - Mixed Operations:**

```http
POST /api/proposal-proposals/{uuid}/submit_answers/
[
  {"question_uuid": "q1-uuid", "answer_data": true},        // Create/update
  {"question_uuid": "q2-uuid", "answer_data": null},        // Remove
  {"question_uuid": "q3-uuid", "answer_data": "New text"}   // Create/update
]
```

## Review Workflow

Questions can be configured to trigger reviews based on answers:

1. **Automatic Review Triggers**: Specific answer values trigger review requirements
2. **Always Review**: Questions that always require review regardless of answer
3. **Review Assignment**: Staff can be assigned to review flagged answers
4. **Review Notes**: Internal notes and approval tracking

## Configuring Conditional Visibility via REST API

The checklist system supports sophisticated conditional logic through two mechanisms: **Question Dependencies** (for question visibility) and **Conditional User Guidance** (for guidance text display). Both use the same flexible operator-based system.

### Supported Operators

All conditional logic supports these operators, with specific question type compatibility:

- `equals` - Exact match
  - **Compatible with**: NUMBER, DATE, BOOLEAN, CONFIRMATION (with `true` only), FILE, YEAR, RATING, DATETIME, PHONE_NUMBER, EMAIL, URL, COUNTRY question types
  - **Example**: Check if boolean answer is `true`, or if file name equals `"document.pdf"`

- `not_equals` - Not equal to
  - **Compatible with**: NUMBER, DATE, BOOLEAN, FILE, YEAR, RATING, DATETIME, PHONE_NUMBER, EMAIL, URL, COUNTRY question types
  - **Example**: Check if boolean answer is not `false`, or if file name is not `"template.pdf"`

- `contains` - Text contains substring
  - **Compatible with**: TEXT_INPUT, TEXT_AREA, FILE, MULTIPLE_FILES, PHONE_NUMBER, EMAIL, URL question types
  - **Example**: Check if text answer contains "sensitive", or if file name contains "confidential"
  - **Note**: Case-sensitive matching

- `in` - Value exists in list
  - **Compatible with**: SINGLE_SELECT, MULTI_SELECT, MULTIPLE_FILES, COUNTRY question types
  - **Example**: Check if selected option is one of `["high", "critical", "urgent"]`, or if country is in `["DE", "FR", "IT"]`
  - **Note**: For single-select, checks if the selected value is in the condition list
  - **Note**: For multi-select and multiple files, checks if any selected value is in the condition list
  - **Note**: For country, enables regional triggers (e.g., EU countries, specific regions)

- `not_in` - Value does not exist in list
  - **Compatible with**: SINGLE_SELECT, MULTI_SELECT, MULTIPLE_FILES, COUNTRY question types
  - **Example**: Check if selected option is not one of `["low", "minimal"]`, or if country is not in `["US", "CA"]`
  - **Note**: For single-select, checks if the selected value is not in the condition list
  - **Note**: For multi-select and multiple files, checks if none of the selected values are in the condition list

- `not_empty` - Has any answer
  - **Compatible with**: all question types except CONFIRMATION, whose conditions use `equals` with `true`
  - **Example**: Show a follow-up question once a free-text question has been answered
  - **Note**: Only for question dependencies, not for review triggers or guidance
  - **Note**: Takes no `required_answer_value`; one that is given is stored as `[]`
  - **Note**: Blank or whitespace-only text, an empty selection and an empty file list are no answer; `false`, `0` and `"na"` are answers
  - **Note**: A required question counts as answered by any saved answer, whitespace-only text included, while `not_empty` does not count that text

### Question Dependencies (Conditional Visibility)

Configure questions to show/hide based on answers to other questions.

#### Creating a Question Dependency

```http
POST /api/checklists-admin-question-dependencies/
Content-Type: application/json

{
  "question": "http://localhost:8000/api/checklists-admin-questions/{dependent_question_uuid}/",
  "depends_on_question": "http://localhost:8000/api/checklists-admin-questions/{trigger_question_uuid}/",
  "required_answer_value": "yes",
  "operator": "equals"
}
```

#### Example Scenarios

**1. Show cloud questions only if user selects "cloud" deployment:**

```http
POST /api/checklists-admin-question-dependencies/
{
  "question": "http://localhost:8000/api/checklists-admin-questions/{cloud_provider_question_uuid}/",
  "depends_on_question": "http://localhost:8000/api/checklists-admin-questions/{deployment_type_question_uuid}/",
  "required_answer_value": "cloud",
  "operator": "equals"
}
```

**2. Show security questions if user indicates sensitive data:**

```http
POST /api/checklists-admin-question-dependencies/
{
  "question": "http://localhost:8000/api/checklists-admin-questions/{security_measures_question_uuid}/",
  "depends_on_question": "http://localhost:8000/api/checklists-admin-questions/{has_sensitive_data_question_uuid}/",
  "required_answer_value": true,
  "operator": "equals"
}
```

**3. Show budget questions for high-value options:**

```http
POST /api/checklists-admin-question-dependencies/
{
  "question": "http://localhost:8000/api/checklists-admin-questions/{budget_approval_question_uuid}/",
  "depends_on_question": "http://localhost:8000/api/checklists-admin-questions/{project_category_question_uuid}/",
  "required_answer_value": ["enterprise", "large_scale"],
  "operator": "in"
}
```

### Conditional User Guidance

Configure guidance text to appear based on user answers.

#### Creating a Question with Always-Visible Guidance

```http
POST /api/checklists-admin-questions/
Content-Type: application/json

{
  "description": "Does your project handle personal data?",
  "question_type": "boolean",
  "checklist": "http://localhost:8000/api/checklists-admin/{checklist_uuid}/",
  "user_guidance": "Personal data includes names, emails, addresses, and any identifiable information.",
  "always_show_guidance": true,
  "order": 1,
  "required": true
}
```

#### Creating a Question with Conditional Guidance

```http
POST /api/checklists-admin-questions/
Content-Type: application/json

{
  "description": "What type of deployment will you use?",
  "question_type": "single_select",
  "checklist": "http://localhost:8000/api/checklists-admin/{checklist_uuid}/",
  "user_guidance": "Since you selected cloud deployment, ensure you have reviewed our cloud security guidelines and compliance requirements.",
  "always_show_guidance": false,
  "guidance_answer_value": "cloud",
  "guidance_operator": "equals",
  "order": 2,
  "required": true
}
```

#### Updating Conditional Guidance

```http
PATCH /api/checklists-admin-questions/{question_uuid}/
Content-Type: application/json

{
  "user_guidance": "Updated guidance text for enterprise projects",
  "always_show_guidance": false,
  "guidance_answer_value": "enterprise",
  "guidance_operator": "equals"
}
```

#### Example Scenarios

**1. Show compliance guidance only for "Yes" answers:**

```http
POST /api/checklists-admin-questions/
{
  "description": "Will you be processing EU citizen data?",
  "question_type": "boolean",
  "user_guidance": "Since you're processing EU data, you must comply with GDPR requirements. Please review our GDPR compliance checklist.",
  "always_show_guidance": false,
  "guidance_answer_value": true,
  "guidance_operator": "equals"
}
```

**2. Show warning guidance for multiple selections:**

```http
POST /api/checklists-admin-questions/
{
  "description": "Which data types will you collect?",
  "question_type": "multi_select",
  "user_guidance": "You've selected multiple sensitive data types. Additional security measures and approvals may be required.",
  "always_show_guidance": false,
  "guidance_answer_value": ["personal_data", "financial_data", "health_data"],
  "guidance_operator": "in"
}
```

**3. Show budget guidance for high-value project categories:**

```http
POST /api/checklists-admin-questions/
{
  "description": "What is your project category?",
  "question_type": "single_select",
  "user_guidance": "Enterprise and large-scale projects require additional financial approvals. Please prepare detailed budget documentation.",
  "always_show_guidance": false,
  "guidance_answer_value": ["enterprise", "large_scale"],
  "guidance_operator": "in"
}
```

### Complex Scenarios

#### Multi-Level Dependencies

Create cascading question visibility:

```http
# First level: Show cloud questions if deployment is cloud
POST /api/checklists-admin-question-dependencies/
{
  "question": "http://localhost:8000/api/checklists-admin-questions/{cloud_provider_question_uuid}/",
  "depends_on_question": "http://localhost:8000/api/checklists-admin-questions/{deployment_type_question_uuid}/",
  "required_answer_value": "cloud",
  "operator": "equals"
}

# Second level: Show AWS-specific questions if provider is AWS
POST /api/checklists-admin-question-dependencies/
{
  "question": "http://localhost:8000/api/checklists-admin-questions/{aws_region_question_uuid}/",
  "depends_on_question": "http://localhost:8000/api/checklists-admin-questions/{cloud_provider_question_uuid}/",
  "required_answer_value": "aws",
  "operator": "equals"
}
```

#### File-Based Conditional Logic

Configure questions to show or trigger reviews based on file uploads:

**Show additional questions if specific file types are uploaded:**

```http
# Base file upload question
POST /api/checklists-admin-questions/
{
  "description": "Upload your project documentation",
  "question_type": "multiple_files",
  "allowed_file_types": [".pdf", ".docx", ".pptx"],
  "allowed_mime_types": ["application/pdf", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "application/vnd.openxmlformats-officedocument.presentationml.presentation"],
  "max_file_size_mb": 50,
  "max_files_count": 10,
  "order": 1
}

# Show compliance questions if any file contains "confidential"
POST /api/checklists-admin-question-dependencies/
{
  "question": "http://localhost:8000/api/checklists-admin-questions/{compliance_question_uuid}/",
  "depends_on_question": "http://localhost:8000/api/checklists-admin-questions/{file_upload_question_uuid}/",
  "required_answer_value": "confidential",
  "operator": "contains"
}
```

**Trigger reviews for sensitive document uploads:**

```http
POST /api/checklists-admin-questions/
{
  "description": "Upload technical specifications",
  "question_type": "file",
  "allowed_file_types": [".pdf", ".docx"],
  "allowed_mime_types": ["application/pdf", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"],
  "max_file_size_mb": 25,

  // Trigger review if filename contains sensitive keywords
  "review_answer_value": ["secret", "confidential", "proprietary"],
  "operator": "contains",
  "always_requires_review": false,

  // Show guidance for sensitive uploads
  "user_guidance": "⚠️ This file appears to contain sensitive information and will require additional review.",
  "always_show_guidance": false,
  "guidance_answer_value": ["secret", "confidential", "proprietary"],
  "guidance_operator": "contains"
}
```

**File size and count-based dependencies:**

```http
# Show budget approval question if large files are uploaded
POST /api/checklists-admin-question-dependencies/
{
  "question": "http://localhost:8000/api/checklists-admin-questions/{budget_approval_question_uuid}/",
  "depends_on_question": "http://localhost:8000/api/checklists-admin-questions/{large_files_question_uuid}/",
  "required_answer_value": ["presentation.pptx", "video.mp4", "dataset.zip"],
  "operator": "in"
}
```

#### Combined Review Triggers and Guidance

Configure a question that both shows guidance and triggers reviews:

```http
POST /api/checklists-admin-questions/
{
  "description": "Does your application handle financial transactions?",
  "question_type": "boolean",
  "required": true,

  // Conditional guidance
  "user_guidance": "Financial transaction handling requires PCI DSS compliance and additional security reviews.",
  "always_show_guidance": false,
  "guidance_answer_value": true,
  "guidance_operator": "equals",

  // Review trigger (same condition)
  "review_answer_value": true,
  "operator": "equals",
  "always_requires_review": false
}
```

### API Response Examples

When questions are retrieved through user-facing endpoints, conditional logic is automatically applied:

**Question with visible guidance:**

```json
{
  "uuid": "123e4567-e89b-12d3-a456-426614174000",
  "description": "What is your deployment type?",
  "question_type": "single_select",
  "user_guidance": "Since you selected cloud deployment, review our cloud security guidelines.",
  "existing_answer": {
    "answer_data": "cloud"
  },
  "question_options": [
    {"uuid": "...", "label": "On-premise", "order": 1},
    {"uuid": "...", "label": "Cloud", "order": 2},
    {"uuid": "...", "label": "Hybrid", "order": 3}
  ]
}
```

**Question with hidden guidance (condition not met):**

```json
{
  "uuid": "123e4567-e89b-12d3-a456-426614174000",
  "description": "What is your deployment type?",
  "question_type": "single_select",
  "user_guidance": null,
  "existing_answer": {
    "answer_data": "on-premise"
  },
  "question_options": [...]
}
```

## Configuring Review Triggers and User Guidance

Beyond conditional visibility, questions can be configured with **review triggers** (to flag answers for staff review) and **conditional user guidance** (to show context-sensitive help text). Both features use the same operator system for maximum flexibility.

### Review Trigger Configuration

Review triggers automatically flag specific answers for staff review, enabling compliance workflows and quality control.

#### Basic Review Trigger Setup

**1. Always Require Review:**

```http
POST /api/checklists-admin-questions/
Content-Type: application/json

{
  "description": "Will this project involve processing personal data?",
  "question_type": "boolean",
  "checklist": "http://localhost:8000/api/checklists-admin/{checklist_uuid}/",
  "required": true,
  "always_requires_review": true,
  "order": 1
}
```

**2. Conditional Review Trigger:**

```http
POST /api/checklists-admin-questions/
Content-Type: application/json

{
  "description": "What type of data will you be processing?",
  "question_type": "multi_select",
  "checklist": "http://localhost:8000/api/checklists-admin/{checklist_uuid}/",
  "required": true,
  "always_requires_review": false,
  "review_answer_value": ["personal_data", "financial_data", "health_data"],
  "operator": "in",
  "order": 2
}
```

#### Review Trigger Scenarios

**1. Security Review for High-Risk Projects:**

```http
POST /api/checklists-admin-questions/
{
  "description": "What is your project's risk level?",
  "question_type": "single_select",
  "review_answer_value": ["high", "critical"],
  "operator": "in",
  "always_requires_review": false
}
```

**2. Budget Review for Large Expenditures:**

```http
POST /api/checklists-admin-questions/
{
  "description": "Select your budget range:",
  "question_type": "single_select",
  "review_answer_value": "over_100k",
  "operator": "equals",
  "always_requires_review": false
}
```

**3. Compliance Review for Specific Text Content:**

```http
POST /api/checklists-admin-questions/
{
  "description": "Describe your data handling procedures:",
  "question_type": "text_area",
  "review_answer_value": "export",
  "operator": "contains",
  "always_requires_review": false
}
```

**4. Multiple Review Conditions:**

```http
POST /api/checklists-admin-questions/
{
  "description": "Which compliance frameworks apply?",
  "question_type": "multi_select",
  "review_answer_value": ["gdpr", "hipaa", "sox", "pci_dss"],
  "operator": "in",
  "always_requires_review": false
}
```

### Advanced User Guidance Configuration

User guidance provides contextual help that appears based on user answers, improving completion rates and data quality.

#### Static vs Conditional Guidance

**1. Static Guidance (Always Visible):**

```http
POST /api/checklists-admin-questions/
{
  "description": "Enter your project start date:",
  "question_type": "date",
  "user_guidance": "The project start date should be when actual development work begins, not when planning started.",
  "always_show_guidance": true
}
```

**2. Conditional Guidance (Answer-Dependent):**

```http
POST /api/checklists-admin-questions/
{
  "description": "Will you be using cloud services?",
  "question_type": "boolean",
  "user_guidance": "Since you're using cloud services, please ensure you review our cloud security checklist and obtain necessary approvals before proceeding.",
  "always_show_guidance": false,
  "guidance_answer_value": true,
  "guidance_operator": "equals"
}
```

#### User Guidance Scenarios

**1. Regulatory Guidance for EU Users:**

```http
POST /api/checklists-admin-questions/
{
  "description": "Which regions will your service operate in?",
  "question_type": "multi_select",
  "user_guidance": "Since you selected EU regions, you must comply with GDPR. Please review our GDPR compliance guide and ensure you have a lawful basis for processing personal data.",
  "always_show_guidance": false,
  "guidance_answer_value": ["eu", "uk"],
  "guidance_operator": "in"
}
```

**2. Technical Guidance for Specific Technologies:**

```http
POST /api/checklists-admin-questions/
{
  "description": "Which technologies will you use?",
  "question_type": "multi_select",
  "user_guidance": "Since you're using AI/ML technologies, additional ethical review and bias testing may be required. Please consult with our AI Ethics team.",
  "always_show_guidance": false,
  "guidance_answer_value": ["machine_learning", "artificial_intelligence", "deep_learning"],
  "guidance_operator": "in"
}
```

**3. Process Guidance for Complex Workflows:**

```http
POST /api/checklists-admin-questions/
{
  "description": "How many users will access this system?",
  "question_type": "single_select",
  "user_guidance": "For enterprise-scale deployments, you'll need to complete additional capacity planning and load testing requirements. Please coordinate with the Infrastructure team.",
  "always_show_guidance": false,
  "guidance_answer_value": ["1000_plus", "enterprise"],
  "guidance_operator": "in"
}
```

**4. Warning Guidance for Risk Factors:**

```http
POST /api/checklists-admin-questions/
{
  "description": "Will you be integrating with external systems?",
  "question_type": "boolean",
  "user_guidance": "⚠️ External integrations require security review and may need additional authentication mechanisms. Please document all external connections and data flows.",
  "always_show_guidance": false,
  "guidance_answer_value": true,
  "guidance_operator": "equals"
}
```

### Combined Review and Guidance Workflows

Configure questions that both provide guidance and trigger reviews for comprehensive workflows.

#### Example: Financial Transaction Handling

```http
POST /api/checklists-admin-questions/
Content-Type: application/json

{
  "description": "Will your application process financial transactions?",
  "question_type": "boolean",
  "checklist": "http://localhost:8000/api/checklists-admin/{checklist_uuid}/",
  "required": true,
  "order": 5,

  // User guidance for "Yes" answers
  "user_guidance": "Financial transaction processing requires PCI DSS compliance. Please review our payment processing guidelines and ensure all credit card data is properly secured.",
  "always_show_guidance": false,
  "guidance_answer_value": true,
  "guidance_operator": "equals",

  // Review trigger for the same condition
  "review_answer_value": true,
  "operator": "equals",
  "always_requires_review": false
}
```

#### Example: Multi-Condition Security Workflow

```http
POST /api/checklists-admin-questions/
{
  "description": "Select all data types you'll be handling:",
  "question_type": "multi_select",
  "required": true,

  // Guidance for any sensitive data
  "user_guidance": "You've selected sensitive data types. Additional security measures, encryption, and audit logging will be required. Please coordinate with the Security team early in your project.",
  "always_show_guidance": false,
  "guidance_answer_value": ["personal_data", "financial_data", "health_data", "confidential"],
  "guidance_operator": "in",

  // Review trigger for high-risk combinations
  "review_answer_value": ["financial_data", "health_data"],
  "operator": "in",
  "always_requires_review": false
}
```

### Updating Existing Questions

#### Adding Review Triggers to Existing Questions

```http
PATCH /api/checklists-admin-questions/{question_uuid}/
Content-Type: application/json

{
  "review_answer_value": ["high_risk", "critical"],
  "operator": "in",
  "always_requires_review": false
}
```

#### Modifying User Guidance

```http
PATCH /api/checklists-admin-questions/{question_uuid}/
Content-Type: application/json

{
  "user_guidance": "Updated guidance text with new requirements and procedures.",
  "always_show_guidance": false,
  "guidance_answer_value": "enterprise",
  "guidance_operator": "equals"
}
```

#### Removing Conditions

```http
PATCH /api/checklists-admin-questions/{question_uuid}/
Content-Type: application/json

{
  "always_requires_review": false,
  "review_answer_value": [],
  "operator": "equals",
  "always_show_guidance": true,
  "guidance_answer_value": [],
  "guidance_operator": "equals"
}
```

### API Response Examples for Review and Guidance

#### Question with Active Guidance (User View)

```json
{
  "uuid": "123e4567-e89b-12d3-a456-426614174000",
  "description": "Will you be using cloud services?",
  "question_type": "boolean",
  "required": true,
  "user_guidance": "Since you're using cloud services, please ensure you review our cloud security checklist.",
  "existing_answer": {
    "uuid": "answer-uuid",
    "answer_data": true,
    "requires_review": false,
    "created": "2024-01-15T10:30:00Z"
  }
}
```

#### Question with Review Flag (Reviewer View)

```json
{
  "uuid": "123e4567-e89b-12d3-a456-426614174000",
  "description": "What type of data will you process?",
  "question_type": "multi_select",
  "required": true,
  "user_guidance": "You've selected sensitive data types. Additional security measures will be required.",
  "existing_answer": {
    "uuid": "answer-uuid",
    "answer_data": ["personal_data", "financial_data"],
    "requires_review": true,
    "created": "2024-01-15T10:30:00Z"
  },
  "operator": "in",
  "review_answer_value": ["personal_data", "financial_data", "health_data"],
  "always_requires_review": false
}
```

#### Completion Status with Review Summary

```json
{
  "uuid": "completion-uuid",
  "is_completed": true,
  "completion_percentage": 100.0,
  "requires_review": true,
  "review_trigger_summary": [
    {
      "question": "What type of data will you process?",
      "answer": ["personal_data", "financial_data"],
      "trigger_value": ["personal_data", "financial_data", "health_data"],
      "operator": "in"
    },
    {
      "question": "Will your application process payments?",
      "answer": true,
      "trigger_value": true,
      "operator": "equals"
    }
  ],
  "reviewed_by": null,
  "reviewed_at": null,
  "review_notes": ""
}
```

### Best Practices

#### Review Trigger Design

1. **Clear Criteria**: Use specific, unambiguous trigger conditions
2. **Risk-Based**: Focus triggers on high-risk or compliance-critical answers
3. **Consistent Operators**: Use the same operators across similar question types
4. **Documentation**: Include internal notes about why specific answers trigger reviews

#### User Guidance Best Practices

1. **Actionable**: Provide specific next steps, not just information
2. **Contextual**: Tailor guidance to the specific answer given
3. **Timely**: Show guidance when users need it most
4. **Resource Links**: Include references to relevant documentation or contacts

#### Workflow Integration

1. **Progressive Disclosure**: Use conditional visibility with guidance to reduce cognitive load
2. **Layered Validation**: Combine client-side guidance with server-side review triggers
3. **Clear Feedback**: Ensure users understand when answers will be reviewed
4. **Review Efficiency**: Design triggers to minimize false positives for reviewers

## Permission System

Access control is implemented through:

- **Staff Administration**: Direct checklist management restricted to staff users,
  and to those an app grants some checklists to edit (`CHECKLIST_EDIT_GRANTS`)
  or read (`CHECKLIST_READ_GRANTS`)
- **App-level Integration**: Checklist access controlled via host application permissions
- **Mixin-based Permissions**: Apps define their own permission requirements for checklist actions
- **Review Segregation**: Separate permissions for users vs reviewers to hide sensitive review logic

## Validation and Data Integrity

The system includes comprehensive validation:

- **Answer Type Validation**: Ensures answers match expected question types
- **Required Question Enforcement**: Prevents submission of incomplete required questions
- **UUID Validation**: Proper UUID format checking for references
- **Circular Dependency Prevention**: Automatic detection of invalid dependency chains

## Integration with Waldur Apps

The checklist system integrates with various Waldur applications:

- **Generic Foreign Key System**: Can be attached to any Django model (proposals, projects, resources, etc.)
- **ViewSet Mixins**: Easy integration through `UserChecklistMixin` and `ReviewerChecklistMixin`
- **Flexible Completion Tracking**: Each integration controls its own completion lifecycle
- **Permission Delegation**: Host applications define appropriate permission checks

### Marketplace Offering Integration

The checklist system provides special integration with marketplace offerings to enforce compliance requirements:

#### Offering Compliance Checklists

Offerings can be associated with compliance checklists to ensure service providers meet organizational requirements:

- **Compliance Checklist Assignment**: Offerings can reference a specific `offering_compliance` checklist
- **Compliance Tracking**: Service providers can monitor compliance rates across all their offerings
- **User-level Compliance**: Each offering user's completion status is tracked individually

#### API Integration

**Offering Serialization:**

- The `compliance_checklist` field is exposed in offering serializers as a hyperlinked relationship
- The `has_compliance_requirements` boolean field indicates whether an offering has compliance requirements

**Service Provider Compliance Endpoints:**

- `GET /api/marketplace-service-providers/{uuid}/compliance/compliance_overview/` - Get paginated compliance overview for all offerings
  - Shows compliance statistics for each offering with a checklist
  - Includes total users, users with completions, completed users, and compliance rate percentage
  - Supports pagination parameters (`page`, `page_size`) with database-level optimization

**Example Response:**

```json
[
  {
    "offering_uuid": "123e4567-e89b-12d3-a456-426614174000",
    "offering_name": "Cloud Storage Service",
    "checklist_name": "Cloud Service Compliance",
    "total_users": 50,
    "users_with_completions": 45,
    "completed_users": 40,
    "pending_users": 5,
    "compliance_rate": 80.0
  }
]
```

#### Updating Offering Compliance Checklist

Service providers can update the compliance checklist for their offerings:

```http
POST /api/marketplace-provider-offerings/{uuid}/update_compliance_checklist/
Content-Type: application/json

{
  "compliance_checklist": "550e8400-e29b-41d4-a716-446655440000"
}
```

## Usage Patterns

### Basic Integration Flow

1. **Admin Setup**: Staff creates checklists with questions, dependencies, and review triggers
2. **App Integration**: Host app (e.g., proposals) creates `ChecklistCompletion` objects linking checklists to domain objects
3. **User Interaction**: End users access checklists through app-specific endpoints using `UserChecklistMixin`
4. **Answer Submission**: Users submit answers, triggering automatic completion status updates
5. **Review Process**: Reviewers access full checklist information through `ReviewerChecklistMixin`
6. **Completion Tracking**: Host apps monitor completion status and take appropriate actions

### File Upload Integration Flow

For file upload questions, the integration includes additional security validation:

1. **Frontend Upload**: Client uploads files to secure storage (e.g., S3, database storage)
2. **File Validation**: Server validates file headers using `python-magic` for MIME type detection
3. **Security Check**: System verifies both file extension and MIME type match allowed criteria
4. **Answer Submission**: File metadata (name, size, MIME type, URL) submitted as answer data
5. **Review Triggers**: Files with sensitive names or large sizes trigger automatic review
6. **Compliance Tracking**: System tracks which files were uploaded for compliance auditing

**File Answer Submission Example:**

```json
POST /api/proposal-proposals/{uuid}/submit_answers/
[
  {
    "question_uuid": "file-upload-question-uuid",
    "answer_data": {
      "name": "compliance_report.pdf",
      "content": "JVBERi0xLjQKMSAwIG9iago8PAovVHlwZSAvQ2F0YWxvZwo+PgplbmRvYmoKeHJlZgowIDEKMDAwMDAwMDAwMCA2NTUzNSBmIAp0cmFpbGVyCjw8Ci9TaXplIDEKL1Jvb3QgMSAwIFIKPj4Kc3RhcnR4cmVmCjkKJSVFT0Y="
    }
  },
  {
    "question_uuid": "multiple-files-question-uuid",
    "answer_data": [
      {
        "name": "technical_spec.pdf",
        "content": "JVBERi0xLjQKMSAwIG9iago8PAovVHlwZSAvQ2F0YWxvZwo+PgplbmRvYmoKeHJlZgowIDEKMDAwMDAwMDAwMCA2NTUzNSBmIAp0cmFpbGVyCjw8Ci9TaXplIDEKL1Jvb3QgMSAwIFIKPj4Kc3RhcnR4cmVmCjkKJSVFT0Y="
      },
      {
        "name": "user_guide.docx",
        "content": "UEsDBBQABgAIAAAAIQAAAAAAAAAAAAAAAQAAABEAAABkb2NQcm9wcy9jb3JlLnhtbIFCwI9Z..."
      }
    ]
  }
]
```

The system automatically:

1. **Decodes base64 content** and validates file integrity
2. **Detects MIME types** from file headers using `python-magic`
3. **Validates against restrictions** (file types, MIME types, sizes)
4. **Stores files securely** in Waldur's media system
5. **Returns metadata** (no longer contains base64 content)

### Example Integration (Proposals)

```python
# proposals/models.py
class Proposal(models.Model):
    # ... other fields
    checklist_completion = models.OneToOneField(
        ChecklistCompletion,
        on_delete=models.CASCADE,
        null=True, blank=True
    )

# proposals/views.py
class ProposalViewSet(UserChecklistMixin, ReviewerChecklistMixin, ActionsViewSet):
    # User permissions
    checklist_permissions = [permission_factory(PermissionEnum.UPDATE_PROPOSAL)]
    submit_answers_permissions = [permission_factory(PermissionEnum.UPDATE_PROPOSAL)]

    # Reviewer permissions
    checklist_review_permissions = [permission_factory(PermissionEnum.REVIEW_PROPOSALS)]
```

## Technical Implementation

The module follows Waldur's standard architecture patterns:

- **Django Models**: Standard ORM with mixins (UuidMixin, DescribableMixin, TimeStampedModel)
- **Generic Foreign Keys**: Flexible linking to any Django model through ChecklistCompletion
- **DRF Serializers**: REST API serialization with context-aware field exposure
- **ViewSet Mixins**: Reusable mixins for consistent integration across applications
- **Admin-Only Core APIs**: Direct checklist management restricted to staff
- **Permissions**: Delegated to host applications with mixin-based controls
- **Filtering**: Advanced filtering for admin interfaces
- **Validation**: Answer validation based on question types and business rules

### Architecture Principles

- **Separation of Concerns**: Core checklist logic separated from app-specific business logic
- **Flexible Integration**: Generic foreign keys allow attachment to any model
- **Security by Design**: Review logic hidden from users, exposed only to authorized reviewers
- **Extensible Question Types**: Support for multiple answer formats with validation
- **Dependency Management**: Sophisticated conditional logic with circular prevention

The system is designed for scalability and extensibility, supporting complex compliance scenarios while maintaining ease of integration for host applications.
