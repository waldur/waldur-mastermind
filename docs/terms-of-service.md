# Terms of Service API Documentation

Waldur provides two separate systems for managing legal agreements:

1. **Platform-Wide User Agreements** - Global Terms of Service and Privacy Policy
   documents that apply to all platform users
2. **Marketplace Offering Terms of Service** - Per-offering ToS that service providers
   can define for their specific offerings

---

## Platform-Wide User Agreements

Platform-wide user agreements are global documents (Terms of Service and Privacy Policy)
that apply to all users of the Waldur platform. These are typically displayed during
user registration or login.

### Overview

- **Agreement Types**: Terms of Service (TOS) and Privacy Policy (PP)
- **Multilingual Support**: Each agreement type can have multiple language versions
- **Fallback Mechanism**: If a requested language version doesn't exist, the default
  version is returned
- **Public Access**: Agreements can be read by anyone; only staff can modify them

### API Endpoints

Base URL: `/api/user-agreements/`

#### List User Agreements

Get all user agreements or filter by type/language.

```http
GET /api/user-agreements/
```

**Query Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `agreement_type` | String | Filter by type: `TOS` or `PP` |
| `language` | String | ISO 639-1 language code (e.g., `en`, `de`, `et`). Returns requested language or falls back to default |

**Example Requests:**

```http
# Get all agreements
GET /api/user-agreements/

# Get Terms of Service in German (falls back to default if unavailable)
GET /api/user-agreements/?agreement_type=TOS&language=de

# Get all agreements in Estonian (each falls back to default if unavailable)
GET /api/user-agreements/?language=et
```

**Response:**

```json
[
  {
    "url": "/api/user-agreements/a1b2c3d4-e5f6-7890-1234-567890abcdef/",
    "uuid": "a1b2c3d4-e5f6-7890-1234-567890abcdef",
    "content": "<h1>Terms of Service</h1><p>By using this platform...</p>",
    "agreement_type": "TOS",
    "language": "",
    "created": "2024-01-10T09:00:00Z",
    "modified": "2024-01-15T14:20:00Z"
  },
  {
    "url": "/api/user-agreements/b2c3d4e5-f678-9012-3456-7890abcdef12/",
    "uuid": "b2c3d4e5-f678-9012-3456-7890abcdef12",
    "content": "<h1>Nutzungsbedingungen</h1><p>Durch die Nutzung...</p>",
    "agreement_type": "TOS",
    "language": "de",
    "created": "2024-01-12T10:00:00Z",
    "modified": "2024-01-12T10:00:00Z"
  }
]
```

**Field Descriptions:**

| Field | Type | Description |
|-------|------|-------------|
| `uuid` | UUID | Unique identifier |
| `content` | String (HTML) | The agreement content (HTML formatted) |
| `agreement_type` | String | Type of agreement: `TOS` or `PP` |
| `language` | String | ISO 639-1 language code. Empty string means default version |
| `created` | DateTime | When the agreement was created |
| `modified` | DateTime | When the agreement was last modified |

#### Retrieve a User Agreement

```http
GET /api/user-agreements/<uuid>/
```

#### Create a User Agreement (Staff Only)

```http
POST /api/user-agreements/
Content-Type: application/json
Authorization: Token <staff-token>

{
  "content": "<h1>Privacy Policy</h1><p>We respect your privacy...</p>",
  "agreement_type": "PP",
  "language": "et"
}
```

**Request Body:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `content` | String (HTML) | No | HTML content of the agreement |
| `agreement_type` | String | Yes | `TOS` or `PP` |
| `language` | String | No | ISO 639-1 code. Leave empty for default version |

**Validation:**

- Each `(agreement_type, language)` combination must be unique
- Only one default version (empty language) per agreement type

#### Update a User Agreement (Staff Only)

```http
PATCH /api/user-agreements/<uuid>/
Content-Type: application/json
Authorization: Token <staff-token>

{
  "content": "<h1>Updated Privacy Policy</h1><p>...</p>"
}
```

#### Delete a User Agreement (Staff Only)

```http
DELETE /api/user-agreements/<uuid>/
Authorization: Token <staff-token>
```

### Language Fallback Behavior

When requesting agreements with a `language` parameter:

1. **Exact match exists**: Returns the localized version
2. **No exact match**: Falls back to the default version (empty language)
3. **No default exists**: Returns empty result for that agreement type

**Example:**

```text
Database contains:
- TOS (default)     ← language=""
- TOS (de)          ← language="de"
- PP (default)      ← language=""

Request: GET /api/user-agreements/?language=de

Result:
- TOS (de)          ← exact match found
- PP (default)      ← fallback to default (no German PP exists)
```

### Management Command

Load agreements from files using the `load_user_agreements` command:

```bash
# Load default Terms of Service
waldur load_user_agreements --tos /path/to/tos.html

# Load German version of Terms of Service
waldur load_user_agreements --tos /path/to/tos_de.html --language de

# Load Estonian Privacy Policy
waldur load_user_agreements --pp /path/to/pp_et.html --language et

# Force overwrite existing agreement
waldur load_user_agreements --pp /path/to/pp.html --force
```

**Options:**

| Option | Description |
|--------|-------------|
| `--tos PATH` | Path to Terms of Service file |
| `--pp PATH` | Path to Privacy Policy file |
| `--language CODE` | ISO 639-1 language code (empty for default) |
| `--force` | Overwrite existing agreement |

### Admin Interface

User agreements can also be managed through the Django admin interface at
`/admin/structure/useragreement/`.

---

## Marketplace Offering Terms of Service

The Marketplace Terms of Service functionality enables service providers to define
Terms of Service for their specific marketplace offerings and track user consent.
Terms of Service are terms of use: they bind the people who use a resource, its
project team. If consent enforcement is active, a team member's access on the
provider's side waits on their consent: their account of the offering, and
their membership of the remote project of a remote offering. Nothing in the
Waldur API waits on consent: nobody is refused an order or a change of a
resource for want of it.

### Overview

The Marketplace Terms of Service system consists of three main components:

1. **Terms of Service Configurations** - Service providers define ToS documents with versioning support
2. **User Consents** - Users grant consent to specific ToS versions for offerings
3. **Consent Enforcement** - The provider gets a project team member's account, or the remote portal their membership, only after consent

### Key Features

- **Versioning**: Track different versions of Terms of Service
- **Re-consent Requirements**: Force users to re-consent when ToS is updated
- **Grace Periods**: Allow time for users to update consent before their access on the provider's side is withdrawn
- **Consent Tracking**: Comprehensive tracking of user consents and revocations
- **Order Integration**: Accept the ToS while placing an order

### Configuration

#### Enabling ToS Enforcement

ToS consent enforcement is controlled by the `ENFORCE_USER_CONSENT_FOR_OFFERINGS` setting. When enabled, a user's access on the provider's side waits on their active consent, for offerings with active Terms of Service that:

- Have `service_provider_can_create_offering_user` enabled in the offering's plugin options: the provider does not see the user's offering account until they consent; or
- Are remote offerings: the user is not pushed to the remote portal until they consent.

On other offerings the terms are shown, but nothing waits on consent.

#### Who Consents

The terms bind every project role (member, admin, manager) on a project with a
live resource of the offering, and holders of an account of the offering. The
ToS page lists those offerings for them; on the offerings where access waits on
consent, the dashboard prompts them and `user_requires_reconsent` flags the
resource until they accept.

Nobody is refused an order, or a change of a resource (limits, plan, options,
renewal), for want of consent: ordering or changing a resource is not use of
it. Organization roles, the provider and site-wide grants are not asked to
consent unless they also hold a project role.

### API Endpoints

### Terms of Service Management

Base URL: `/api/marketplace-offering-terms-of-service/`

#### List Terms of Service Configurations

Get all Terms of Service configurations visible to the current user.

```http
GET /api/marketplace-offering-terms-of-service/
Authorization: Token <token>
```

**Permissions:**

- **Staff/Support**: See all ToS configurations
- **Service Providers**: See ToS for their own offerings
- **Regular Users**: See ToS for offerings they've consented to or shared offerings

**Query Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `offering` | URL | Filter by offering URL |
| `offering_uuid` | UUID | Filter by offering UUID |
| `is_active` | Boolean | Filter by active status |
| `version` | String | Filter by version |
| `requires_reconsent` | Boolean | Filter by re-consent requirement |
| `o` | String | Order by (`created`, `-created`, `modified`, `-modified`, `version`, `-version`) |

**Example Request:**

```http
GET /api/marketplace-offering-terms-of-service/?offering_uuid=a1b2c3d4-e5f6-7890-1234-567890abcdef&is_active=true
```

**Response:**

```json
[
  {
    "url": "/api/marketplace-offering-terms-of-service/b2c3d4e5-f678-9012-3456-7890abcdef12/",
    "uuid": "b2c3d4e5-f678-9012-3456-7890abcdef12",
    "offering_uuid": "a1b2c3d4-e5f6-7890-1234-567890abcdef",
    "offering_name": "Cloud VM Service",
    "terms_of_service": "<h1>Terms of Service</h1><p>By using this service...</p>",
    "terms_of_service_link": "https://example.com/tos",
    "version": "2.0",
    "is_active": true,
    "requires_reconsent": true,
    "grace_period_days": 60,
    "user_consent": {
      "uuid": "c3d4e5f6-7890-1234-5678-90abcdef1234",
      "version": "2.0",
      "agreement_date": "2024-01-15T10:30:00Z",
      "is_revoked": false
    },
    "has_user_consent": true,
    "created": "2024-01-10T09:00:00Z",
    "modified": "2024-01-15T14:20:00Z"
  }
]
```

**Field Descriptions:**

| Field | Type | Description |
|-------|------|-------------|
| `uuid` | UUID | Unique identifier for the ToS configuration |
| `offering_uuid` | UUID | UUID of the associated offering |
| `offering_name` | String | Name of the offering |
| `terms_of_service` | String (HTML) | The Terms of Service content (HTML formatted) |
| `terms_of_service_link` | URL | Optional external link to Terms of Service |
| `version` | String | Version identifier (e.g., "1.0", "2.0") |
| `is_active` | Boolean | Whether this ToS configuration is currently active |
| `requires_reconsent` | Boolean | Whether users must re-consent when this version is active |
| `grace_period_days` | Integer | Number of days before outdated consents are revoked (only when `requires_reconsent=True`) |
| `user_consent` | Object/null | Current user's consent information (if any) |
| `has_user_consent` | Boolean | Whether current user has valid consent for this ToS version |
| `created` | DateTime | When the ToS configuration was created |
| `modified` | DateTime | When the ToS configuration was last modified |

#### Retrieve a Terms of Service Configuration

Get details of a specific ToS configuration.

```http
GET /api/marketplace-offering-terms-of-service/<tos-uuid>/
Authorization: Token <token>
```

**Response:** Same structure as list endpoint, single object.

#### Create a Terms of Service Configuration

Create a new Terms of Service configuration for an offering.

```http
POST /api/marketplace-offering-terms-of-service/
Content-Type: application/json
Authorization: Token <service-provider-token>

{
  "offering": "/api/marketplace-provider-offerings/a1b2c3d4-e5f6-7890-1234-567890abcdef/",
  "terms_of_service": "<h1>Terms of Service</h1><p>By using this service, you agree to...</p>",
  "terms_of_service_link": "https://example.com/tos",
  "version": "2.0",
  "is_active": true,
  "requires_reconsent": true,
  "grace_period_days": 60
}
```

**Permissions Required:**

- `UPDATE_OFFERING` permission on the offering, its customer, or service provider

**Request Body:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `offering` | URL | Yes | URL to the offering |
| `terms_of_service` | String (HTML) | No | HTML content of the Terms of Service |
| `terms_of_service_link` | URL | No | External link to Terms of Service |
| `version` | String | No | Version identifier |
| `is_active` | Boolean | No | Whether to activate this ToS (default: `false`) |
| `requires_reconsent` | Boolean | No | Whether to require re-consent (default: `false`) |
| `grace_period_days` | Integer | No | Grace period in days (default: `60`, only used when `requires_reconsent=True`) |

**Validation Rules:**

- Only one active ToS configuration is allowed per offering
- If `is_active=true`, any existing active ToS for the offering must be deactivated first
- `version` and `requires_reconsent` cannot be changed after creation

**Response:** 201 Created with the created ToS configuration object.

#### Update a Terms of Service Configuration

Update an existing ToS configuration. This is intended for minor changes, major ToS changes must be done via creating a new ToS and requiring reconsent. Note that `version` and `requires_reconsent` are protected and cannot be changed.

```http
PATCH /api/marketplace-offering-terms-of-service/<tos-uuid>/
Content-Type: application/json
Authorization: Token <service-provider-token>

{
  "terms_of_service": "<h1>Updated Terms</h1><p>Revised terms...</p>",
  "terms_of_service_link": "https://example.com/tos-v2",
  "is_active": false,
  "grace_period_days": 90
}
```

**Permissions Required:**

- `UPDATE_OFFERING` permission on the offering's customer

**Updatable Fields:**

- `terms_of_service`
- `terms_of_service_link`
- `is_active`
- `grace_period_days`

**Protected Fields (cannot be changed):**

- `version`
- `requires_reconsent`

#### Delete a Terms of Service Configuration

Delete a ToS configuration. This is a hard delete.

```http
DELETE /api/marketplace-offering-terms-of-service/<tos-uuid>/
Authorization: Token <service-provider-token>
```

**Permissions Required:**

- `UPDATE_OFFERING` permission on the offering's customer

### User Consent Management

Base URL: `/api/marketplace-user-offering-consents/`

#### List User Consents

Get all consent records for the current user (or all consents for staff/support).

```http
GET /api/marketplace-user-offering-consents/
Authorization: Token <token>
```

**Permissions:**

- **Regular Users**: See only their own consents
- **Staff/Support**: See all consents

**Query Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `user` | URL | Filter by user URL |
| `user_uuid` | UUID | Filter by user UUID |
| `offering` | URL | Filter by offering URL |
| `offering_uuid` | UUID | Filter by offering UUID |
| `version` | String | Filter by ToS version |
| `has_consent` | Boolean | Filter by active consent status (`true` for active, `false` for revoked) |
| `requires_reconsent` | Boolean | Filter by whether re-consent is required |

**Example Request:**

```http
GET /api/marketplace-user-offering-consents/?offering_uuid=a1b2c3d4-e5f6-7890-1234-567890abcdef&has_consent=true
```

**Response:**

```json
[
  {
    "url": "/api/marketplace-user-offering-consents/c3d4e5f6-7890-1234-5678-90abcdef1234/",
    "uuid": "c3d4e5f6-7890-1234-5678-90abcdef1234",
    "user": "/api/users/d4e5f678-9012-3456-7890-abcdef123456/",
    "user_uuid": "d4e5f678-9012-3456-7890-abcdef123456",
    "username": "johndoe",
    "offering": "/api/marketplace-provider-offerings/a1b2c3d4-e5f6-7890-1234-567890abcdef/",
    "offering_uuid": "a1b2c3d4-e5f6-7890-1234-567890abcdef",
    "offering_name": "Cloud VM Service",
    "agreement_date": "2024-01-15T10:30:00Z",
    "version": "2.0",
    "revocation_date": null,
    "is_revoked": false,
    "created": "2024-01-15T10:30:00Z",
    "modified": "2024-01-15T10:30:00Z"
  }
]
```

**Field Descriptions:**

| Field | Type | Description |
|-------|------|-------------|
| `uuid` | UUID | Unique identifier for the consent record |
| `user_uuid` | UUID | UUID of the user who granted consent |
| `username` | String | Username of the consenting user |
| `offering_uuid` | UUID | UUID of the offering |
| `offering_name` | String | Name of the offering |
| `agreement_date` | DateTime | When the consent was granted |
| `version` | String | Version of ToS that was consented to |
| `revocation_date` | DateTime/null | When the consent was revoked (if revoked) |
| `is_revoked` | Boolean | Whether the consent has been revoked |
| `created` | DateTime | When the consent record was created |
| `modified` | DateTime | When the consent record was last modified |

#### Retrieve a User Consent

Get details of a specific consent record.

```http
GET /api/marketplace-user-offering-consents/<consent-uuid>/
Authorization: Token <token>
```

**Response:** Same structure as list endpoint, single object.

#### Grant Consent to Terms of Service

Create a consent record for the current user and a specific offering.

```http
POST /api/marketplace-user-offering-consents/
Content-Type: application/json
Authorization: Token <user-token>

{
  "offering": "a1b2c3d4-e5f6-7890-1234-567890abcdef"
}
```

**Request Body:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `offering` | UUID | Yes | UUID of the offering |

**Validation:**

- The offering must have active Terms of Service
- If user already has active consent for the current ToS version, returns an error
- If user has revoked consent, it will be reactivated with the current ToS version

**Response:** 201 Created with the consent record.

**Behavior:**

- If consent already exists (even if revoked), it will be reactivated and updated with the current ToS version
- The consent version is automatically set to match the active ToS version

#### Revoke Consent

Revoke a user's consent to Terms of Service.

```http
POST /api/marketplace-user-offering-consents/<consent-uuid>/revoke/
Authorization: Token <user-token>
```

**Permissions:**

- Users can revoke their own consent
- Staff can revoke any consent

**Response:** 200 OK with updated consent record (now with `revocation_date` set).

### Offering Statistics

#### Get ToS Consent Statistics

Get comprehensive consent statistics for a specific offering.

```http
GET /api/marketplace-provider-offerings/<offering-uuid>/tos_stats/
Authorization: Token <service-provider-token>
```

**Permissions Required:**

- `UPDATE_OFFERING` permission on the offering or its customer

**Response:**

```json
{
  "active_users_count": 150,
  "total_users_count": 200,
  "active_users_percentage": 75.0,
  "accepted_consents_count": 180,
  "revoked_consents_count": 20,
  "total_consents_count": 200,
  "revoked_consents_over_time": [
    {
      "date": "2024-01-15",
      "count": 5
    },
    {
      "date": "2024-01-16",
      "count": 3
    }
  ],
  "tos_version_adoption": [
    {
      "version": "2.0",
      "users_count": 120
    },
    {
      "version": "1.0",
      "users_count": 60
    }
  ],
  "active_users_over_time": [
    {
      "date": "2024-01-15",
      "count": 145
    },
    {
      "date": "2024-01-16",
      "count": 150
    }
  ]
}
```

**Field Descriptions:**

| Field | Type | Description |
|-------|------|-------------|
| `active_users_count` | Integer | Number of users with active consent |
| `total_users_count` | Integer | Total number of users for the offering |
| `active_users_percentage` | Float | Percentage of users with active consent |
| `accepted_consents_count` | Integer | Total number of accepted consents |
| `revoked_consents_count` | Integer | Total number of revoked consents |
| `total_consents_count` | Integer | Total number of consent records |
| `revoked_consents_over_time` | Array | Time series of revoked consents |
| `tos_version_adoption` | Array | Distribution of users across ToS versions |
| `active_users_over_time` | Array | Time series of active users |

### Order Integration

When creating an order for an offering with Terms of Service, the orderer may accept the terms with the order by including the `accepting_terms_of_service` field.

#### Create Order with ToS Acceptance

```http
POST /api/marketplace-orders/
Content-Type: application/json
Authorization: Token <user-token>

{
  "offering": "/api/marketplace-public-offerings/a1b2c3d4-e5f6-7890-1234-567890abcdef/",
  "project": "/api/projects/b2c3d4e5-f678-9012-3456-7890abcdef12/",
  "plan": "/api/marketplace-public-offerings/a1b2c3d4-e5f6-7890-1234-567890abcdef/plans/c3d4e5f678901234567890abcdef1234/",
  "attributes": {
    "name": "My Resource"
  },
  "accepting_terms_of_service": true
}
```

**Request Body:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `accepting_terms_of_service` | Boolean | No | `true` records the orderer's consent to the active ToS |

**Validation:**

- The order is placed whether or not the terms are accepted
- If provided as `true`, a consent record is automatically created for the user
- If the user already has active consent, nothing changes

Send `true` only when the user has seen and accepted the terms, for example
by ticking a checkbox next to them. A client or integration (an SDK, Ansible,
a CLI) must not send it by default: the order does not need it, and the
recorded consent is what lets the provider see the user's account and a
remote offering push the user to the remote project.

## Workflows

### Service Provider: Setting Up Terms of Service

1. **Create ToS Configuration**

   ```http
   POST /api/marketplace-offering-terms-of-service/
   {
     "offering": "/api/marketplace-provider-offerings/<uuid>/",
     "terms_of_service": "<h1>Terms</h1><p>Content...</p>",
     "version": "1.0",
     "is_active": true,
     "requires_reconsent": false
   }
   ```

2. **Update ToS (Requiring Re-consent)**

   ```http
   # First, deactivate current ToS
   PATCH /api/marketplace-offering-terms-of-service/<current-tos-uuid>/
   {
     "is_active": false
   }

   # Create new ToS version
   POST /api/marketplace-offering-terms-of-service/
   {
     "offering": "/api/marketplace-provider-offerings/<uuid>/",
     "terms_of_service": "<h1>Updated Terms</h1><p>New content...</p>",
     "version": "2.0",
     "is_active": true,
     "requires_reconsent": true,
     "grace_period_days": 60
   }
   ```

3. **Monitor Consent Statistics**

   ```http
   GET /api/marketplace-provider-offerings/<offering-uuid>/tos_stats/
   ```

### User: Granting Consent

1. **Check if Offering Requires ToS**

   ```http
   GET /api/marketplace-public-offerings/<offering-uuid>/
   ```

   Check the `has_terms_of_service` field in the response.

2. **View Terms of Service**

   ```http
   GET /api/marketplace-offering-terms-of-service/?offering_uuid=<uuid>&is_active=true
   ```

3. **Grant Consent**

   ```http
   POST /api/marketplace-user-offering-consents/
   {
     "offering": "<offering-uuid>"
   }
   ```

4. **Create Order (Consent Included)**

   ```http
   POST /api/marketplace-orders/
   {
     "offering": "...",
     "project": "...",
     "accepting_terms_of_service": true
   }
   ```

### User: Re-consenting After ToS Update

1. **Check Consent Status**

   ```http
   GET /api/marketplace-user-offering-consents/?offering_uuid=<uuid>
   ```

   Check if `requires_reconsent` filter returns the consent.

2. **View Updated ToS**

   ```http
   GET /api/marketplace-offering-terms-of-service/?offering_uuid=<uuid>&is_active=true
   ```

3. **Grant New Consent**

   ```http
   POST /api/marketplace-user-offering-consents/
   {
     "offering": "<offering-uuid>"
   }
   ```

   This will update the existing consent with the new version.

## Permission Model

### Terms of Service Management

- **Create/Update/Delete ToS**: Requires `UPDATE_OFFERING` permission on:
  - The offering itself, OR
  - The offering's customer, OR
  - The offering's customer's service provider

### User Consent

- **View Consents**:
  - Users can see their own consents
  - Staff/Support can see all consents
- **Grant Consent**: Users can grant consent for themselves
- **Revoke Consent**:
  - Users can revoke their own consent
  - Staff can revoke any consent

## Grace Periods

When `requires_reconsent=True` is set on a ToS configuration:

1. **Grace Period**: Users have `grace_period_days` (default: 60) to update their consent
2. **During Grace Period**: Users keep their access on the provider's side even with outdated consent
3. **After Grace Period**: An outdated consent is revoked, and the user's access on the provider's side waits on consent again
4. **Automatic Enforcement**: The account shown to the provider and the remote push follow the consent; orders and resource changes never wait on it

## Best Practices

### For Service Providers

1. **Version Management**
   - Use semantic versioning (e.g., "1.0", "2.0", "2.1")
   - Document changes between versions
   - Set appropriate grace periods for major updates
   - Major ToS revisions require creating a new ToS object

2. **Re-consent Strategy**
   - Use `requires_reconsent=true` for significant changes
   - Provide adequate grace periods (60+ days recommended)
   - Communicate ToS updates to users proactively

3. **Content Guidelines**
   - Keep Terms of Service clear and concise
   - Use HTML formatting for better readability
   - Consider providing both inline content and external link

4. **Monitoring**
   - Regularly check consent statistics
   - Monitor grace period expirations
   - Follow up with users who haven't re-consented

## Related Endpoints

- **Offerings**: `/api/marketplace-provider-offerings/` - Check `has_terms_of_service` field
- **Orders**: `/api/marketplace-orders/` - Optionally include `accepting_terms_of_service` when creating orders
- **Resources**: `user_requires_reconsent` flags resources whose terms the current user, on the project team, still has to accept

## Configuration Settings

- `ENFORCE_USER_CONSENT_FOR_OFFERINGS`: Global setting to enable/disable ToS consent enforcement
- Only applies to offerings with `service_provider_can_create_offering_user` enabled in plugin options
