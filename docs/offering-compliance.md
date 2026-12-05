# Offering Compliance API Documentation

Offering compliance functionality enables service providers to define and track compliance requirements for their marketplace offerings. Users of these offerings must complete compliance checklists, and service providers can monitor completion status across all their offerings.

## Overview

The offering compliance system allows service providers to:

- Define compliance checklists for their offerings
- Track user compliance across all offerings
- Monitor completion rates and identify users needing attention
- Ensure regulatory and organizational compliance requirements are met

## Architecture

The system consists of three main components:

1. **Compliance Checklists** - Customizable questionnaires attached to offerings
2. **Offering Users** - Users who have access to offerings and must complete compliance
3. **Service Provider Management** - Dashboard and APIs for compliance monitoring

## Configuration

### Setting Up Offering Compliance

#### 1. Create a Compliance Checklist

First, create a checklist with type `offering_compliance`:

```http
POST /api/checklists-admin/
Content-Type: application/json
Authorization: Token <admin-token>

{
  "name": "Security Compliance Checklist",
  "description": "Required security compliance information for cloud services",
  "checklist_type": "offering_compliance"
}
```

#### 2. Add Questions to the Checklist

```http
POST /api/checklists-admin-questions/
Content-Type: application/json
Authorization: Token <admin-token>

{
  "checklist": "https://waldur.example.com/api/checklists-admin/<checklist-uuid>/",
  "description": "Have you completed security training?",
  "question_type": "boolean",
  "required": true,
  "order": 1
}
```

#### 3. Assign Checklist to Offering

Attach the compliance checklist to an offering:

```http
POST /api/marketplace-provider-offerings/<offering-uuid>/update_compliance_checklist/
Content-Type: application/json
Authorization: Token <service-provider-token>

{
  "compliance_checklist": "<checklist-uuid>"
}
```

#### 4. Remove Checklist from Offering

Remove the compliance checklist from an offering:

```http
POST /api/marketplace-provider-offerings/<offering-uuid>/update_compliance_checklist/
Content-Type: application/json
Authorization: Token <service-provider-token>

{
  "compliance_checklist": null
}
```

## API Endpoints

### Checking Offering Compliance Requirements

Before accessing compliance-specific endpoints, you can check if an offering has compliance requirements using the standard offering API.

#### Get Offering Details

```http
GET /api/marketplace-public-offerings/<offering-uuid>/
```

**Response includes:**

```json
{
  "uuid": "offering-uuid",
  "name": "Cloud VM Service",
  "has_compliance_requirements": true,
  // ... other offering fields
}
```

**Field Description:**

| Field | Type | Description |
|-------|------|-------------|
| `has_compliance_requirements` | Boolean | Indicates whether this offering requires users to complete compliance checklists |

**Usage:**

- `true` - This offering requires compliance. Users must complete checklists before using the service.
- `false` - This offering has no compliance requirements. Users can use the service without additional checklists.

### For Offering Users

These endpoints allow offering users to view and complete their compliance requirements.

#### Base URL Pattern

```http
/api/marketplace-offering-users/<offering-user-uuid>/
```

#### 1. Get Compliance Checklist

Retrieves the compliance checklist for an offering user, including all questions and existing answers.

```http
GET /api/marketplace-offering-users/<offering-user-uuid>/checklist/
Authorization: Token <user-token>
```

**Permissions Required:**

- The authenticated user must be the offering user
- Service provider staff with UPDATE_OFFERING_USER permission

**Response:**

```json
{
  "checklist": {
    "uuid": "checklist-uuid",
    "name": "Security Compliance Checklist",
    "description": "Required security compliance information",
    "checklist_type": "offering_compliance"
  },
  "completion": {
    "uuid": "completion-uuid",
    "is_completed": false,
    "completion_percentage": 50.0,
    "unanswered_required_questions": [
      {
        "uuid": "question-uuid",
        "description": "Data handling procedures",
        "question_type": "text_area"
      }
    ],
    "checklist_name": "Security Compliance Checklist",
    "created": "2024-01-15T10:30:00Z",
    "modified": "2024-01-15T14:20:00Z"
  },
  "questions": [
    {
      "uuid": "question-uuid-1",
      "description": "Have you completed security training?",
      "question_type": "boolean",
      "required": true,
      "order": 1,
      "existing_answer": {
        "uuid": "answer-uuid",
        "answer_data": true,
        "user": "user-uuid",
        "user_name": "John Doe",
        "created": "2024-01-15T14:20:00Z"
      }
    },
    {
      "uuid": "question-uuid-2",
      "description": "Compliance level",
      "question_type": "single_select",
      "required": true,
      "order": 2,
      "existing_answer": null,
      "question_options": [
        {
          "uuid": "option-uuid-1",
          "label": "Basic",
          "order": 1
        },
        {
          "uuid": "option-uuid-2",
          "label": "Advanced",
          "order": 2
        }
      ]
    }
  ]
}
```

#### 2. Get Completion Status

Retrieves only the completion status for the offering user's compliance.

```http
GET /api/marketplace-offering-users/<offering-user-uuid>/completion_status/
Authorization: Token <user-token>
```

**Response:**

```json
{
  "uuid": "completion-uuid",
  "is_completed": false,
  "completion_percentage": 75.0,
  "unanswered_required_questions": [
    {
      "uuid": "question-uuid",
      "description": "Emergency contact",
      "question_type": "text_input"
    }
  ],
  "checklist_name": "Security Compliance Checklist",
  "created": "2024-01-15T10:30:00Z",
  "modified": "2024-01-15T14:20:00Z"
}
```

#### 3. Submit Compliance Answers

Submit or update answers to compliance questions.

```http
POST /api/marketplace-offering-users/<offering-user-uuid>/submit_answers/
Content-Type: application/json
Authorization: Token <user-token>

[
  {
    "question_uuid": "question-uuid-1",
    "answer_data": true
  },
  {
    "question_uuid": "question-uuid-2",
    "answer_data": "Completed advanced security training on 2024-01-10"
  },
  {
    "question_uuid": "question-uuid-3",
    "answer_data": ["option-uuid-1"]
  }
]
```

**Answer Data Formats:**

| Question Type | Format | Example |
|---------------|--------|---------|
| `text_input` | String | `"Short text answer"` |
| `text_area` | String | `"Detailed compliance information"` |
| `boolean` | Boolean | `true` or `false` |
| `number` | Number | `42` or `3.14` |
| `single_select` | Array with one UUID | `["option-uuid"]` |
| `multi_select` | Array with multiple UUIDs | `["option-1", "option-2"]` |

**Response:**

```json
{
  "detail": "Answers submitted successfully",
  "completion": {
    "uuid": "completion-uuid",
    "is_completed": true,
    "completion_percentage": 100.0,
    "unanswered_required_questions": [],
    "checklist_name": "Security Compliance Checklist",
    "created": "2024-01-15T10:30:00Z",
    "modified": "2024-01-15T15:45:00Z"
  }
}
```

### For Service Providers

These endpoints allow service providers to monitor and manage compliance across all their offerings.

#### Base URL Pattern

```http
/api/marketplace-service-providers/<service-provider-uuid>/compliance/
```

### Checklist Completions API

This endpoint provides a comprehensive view of checklist completions across all offerings that the current user has access to.

#### List All Checklist Completions

Get a paginated list of all checklist completions for offering users that the current user is allowed to see.

```http
GET /api/marketplace-offering-user-checklist-completions/
Authorization: Token <user-token>
```

**Permissions:**

- **Regular users**: See only their own checklist completions
- **Staff users**: See all checklist completions
- **Support users**: See all checklist completions
- **Service providers**: See completions for offerings they manage

**Query Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `user_uuid` | UUID | Filter by specific user |
| `offering_uuid` | UUID | Filter by specific offering |
| `is_completed` | Boolean | Filter by completion status (`true` or `false`) |
| `o` | String | Order by field (`modified`, `-modified`, `is_completed`, `-is_completed`) |
| `page_size` | Integer | Number of results per page (default: 10, max: 300) |

**Example Requests:**

```http
# Get all completions for current user
GET /api/marketplace-offering-user-checklist-completions/

# Filter by specific user (staff/support only)
GET /api/marketplace-offering-user-checklist-completions/?user_uuid=<user-uuid>

# Filter by offering
GET /api/marketplace-offering-user-checklist-completions/?offering_uuid=<offering-uuid>

# Filter by completion status
GET /api/marketplace-offering-user-checklist-completions/?is_completed=false

# Order by last modified
GET /api/marketplace-offering-user-checklist-completions/?o=-modified

# Combine filters
GET /api/marketplace-offering-user-checklist-completions/?offering_uuid=<uuid>&is_completed=false&o=-modified
```

**Response:**

```json
[
  {
    "uuid": "completion-uuid-1",
    "offering_user_uuid": "offering-user-uuid-1",
    "offering_name": "Cloud VM Service",
    "offering_uuid": "offering-uuid-1",
    "customer_provider_uuid": "provider-customer-uuid-1",
    "customer_provider_name": "TechCorp Solutions",
    "checklist_uuid": "checklist-uuid",
    "checklist_name": "Security Compliance Checklist",
    "checklist_description": "Required security compliance information",
    "is_completed": false,
    "completion_percentage": 75.0,
    "unanswered_required_questions": 1,
    "requires_review": false,
    "reviewed_by": null,
    "reviewed_at": null,
    "review_notes": "",
    "created": "2024-01-15T10:30:00Z",
    "modified": "2024-01-19T14:20:00Z",
    "offering_user": {
      "uuid": "offering-user-uuid-1",
      "username": "johndoe",
      "user_full_name": "John Doe",
      "user_email": "john.doe@example.com",
      "state": "OK",
      "is_restricted": false
    }
  },
  {
    "uuid": "completion-uuid-2",
    "offering_user_uuid": "offering-user-uuid-2",
    "offering_name": "Storage Service",
    "offering_uuid": "offering-uuid-2",
    "customer_provider_uuid": "provider-customer-uuid-2",
    "customer_provider_name": "DataVault Inc",
    "checklist_uuid": "checklist-uuid-2",
    "checklist_name": "Data Protection Compliance",
    "checklist_description": "Data handling and protection requirements",
    "is_completed": true,
    "completion_percentage": 100.0,
    "unanswered_required_questions": 0,
    "requires_review": true,
    "reviewed_by": "reviewer-uuid",
    "reviewed_at": "2024-01-18T16:30:00Z",
    "review_notes": "Approved after verification",
    "created": "2024-01-10T09:00:00Z",
    "modified": "2024-01-18T16:30:00Z",
    "offering_user": {
      "uuid": "offering-user-uuid-2",
      "username": "janesmith",
      "user_full_name": "Jane Smith",
      "user_email": "jane.smith@example.com",
      "state": "OK",
      "is_restricted": false
    }
  }
]
```

**Response Headers (Pagination):**

| Header | Description |
|--------|-------------|
| `X-Result-Count` | Total number of completions matching filters |
| `Link` | Navigation links for pagination (first, prev, next, last) |

**Field Descriptions:**

| Field | Type | Description |
|-------|------|-------------|
| `uuid` | UUID | Unique identifier for the checklist completion |
| `offering_user_uuid` | UUID | UUID of the associated offering user |
| `offering_name` | String | Name of the offering |
| `offering_uuid` | UUID | UUID of the offering |
| `customer_provider_uuid` | UUID | UUID of the service provider customer |
| `customer_provider_name` | String | Name of the service provider customer |
| `checklist_uuid` | UUID | UUID of the compliance checklist |
| `checklist_name` | String | Name of the compliance checklist |
| `checklist_description` | String | Description of the compliance checklist |
| `is_completed` | Boolean | Whether all required questions are answered |
| `completion_percentage` | Float | Percentage of questions answered (0-100) |
| `unanswered_required_questions` | Integer | Count of required questions not yet answered |
| `requires_review` | Boolean | Whether any answers triggered review requirements |
| `reviewed_by` | UUID/null | UUID of user who reviewed (if reviewed) |
| `reviewed_at` | Datetime/null | When the completion was reviewed |
| `review_notes` | String | Notes from the reviewer |
| `created` | Datetime | When the completion was created |
| `modified` | Datetime | When the completion was last modified |
| `offering_user` | Object | Details about the offering user |

**Use Cases:**

1. **Service Provider Dashboard**: Monitor compliance across all managed offerings
2. **User Dashboard**: View personal compliance status across all services
3. **Compliance Reporting**: Generate reports on completion rates and pending items
4. **Administrative Overview**: Staff can see system-wide compliance status

**Performance Notes:**

This endpoint is optimized for performance with:

- Database query optimization to prevent N+1 problems
- Efficient filtering using database-level operations
- Proper pagination support for large datasets
- Cached relationship data to minimize database queries

#### 1. Compliance Overview

Get aggregated compliance statistics for all offerings managed by the service provider.

```http
GET /api/marketplace-service-providers/<service-provider-uuid>/compliance/compliance_overview/
Authorization: Token <service-provider-token>
```

**Permissions Required:**

- Customer owner or staff with LIST_SERVICE_PROVIDER_CUSTOMERS permission

**Response:**

```json
[
  {
    "offering_uuid": "offering-uuid-1",
    "offering_name": "Cloud VM Service",
    "checklist_name": "Security Compliance Checklist",
    "total_users": 25,
    "users_with_completions": 23,
    "completed_users": 18,
    "pending_users": 5,
    "compliance_rate": 72.0
  },
  {
    "offering_uuid": "offering-uuid-2",
    "offering_name": "Storage Service",
    "checklist_name": "Data Protection Compliance",
    "total_users": 15,
    "users_with_completions": 15,
    "completed_users": 15,
    "pending_users": 0,
    "compliance_rate": 100.0
  },
  {
    "offering_uuid": "offering-uuid-3",
    "offering_name": "Basic Compute",
    "checklist_name": null,
    "total_users": 10,
    "users_with_completions": 0,
    "completed_users": 0,
    "pending_users": 0,
    "compliance_rate": 0.0
  }
]
```

#### 2. List Offering Users with Compliance Status

Get detailed compliance status for individual offering users.

```http
GET /api/marketplace-service-providers/<service-provider-uuid>/compliance/offering_users/
Authorization: Token <service-provider-token>
```

**Query Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `offering_uuid` | UUID | Filter by specific offering |
| `compliance_status` | String | Filter by status: `completed`, `pending`, `no_checklist` |

**Example Request:**

```http
GET /api/marketplace-service-providers/<uuid>/compliance/offering_users/?compliance_status=pending
```

**Response:**

```json
[
  {
    "uuid": "offering-user-uuid-1",
    "user_full_name": "John Doe",
    "user_email": "john.doe@example.com",
    "offering_name": "Cloud VM Service",
    "checklist_name": "Security Compliance Checklist",
    "username": "johndoe",
    "state": "OK",
    "completion_percentage": 75,
    "compliance_status": "pending",
    "last_updated": "2024-01-19T10:30:00Z",
    "created": "2024-01-15T09:00:00Z"
  },
  {
    "uuid": "offering-user-uuid-2",
    "user_full_name": "Jane Smith",
    "user_email": "jane.smith@example.com",
    "offering_name": "Cloud VM Service",
    "checklist_name": "Security Compliance Checklist",
    "username": "janesmith",
    "state": "OK",
    "completion_percentage": 50,
    "compliance_status": "pending",
    "last_updated": "2024-01-18T14:20:00Z",
    "created": "2024-01-10T11:00:00Z"
  }
]
```

## Workflow Examples

### Complete User Compliance Flow

1. **Check if offering requires compliance**

   ```http
   GET /api/marketplace-public-offerings/<offering-uuid>/
   ```

   Check the `has_compliance_requirements` field in the response.

2. **User receives offering access**
  - When an offering user is created for an offering with compliance requirements, a compliance checklist completion is automatically created

3. **User views compliance requirements** (only if `has_compliance_requirements` is `true`)

   ```http
   GET /api/marketplace-offering-users/<uuid>/checklist/
   ```

4. **User submits compliance answers**

   ```http
   POST /api/marketplace-offering-users/<uuid>/submit_answers/
   ```

5. **Service provider monitors compliance**

   ```http
   GET /api/marketplace-service-providers/<uuid>/compliance/compliance_overview/
   ```

### Service Provider Monitoring Flow

1. **View overall compliance statistics**

   ```http
   GET /api/marketplace-service-providers/<uuid>/compliance/compliance_overview/
   ```

2. **Get detailed checklist completions** (Alternative comprehensive view)

   ```http
   GET /api/marketplace-offering-user-checklist-completions/?is_completed=false&o=-modified
   ```

3. **Identify non-compliant users**

   ```http
   GET /api/marketplace-service-providers/<uuid>/compliance/offering_users/?compliance_status=pending
   ```

4. **Follow up with specific users**

   Use the user details from the response to send reminders or take action

### User Dashboard Flow

1. **View personal compliance status across all services**

   ```http
   GET /api/marketplace-offering-user-checklist-completions/
   ```

2. **Filter for pending completions**

   ```http
   GET /api/marketplace-offering-user-checklist-completions/?is_completed=false
   ```

3. **Access specific checklist for completion**

   ```http
   GET /api/marketplace-offering-users/<offering-user-uuid>/checklist/
   ```

## Lifecycle Management

### Automatic Checklist Creation

When an offering user is created:

1. System checks if the offering has a compliance checklist
2. If present, creates a ChecklistCompletion object automatically
3. Links it to the offering user via generic foreign key

### Automatic Cleanup

When an offering user is deleted:

1. Associated ChecklistCompletion is automatically deleted
2. All related answers are cascade deleted
3. No orphaned data remains

## Error Handling

### Common Error Responses

#### 400 Bad Request - No Checklist Configured

```json
{
  "detail": "No checklist configured for this object"
}
```

This occurs when trying to access compliance endpoints for an offering without a configured checklist.

#### 403 Forbidden - Insufficient Permissions

```json
{
  "detail": "You do not have permission to perform this action."
}
```

#### 404 Not Found - Resource Not Found

```json
{
  "detail": "Not found."
}
```

This can occur when:

- The offering user doesn't exist
- The service provider doesn't exist
- The user doesn't have access to the resource

### Validation Errors

When submitting invalid answers:

```json
[
  {},  // First answer valid
  {
    "non_field_errors": [
      "Answer value 'invalid text' is not valid for the question 'Accept terms' (type: boolean)."
    ]
  },
  {}   // Third answer valid
]
```

## Integration Patterns

### Frontend Integration

When displaying offerings in your application, use the `has_compliance_requirements` field to show appropriate UI elements:

```javascript
// Example: React component for offering display
function OfferingCard({ offering }) {
  return (
    <div className="offering-card">
      <h3>{offering.name}</h3>
      <p>{offering.description}</p>

      {offering.has_compliance_requirements && (
        <div className="compliance-notice">
          <Icon name="shield" />
          <span>Compliance requirements apply</span>
        </div>
      )}

      <button onClick={() => handleOrder(offering)}>
        Order Service
      </button>
    </div>
  );
}
```

### Order Flow Integration

```javascript
// Example: Check compliance before allowing order completion
async function handleOfferingOrder(offering, user) {
  if (offering.has_compliance_requirements) {
    // Redirect to compliance checklist first
    const complianceStatus = await checkUserCompliance(offering, user);

    if (!complianceStatus.is_completed) {
      return redirectToCompliance(offering, user);
    }
  }

  // Proceed with normal order flow
  return processOrder(offering, user);
}
```

### Service Provider Dashboard

Use the compliance overview endpoints to build monitoring dashboards:

```javascript
// Example: Compliance dashboard component
function ComplianceDashboard({ serviceProvider }) {
  const [complianceData, setComplianceData] = useState([]);

  useEffect(() => {
    fetch(`/api/marketplace-service-providers/${serviceProvider.uuid}/compliance/compliance_overview/`)
      .then(response => response.json())
      .then(data => setComplianceData(data));
  }, [serviceProvider.uuid]);

  return (
    <div className="compliance-dashboard">
      {complianceData.map(offering => (
        <div key={offering.offering_uuid} className="offering-compliance">
          <h4>{offering.offering_name}</h4>
          {offering.checklist_name ? (
            <div className="compliance-stats">
              <span>Compliance Rate: {offering.compliance_rate}%</span>
              <span>Pending Users: {offering.pending_users}</span>
            </div>
          ) : (
            <span className="no-compliance">No compliance requirements</span>
          )}
        </div>
      ))}
    </div>
  );
}
```

### User Compliance Dashboard

Use the checklist completions endpoint to build user-facing compliance dashboards:

```javascript
// Example: User compliance status component
function UserComplianceDashboard({ user }) {
  const [completions, setCompletions] = useState([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    // Fetch user's compliance status across all services
    fetch('/api/marketplace-offering-user-checklist-completions/')
      .then(response => response.json())
      .then(data => {
        setCompletions(data);
        setLoading(false);
      });
  }, []);

  const pendingCompletions = completions.filter(c => !c.is_completed);
  const completedCompletions = completions.filter(c => c.is_completed);

  if (loading) return <div>Loading compliance status...</div>;

  return (
    <div className="user-compliance-dashboard">
      <div className="compliance-summary">
        <h3>Your Compliance Status</h3>
        <div className="stats">
          <span className="completed">Completed: {completedCompletions.length}</span>
          <span className="pending">Pending: {pendingCompletions.length}</span>
        </div>
      </div>

      {pendingCompletions.length > 0 && (
        <div className="pending-section">
          <h4>⚠️ Action Required</h4>
          {pendingCompletions.map(completion => (
            <div key={completion.uuid} className="completion-card pending">
              <h5>{completion.offering_name}</h5>
              <p>{completion.checklist_name}</p>
              <div className="progress">
                <span>{completion.completion_percentage}% complete</span>
                <div className="progress-bar">
                  <div
                    className="progress-fill"
                    style={{ width: `${completion.completion_percentage}%` }}
                  />
                </div>
              </div>
              <button
                onClick={() => navigateToChecklist(completion.offering_user_uuid)}
                className="complete-button"
              >
                Complete Compliance
              </button>
            </div>
          ))}
        </div>
      )}

      {completedCompletions.length > 0 && (
        <div className="completed-section">
          <h4>✅ Completed</h4>
          {completedCompletions.map(completion => (
            <div key={completion.uuid} className="completion-card completed">
              <h5>{completion.offering_name}</h5>
              <p>{completion.checklist_name}</p>
              <span className="completed-date">
                Completed: {new Date(completion.modified).toLocaleDateString()}
              </span>
              {completion.requires_review && (
                <span className="review-status">Under Review</span>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
```

### Detailed Compliance Monitoring

Use filtering and pagination for detailed compliance monitoring:

```javascript
// Example: Detailed compliance monitoring with filters
function DetailedComplianceMonitor() {
  const [completions, setCompletions] = useState([]);
  const [filters, setFilters] = useState({
    is_completed: '',
    offering_uuid: '',
    user_uuid: '',
    ordering: '-modified'
  });
  const [totalCount, setTotalCount] = useState(0);
  const [currentPage, setCurrentPage] = useState(1);

  const fetchCompletions = async (page = 1) => {
    const params = new URLSearchParams({
      page_size: 20,
      ...filters
    });

    if (page > 1) params.set('page', page);

    const response = await fetch(`/api/marketplace-offering-user-checklist-completions/?${params}`);
    const data = await response.json();

    setCompletions(data);
    setTotalCount(parseInt(response.headers.get('X-Result-Count') || '0'));
  };

  useEffect(() => {
    fetchCompletions(currentPage);
  }, [filters, currentPage]);

  return (
    <div className="detailed-compliance-monitor">
      <div className="filters">
        <select
          value={filters.is_completed}
          onChange={(e) => setFilters({...filters, is_completed: e.target.value})}
        >
          <option value="">All Statuses</option>
          <option value="true">Completed</option>
          <option value="false">Pending</option>
        </select>

        <select
          value={filters.ordering}
          onChange={(e) => setFilters({...filters, ordering: e.target.value})}
        >
          <option value="-modified">Newest First</option>
          <option value="modified">Oldest First</option>
          <option value="-is_completed">Completed First</option>
          <option value="is_completed">Pending First</option>
        </select>
      </div>

      <div className="results">
        <h4>Compliance Results ({totalCount} total)</h4>
        {completions.map(completion => (
          <div key={completion.uuid} className="result-row">
            <div className="user-info">
              <strong>{completion.offering_user.user_full_name}</strong>
              <span>{completion.offering_user.user_email}</span>
            </div>
            <div className="offering-info">
              <span>{completion.offering_name}</span>
              <span>{completion.checklist_name}</span>
            </div>
            <div className="status-info">
              <span className={`status ${completion.is_completed ? 'completed' : 'pending'}`}>
                {completion.is_completed ? '✅ Complete' : '⏳ Pending'}
              </span>
              <span>{completion.completion_percentage}%</span>
            </div>
            <div className="actions">
              <button onClick={() => viewDetails(completion.offering_user_uuid)}>
                View Details
              </button>
            </div>
          </div>
        ))}
      </div>

      <Pagination
        currentPage={currentPage}
        totalCount={totalCount}
        pageSize={20}
        onPageChange={setCurrentPage}
      />
    </div>
  );
}
```

## Best Practices

### Service Provider Guidelines

1. **Define Clear Questions**
  - Use descriptive question text
  - Mark truly required fields as required
  - Provide helpful guidance text where needed

2. **Regular Monitoring**
  - Check compliance overview regularly
  - Follow up with users who have pending compliance
  - Consider setting up automated reminders

3. **Checklist Design**
  - Keep checklists concise and relevant
  - Group related questions logically
  - Use appropriate question types for each data point

### For Developers

1. **Performance Optimization**
  - Use the `has_compliance_requirements` field to avoid unnecessary API calls
  - Use the `compliance_overview` endpoint for dashboard views
  - Use the `/marketplace-offering-user-checklist-completions/` endpoint for detailed monitoring
  - Apply filters to reduce data transfer and improve response times
  - Use pagination parameters to manage large datasets efficiently
  - Cache compliance status where appropriate to reduce API calls

2. **Error Handling**
  - Always check `has_compliance_requirements` before accessing compliance endpoints
  - Handle gracefully when compliance endpoints return 400 (no checklist configured)
  - Handle permission errors gracefully (403 responses)
  - Handle pagination limits and empty result sets
  - Provide clear feedback to users about their compliance status

3. **Integration**
  - Check `has_compliance_requirements` in offering lists to show UI indicators
  - Only call compliance endpoints when `has_compliance_requirements` is `true`
  - Use the checklist completions endpoint for cross-service compliance dashboards
  - Implement filtering to show relevant compliance items to different user types
  - Consider webhooks for compliance completion events
  - Integrate with notification systems for reminders
  - Build comprehensive dashboards using both overview and detailed endpoints

4. **API Usage Patterns**
  - **User Dashboards**: Use `/marketplace-offering-user-checklist-completions/` to show personal compliance status
  - **Service Provider Monitoring**: Combine `compliance_overview` and checklist completions for complete monitoring
  - **Administrative Views**: Use filtering by `user_uuid` and `offering_uuid` for targeted views
  - **Reporting**: Use ordering and filtering to generate compliance reports

## Migration Guide

### Adding Compliance to Existing Offerings

1. Create the compliance checklist
2. Update the offering with the checklist UUID
3. **Background task automatically creates completions for all existing offering users**
4. New offering users will get compliance requirements automatically
5. Users can immediately begin completing their compliance requirements

### Removing Compliance Requirements

1. Set offering's `compliance_checklist` to null
2. **Background task automatically removes ALL existing completions and user data**
3. **No audit trail is preserved - all compliance data is permanently deleted**
4. No new completions will be created

### Changing Compliance Requirements

1. Update the offering with the new checklist UUID
2. **Background task automatically removes old completions and creates new ones**
3. **Users start fresh with the new compliance requirements**
4. **Previous compliance work is permanently deleted**

## Security Considerations

1. **Data Privacy**
  - Compliance data is only visible to authorized users
  - Service providers can only see data for their own offerings
  - Users can only see and edit their own compliance data

2. **Audit Trail**
  - All answer submissions are tracked with timestamps
  - User information is preserved with each answer
  - Changes are logged for compliance auditing

3. **Permission Model**
  - Based on existing Waldur permission system
  - Respects customer and project boundaries
  - Service provider permissions are strictly scoped

## Compliance Lifecycle Management

When compliance requirements change for an offering, the system automatically manages checklist completions for existing users through background processing to ensure scalability and performance.

### Lifecycle Scenarios

The system handles three main compliance lifecycle scenarios:

#### 1. Adding Compliance Requirements

**Scenario**: Offering transitions from no compliance requirements to having compliance requirements.

**Trigger**: `compliance_checklist` field changes from `None` to a checklist

**Behavior**:

- Background task creates ChecklistCompletion objects for all existing OfferingUsers
- New users get completions automatically during OfferingUser creation
- Processing is done in batches of 100 users for performance

**Example**:

```http
POST /api/marketplace-provider-offerings/{offering-uuid}/update_compliance_checklist/
{
  "compliance_checklist": "checklist-uuid-here"
}
```

#### 2. Removing Compliance Requirements

**Scenario**: Offering transitions from having compliance requirements to no requirements.

**Trigger**: `compliance_checklist` field changes from a checklist to `None`

**Behavior**:

- **Background task removes ALL ChecklistCompletion objects** for the offering
- **All user answers and completion data are permanently deleted**
- Users get a clean slate with no compliance history
- Processing is done in batches for performance

**Example**:

```http
POST /api/marketplace-provider-offerings/{offering-uuid}/update_compliance_checklist/
{
  "compliance_checklist": null
}
```

#### 3. Changing Compliance Requirements

**Scenario**: Offering switches from one checklist to a different checklist.

**Trigger**: `compliance_checklist` field changes from `checklist_A` to `checklist_B`

**Behavior**:

- **Background task removes all old ChecklistCompletion objects** (checklist_A)
- **Background task creates fresh ChecklistCompletion objects** (checklist_B)
- Users start fresh with the new compliance requirements
- No historical data from the previous checklist is retained
- Processing is done in batches for both removal and creation

**Example**:

```http
POST /api/marketplace-provider-offerings/{offering-uuid}/update_compliance_checklist/
{
  "compliance_checklist": "new-checklist-uuid-here"
}
```

### Background Processing

All compliance lifecycle changes are processed asynchronously using Celery tasks to ensure:

- **Non-blocking Operations**: Admin interface remains responsive
- **Scalability**: Can handle thousands of users efficiently
- **Reliability**: Automatic retry on failure
- **Progress Tracking**: Comprehensive logging of all operations

#### Task Types

1. **`create_checklist_completions_for_offering_users`**
   - Creates completions for existing users when compliance is added
   - Processes users in batches of 100
   - Prevents duplicates for users who already have completions

2. **`remove_checklist_completions_for_offering_users`**
   - Removes all completions when compliance is removed
   - Processes deletions in batches of 100
   - Permanently deletes all associated user answers

3. **`replace_checklist_completions_for_offering_users`**
   - Replaces completions when checklist is changed
   - First removes old completions, then creates new ones
   - Ensures atomic operation per batch

### Performance Characteristics

| Scenario | Users | Processing Time | Memory Usage | Blocking |
|----------|-------|-----------------|--------------|----------|
| Add compliance | 5,000 | ~2-5 minutes | Low (batched) | Non-blocking |
| Remove compliance | 5,000 | ~1-3 minutes | Low (batched) | Non-blocking |
| Change compliance | 5,000 | ~3-6 minutes | Low (batched) | Non-blocking |

### Monitoring and Logging

All compliance lifecycle operations are logged with the following information:

- **Start/completion timestamps**
- **Number of users processed**
- **Batch progress updates**
- **Error details if any failures occur**
- **Total counts of completions created/removed**

**Example Log Output**:

```text
INFO: Queued background task to remove checklist completions for offering Cloud VM Service
INFO: Starting checklist completion removal for offering 'Cloud VM Service' with checklist 'Security Compliance'
INFO: Found 2500 offering users to process for removal
INFO: Processed batch 1/25: deleted 100 completions
INFO: Processed batch 25/25: deleted 100 completions
INFO: Checklist completion removal completed: deleted 2500 completions for 2500 users
```

### Data Cleanup Policy

**Important**: The system follows a **clean slate** policy for compliance data:

- **Removing compliance**: All user completion data is permanently deleted
- **Changing compliance**: Previous compliance data is removed, fresh start with new requirements
- **No audit trail**: Historical compliance data is not preserved for removed/changed requirements

This approach ensures:

- ✅ **Clean user experience** - No confusing historical compliance records
- ✅ **Clear requirements** - Users only see current compliance needs
- ✅ **Performance** - No accumulation of obsolete compliance data
- ❌ **No historical audit** - Previous compliance work is not preserved

### Migration Scenarios

#### Scenario A: Temporary Compliance Removal

```text
1. checklist_A → None           [All completions deleted]
2. None → checklist_A           [Fresh completions created]
```

**Result**: Users start fresh, previous answers are lost

#### Scenario B: Compliance Checklist Evolution

```text
1. security_v1 → security_v2    [Old completions deleted, new created]
```

**Result**: Users must complete new security_v2 requirements from scratch

#### Scenario C: Compliance Requirement Changes

```text
1. security_checklist → gdpr_checklist    [Security data deleted, fresh GDPR completions]
```

**Result**: Users transition to completely new compliance domain

### API Impact

When compliance lifecycle changes occur, the following APIs are affected:

#### Immediate Changes

- `/api/marketplace-public-offerings/{uuid}/` - `has_compliance_requirements` field updates immediately
- `/api/marketplace-provider-offerings/{uuid}/` - `compliance_checklist` field updates immediately

#### API Changes During Processing

- `/api/marketplace-offering-user-checklist-completions/` - Results change after background tasks complete
- `/api/marketplace-offering-users/{uuid}/checklist/` - May return 404 if completions are being processed

### Lifecycle Management Best Practices

#### Service Provider Lifecycle Management

1. **Plan Compliance Changes**: Understand that removing/changing compliance deletes user data
2. **Communicate Changes**: Inform users before making compliance changes
3. **Timing**: Make compliance changes during maintenance windows if possible
4. **Monitor Progress**: Check logs to ensure background tasks complete successfully

#### For Integrations

1. **Handle Async Operations**: Account for background processing delays
2. **Error Handling**: Handle cases where completions might be temporarily unavailable
3. **Polling**: Use appropriate intervals when checking completion status after changes
4. **Graceful Degradation**: Show appropriate messages when compliance is being processed

#### For Users

1. **Save Work Frequently**: Complete compliance promptly as requirements may change
2. **Expect Clean Slate**: Understand that compliance changes mean starting fresh
3. **Current Requirements Only**: Focus on current compliance, not historical requirements
