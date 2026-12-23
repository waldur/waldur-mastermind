# Configuration options

## Static options

### WALDUR_AUTH_SAML2 plugin

Default value:

```python
WALDUR_AUTH_SAML2 = {'ALLOW_TO_SELECT_IDENTITY_PROVIDER': True,
 'ALLOW_UNSOLICITED': True,
 'ATTRIBUTE_MAP_DIR': '/etc/waldur/saml2/attributemaps',
 'AUTHN_REQUESTS_SIGNED': 'true',
 'CATEGORIES': ['http://www.geant.net/uri/dataprotection-code-of-conduct/v1'],
 'CERT_FILE': '',
 'DEBUG': False,
 'DEFAULT_BINDING': 'urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST',
 'DESCRIPTION': 'Service provider description',
 'DIGEST_ALGORITHM': None,
 'DISCOVERY_SERVICE_LABEL': None,
 'DISCOVERY_SERVICE_URL': None,
 'DISPLAY_NAME': 'Service provider display name',
 'ENABLE_SINGLE_LOGOUT': False,
 'IDENTITY_PROVIDER_LABEL': None,
 'IDENTITY_PROVIDER_URL': None,
 'IDP_METADATA_LOCAL': [],
 'IDP_METADATA_REMOTE': [],
 'KEY_FILE': '',
 'LOGOUT_REQUESTS_SIGNED': 'true',
 'LOG_FILE': '',
 'LOG_LEVEL': 'INFO',
 'MANAGEMENT_URL': '',
 'NAME': 'saml2',
 'NAMEID_FORMAT': None,
 'OPTIONAL_ATTRIBUTES': [],
 'ORGANIZATION': {},
 'PRIVACY_STATEMENT_URL': 'http://example.com/privacy-policy/',
 'REGISTRATION_AUTHORITY': 'http://example.com/registration-authority/',
 'REGISTRATION_INSTANT': '2017-01-01T00:00:00',
 'REGISTRATION_POLICY': 'http://example.com/registration-policy/',
 'REQUIRED_ATTRIBUTES': [],
 'SAML_ATTRIBUTE_MAPPING': {},
 'SIGNATURE_ALGORITHM': None,
 'WANT_LOGOUT_REQUESTS_SIGNED': True,
 'XMLSEC_BINARY': '/usr/bin/xmlsec1'}
```

#### ALLOW_TO_SELECT_IDENTITY_PROVIDER

**Type:** bool

#### ALLOW_UNSOLICITED

**Type:** bool

Accept responses that do not answer a request found in the session. Needed for logins started in Waldur when the identity provider is on another site: browsers do not send the SameSite=Lax session cookie with its cross-site POST.

#### ATTRIBUTE_MAP_DIR

**Type:** str

Directory with attribute mapping

#### AUTHN_REQUESTS_SIGNED

**Type:** str

Indicates if the authentication requests sent should be signed by default

#### CATEGORIES

**Type:** List[str]

Links to the entity categories

#### CERT_FILE

**Type:** str

PEM formatted certificate chain file

#### DEBUG

**Type:** bool

Set to True to output debugging information

#### DEFAULT_BINDING

**Type:** str

#### DESCRIPTION

**Type:** str

Service provider description (required by CoC)

#### DIGEST_ALGORITHM

**Type:** Optional[str]

Identifies the Message Digest algorithm URL according to the XML Signature specification (SHA1 is used by default)

#### DISCOVERY_SERVICE_LABEL

**Type:** Optional[str]

#### DISCOVERY_SERVICE_URL

**Type:** Optional[str]

#### DISPLAY_NAME

**Type:** str

Service provider display name (required by CoC)

#### ENABLE_SINGLE_LOGOUT

**Type:** bool

#### IDENTITY_PROVIDER_LABEL

**Type:** Optional[str]

#### IDENTITY_PROVIDER_URL

**Type:** Optional[str]

#### IDP_METADATA_LOCAL

**Type:** List[str]

IdPs metadata XML files stored locally

#### IDP_METADATA_REMOTE

**Type:** List[str]

IdPs metadata XML files stored remotely

#### KEY_FILE

**Type:** str

PEM formatted certificate key file

#### LOGOUT_REQUESTS_SIGNED

**Type:** str

Indicates if the entity will sign the logout requests

#### LOG_FILE

**Type:** str

Empty to disable logging SAML2-related stuff to file

#### LOG_LEVEL

**Type:** str

Log level for SAML2

#### MANAGEMENT_URL

**Type:** str

The endpoint for user details management.

#### NAME

**Type:** str

Name used for assigning the registration method to the user

#### NAMEID_FORMAT

**Type:** Optional[str]

Identified NameID format to use. None means default, empty string ("") disables addition of entity

#### OPTIONAL_ATTRIBUTES

**Type:** List[str]

SAML attributes that may be useful to have but not required

#### ORGANIZATION

**Type:** Mapping[str, Any]

Organization responsible for the service (you can set multilanguage information here)

#### PRIVACY_STATEMENT_URL

**Type:** str

URL with privacy statement (required by CoC)

#### REGISTRATION_AUTHORITY

**Type:** str

Registration authority required by mdpi

#### REGISTRATION_INSTANT

**Type:** str

Registration instant time required by mdpi

#### REGISTRATION_POLICY

**Type:** str

Registration policy required by mdpi

#### REQUIRED_ATTRIBUTES

**Type:** List[str]

SAML attributes that are required to identify a user

#### SAML_ATTRIBUTE_MAPPING

**Type:** Mapping[str, list[str]]

Mapping between SAML attributes and User fields

#### SIGNATURE_ALGORITHM

**Type:** Optional[str]

Identifies the Signature algorithm URL according to the XML Signature specification (SHA1 is used by default)

#### WANT_LOGOUT_REQUESTS_SIGNED

**Type:** bool

Accept a logout request from an identity provider only if the identity provider signed it. Without a signature, anybody who knows a user's NameID could log that user out with a link. Turn off only for an identity provider that does not sign its logout requests.

#### XMLSEC_BINARY

**Type:** str

Full path to the xmlsec1 binary program

### WALDUR_AUTH_SOCIAL plugin

Default value:

```python
WALDUR_AUTH_SOCIAL = {'ENABLE_EDUTEAMS_SYNC': False,
 'REMOTE_EDUTEAMS_CLIENT_ID': '',
 'REMOTE_EDUTEAMS_ENABLED': False,
 'REMOTE_EDUTEAMS_REFRESH_TOKEN': '',
 'REMOTE_EDUTEAMS_SECRET': '',
 'REMOTE_EDUTEAMS_SSH_API_PASSWORD': '',
 'REMOTE_EDUTEAMS_SSH_API_URL': '',
 'REMOTE_EDUTEAMS_SSH_API_USERNAME': '',
 'REMOTE_EDUTEAMS_TOKEN_URL': 'https://proxy.acc.researcher-access.org/OIDC/token',
 'REMOTE_EDUTEAMS_USERINFO_URL': 'https://proxy.acc.researcher-access.org/api/userinfo'}
```

#### ENABLE_EDUTEAMS_SYNC

**Type:** bool

Enable eduTEAMS synchronization with remote Waldur.

#### REMOTE_EDUTEAMS_CLIENT_ID

**Type:** str

ID of application used for OAuth authentication.

#### REMOTE_EDUTEAMS_ENABLED

**Type:** bool

Enable remote eduTEAMS extension.

#### REMOTE_EDUTEAMS_REFRESH_TOKEN

**Type:** str

Token is used to authenticate against user info endpoint.

#### REMOTE_EDUTEAMS_SECRET

**Type:** str

Application secret key.

#### REMOTE_EDUTEAMS_SSH_API_PASSWORD

**Type:** str

Password for SSH API URL

#### REMOTE_EDUTEAMS_SSH_API_URL

**Type:** str

API URL SSH keys

#### REMOTE_EDUTEAMS_SSH_API_USERNAME

**Type:** str

Username for SSH API URL

#### REMOTE_EDUTEAMS_TOKEN_URL

**Type:** str

The token endpoint is used to obtain tokens.

#### REMOTE_EDUTEAMS_USERINFO_URL

**Type:** str

It allows to get user data based on userid aka CUID.

### WALDUR_CORE plugin

Default value:

```python
WALDUR_CORE = {'ATTACHMENT_LINK_MAX_AGE': datetime.timedelta(seconds=3600),
 'AUTHENTICATION_METHODS': ['LOCAL_SIGNIN'],
 'BACKEND_FIELDS_EDITABLE': True,
 'CHANGELOG_ENABLED': True,
 'COURSE_ACCOUNT_TOKEN_CLIENT_ID': '',
 'COURSE_ACCOUNT_TOKEN_SECRET': '',
 'COURSE_ACCOUNT_TOKEN_URL': '',
 'COURSE_ACCOUNT_URL': '',
 'COURSE_ACCOUNT_USE_API': False,
 'CREATE_DEFAULT_PROJECT_ON_ORGANIZATION_CREATION': False,
 'DEMO_PRESETS_ALLOWED': [],
 'DEMO_PRESETS_ENABLED': False,
 'DEMO_PRESETS_EXTRA_DIRS': [],
 'DEMO_PRESETS_OPENSTACK_EMULATORS': {},
 'DEMO_PRESETS_OVERLAY': '',
 'DEMO_PRESETS_STAFF_PASSWORD': '',
 'EMAIL_CHANGE_MAX_AGE': datetime.timedelta(days=1),
 'ENABLE_ACCOUNTING_START_DATE': False,
 'ENABLE_PROJECT_KIND_COURSE': False,
 'EVENT_RETENTION_DAYS': 0,
 'EXTENSIONS_AUTOREGISTER': True,
 'EXTERNAL_LINKS': [],
 'HOMEPORT_SENTRY_DSN': None,
 'HOMEPORT_SENTRY_ENVIRONMENT': 'waldur-production',
 'HOMEPORT_SENTRY_TRACES_SAMPLE_RATE': 0.01,
 'HTTP_CHUNK_SIZE': 50,
 'INVITATIONS_ENABLED': True,
 'INVITATION_CIVIL_NUMBER_LABEL': '',
 'INVITATION_CREATE_MISSING_USER': False,
 'INVITATION_LIFETIME': datetime.timedelta(days=7),
 'INVITATION_MAX_AGE': None,
 'INVITATION_USE_WEBHOOKS': False,
 'INVITATION_WEBHOOK_TOKEN_CLIENT_ID': '',
 'INVITATION_WEBHOOK_TOKEN_SECRET': '',
 'INVITATION_WEBHOOK_TOKEN_URL': '',
 'INVITATION_WEBHOOK_URL': '',
 'LOCAL_IDP_LABEL': 'Local DB',
 'LOCAL_IDP_MANAGEMENT_URL': '',
 'LOCAL_IDP_NAME': 'Local DB',
 'LOCAL_IDP_PROTECTED_FIELDS': [],
 'LOGGING_REPORT_DIRECTORY': '/var/log/waldur',
 'LOGGING_REPORT_INTERVAL': datetime.timedelta(days=7),
 'MASTERMIND_URL': '',
 'MATOMO_SITE_ID': None,
 'MATOMO_URL_BASE': None,
 'NOTIFICATIONS_PROFILE_CHANGES': {'ENABLE_OPERATOR_OWNER_NOTIFICATIONS': False,
                                   'FIELDS': ('email',
                                              'phone_number',
                                              'job_title'),
                                   'OPERATOR_NOTIFICATION_EMAILS': []},
 'NOTIFICATION_DELIVERY_RETENTION_DAYS': 365,
 'NOTIFICATION_SUBJECT': 'Notifications from Waldur',
 'OECD_FOS_2007_CODE_MANDATORY': False,
 'ONLY_STAFF_CAN_INVITE_USERS': False,
 'OUTBOUND_PROXY_CONNECT_BY_HOSTNAME': False,
 'PASSKEY_ALLOWED_ORIGINS': [],
 'PASSKEY_ENFORCED_FOR_STAFF': False,
 'PASSKEY_RP_ID': '',
 'PASSKEY_RP_NAME': '',
 'PROTECT_USER_DETAILS_FOR_REGISTRATION_METHODS': [],
 'REAUTHENTICATION_ENFORCED_FOR_IDP_STAFF': False,
 'REQUEST_HEADER_IMPERSONATED_USER_UUID': 'HTTP_X_IMPERSONATED_USER_UUID',
 'RESPONSE_HEADER_IMPERSONATOR_UUID': 'X-impersonator-uuid',
 'SELLER_COUNTRY_CODE': None,
 'SERVICE_ACCOUNT_TOKEN_CLIENT_ID': '',
 'SERVICE_ACCOUNT_TOKEN_SECRET': '',
 'SERVICE_ACCOUNT_TOKEN_URL': '',
 'SERVICE_ACCOUNT_URL': '',
 'SERVICE_ACCOUNT_USE_API': False,
 'SUBNET_BLACKLIST': ['0.0.0.0/8',
                      '10.0.0.0/8',
                      '100.64.0.0/10',
                      '127.0.0.0/8',
                      '169.254.0.0/16',
                      '172.16.0.0/12',
                      '192.0.0.0/24',
                      '192.0.2.0/24',
                      '192.168.0.0/16',
                      '198.18.0.0/15',
                      '198.51.100.0/24',
                      '203.0.113.0/24',
                      '224.0.0.0/4',
                      '240.0.0.0/4',
                      '::/128',
                      '::1/128',
                      '::ffff:0:0:0/96',
                      '64:ff9b:1::/48',
                      '100::/64',
                      '2001:db8::/32',
                      'fc00::/7',
                      'fe80::/10',
                      'fec0::/10',
                      'ff00::/8'],
 'SUPPORT_PORTAL_URL': '',
 'TOKEN_LIFETIME': datetime.timedelta(seconds=3600),
 'TRANSLATION_DOMAIN': '',
 'TRUSTED_PROXY_COUNT': 1,
 'USER_MANAGEMENT_API_TIMEOUT': 5,
 'USER_MANDATORY_FIELDS': ['first_name', 'last_name', 'email'],
 'USER_REGISTRATION_HIDDEN_FIELDS': ['registration_method',
                                     'job_title',
                                     'phone_number',
                                     'organization'],
 'USE_ATOMIC_TRANSACTION': True,
 'VALIDATE_INVITATION_EMAIL': False,
 'WEB_SHELL_ENABLED': False,
 'WEB_SHELL_URL': ''}
```

#### ATTACHMENT_LINK_MAX_AGE

**Type:** timedelta

Max age of secure token for media download.

#### AUTHENTICATION_METHODS

**Type:** List[str]

List of enabled authentication methods.

#### BACKEND_FIELDS_EDITABLE

**Type:** bool

Allows to control /admin writable fields. If this flag is disabled it is impossible to edit any field that corresponds to backend value via /admin. Such restriction allows to save information from corruption.

#### CHANGELOG_ENABLED

**Type:** bool

Enable changelog and version checking against upstream releases. Disable for forks that maintain their own release cycle.

#### COURSE_ACCOUNT_TOKEN_CLIENT_ID

**Type:** str

Client ID to get access token for course account.

#### COURSE_ACCOUNT_TOKEN_SECRET

**Type:** str

Client secret to get access for course account.

#### COURSE_ACCOUNT_TOKEN_URL

**Type:** str

Webhook URL for getting token for further course account management.

#### COURSE_ACCOUNT_URL

**Type:** str

Webhook URL for course account management.

#### COURSE_ACCOUNT_USE_API

**Type:** bool

Send course account creation and deletion requests to API.

#### CREATE_DEFAULT_PROJECT_ON_ORGANIZATION_CREATION

**Type:** bool

Enables generation of the first project on organization creation.

#### DEMO_PRESETS_ALLOWED

**Type:** List[str]

Names of the demo presets offered when DEMO_PRESETS_ENABLED is on. Empty offers every preset.

#### DEMO_PRESETS_ENABLED

**Type:** bool

Let staff list, preview and load demo presets through the API and the portal. Loading a preset deletes every organization, project, offering, user and token in the database, so enable it only on demo deployments. Set by the deployment only; it is not a runtime setting.

#### DEMO_PRESETS_EXTRA_DIRS

**Type:** List[str]

Directories with the deployment's own demo presets, one JSON file per preset, read by the API and the `waldur demo_presets` command alike. A preset here replaces a built-in one of the same name.

#### DEMO_PRESETS_OPENSTACK_EMULATORS

**Type:** Mapping[str, dict[str, str]]

openstack-emulators the presets' OpenStack clouds load into, by the name a preset's service settings give in `emulator`: each with `keystone_url`, `status_url` (the emulator's status UI), `username`, `password`, `domain` and `project` of its admin. A load that cleans up first resets every one of them and loads its clouds before anything is deleted. Empty leaves the presets' clouds at their placeholder hosts. Never shown by the API.

#### DEMO_PRESETS_OVERLAY

**Type:** str

A preset imported, without cleanup, after every load that cleans up first, for what the deployment needs whatever the demo: offerings, agent users and tokens, features. It is never offered as a preset of its own.

#### DEMO_PRESETS_STAFF_PASSWORD

**Type:** str

Password every staff and support user of a loaded preset gets in place of the one the preset publishes. Never shown by the API.

#### EMAIL_CHANGE_MAX_AGE

**Type:** timedelta

Max age of change email request.

#### ENABLE_ACCOUNTING_START_DATE

**Type:** bool

Allows to enable accounting for organizations using value of accounting_start_date field.

#### ENABLE_PROJECT_KIND_COURSE

**Type:** bool

Enable course kind for projects.

#### EVENT_RETENTION_DAYS

**Type:** int

Delete events older than this many days, together with their feed entries, in a daily background job. 0 or a negative value keeps events forever. Deletion is permanent, and the event log is the audit trail users and auditors read, so the period is a policy decision for the deployment. Set by the deployment (in the container image through the WALDUR_EVENT_RETENTION_DAYS environment variable); staff cannot change it at runtime.

#### EXTENSIONS_AUTOREGISTER

**Type:** bool

Defines whether extensions should be automatically registered.

#### EXTERNAL_LINKS

**Type:** List[ExternalLink]

Render external links in dropdown in header. Each item should be object with label and url fields. For example: {"label": "Helpdesk", "url": "`https://example.com/`"}

#### HOMEPORT_SENTRY_DSN

**Type:** Optional[str]

Sentry Data Source Name for Waldur HomePort project.

#### HOMEPORT_SENTRY_ENVIRONMENT

**Type:** str

Sentry environment name for Waldur Homeport.

#### HOMEPORT_SENTRY_TRACES_SAMPLE_RATE

**Type:** float

Percentage of transactions sent to Sentry for tracing.

#### HTTP_CHUNK_SIZE

**Type:** int

Chunk size for resource fetching from backend API. It is needed in order to avoid too long HTTP request error.

#### INVITATIONS_ENABLED

**Type:** bool

Allows to disable invitations feature.

#### INVITATION_CIVIL_NUMBER_LABEL

**Type:** str

Custom label for civil number field in invitation creation dialog.

#### INVITATION_CREATE_MISSING_USER

**Type:** bool

Allow to create FreeIPA user using details specified in invitation if user does not exist yet.

#### INVITATION_LIFETIME

**Type:** timedelta

Defines for how long invitation remains valid.

#### INVITATION_MAX_AGE

**Type:** Optional[timedelta]

Max age of invitation token. It is used in approve and reject actions.

#### INVITATION_USE_WEBHOOKS

**Type:** bool

Allow sending of webhooks instead of sending of emails.

#### INVITATION_WEBHOOK_TOKEN_CLIENT_ID

**Type:** str

Client ID to get access token from Keycloak.

#### INVITATION_WEBHOOK_TOKEN_SECRET

**Type:** str

Client secret to get access token from Keycloak.

#### INVITATION_WEBHOOK_TOKEN_URL

**Type:** str

Keycloak URL to get access token.

#### INVITATION_WEBHOOK_URL

**Type:** str

Webhook URL for sending invitations.

#### LOCAL_IDP_LABEL

**Type:** str

The label of local auth.

#### LOCAL_IDP_MANAGEMENT_URL

**Type:** str

The URL for management of local user details.

#### LOCAL_IDP_NAME

**Type:** str

The name of local auth.

#### LOCAL_IDP_PROTECTED_FIELDS

**Type:** List[str]

The list of protected fields for local IdP.

#### LOGGING_REPORT_DIRECTORY

**Type:** str

Directory where log files are located.

#### LOGGING_REPORT_INTERVAL

**Type:** timedelta

Files older that specified interval are filtered out.

#### MASTERMIND_URL

**Type:** str

It is used for rendering callback URL in MasterMind.

#### MATOMO_SITE_ID

**Type:** Optional[int]

Site ID is used by Matomo analytics application.

#### MATOMO_URL_BASE

**Type:** Optional[str]

URL base is used by Matomo analytics application.

#### NOTIFICATIONS_PROFILE_CHANGES

**Type:** Mapping[str, Any]

Configure notifications about profile changes of organization owners.

#### NOTIFICATION_DELIVERY_RETENTION_DAYS

**Type:** int

Delete the per-recipient record of notifications (what each user was sent, or would have been, and whether they read it in the portal) older than this many days, in a daily background job. 0 or a negative value keeps the records forever. The period is a policy decision for the deployment. Set by the deployment (in the container image through the WALDUR_NOTIFICATION_DELIVERY_RETENTION_DAYS environment variable); staff cannot change it at runtime.

#### NOTIFICATION_SUBJECT

**Type:** str

It is used as a subject of email emitted by event logging hook.

#### OECD_FOS_2007_CODE_MANDATORY

**Type:** bool

Field oecd_fos_2007_code must be required for project.

#### ONLY_STAFF_CAN_INVITE_USERS

**Type:** bool

Allow to limit invitation management to staff only.

#### OUTBOUND_PROXY_CONNECT_BY_HOSTNAME

**Type:** bool

When Waldur calls a remote Waldur through an egress proxy, open the CONNECT tunnel by hostname instead of by the checked IP address. Only for proxies that refuse CONNECT to IP addresses: the address check still runs first, but the proxy resolves the name itself, so the proxy's ACL then decides which destinations are reachable. With this on, the address check does not protect against DNS rebinding or internal names; enable it only if the proxy itself denies internal destinations. This applies to every outbound call made through the proxy, order callbacks included.

#### PASSKEY_ALLOWED_ORIGINS

**Type:** List[str]

Full origins the SPA may run WebAuthn ceremonies from, e.g. ['https://waldur.example.com']. Each must be subordinate to PASSKEY_RP_ID, and HTTPS outside localhost.

#### PASSKEY_ENFORCED_FOR_STAFF

**Type:** bool

Require staff and support accounts to hold a passkey and to have satisfied it for the current session. Closes the paths that otherwise yield a privileged session without one: reading another user's raw API token, impersonation, the Django admin login form, and minting a personal access token. Enabling it logs every staff member out, because pre-existing tokens were issued without a passkey; run 'waldur revoke_unverified_staff_tokens' as part of the rollout.

#### PASSKEY_RP_ID

**Type:** str

WebAuthn Relying Party ID: the bare registrable domain that passkeys are bound to, without scheme or port, e.g. 'waldur.example.com'. Has no default and is not derived from the request host. Changing it orphans every credential already registered.

#### PASSKEY_RP_NAME

**Type:** str

Human-readable Relying Party name shown by the authenticator during registration. Defaults to SITE_NAME when left empty.

#### PROTECT_USER_DETAILS_FOR_REGISTRATION_METHODS

**Type:** List[str]

List of authentication methods for which a manual update of user details is not allowed.

#### REAUTHENTICATION_ENFORCED_FOR_IDP_STAFF

**Type:** bool

Require staff who sign in only through an identity provider to confirm their identity again before sensitive changes, such as setting another user's password. They have no password or passkey to confirm with, so while this is on those changes are refused for them. While it is off, the changes go through without confirmation and each is logged, so a stolen staff session is enough to make them. Where passkeys are enforced for staff, the changes are refused either way.

#### REQUEST_HEADER_IMPERSONATED_USER_UUID

**Type:** str

The request header, which contains the user UUID of the user to be impersonated.

#### RESPONSE_HEADER_IMPERSONATOR_UUID

**Type:** str

The response header, which contains the UUID of the user who requested the impersonation.

#### SELLER_COUNTRY_CODE

**Type:** Optional[str]

Specifies seller legal or effective country of registration or residence as an ISO 3166-1 alpha-2 country code. It is used for computing VAT charge rate.

#### SERVICE_ACCOUNT_TOKEN_CLIENT_ID

**Type:** str

Client ID to get access token for service account.

#### SERVICE_ACCOUNT_TOKEN_SECRET

**Type:** str

Client secret to get access for service account.

#### SERVICE_ACCOUNT_TOKEN_URL

**Type:** str

Webhook URL for getting token for further service account management.

#### SERVICE_ACCOUNT_URL

**Type:** str

Webhook URL for service account management.

#### SERVICE_ACCOUNT_USE_API

**Type:** bool

Send service account creation and deletion requests to API.

#### SUBNET_BLACKLIST

**Type:** List[str]

IP ranges that Waldur refuses to connect to when it calls a remote Waldur (remote offerings, offering import and sync). Every address a host resolves to is checked; IPv4 addresses embedded in IPv6 (IPv4-mapped, NAT64 64:ff9b::/96, 6to4, Teredo) are checked in their IPv4 form, so a range blocks every encoding of its addresses. Remove a range to let Waldur reach a remote Waldur on that network, e.g. 127.0.0.0/8 and ::1/128 for a remote Waldur on localhost during development. The default covers the standard non-routable ranges only; add your own internal ranges, such as publicly routed cloud host endpoints (Azure's 168.63.129.16), network-specific NAT64 prefixes or internal global IPv6. Behind an egress proxy from the environment (http_proxy, https_proxy), Waldur tunnels to the checked address with CONNECT, so the check holds there too. Plain-http remotes and ports other than 443 also use CONNECT; a proxy that only allows CONNECT to SSL ports (squid's default 'http_access deny CONNECT !SSL_ports') refuses them with 'The proxy refused the tunnel' unless it allows CONNECT to those ports.

#### SUPPORT_PORTAL_URL

**Type:** str

Support portal URL is rendered as a shortcut on dashboard

#### TOKEN_LIFETIME

**Type:** timedelta

Defines for how long user token should remain valid if there was no action from user.

#### TRANSLATION_DOMAIN

**Type:** str

Identifier of translation domain applied to current deployment.

#### TRUSTED_PROXY_COUNT

**Type:** int

How many proxies in front of Waldur add an entry to X-Forwarded-For, such as the ingress, and a load balancer in front of it. The client address is the entry this many places from the right, as for NUM_PROXIES in Django REST framework, and without the header the connection's own address. With fewer entries, or when that entry is not an address, the request has no client address: network restrictions refuse it, the audit trail records none, per-address limits count it under the connection's address, and a warning is logged. It is used everywhere a client address is: organization access subnets, offering subnet concealment, personal access token networks, the sign-in lockout, the limit on failed passwords per address and the addresses recorded in the audit trail. 1 fits an ingress that replaces the header or appends to it; a load balancer in front of the ingress makes it 2. 0 ignores the header. Too high a count lets clients choose their address; too low a count makes every client appear as a proxy.

#### USER_MANAGEMENT_API_TIMEOUT

**Type:** ConstrainedFloatValue

Timeout in seconds, at most 30, for each connect, read, write and pool operation of calls to the service account API, the course account API, the invitation webhook and their token endpoints. It bounds each operation, not the whole call. Some of these calls run inside API requests, so a higher value lets a slow backend hold API workers for longer.

#### USER_MANDATORY_FIELDS

**Type:** List[str]

List of user profile attributes that would be required for filling in HomePort. Note that backend will not be affected. If a mandatory field is missing in profile, a profile edit view will be forced upon user on any HomePort logged in action. Possible values are: description, email, full_name, job_title, organization, phone_number

#### USER_REGISTRATION_HIDDEN_FIELDS

**Type:** List[str]

List of user profile attributes that would be concealed on registration form in HomePort. Possible values are: job_title, registration_method, phone_number

#### USE_ATOMIC_TRANSACTION

**Type:** bool

Wrap action views in atomic transaction.

#### VALIDATE_INVITATION_EMAIL

**Type:** bool

Ensure that invitation and user emails match.

#### WEB_SHELL_ENABLED

**Type:** bool

Let staff open `waldur shell` in the browser, served by the separate `waldur web_shell` process. Takes effect only when DEBUG is on.

#### WEB_SHELL_URL

**Type:** str

Public URL of the page served by `waldur web_shell`, e.g. http://localhost:18090/webshell/.

### WALDUR_HPC plugin

Default value:

```python
WALDUR_HPC = {'ENABLED': False,
 'EXTERNAL_AFFILIATIONS': [],
 'EXTERNAL_CUSTOMER_UUID': '',
 'EXTERNAL_EMAIL_PATTERNS': [],
 'EXTERNAL_LIMITS': {},
 'INTERNAL_AFFILIATIONS': [],
 'INTERNAL_CUSTOMER_UUID': '',
 'INTERNAL_EMAIL_PATTERNS': [],
 'INTERNAL_LIMITS': {},
 'OFFERING_UUID': '',
 'PLAN_UUID': ''}
```

#### ENABLED

**Type:** bool

Enable HPC-specific hooks in Waldur deployment

#### EXTERNAL_AFFILIATIONS

**Type:** List[str]

List of user affiliations (eduPersonScopedAffiliation fields) that define if the user belongs to external organization.

#### EXTERNAL_CUSTOMER_UUID

**Type:** str

UUID of a Waldur organization (aka customer) where new external users would be added

#### EXTERNAL_EMAIL_PATTERNS

**Type:** List[str]

List of user email patterns (as regex) that define if the user belongs to external organization.

#### EXTERNAL_LIMITS

**Type:** Mapping[str, Any]

Overrided default values for SLURM offering to be created for users belonging to external organization.

#### INTERNAL_AFFILIATIONS

**Type:** List[str]

List of user affiliations (eduPersonScopedAffiliation fields) that define if the user belongs to internal organization.

#### INTERNAL_CUSTOMER_UUID

**Type:** str

UUID of a Waldur organization (aka customer) where new internal users would be added

#### INTERNAL_EMAIL_PATTERNS

**Type:** List[str]

List of user email patterns (as regex) that define if the user belongs to internal organization.

#### INTERNAL_LIMITS

**Type:** Mapping[str, Any]

Overrided default values for SLURM offering to be created for users belonging to internal organization.

#### OFFERING_UUID

**Type:** str

UUID of a Waldur SLURM offering, which will be used for creating allocations for users

#### PLAN_UUID

**Type:** str

UUID of a Waldur SLURM offering plan, which will be used for creating allocations for users

### WALDUR_OPENPORTAL plugin

Default value:

```python
WALDUR_OPENPORTAL = {'DEFAULT_LIMITS': {'NODE': 1000}, 'ENABLED': False}
```

#### DEFAULT_LIMITS

**Type:** Mapping[str, int]

Default limits of account that are set when OpenPortal account is provisioned.

#### ENABLED

**Type:** bool

Enable support for OpenPortal plugin in a deployment

### WALDUR_OPENSTACK plugin

Default value:

```python
WALDUR_OPENSTACK = {'ALLOW_CUSTOMER_USERS_OPENSTACK_CONSOLE_ACCESS': True,
 'ALLOW_DIRECT_EXTERNAL_NETWORK_CONNECTION': False,
 'DEFAULT_BLACKLISTED_USERNAMES': ['admin', 'service'],
 'DEFAULT_SECURITY_GROUPS': ({'description': 'Security group for secure shell '
                                             'access',
                              'name': 'ssh',
                              'rules': ({'cidr': '0.0.0.0/0',
                                         'ethertype': 'IPv4',
                                         'from_port': 22,
                                         'protocol': 'tcp',
                                         'to_port': 22},
                                        {'cidr': '::/0',
                                         'ethertype': 'IPv6',
                                         'from_port': 22,
                                         'protocol': 'tcp',
                                         'to_port': 22})},
                             {'description': 'Security group for ping',
                              'name': 'ping',
                              'rules': ({'cidr': '0.0.0.0/0',
                                         'ethertype': 'IPv4',
                                         'icmp_code': -1,
                                         'icmp_type': -1,
                                         'protocol': 'icmp'},
                                        {'cidr': '::/0',
                                         'ethertype': 'IPv6',
                                         'from_port': -1,
                                         'protocol': '58',
                                         'to_port': -1})},
                             {'description': 'Security group for remote '
                                             'desktop access',
                              'name': 'rdp',
                              'rules': ({'cidr': '0.0.0.0/0',
                                         'ethertype': 'IPv4',
                                         'from_port': 3389,
                                         'protocol': 'tcp',
                                         'to_port': 3389},
                                        {'cidr': '::/0',
                                         'ethertype': 'IPv6',
                                         'from_port': 3389,
                                         'protocol': 'tcp',
                                         'to_port': 3389})},
                             {'description': 'Security group for http and '
                                             'https access',
                              'name': 'web',
                              'rules': ({'cidr': '0.0.0.0/0',
                                         'ethertype': 'IPv4',
                                         'from_port': 80,
                                         'protocol': 'tcp',
                                         'to_port': 80},
                                        {'cidr': '::/0',
                                         'ethertype': 'IPv6',
                                         'from_port': 80,
                                         'protocol': 'tcp',
                                         'to_port': 80},
                                        {'cidr': '0.0.0.0/0',
                                         'ethertype': 'IPv4',
                                         'from_port': 443,
                                         'protocol': 'tcp',
                                         'to_port': 443},
                                        {'cidr': '::/0',
                                         'ethertype': 'IPv6',
                                         'from_port': 443,
                                         'protocol': 'tcp',
                                         'to_port': 443})}),
 'MAX_CONCURRENT_PROVISION': {'OpenStack.Instance': 4,
                              'OpenStack.Snapshot': 4,
                              'OpenStack.Volume': 4},
 'REQUIRE_AVAILABILITY_ZONE': False,
 'SUBNET': {'ALLOCATION_POOL_END': '{first_octet}.{second_octet}.{third_octet}.200',
            'ALLOCATION_POOL_START': '{first_octet}.{second_octet}.{third_octet}.10'},
 'TENANT_CREDENTIALS_VISIBLE': False}
```

#### ALLOW_CUSTOMER_USERS_OPENSTACK_CONSOLE_ACCESS

**Type:** bool

If true, customer users would be offered actions for accessing OpenStack console

#### ALLOW_DIRECT_EXTERNAL_NETWORK_CONNECTION

**Type:** bool

If true, allow connecting of instances directly to external networks

#### DEFAULT_BLACKLISTED_USERNAMES

**Type:** List[str]

Usernames that cannot be created by Waldur in OpenStack

#### DEFAULT_SECURITY_GROUPS

**Type:** `Tuple[dict[str, str | tuple[dict[str, str | int], ...]], ...]`

Default security groups and rules created in each of the provisioned OpenStack tenants. Rules with the IPv6 ethertype are created only in tenants with IPv6: an IPv6 subnet of their own, or an IPv6 subnet on the external network they use.

#### MAX_CONCURRENT_PROVISION

**Type:** Mapping[str, int]

Maximum parallel executions of provisioning operations for OpenStack resources

#### REQUIRE_AVAILABILITY_ZONE

**Type:** bool

If true, specification of availability zone during provisioning will become mandatory

#### SUBNET

**Type:** Mapping[str, str]

Default allocation pool for auto-created internal network

#### TENANT_CREDENTIALS_VISIBLE

**Type:** bool

If true, generated credentials of a tenant are exposed to project users

### WALDUR_PID plugin

Default value:

```python
WALDUR_PID = {'DATACITE': {'API_URL': 'https://example.com',
              'COLLECTION_DOI': '',
              'PASSWORD': '',
              'PREFIX': '',
              'PUBLISHER': 'Waldur',
              'REPOSITORY_ID': ''}}
```

#### DATACITE

**Type:** Mapping[str, str]

Settings for integration of Waldur with Datacite PID service. Collection DOI is used to aggregate generated DOIs.

### WALDUR_SLURM plugin

Default value:

```python
WALDUR_SLURM = {'ALLOCATION_PREFIX': 'waldur_allocation_',
 'CUSTOMER_PREFIX': 'waldur_customer_',
 'DEFAULT_LIMITS': {'CPU': 16000, 'GPU': 400, 'RAM': 102400000},
 'ENABLED': False,
 'PROJECT_PREFIX': 'waldur_project_'}
```

#### ALLOCATION_PREFIX

**Type:** str

Prefix for SLURM account name corresponding to Waldur allocation

#### CUSTOMER_PREFIX

**Type:** str

Prefix for SLURM account name corresponding to Waldur organization.

#### DEFAULT_LIMITS

**Type:** Mapping[str, int]

Default limits of account that are set when SLURM account is provisioned.

#### ENABLED

**Type:** bool

Enable support for SLURM plugin in a deployment

#### PROJECT_PREFIX

**Type:** str

Prefix for SLURM account name corresponding to Waldur project.

### WALDUR_USER_ACTIONS plugin

Default value:

```python
WALDUR_USER_ACTIONS = {'CLEANUP_EXECUTION_HISTORY_DAYS': 90,
 'DEFAULT_SILENCE_DURATION_DAYS': 7,
 'ENABLED': False,
 'HIGH_URGENCY_NOTIFICATION_THRESHOLD': 1,
 'MAX_ACTIONS_PER_USER': 100,
 'NOTIFICATION_ENABLED': False}
```

#### CLEANUP_EXECUTION_HISTORY_DAYS

**Type:** int

Number of days to keep action execution history.

#### DEFAULT_SILENCE_DURATION_DAYS

**Type:** int

Default number of days to silence actions when no duration is specified.

#### ENABLED

**Type:** bool

Enable the user actions notification system.

#### HIGH_URGENCY_NOTIFICATION_THRESHOLD

**Type:** int

Number of high urgency actions that trigger immediate notification.

#### MAX_ACTIONS_PER_USER

**Type:** int

Maximum number of actions to store per user.

#### NOTIFICATION_ENABLED

**Type:** bool

Enable daily digest notifications for user actions.

### Other variables

#### DEFAULT_FROM_EMAIL

**Type:** str, **default value:** webmaster@localhost

Default email address to use for automated correspondence from Waldur.

#### DEFAULT_REPLY_TO_EMAIL

**Type:** str

Default email address to use for email replies.

#### EMAIL_HOOK_FROM_EMAIL

**Type:** str

Alternative email address to use for email hooks.

#### IMPORT_EXPORT_USE_TRANSACTIONS

**Type:** bool, **default value:** True

Controls if resource importing should use database transactions. Using transactions makes imports safer as a failure during import won't import only part of the data set.

#### IPSTACK_ACCESS_KEY

**Type:** Optional[str]

Unique authentication key used to gain access to the ipstack API.

#### LANGUAGES

**Type:** List[tuple[str, str]], **default value:** [('en', 'English'), ('et', 'Eesti')]

The list is a list of two-tuples in the format (language code, language name) – for example, ('ja', 'Japanese').

#### LANGUAGE_CODE

**Type:** str, **default value:** en

Represents the name of a default language.

#### VERIFY_WEBHOOK_REQUESTS

**Type:** bool, **default value:** True

Verify the TLS certificate of webhook destinations, including event consumer webhooks. Certificates are checked against the public CAs, or against the bundle in REQUESTS_CA_BUNDLE, which is how a private CA is added. Turned off, no webhook is verified.

## Dynamic options

### Branding

#### SITE_NAME

**Type:** str

**Default value:** Waldur

Human-friendly name of the Waldur deployment.

#### SHORT_PAGE_TITLE

**Type:** str

**Default value:** Waldur

It is used as prefix for page title.

#### FULL_PAGE_TITLE

**Type:** str

**Default value:** `Waldur | Cloud Service Management`

It is used as default page title if it's not specified explicitly.

#### SITE_DESCRIPTION

**Type:** str

**Default value:** Your single pane of control for managing projects, teams and resources in a self-service manner.

Description of the Waldur deployment.

#### HOMEPORT_URL

**Type:** str

**Default value:** <https://example.com/>

It is used for rendering callback URL in HomePort

#### RANCHER_USERNAME_INPUT_LABEL

**Type:** str

**Default value:** Username

Label for the username field in Rancher external user resource access management.

#### DISCLAIMER_AREA_TEXT

**Type:** text_field

Text content rendered in the disclaimer area below the footer.

### Marketplace Branding

#### SITE_ADDRESS

**Type:** str

It is used in marketplace order header.

#### SITE_EMAIL

**Type:** str

It is used in marketplace order header and UI footer.

#### SITE_PHONE

**Type:** str

It is used in marketplace order header and UI footer.

#### CURRENCY_NAME

**Type:** str

**Default value:** EUR

It is used in marketplace order details and invoices for currency formatting.

#### MARKETPLACE_LANDING_PAGE

**Type:** str

**Default value:** Marketplace

Marketplace landing page title.

#### MARKETPLACE_LAYOUT_MODE

**Type:** choice_field

**Default value:** classic

Default marketplace layout mode.

#### MARKETPLACE_CARD_STYLE

**Type:** choice_field

**Default value:** detailed

Default marketplace offering card style.

#### COUNTRIES

**Type:** country_list_field

**Default value:** ['AL', 'AT', 'BA', 'BE', 'BG', 'CH', 'CY', 'CZ', 'DE', 'DK', 'EE', 'ES', 'EU', 'FI', 'FR', 'GB', 'GE', 'GR', 'HR', 'HU', 'IE', 'IS', 'IT', 'LT', 'LU', 'LV', 'MC', 'MK', 'MT', 'NL', 'NO', 'PL', 'PT', 'RO', 'RS', 'SE', 'SI', 'SK', 'UA']

It is used in organization creation dialog in order to limit country choices to predefined set.

### Marketplace visibility & access

#### ANONYMOUS_USER_CAN_VIEW_OFFERINGS

**Type:** bool

**Default value:** True

Allow anonymous users to see shared offerings in active, paused and archived states

#### ANONYMOUS_USER_CAN_VIEW_PLANS

**Type:** bool

**Default value:** True

Allow anonymous users to see plans

#### RESTRICTED_OFFERING_VISIBILITY_MODE

**Type:** choice_field

**Default value:** show_all

Controls offering visibility for regular users. 'show_all': Show all shared offerings (current behavior). 'show_restricted_disabled': Show all but mark inaccessible as disabled. 'hide_inaccessible': Hide offerings user cannot access. 'require_membership': Hide all unless user belongs to an organization/project.

#### SERVICE_ACCESS_MODE

**Type:** choice_field

**Default value:** both

How users reach services. 'calls': only through calls for proposals, no marketplace navigation. 'marketplace': the marketplace is the single entry point; calls are reached through an offering and proposals are tracked in the user profile. 'both': marketplace and calls are browsable independently. Navigation only — the API serves the same data in every mode.

#### SHOW_OFFERING_COVER_IMAGE

**Type:** bool

Show offering cover image as a banner above the name on the offering page.

#### ENFORCE_USER_CONSENT_FOR_OFFERINGS

**Type:** bool

If True, users must have active consent to access offerings that have active Terms of Service.

#### ENFORCE_OFFERING_USER_PROFILE_COMPLETENESS

**Type:** bool

If True, service providers only see offering users whose profiles have all exposed attributes filled (per OfferingUserAttributeConfig).

#### OFFERING_USER_STUCK_AFTER_HOURS

**Type:** <class 'int'>

**Default value:** 24

Hours after which service providers are warned about an offering user that is still waiting to be created, validated or deleted, and about a site agent resource that has not been synced.

#### ALLOW_SERVICE_PROVIDER_OFFERING_MANAGEMENT

**Type:** bool

If true, service provider owners and managers can manage offering lifecycle (activate, pause, unpause, archive, draft, delete) without staff approval.

### Marketplace notifications

#### NOTIFY_STAFF_ABOUT_APPROVALS

**Type:** bool

If true, users with staff role are notified when request for order approval is generated

#### NOTIFY_ABOUT_RESOURCE_CHANGE

**Type:** bool

**Default value:** True

If true, notify users about resource changes from Marketplace perspective. Can generate duplicate events if plugins also log

#### DISABLE_SENDING_NOTIFICATIONS_ABOUT_RESOURCE_UPDATE

**Type:** bool

**Default value:** True

Disable only resource update events.

#### ENABLE_STALE_RESOURCE_NOTIFICATIONS

**Type:** bool

Enable reminders to owners about resources of shared offerings that have not generated any cost for the last 3 months.

#### SEND_INVOICES_ON_FINALIZATION

**Type:** bool

Email each invoice to the organization's invoice recipients once it is finalized at month end. Invoices with a zero total are not sent; a failed send is retried hourly for a week after finalization.

#### RESOURCE_ENDING_EMAIL_REMINDERS

**Type:** list_field

**Default value:** [7, 1]

Days before a resource's end date on which its project users are emailed that it is ending, for offerings without their own resource_expiration_reminders. An offering's own schedule wins over this setting; when both are empty or invalid, the email goes out 7 days and 1 day before the end. Whole days from 1 to 3650, at most 10 of them. The dashboard does not follow this setting: it uses USER_ACTIONS_DEFAULT_EXPIRATION_REMINDERS.

### Offerings & orders

#### THUMBNAIL_SIZE

**Type:** str

**Default value:** 120x120

Size of the thumbnail to generate when screenshot is uploaded for an offering.

#### ENABLE_MARKDOWN_IMAGE_UPLOAD

**Type:** bool

Allow uploading images for embedding in offering markdown descriptions.

#### MARKDOWN_IMAGE_MAX_SIZE_MB

**Type:** int

**Default value:** 5

Maximum size in megabytes for a markdown image upload.

#### DISABLED_OFFERING_TYPES

**Type:** multiple_choice_field

List of offering types disabled for creation and selection.

#### ENABLE_ORDER_START_DATE

**Type:** bool

Allow setting start date to control when resource creation order is processed.

### Marketplace development

#### ENABLE_MOCK_SERVICE_ACCOUNT_BACKEND

**Type:** bool

Enable mock returns for the service account service

#### ENABLE_MOCK_COURSE_ACCOUNT_BACKEND

**Type:** bool

Enable mock returns for the course account service

### Project

#### PROJECT_END_DATE_MANDATORY

**Type:** bool

If true, project end date field becomes mandatory when creating or updating projects.

#### AFFILIATION_REQUIRED_AT_PROJECT_CREATION

**Type:** bool

If true, the affiliation field is required when creating or updating projects.

#### PROJECT_NAME_REGEX

**Type:** str

Regular expression that a project name must fully match when creating or renaming a project. The whole name has to match the pattern. Leave empty to disable the check. Examples: '^.{1,32}$' limits the name to at most 32 characters; '^[A-Za-z0-9 _-]{1,32}$' also restricts it to letters, digits, spaces, underscores and hyphens; '^[A-Za-z].{0,31}$' additionally requires it to start with a letter.

#### PROJECT_NAME_REGEX_ERROR_MESSAGE

**Type:** str

Custom validation error shown when a project name does not match PROJECT_NAME_REGEX. Leave empty to use the default message.

#### OPENPORTAL_MEMBERSHIP_SYNC_MODE

**Type:** choice_field

**Default value:** invitation

How to add a user to a project when an OpenPortal award lists them as a member. 'invitation': create a pending invitation, so the user accepts, agrees to the terms and is provisioned locally before gaining access. 'direct': create the account if it does not exist and grant the role immediately. A pending invitation is reported back to the allocating portal as a member either way, so the award reaches a consistent state without waiting for the user to act.

### Telemetry

#### TELEMETRY_URL

**Type:** str

**Default value:** <https://telemetry.waldur.com/>

URL for sending telemetry data.

#### TELEMETRY_VERSION

**Type:** int

**Default value:** 1

Telemetry service version.

#### TELEMETRY_DEPLOYMENT_ID

**Type:** str

Random identifier sent with telemetry so reports from one deployment can be grouped. Generated on the first report; clear it to rotate.

#### CHECK_FOR_UPDATES

**Type:** bool

**Default value:** True

If true, the version endpoint queries GitHub for the latest released Waldur version. Disable in deployments without outbound internet access to avoid failed requests to api.github.com.

#### VERSION_UPDATE_NOTIFICATION_EMAILS

**Type:** str

Receive email update notifications: comma-separated list of email addresses that are emailed once for every new Waldur release this deployment can be upgraded to. Leave empty to send none. An address added later also receives the current release.

### Custom Scripts

#### SCRIPT_RUN_MODE

**Type:** choice_field

**Default value:** docker

Type of jobs deployment. Valid values: "docker" for simple docker deployment, "k8s" for Kubernetes-based one

#### DOCKER_CLIENT

**Type:** dict_field

**Default value:** {'base_url': 'unix:///var/run/docker.sock'}

Options for docker client. See also: <https://docker-py.readthedocs.io/en/stable/client.html#docker.client.DockerClient>

#### DOCKER_RUN_OPTIONS

**Type:** dict_field

**Default value:** {'mem_limit': '512m'}

Options for the script containers, passed to docker-py's containers.create: <https://docker-py.readthedocs.io/en/stable/containers.html#docker.models.containers.ContainerCollection.create>. remove, detach, stdout, stderr, stream and auto_remove are ignored. read_only is not supported: the script is copied into the container before it starts.

#### DOCKER_SCRIPT_DIR

**Type:** str

Not used: scripts are copied into their container. Kept so that existing configuration stays valid.

#### DOCKER_REMOVE_CONTAINER

**Type:** bool

**Default value:** True

Remove Docker container after script execution

#### DOCKER_IMAGES

**Type:** dict_field

**Default value:** {'python': {'image': 'python:3.12-alpine', 'command': 'python'}, 'shell': {'image': 'alpine:3', 'command': 'sh'}, 'ansible': {'image': 'alpine/ansible:2.18.6', 'command': 'ansible-playbook'}}

Key is command to execute script, value is a dictionary of image name and command.

#### DOCKER_VOLUME_NAME

**Type:** str

**Default value:** waldur-docker-compose_waldur_script_launchzone

Not used: scripts are copied into their container rather than shared through a volume. Kept so that existing configuration stays valid.

#### K8S_NAMESPACE

**Type:** str

**Default value:** default

Kubernetes namespace where jobs will be executed

#### K8S_CONFIG_PATH

**Type:** str

**Default value:** ~/.kube/config

Path to Kubernetes configuration file

#### K8S_JOB_TIMEOUT

**Type:** int

**Default value:** 1800

Timeout for execution of one Kubernetes job in seconds

#### K8S_JOB_EPHEMERAL_STORAGE_LIMIT

**Type:** str

**Default value:** 1Gi

Local disk a script Job may use: its writable layer, logs and scratch files, as a Kubernetes quantity such as 1Gi. The kubelet evicts a pod that exceeds it, and the order fails. Empty means no limit.

#### SCRIPT_PULL_MIN_INTERVAL

**Type:** int

**Default value:** 300

Seconds a user must wait after requesting a pull of a script offering's resource before requesting another one. 0 turns the limit off.

### Notifications

#### COMMON_FOOTER_TEXT

**Type:** text_field

Common footer in txt format for all emails.

#### COMMON_FOOTER_HTML

**Type:** html_field

Common footer in html format for all emails.

#### MAINTENANCE_ANNOUNCEMENT_NOTIFY_BEFORE_MINUTES

**Type:** int

**Default value:** 60

How many minutes before scheduled maintenance users should be notified.

#### MAINTENANCE_ANNOUNCEMENT_TRAILING_BUFFER_MINUTES

**Type:** int

**Default value:** 60

Minutes the announcement banner stays visible after maintenance completes

#### MAINTENANCE_ANNOUNCEMENT_NOTIFY_SYSTEM

**Type:** multiple_choice_field

**Default value:** ['AdminAnnouncement']

How maintenance notifications are delivered.

#### NOTIFICATIONS_MATCH_BY_ADDRESS

**Type:** bool

Show each user, in their list of notifications, the mail sent to their address before it was recorded against their account: only mail sent since they took the address, while no other account has it, and never sensitive mail or mail that carried a secret. Mail sent to a wrong address can then be read by whoever holds that address. It trusts the addresses accounts hold, including those set by identity providers or staff without proof that the user owns the mailbox: turn it on only where every source of addresses verifies them. Turning it off deletes what users have marked as read of that mail.

### Links

#### DOCS_URL

**Type:** url_field

Renders link to docs in header

#### HERO_LINK_LABEL

**Type:** str

Label for link in hero section of HomePort landing page. It can be lead to support site or blog post.

#### HERO_LINK_URL

**Type:** url_field

Link URL in hero section of HomePort landing page.

#### SUPPORT_PORTAL_URL

**Type:** url_field

Link URL to support portal. Rendered as a shortcut on dashboard

### Theme

#### SIDEBAR_STYLE

**Type:** choice_field

**Default value:** dark

Style of sidebar.

#### FONT_FAMILY

**Type:** choice_field

**Default value:** Inter

Font family used in the UI.

#### BRAND_COLOR

**Type:** color_field

**Default value:** #307300

Brand color is used for button background.

#### DISABLE_DARK_THEME

**Type:** bool

Toggler to disable dark theme.

### About us page

#### ABOUT_US_PAGE_ENABLED

**Type:** bool

Show the About us page and its link in the footer.

#### ABOUT_US_PAGE_CONTENT

**Type:** markdown_field

Markdown content of the About us page.

### Login page

#### LOGIN_PAGE_LAYOUT

**Type:** choice_field

**Default value:** split-screen

Login page layout style.

#### LOGIN_PAGE_VIDEO_URL

**Type:** url_field

Video URL for the video-background login page layout. Supports MP4 format. Leave empty to use default sample video.

#### LOGIN_PAGE_STATS

**Type:** json_list_field

Stats displayed in the Stats login page layout. List of objects with 'value' and 'label' keys, e.g., [{'value': '10K+', 'label': 'Active Users'}, {'value': '99.9%', 'label': 'Uptime'}].

#### LOGIN_PAGE_CAROUSEL_SLIDES

**Type:** json_list_field

Carousel slides displayed in the Carousel login page layout. List of objects with 'title' and 'subtitle' keys, e.g., [{'title': 'Welcome', 'subtitle': 'Get started with our platform'}].

#### LOGIN_PAGE_NEWS

**Type:** json_list_field

News items displayed in the News login page layout. List of objects with 'date', 'title', 'description', and 'tag' keys. Supported tags: Feature, Update, Security, Announcement, Maintenance. Example: [{'date': 'Jan 2025', 'title': 'New Feature', 'description': 'Description here', 'tag': 'Feature'}].

### Images

#### SIDEBAR_LOGO

**Type:** image_field

The image rendered at the top of sidebar menu in HomePort.

#### SIDEBAR_LOGO_MOBILE

**Type:** image_field

The image rendered at the top of mobile sidebar menu in HomePort.

#### SIDEBAR_LOGO_DARK

**Type:** image_field

The image rendered at the top of sidebar menu in dark mode.

#### POWERED_BY_LOGO

**Type:** image_field

The image rendered at the bottom of login menu in HomePort.

#### HERO_IMAGE

**Type:** image_field

The image rendered at hero section of HomePort landing page.

#### MARKETPLACE_HERO_IMAGE

**Type:** image_field

The image rendered at hero section of Marketplace landing page. Please, use a wide image (min. 1920×600px) with no text or logos. Keep the center area clean, and choose a darker image for dark mode or a brighter image for light mode.

#### CALL_MANAGEMENT_HERO_IMAGE

**Type:** image_field

The image rendered at hero section of Call Management landing page. Please, use a wide image (min. 1920×600px) with no text or logos. Keep the center area clean, and choose a darker image for dark mode or a brighter image for light mode.

#### LOGIN_LOGO

**Type:** image_field

A custom .png image file for login page

#### LOGIN_LOGO_DARK

**Type:** image_field

The login page logo in dark mode. Falls back to LOGIN_LOGO when not set; language-specific logos apply to the light logo only.

#### LOGIN_LOGO_MULTILINGUAL

**Type:** multilingual_image_field

Language-specific login logos. Dict mapping language codes to image paths, e.g., {'de': 'path/to/german_logo.png'}. Falls back to LOGIN_LOGO if requested language not found.

#### FAVICON

**Type:** image_field

A custom favicon .png image file

#### OFFERING_LOGO_PLACEHOLDER

**Type:** image_field

Default logo for offering

#### KEYCLOAK_ICON

**Type:** image_field

A custom PNG icon for Keycloak login button

#### DISCLAIMER_AREA_LOGO

**Type:** image_field

The logo image rendered in the disclaimer area below the footer.

### Service desk integration settings

#### WALDUR_SUPPORT_ENABLED

**Type:** bool

**Default value:** True

Toggler for support plugin.

#### WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE

**Type:** choice_field

**Default value:** basic

Type of support backend. Possible values: basic, atlassian, zammad, smax.

#### WALDUR_SUPPORT_DISPLAY_REQUEST_TYPE

**Type:** bool

**Default value:** True

Toggler for request type displaying

#### WALDUR_SUPPORT_ISSUE_KEY_PREFIX

**Type:** issue_key_prefix_field

**Default value:** WLD

Prefix of ticket keys created by the built-in service desk, e.g. WLD in WLD-A1B2C3D4. Three to five capital latin letters. Keys of existing tickets are not rewritten.

#### WALDUR_SUPPORT_PROVIDER_ROUTING_ENABLED

**Type:** bool

Enable automatic routing of tickets to provider helpdesks.

#### WALDUR_SUPPORT_AUTO_ASSIGN

**Type:** bool

Enable automatic assignment of tickets to support users.

#### WALDUR_SUPPORT_AUTO_ASSIGN_STRATEGY

**Type:** str

**Default value:** least_loaded

Strategy for auto-assignment. Possible values: least_loaded, round_robin.

#### WALDUR_SUPPORT_SLA_ENABLED

**Type:** bool

Enable SLA deadline tracking for the basic support backend.

#### WALDUR_SUPPORT_SLA_RESPONSE_HOURS

**Type:** <class 'int'>

**Default value:** 4

SLA deadline for first response in hours.

#### WALDUR_SUPPORT_SLA_RESOLUTION_HOURS

**Type:** <class 'int'>

**Default value:** 24

SLA deadline for issue resolution in hours.

### Atlassian settings

#### ATLASSIAN_API_URL

**Type:** url_field

**Default value:** <https://example.com/>

Atlassian API server URL

#### ATLASSIAN_USERNAME

**Type:** str

**Default value:** USERNAME

Username for access user

#### ATLASSIAN_PASSWORD

**Type:** secret_field

**Default value:** PASSWORD

Password for access user

#### ATLASSIAN_EMAIL

**Type:** email_field

Email for access user

#### ATLASSIAN_TOKEN

**Type:** secret_field

Token for access user

#### ATLASSIAN_PERSONAL_ACCESS_TOKEN

**Type:** secret_field

Personal Access Token for user

#### ATLASSIAN_OAUTH2_CLIENT_ID

**Type:** secret_field

OAuth 2.0 Client ID

#### ATLASSIAN_OAUTH2_CLIENT_SECRET

**Type:** secret_field

OAuth 2.0 Client Secret. With the client ID set, Waldur obtains and renews access tokens itself (client credentials grant).

#### ATLASSIAN_OAUTH2_ACCESS_TOKEN

**Type:** secret_field

OAuth 2.0 Access Token

#### ATLASSIAN_OAUTH2_TOKEN_TYPE

**Type:** str

**Default value:** Bearer

OAuth 2.0 Token Type

#### ATLASSIAN_PROJECT_ID

**Type:** str

Service desk ID or key

#### ATLASSIAN_DEFAULT_OFFERING_ISSUE_TYPE

**Type:** str

**Default value:** Service Request

Issue type used for request-based item processing.

#### ATLASSIAN_EXCLUDED_ATTACHMENT_TYPES

**Type:** str

Comma-separated list of file extensions not allowed for attachment.

#### ATLASSIAN_AFFECTED_RESOURCE_FIELD

**Type:** str

Affected resource field name

#### ATLASSIAN_DESCRIPTION_TEMPLATE

**Type:** str

Template for issue description

#### ATLASSIAN_SUMMARY_TEMPLATE

**Type:** str

Template for issue summary

#### ATLASSIAN_IMPACT_FIELD

**Type:** str

**Default value:** Impact

Impact field name

#### ATLASSIAN_ORGANISATION_FIELD

**Type:** str

Organization field name

#### ATLASSIAN_RESOLUTION_SLA_FIELD

**Type:** str

Resolution SLA field name

#### ATLASSIAN_PROJECT_FIELD

**Type:** str

Project field name

#### ATLASSIAN_REPORTER_FIELD

**Type:** str

**Default value:** Original Reporter

Reporter field name

#### ATLASSIAN_CALLER_FIELD

**Type:** str

**Default value:** Caller

Caller field name

#### ATLASSIAN_SLA_FIELD

**Type:** str

**Default value:** Time to first response

SLA field name

#### ATLASSIAN_LINKED_ISSUE_TYPE

**Type:** str

**Default value:** Relates

Type of linked issue field name

#### ATLASSIAN_SATISFACTION_FIELD

**Type:** str

**Default value:** Customer satisfaction

Customer satisfaction field name

#### ATLASSIAN_REQUEST_FEEDBACK_FIELD

**Type:** str

**Default value:** Request feedback

Request feedback field name

#### ATLASSIAN_TEMPLATE_FIELD

**Type:** str

Template field name

#### ATLASSIAN_WALDUR_BACKEND_ID_FIELD

**Type:** str

**Default value:** customfield_10200

Waldur backend ID custom field ID (fallback when field lookup by name fails)

#### ATLASSIAN_CUSTOM_ISSUE_FIELD_MAPPING_ENABLED

**Type:** bool

**Default value:** True

Should extra issue field mappings be applied

#### ATLASSIAN_SHARED_USERNAME

**Type:** bool

Is Service Desk username the same as in Waldur

#### ATLASSIAN_VERIFY_SSL

**Type:** bool

**Default value:** True

Toggler for SSL verification

#### ATLASSIAN_USE_OLD_API

**Type:** bool

Toggler for legacy API usage.

#### ATLASSIAN_MAP_WALDUR_USERS_TO_SERVICEDESK_AGENTS

**Type:** bool

Toggler for mapping between waldur user and service desk agents.

#### JIRA_WEBHOOK_SHARED_SECRET

**Type:** secret_field

Shared secret expected in the X-Webhook-Secret header of inbound JIRA webhook deliveries. If empty, authentication is not enforced and the receiver accepts unauthenticated requests (legacy behavior). Configure your JIRA automation/webhook to send the same value to enable authentication.

### Zammad settings

#### ZAMMAD_API_URL

**Type:** url_field

Zammad API server URL. For example <https://localhost:8080/>

#### ZAMMAD_TOKEN

**Type:** secret_field

Authorization token.

#### ZAMMAD_GROUP

**Type:** str

The name of the group to which the ticket will be added. If not specified, the first group will be used.

#### ZAMMAD_ARTICLE_TYPE

**Type:** choice_field

**Default value:** email

Type of a comment.

#### ZAMMAD_COMMENT_MARKER

**Type:** str

**Default value:** Created by Waldur

Marker for comment. Used for separating comments made via Waldur from natively added comments.

#### ZAMMAD_COMMENT_PREFIX

**Type:** str

**Default value:** User: {name}

Comment prefix with user info.

#### ZAMMAD_COMMENT_COOLDOWN_DURATION

**Type:** int

**Default value:** 5

Time in minutes. Time in minutes while comment deletion is available <https://github.com/zammad/zammad/issues/2687/>, <https://github.com/zammad/zammad/issues/3086/>

#### ZAMMAD_WEBHOOK_SHARED_SECRET

**Type:** secret_field

Shared secret expected in the X-Webhook-Secret header of inbound Zammad webhook deliveries. If empty, authentication is not enforced and the receiver accepts unauthenticated requests (legacy behavior).

### SMAX settings

#### SMAX_API_URL

**Type:** url_field

SMAX API server URL. For example <https://localhost:8080/>

#### SMAX_TENANT_ID

**Type:** str

User tenant ID.

#### SMAX_LOGIN

**Type:** str

Authorization login.

#### SMAX_PASSWORD

**Type:** secret_field

Authorization password.

#### SMAX_ORGANISATION_FIELD

**Type:** str

Organization field name.

#### SMAX_PROJECT_FIELD

**Type:** str

Project field name.

#### SMAX_AFFECTED_RESOURCE_FIELD

**Type:** str

Resource field name.

#### SMAX_REQUESTS_OFFERING

**Type:** str

Requests offering code for all issues.

#### SMAX_SECONDS_TO_WAIT

**Type:** int

**Default value:** 1

Duration in seconds of delay between pull user attempts.

#### SMAX_TIMES_TO_PULL

**Type:** int

**Default value:** 10

The maximum number of attempts to pull user from backend.

#### SMAX_CREATION_SOURCE_NAME

**Type:** str

Creation source name.

#### SMAX_VERIFY_SSL

**Type:** bool

**Default value:** True

Toggler for SSL verification

#### SMAX_CERTIFICATE

**Type:** text_field

Custom CA certificate (PEM format) used to verify the TLS connection to the SMAX server. When set, it overrides the default CA bundle. Ignored if SSL verification is disabled.

#### SMAX_WEBHOOK_SHARED_SECRET

**Type:** secret_field

Shared secret expected in the X-Webhook-Secret header of inbound SMAX webhook deliveries. If empty, authentication is not enforced and the receiver accepts unauthenticated requests (legacy behavior).

### Proposal settings

#### PROPOSAL_REVIEW_DURATION

**Type:** int

**Default value:** 7

Review duration in days.

#### PROPOSAL_DASHBOARD_REVIEWS_DUE_WITHIN_DAYS

**Type:** int

**Default value:** 7

How many days ahead a deadline counts as due soon: for reviews on the call manager dashboard, where past-due reviews are always included, and for the tasks in My tasks, where past-due tasks count as overdue instead.

#### DEFAULT_PROPOSAL_REQUIRED_FIELDS

**Type:** multiple_choice_field

**Default value:** ['project_summary']

Project details fields a new call requires by default. Applied when the call is created; changing this never alters an existing call.

#### DEFAULT_PROPOSAL_HIDDEN_FIELDS

**Type:** multiple_choice_field

Project details fields a new call does not ask for at all. Applied when the call is created; changing this never alters an existing call. Contact emails are not asked for unless listed as required.

#### REVIEWER_PROFILES_ENABLED

**Type:** bool

**Default value:** True

Let users create and publish reviewer profiles, and let call managers discover reviewers from published profiles. When off, existing profiles are kept but no new one is created or published.

#### REVIEWER_PUBLICATION_REQUIRES_APPROVAL

**Type:** bool

Require staff approval before a reviewer profile is published and becomes discoverable by call managers. Profiles already published stay published; requests left pending when this is turned off can still be resolved.

#### COI_DETECTION_ENABLED

**Type:** bool

**Default value:** True

Allow call managers to run automated conflict of interest detection.

#### COI_DISCLOSURE_REQUIRED

**Type:** bool

Require reviewers to file a certified, current conflict of interest disclosure for a call before taking on any of its reviews.

#### AUTOMATED_MATCHING_ENABLED

**Type:** bool

**Default value:** True

Allow automated reviewer matching: reviewer suggestions, affinity scores and generated assignments.

#### COI_COAUTHORSHIP_LOOKBACK_YEARS

**Type:** int

**Default value:** 5

Default number of years to look back for co-authorship COI detection.

#### COI_COAUTHORSHIP_THRESHOLD_PAPERS

**Type:** int

**Default value:** 2

Default number of co-authored papers to trigger a COI.

#### COI_INSTITUTIONAL_LOOKBACK_YEARS

**Type:** int

**Default value:** 3

Default number of years after leaving institution before COI expires.

### ORCID integration settings

#### ORCID_CLIENT_ID

**Type:** str

ORCID OAuth2 Client ID for reviewer profile integration.

#### ORCID_CLIENT_SECRET

**Type:** secret_field

ORCID OAuth2 Client Secret.

#### ORCID_REDIRECT_URI

**Type:** url_field

ORCID OAuth2 Redirect URI. Must be {HOMEPORT_URL}/orcid-callback/, the portal page that completes the connection; register the same URI with ORCID.

#### ORCID_API_URL

**Type:** url_field

**Default value:** <https://pub.orcid.org/v3.0>

ORCID API Base URL. Use https://pub.sandbox.orcid.org/v3.0 for testing.

#### ORCID_AUTH_URL

**Type:** url_field

**Default value:** <https://orcid.org/oauth>

ORCID OAuth Authorization URL. Use https://sandbox.orcid.org/oauth for testing.

#### ORCID_SANDBOX_MODE

**Type:** bool

Use ORCID sandbox environment for testing. When enabled, uses sandbox URLs automatically.

### Publication API settings

#### SEMANTIC_SCHOLAR_API_KEY

**Type:** secret_field

Semantic Scholar API Key for publication imports. Optional but recommended for higher rate limits.

#### CROSSREF_MAILTO

**Type:** email_field

Email address for Crossref API polite pool. Provides higher rate limits.

### S3 bucket browser

#### S3_BROWSER_ALLOWED_ENDPOINTS

**Type:** str

Hosts the S3 bucket browser may contact, one per line or comma separated, each optionally with :port. The endpoint comes from what a provider's site agent publishes, so nothing is contacted unless listed.

#### S3_BROWSER_VERIFY_TLS

**Type:** bool

**Default value:** True

Verify the TLS certificate of S3 gateways the bucket browser contacts.

#### S3_BROWSER_MAX_UPLOAD_SIZE_MB

**Type:** int

**Default value:** 50

Largest file the S3 bucket browser uploads through Waldur, in MB. Larger files are left to S3 clients, whose instructions the browser shows.

### Table settings

#### USER_TABLE_COLUMNS

**Type:** str

Comma-separated list of columns for users table.

### Localization

#### LANGUAGE_CHOICES

**Type:** str

**Default value:** en,et,lt,lv,ru,it,de,da,sv,es,fr,nb,ar,cs,hr,km

List of enabled languages

### Authentication settings

#### AUTO_APPROVE_USER_TOS

**Type:** bool

Mark terms of services as approved for new users.

#### DEFAULT_IDP

**Type:** choice_field

Triggers authentication flow at once.

#### DEACTIVATE_USER_IF_NO_ROLES

**Type:** bool

Deactivate user if all roles are revoked (except staff/support)

#### OIDC_BLOCK_CREATION_OF_UNINVITED_USERS

**Type:** bool

If true, block creation of an account on OIDC login if user email is not provided or provided and is not in the list of one of the active invitations or matching active group invitation email patterns.

#### OIDC_BLOCK_CREATION_OF_UNINVITED_USERS_RESPONSE_MESSAGE

**Type:** text_field

**Default value:** Account creation is blocked for uninvited users.

The message to show when OIDC account creation is blocked for uninvited users. URLs are rendered as clickable links; include the scheme (e.g. https://example.com) so bare URLs are linked. Public: the login-failed page reads it from the configuration for the oidc_uninvited code.

#### OIDC_ALLOWED_USER_EMAIL_PATTERNS

**Type:** list_field

Comma-separated list of regular expressions matched against the user email, e.g. '.*@example\.com'. Only has an effect when OIDC_BLOCK_CREATION_OF_UNINVITED_USERS is enabled. When non-empty, a user whose email matches any of the patterns may sign up without an invitation, and existing users must keep matching in order to log in - except staff and support users, users holding at least one unexpired role, users with a pending invitation and users matching an autoprovisioning rule, which are always allowed. Only interactive logins are gated; background identity synchronization is not. Patterns must match the whole email and are case-insensitive. Note: values are split on commas, so a pattern cannot contain a comma - '{n,m}' quantifiers are not supported, repeat the expression instead.

#### OIDC_BLOCKED_LOGIN_RESPONSE_MESSAGE

**Type:** text_field

**Default value:** Access to this deployment is restricted.

The message to show when an existing account is refused at login because its email no longer matches OIDC_ALLOWED_USER_EMAIL_PATTERNS. Kept separate from the account creation message so a long-standing user is not told their account cannot be created. URLs are rendered as clickable links; include the scheme (e.g. https://example.com) so bare URLs are linked. Public: the login-failed page reads it from the configuration for the oidc_blocked code.

#### OIDC_MATCHMAKING_BY_EMAIL

**Type:** bool

If true, when OIDC login fails to find a user by the primary lookup field, attempt a secondary lookup by email before creating a new user. On successful email match, the user's primary lookup field is updated to the OIDC claim value. An email the user set themselves (a self-service email change) is not matched; a login that finds only such an account is refused, and staff setting the email makes it matchable.

#### OIDC_ACCESS_TOKEN_ENABLED

**Type:** bool

If true, OIDC complete view returns access token instead of Waldur token

#### REMOTE_EDUTEAMS_REFRESH_TOKEN

**Type:** secret_field

Rotating OAuth2 refresh token for remote eduTEAMS API access. Automatically updated by the periodic token rotation task. If empty, falls back to REMOTE_EDUTEAMS_REFRESH_TOKEN from Django settings.

#### API_TOKEN_MAX_LIFETIME_MINUTES

**Type:** int

Maximum API token lifetime, in minutes, that a non-staff user can choose. 0 means no limit, which also allows tokens that never expire. Staff can choose any lifetime. A lifetime chosen before the limit was set is kept until the user changes it.

#### REAUTHENTICATION_GRANT_LIFETIME_SECONDS

**Type:** int

**Default value:** 300

How long, in seconds, a re-authentication grant stays usable. Users confirm their identity again, with their password or a passkey, before changing their email, their API token lifetime, their passkeys or their personal access tokens; the grant this returns is good for one such change within this time.

#### REAUTHENTICATION_REVEAL_REUSE_SECONDS

**Type:** int

**Default value:** 600

How long, in seconds from its first use, a re-authentication grant for revealing a resource API key or an offering user's initial password keeps revealing secrets of the same kind, so that a user who reloads the inference playground or reveals a second key is not asked to confirm their identity again. Each reveal is still logged. 0 makes those grants single-use, like every other. A change applies to grants used from then on; one already in use keeps the window its first use set.

#### PASSWORD_FAILURES_PER_ADDRESS_LIMIT

**Type:** int

**Default value:** 50

How many failed password attempts one client address may make, across all usernames, within PASSWORD_FAILURES_PER_ADDRESS_WINDOW_MINUTES of its first. An address that reaches it gets 429 from password sign-in, re-authentication with a password and the admin login for PASSWORD_FAILURES_PER_ADDRESS_COOLOFF_MINUTES, and is then counted afresh. Successful attempts do not count. IPv6 addresses count per /64. 0 turns the limit off. Accounts are locked separately, after 5 failures, for 10 minutes.

#### PASSWORD_FAILURES_PER_ADDRESS_WINDOW_MINUTES

**Type:** int

**Default value:** 60

The window, in minutes from an address's first failed password, over which PASSWORD_FAILURES_PER_ADDRESS_LIMIT counts that address's failures.

#### PASSWORD_FAILURES_PER_ADDRESS_COOLOFF_MINUTES

**Type:** int

**Default value:** 10

How long, in minutes, an address that reached PASSWORD_FAILURES_PER_ADDRESS_LIMIT is refused password sign-in, re-authentication with a password and the admin login.

### Invitation settings

#### ENABLE_STRICT_CHECK_ACCEPTING_INVITATION

**Type:** bool

If true, the email of the user accepting an invitation must match the invitation's (ignoring case), with no exceptions: staff accepting for a named user cannot bypass it with allow_email_mismatch. If false, users may accept with another address of their own, and staff accepting for a named user with a different address must pass allow_email_mismatch.

#### INVITATION_DISABLE_MULTIPLE_ROLES

**Type:** bool

Do not allow a user to hold multiple roles within the same scope (project or organization). Applies to invitations, permission requests and direct role assignment. When enabled, users can still get roles in different scopes but cannot have multiple roles in the same scope.

#### INVITATION_REMINDER_HOURS_BEFORE_EXPIRATION

**Type:** int

**Default value:** 72

How many hours before a pending invitation expires its reminder email is sent. Each invitation gets at most one reminder, and none once it has expired. No reminder is sent if this is not shorter than the invitation lifetime. Set to 0 to disable reminders.

#### ONLY_ONE_PROJECT_MANAGER

**Type:** bool

If true, a project may have at most one active project manager (PROJECT.MANAGER).

#### INVITATION_ALLOWED_FIELDS

**Type:** multiple_choice_field

**Default value:** ['full_name', 'organization', 'job_title']

Fields that can be provided in invitations for email personalization. These are NOT copied to user profile.

### User profile settings

#### DEFAULT_OFFERING_USER_ATTRIBUTES

**Type:** multiple_choice_field

**Default value:** ['username', 'full_name', 'email']

Default user attributes exposed to service providers (OfferingUser API) when no explicit config exists.

#### DEFAULT_CALL_USER_ATTRIBUTES

**Type:** multiple_choice_field

**Default value:** ['username', 'full_name', 'email']

Default applicant attributes exposed to call reviewers when no explicit CallApplicantVisibilityConfig exists.

#### ENABLED_USER_PROFILE_ATTRIBUTES

**Type:** multiple_choice_field

**Default value:** ['phone_number', 'organization', 'job_title', 'affiliations']

List of enabled user profile attributes. Controls IdP sync and UI display.

#### MANDATORY_USER_ATTRIBUTES

**Type:** multiple_choice_field

List of user profile attributes that are mandatory.

#### ENFORCE_MANDATORY_USER_ATTRIBUTES

**Type:** bool

If True, users with incomplete mandatory attributes will be blocked from most API endpoints until they complete their profile.

### Data privacy settings

#### USER_DATA_ACCESS_LOGGING_ENABLED

**Type:** bool

Enable logging of user profile data access events for GDPR compliance.

#### USER_DATA_ACCESS_LOG_RETENTION_DAYS

**Type:** int

**Default value:** 90

Number of days to retain user data access logs before automatic cleanup. 0 keeps them forever.

#### USER_DATA_ACCESS_LOG_SELF_ACCESS

**Type:** bool

Log when users access their own profile data. Disabled by default to reduce log volume.

### FreeIPA settings

#### FREEIPA_ENABLED

**Type:** bool

Enable integration of identity provisioning in configured FreeIPA.

#### FREEIPA_HOSTNAME

**Type:** str

**Default value:** ipa.example.com

Hostname of FreeIPA server.

#### FREEIPA_USERNAME

**Type:** str

**Default value:** admin

Username of FreeIPA user with administrative privileges.

#### FREEIPA_PASSWORD

**Type:** secret_field

**Default value:** secret

Password of FreeIPA user with administrative privileges

#### FREEIPA_VERIFY_SSL

**Type:** bool

**Default value:** True

Validate TLS certificate of FreeIPA web interface / REST API

#### FREEIPA_USERNAME_PREFIX

**Type:** non_empty_field

**Default value:** waldur_

Prefix to be appended to all usernames created in FreeIPA by Waldur. It marks which accounts are managed by Waldur, so it may not be empty.

#### FREEIPA_GROUPNAME_PREFIX

**Type:** non_empty_field

**Default value:** waldur_

Prefix to be appended to all group names created in FreeIPA by Waldur. It marks which groups are managed by Waldur, so it may not be empty.

#### FREEIPA_BLACKLISTED_USERNAMES

**Type:** list_field

**Default value:** ['root']

List of username that users are not allowed to select

#### FREEIPA_GROUP_SYNCHRONIZATION_ENABLED

**Type:** bool

**Default value:** True

Optionally disable creation of user groups in FreeIPA matching Waldur structure

### SCIM Entitlements (outbound push)

#### SCIM_MEMBERSHIP_SYNC_ENABLED

**Type:** bool

Enable SCIM entitlement synchronization to external identity provider.

#### SCIM_API_URL

**Type:** str

Base URL of the SCIM API service.

#### SCIM_API_KEY

**Type:** secret_field

SCIM API key for X-API-Key header.

#### SCIM_URN_NAMESPACE

**Type:** str

URN namespace for SCIM entitlements.

### SCIM Identity Provider

#### SCIM_INBOUND_ENABLED

**Type:** bool

Enable inbound SCIM 2.0 service provider at /scim/v2/. Allows external identity providers (Okta, Entra ID, Keycloak) to provision users and groups.

#### SCIM_INBOUND_SOURCE_NAME

**Type:** str

**Default value:** scim:default

Source label written to User.attribute_sources for inbound SCIM writes. Used by the multi-source attribute merge to track ownership.

#### SCIM_INBOUND_ALLOWED_ATTRIBUTES

**Type:** multiple_choice_field

**Default value:** ['first_name', 'last_name', 'email', 'organization', 'affiliations']

User attributes settable via inbound SCIM.

#### SCIM_INBOUND_SSH_KEYS_ENABLED

**Type:** bool

Allow inbound SCIM to manage user SSH public keys via the sshPublicKeys attribute of the Waldur User extension. When enabled, SCIM is authoritative: a full-replace (PUT / PATCH replace) that omits a key deletes it, including keys the user added via the UI. Off by default because SSH keys grant access.

#### SCIM_USER_MATCH_WALDUR_ATTRIBUTE

**Type:** choice_field

**Default value:** username

Waldur user attribute that links an inbound SCIM user to an existing account. Must be username or an enabled identifying attribute. With username, new accounts are named after the matched value.

#### SCIM_USER_MATCH_SCIM_ATTRIBUTE

**Type:** str

**Default value:** userName

SCIM attribute holding the value matched against SCIM_USER_MATCH_WALDUR_ATTRIBUTE, e.g. userName, emails, or an extension path such as urn:mace:surf.nl:sram:scim:extension:User.eduPersonUniqueId.

#### SRAM_INTEGRATION_ENABLED

**Type:** bool

Accept SCIM provisioning from SURF Research Access Management (SRAM) at /scim/v2/sram/. Also requires SCIM_INBOUND_ENABLED and a staff service-account token registered as the service's SCIM bearer token in SRAM.

#### SRAM_PLACEHOLDER_ROLE_TEMPLATE

**Type:** str

Name of the organization role whose permissions SRAM placeholder roles copy. Empty gives placeholders no permissions. Placeholders are refreshed on the next push or by 'waldur sram_resync'.

#### SCIM_PULL_API_URL

**Type:** str

Base URL for outbound SCIM pull (fetching user attributes from an external IdP).

#### SCIM_PULL_API_KEY

**Type:** secret_field

Bearer token for outbound SCIM pull.

#### SCIM_PULL_SOURCE_NAME

**Type:** str

**Default value:** scim:pull

Source label written to User.attribute_sources for attributes pulled from a remote SCIM directory.

### API token authentication

#### OIDC_AUTH_URL

**Type:** str

OIDC authorization endpoint URL. Reserved for future OAuth 2.0 authorization code flow integration.

#### OIDC_INTROSPECTION_URL

**Type:** str

RFC 7662 Token Introspection endpoint URL. Used to validate API bearer tokens. When a client sends Authorization: Bearer <token>, Waldur calls this endpoint to verify the token is active.

#### OIDC_CLIENT_ID

**Type:** str

Client ID for HTTP Basic authentication when calling the token introspection endpoint. Required together with OIDC_CLIENT_SECRET and OIDC_INTROSPECTION_URL.

#### OIDC_CLIENT_SECRET

**Type:** secret_field

Client secret for HTTP Basic authentication when calling the token introspection endpoint. Required together with OIDC_CLIENT_ID and OIDC_INTROSPECTION_URL.

#### OIDC_USER_FIELD

**Type:** str

**Default value:** username

Field name from the introspection response JSON used to identify the Waldur user. Common values: 'username', 'email', 'sub', 'client_id'. The value is matched against User.username.

#### OIDC_CACHE_TIMEOUT

**Type:** int

**Default value:** 300

Seconds to cache successful token introspection results. Reduces load on the introspection endpoint. Set to 0 to disable caching. Default: 300 (5 minutes).

#### OIDC_REGISTRATION_METHOD

**Type:** str

**Default value:** oidc

Value stored in User.registration_method for accounts created or adopted via Bearer token introspection (OIDCAuthentication). Set to the social IdP provider slug (e.g. 'eduteams') when introspection and OAuth share the same identity provider so IdentityProvider.protected_fields apply.

#### OIDC_DEFAULT_LOGOUT_URL

**Type:** url_field

Default logout URL used as fallback when IdentityProvider does not have a logout_url set. This allows configuring a global logout endpoint for OIDC providers that don't expose end_session_endpoint in their discovery document.

#### WALDUR_AUTH_SOCIAL_ROLE_CLAIM

**Type:** str

OAuth/OIDC token claim name containing user roles for automatic staff/support assignment. If the claim contains 'staff', user gets is_staff=True. If it contains 'support', user gets is_support=True. Leave empty to disable role synchronization from identity provider.

### Operator report

#### OPERATOR_REPORT_EMAILS

**Type:** str

Comma-separated list of email addresses that receive the weekly operator report, a summary of the previous 7 days. The purchase orders section attaches the purchase order PDFs of offerings with include_purchase_orders_in_operator_report. Leave empty to send none. The structure.operator_report notification must also be enabled.

#### OPERATOR_REPORT_DAY_OF_WEEK

**Type:** choice_field

**Default value:** monday

Day the operator report is sent, at 10:00 UTC.

#### OPERATOR_REPORT_MAX_EMAIL_SIZE_MB

**Type:** int

**Default value:** 10

Largest operator report email, in megabytes, counting the encoded attachments. Attachments that do not fit go into further numbered emails; a file larger than about 70% of this is listed, not attached.

### Onboarding settings

#### ONBOARDING_VALIDATION_METHODS

**Type:** multiple_choice_field

List of automatic validation methods available for this portal.

#### ONBOARDING_VERIFICATION_EXPIRY_HOURS

**Type:** int

**Default value:** 48

Number of hours after which onboarding verifications expire.

#### ONBOARDING_NOTIFICATION_EMAILS

**Type:** str

Comma-separated list of email addresses that are told when a user submits an onboarding justification for manual review, and when an organization is created after passing automatic validation without review. The emails link to the relevant page and carry no details of the applicant or the organization. Leave empty to send none. The onboarding.justification_submitted and onboarding.customer_created_automatically notifications must also be enabled, as new notifications are disabled by default.

#### ONBOARDING_ARIREGISTER_BASE_URL

**Type:** url_field

**Default value:** <https://demo-ariregxmlv6.rik.ee/>

Base URL for Estonian Äriregister API endpoint.

#### ONBOARDING_ARIREGISTER_USERNAME

**Type:** str

Username for Estonian Äriregister API authentication.

#### ONBOARDING_ARIREGISTER_PASSWORD

**Type:** secret_field

Password for Estonian Äriregister API authentication.

#### ONBOARDING_ARIREGISTER_TIMEOUT

**Type:** int

**Default value:** 30

Timeout in seconds for Estonian Äriregister API requests.

#### ONBOARDING_WICO_API_URL

**Type:** url_field

**Default value:** <https://api.wirtschaftscompass.at/>

WirtschaftsCompass API server URL

#### ONBOARDING_WICO_TOKEN

**Type:** secret_field

WirtschaftsCompass API token

#### ONBOARDING_BOLAGSVERKET_API_URL

**Type:** url_field

**Default value:** <https://gw-accept2.api.bolagsverket.se/>

Sweden Business Register API server URL

#### ONBOARDING_BOLAGSVERKET_TOKEN_API_URL

**Type:** url_field

**Default value:** <https://portal-accept2.api.bolagsverket.se/>

Bolagsverket OAuth2 token server base URL

#### ONBOARDING_BOLAGSVERKET_CLIENT_ID

**Type:** str

Sweden Business Register API client identifier

#### ONBOARDING_BOLAGSVERKET_CLIENT_SECRET

**Type:** secret_field

Sweden Business Register API client secret

#### ONBOARDING_BREG_API_URL

**Type:** url_field

**Default value:** <https://data.brreg.no/>

Norway Business Register API server URL

#### ONBOARDING_DNB_API_URL

**Type:** url_field

**Default value:** <https://sandbox-api.bisnode.com/credit-data-companies/v2>

Dun & Bradstreet (Bisnode) Credit Data API base URL

#### ONBOARDING_DNB_RTS_API_URL

**Type:** url_field

**Default value:** <https://sandbox-api.bisnode.com/nordic-rts/v1>

Dun & Bradstreet (Bisnode) Nordic Right to Sign API base URL

#### ONBOARDING_DNB_TOKEN_URL

**Type:** url_field

**Default value:** <https://login.bisnode.com/as/token.oauth2>

Dun & Bradstreet OAuth2 token endpoint URL

#### ONBOARDING_DNB_CLIENT_ID

**Type:** str

Dun & Bradstreet API client identifier

#### ONBOARDING_DNB_CLIENT_SECRET

**Type:** secret_field

Dun & Bradstreet API client secret

### AI assistant general

#### AI_ASSISTANT_ENABLED

**Type:** bool

Enable AI Assistant feature and calls to the inference service.

#### AI_ASSISTANT_ENABLED_ROLES

**Type:** choice_field

**Default value:** disabled

Controls which user roles can access the AI Assistant. 'disabled': No role-based access. 'staff': Staff users only. 'staff_and_support': Staff and support users. 'all': All authenticated users. 'anonymous': All users including anonymous (enables the public anonymous chat endpoint).

#### AI_ASSISTANT_NAME

**Type:** str

**Default value:** Waldur Assistant

Display name for the AI Assistant persona (e.g. 'Mari', 'Waldur Assistant').

#### AI_ASSISTANT_SYSTEM_PROMPT_CUSTOM_INSTRUCTIONS

**Type:** text_field

Additional instructions injected into the AI Assistant system prompt. Use this for organization-specific context, terminology, FAQ content, or behavioral guidelines. Supports {assistant_name} and {organization} placeholders. Overridden by the active SystemPrompt record when set.

#### DOCS_SEARCH_ENABLED

**Type:** bool

**Default value:** True

Let users search the bundled Waldur documentation: the AI assistant's and MCP's search_docs tool, and the /api/docs-search/ endpoint. Turn it off to keep the Waldur documentation out of answers, for example when this portal provides its own documentation to end users.

### AI assistant model

#### AI_ASSISTANT_BACKEND_TYPE

**Type:** str

**Default value:** vllm

Type of AI Assistant backend. For example: vllm, openai, ollama.

#### AI_ASSISTANT_API_URL

**Type:** url_field

Base URL for AI Assistant service API.

#### AI_ASSISTANT_API_TOKEN

**Type:** secret_field

API key for authenticating with the AI Assistant service.

#### AI_ASSISTANT_MODEL

**Type:** str

Name of the AI Assistant model to use for inference.

#### AI_ASSISTANT_COMPLETION_KWARGS

**Type:** dict_field

Override keyword arguments merged on top of provider defaults for AI Assistant chat completion. Supported keys: temperature, top_p, top_k, max_tokens, max_completion_tokens, presence_penalty, frequency_penalty, repetition_penalty, stop, seed, reasoning_effort, extra_body. Leave empty to use provider defaults.

#### AI_ASSISTANT_STREAM_TIMEOUT_SECONDS

**Type:** int

**Default value:** 120

Seconds a streaming request may go without receiving anything from the LLM or sending anything to the client before it times out.

#### AI_ASSISTANT_SHOW_REASONING

**Type:** bool

Stream and store a thinking model's reasoning for logged-in users, and show what the model says before a tool call as narration. Anonymous users get neither.

### AI assistant limits

#### AI_ASSISTANT_TOKEN_LIMIT_DAILY

**Type:** int

**Default value:** -1

Per-actor daily token cap (authenticated OR anonymous). -1 means unlimited.

#### AI_ASSISTANT_TOKEN_LIMIT_WEEKLY

**Type:** int

**Default value:** -1

Per-actor (authenticated OR anonymous) weekly token cap. -1 means unlimited.

#### AI_ASSISTANT_TOKEN_LIMIT_MONTHLY

**Type:** int

**Default value:** -1

Per-actor (authenticated OR anonymous) monthly token cap. -1 means unlimited.

#### AI_ASSISTANT_GLOBAL_DAILY_TOKEN_BUDGET

**Type:** int

**Default value:** 5000000

Site-wide daily token cap across all assistant traffic (auth + anonymous). -1 means unlimited.

#### AI_ASSISTANT_GLOBAL_REQUESTS_PER_MINUTE

**Type:** int

**Default value:** 60

Site-wide burst cap across all assistant traffic.

### AI assistant conversations

#### AI_ASSISTANT_HISTORY_LIMIT

**Type:** int

**Default value:** 50

Maximum number of past messages included in the AI Assistant context window.

#### AI_ASSISTANT_SESSION_RETENTION_DAYS

**Type:** int

**Default value:** 90

Number of days to retain AI Assistant sessions before automatic deletion. Set to -1 to disable automatic cleanup.

#### AI_ASSISTANT_INJECTION_ALLOWLIST

**Type:** str

Comma-separated allowlist phrases that bypass injection detection.

### AI assistant public chat

#### ANONYMOUS_CHAT_USER_SLUG_SALT

**Type:** secret_field

Scrypt salt for per-IP user_slug derivation. Empty disables slug computation (interactions are written without it).

#### ANONYMOUS_CHAT_FEEDBACK_TOKEN_SECRET

**Type:** secret_field

HMAC-SHA256 secret for /feedback/ anti-replay tokens. Loss of secrecy invalidates all in-flight feedback submissions.

#### ANONYMOUS_CHAT_CATALOG_MAX_ENTRIES

**Type:** int

**Default value:** 50

Hard cap on the number of offerings injected into the anonymous assistant's system prompt catalog summary. Past this, drop the tail.

#### ANONYMOUS_CHAT_REVIEW_ENABLED

**Type:** bool

**Default value:** True

Master toggle for the nightly LLM-as-judge review of completed anonymous sessions. On by default — cost is bounded by ANONYMOUS_CHAT_REVIEW_DAILY_TOKEN_BUDGET.

#### ANONYMOUS_CHAT_REVIEW_DAILY_TOKEN_BUDGET

**Type:** int

**Default value:** 2000000

Independent budget for the LLM judge so review can't starve user-facing traffic. Reuses AI_ASSISTANT_API_URL/TOKEN/MODEL.

#### ANONYMOUS_CHAT_ARTIFACT_RETENTION_DAYS

**Type:** int

**Default value:** 30

Days of inactivity after which pseudonymous bookkeeping rows (SessionBinding, AnonymousChatBudget) are purged. Active blocks are always retained until they expire. Set to -1 to disable.

### Software catalog general

#### SOFTWARE_CATALOG_UPDATE_EXISTING_PACKAGES

**Type:** bool

**Default value:** True

Update existing packages during catalog refresh

#### SOFTWARE_CATALOG_CLEANUP_ENABLED

**Type:** bool

**Default value:** True

Enable automatic cleanup of old catalog data

#### SOFTWARE_CATALOG_RETENTION_DAYS

**Type:** int

**Default value:** 90

Number of days to retain old catalog versions

#### SOFTWARE_CATALOG_PUSH_MAX_ENTRIES

**Type:** int

**Default value:** 100000

Maximum number of entries in one software catalog push: packages, versions and targets of a pushed catalog, or items of an availability update

#### SOFTWARE_CATALOG_PUSH_MAX_CATALOGS

**Type:** int

**Default value:** 20

Maximum number of pushed software catalogs an organization may own. A push that would create one more is refused; pushes into existing catalogs and staff pushes are not limited. 0 means no limit.

### Software catalog EESSI

#### SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED

**Type:** bool

Enable automated daily updates for EESSI software catalog

#### SOFTWARE_CATALOG_EESSI_VERSION

**Type:** str

EESSI catalog version to load (auto-detect if empty)

#### SOFTWARE_CATALOG_EESSI_API_URL

**Type:** str

**Default value:** <https://www.eessi.io/api_data/data/>

Base URL for EESSI API data

#### SOFTWARE_CATALOG_EESSI_INCLUDE_EXTENSIONS

**Type:** bool

**Default value:** True

Include extension packages (Python, R packages, etc.) from EESSI

### Software catalog Spack

#### SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED

**Type:** bool

Enable automated daily updates for Spack software catalog

#### SOFTWARE_CATALOG_SPACK_VERSION

**Type:** str

Spack catalog version to load (auto-detect if empty)

#### SOFTWARE_CATALOG_SPACK_DATA_URL

**Type:** str

**Default value:** <https://raw.githubusercontent.com/spack/packages.spack.io/refs/heads/gh-pages/data/repology.json>

URL for Spack repology.json data

### System Logging

#### SYSTEM_LOG_ENABLED

**Type:** bool

Enable storing system logs (API, Worker, Beat) in the database for staff viewing.

#### SYSTEM_LOG_MAX_ROWS_PER_SOURCE

**Type:** int

**Default value:** 5000

Maximum number of log rows to keep per source (api, worker, beat). Oldest rows are deleted when exceeded.

#### OPENSTACK_LOG_CALLS_ENABLED

**Type:** bool

Emit one log line per OpenStack HTTP call on logger `waldur_openstack.calls` (method, host+path, status, elapsed ms, originating backend action). Useful for diagnosing slow tenant operations; off by default because chatty under steady-state load.

#### OPENSTACK_LOG_CALLS_THRESHOLD_MS

**Type:** int

When OPENSTACK_LOG_CALLS_ENABLED is on, only emit lines for calls slower than this many milliseconds. 0 logs every call. Errors are always logged regardless of this threshold.

### Table Growth Monitoring

#### TABLE_GROWTH_MONITORING_ENABLED

**Type:** bool

**Default value:** True

Enable table growth monitoring to detect potential data leaks from bugs.

#### TABLE_GROWTH_WEEKLY_THRESHOLD_PERCENT

**Type:** int

**Default value:** 50

Alert if a table grows by more than this percentage in a week.

#### TABLE_GROWTH_MONTHLY_THRESHOLD_PERCENT

**Type:** int

**Default value:** 200

Alert if a table grows by more than this percentage in a month.

#### TABLE_GROWTH_RETENTION_DAYS

**Type:** int

**Default value:** 90

Number of days to retain table size history data.

#### TABLE_GROWTH_MIN_SIZE_BYTES

**Type:** int

**Default value:** 1048576

Minimum table size in bytes (default 1MB) to monitor. Smaller tables are ignored.

### User Revision History

#### USER_REVISION_RETENTION_DAYS

**Type:** int

**Default value:** 730

Delete user profile revision history older than this many days. Set to 0 to keep it forever.

#### USER_REVISION_KEEP_MINIMUM

**Type:** int

**Default value:** 20

Always keep at least this many most recent revisions per user, however old they are. Must be above 0, otherwise pruning can erase a user's history entirely.

### User Actions

#### USER_ACTIONS_ENABLED

**Type:** bool

Enable user actions notification system.

#### USER_ACTIONS_PENDING_ORDER_HOURS

**Type:** int

**Default value:** 24

Hours before pending order becomes a user action item (1-168).

#### USER_ACTIONS_HIGH_URGENCY_NOTIFICATION

**Type:** bool

**Default value:** True

Send digest notification if user has high urgency actions.

#### USER_ACTIONS_NOTIFICATION_THRESHOLD

**Type:** int

**Default value:** 5

Send digest notification if user has more than N actions.

#### USER_ACTIONS_EXECUTION_RETENTION_DAYS

**Type:** int

**Default value:** 90

Number of days to keep action execution history.

#### USER_ACTIONS_DEFAULT_EXPIRATION_REMINDERS

**Type:** list_field

**Default value:** [30, 14, 7, 1]

Default reminder schedule (days before expiration) for expiring resources. Can be overridden per offering via plugin_options.resource_expiration_reminders.

### Arrow Integration

#### ARROW_AUTO_RECONCILIATION

**Type:** bool

Auto-apply compensations when Arrow validates billing

#### ARROW_SYNC_INTERVAL_HOURS

**Type:** int

**Default value:** 6

Billing sync interval in hours

#### ARROW_CONSUMPTION_SYNC_ENABLED

**Type:** bool

Enable real-time consumption sync from Arrow API

#### ARROW_CONSUMPTION_SYNC_INTERVAL_HOURS

**Type:** int

**Default value:** 1

Consumption sync interval in hours (default: hourly)

#### ARROW_BILLING_CHECK_INTERVAL_HOURS

**Type:** int

**Default value:** 6

Billing export check interval in hours for reconciliation

### SLURM Policy

#### SLURM_POLICY_EVALUATION_LOG_RETENTION_DAYS

**Type:** int

**Default value:** 90

Number of days to retain SLURM policy evaluation log entries before automatic cleanup.

#### SLURM_POLICY_COMMAND_HISTORY_RETENTION_DAYS

**Type:** int

**Default value:** 90

Number of days to retain the SLURM commands sent for a resource by a periodic usage policy before automatic cleanup.

#### SLURM_POLICY_COMMAND_HISTORY_MAX_PER_RESOURCE

**Type:** int

**Default value:** 500

Most SLURM command history entries kept for each resource of a periodic usage policy, however recent; the cleanup deletes the older ones.

### HPC workspace

#### FIRECREST_ALLOWED_API_URLS

**Type:** str

FirecREST API URLs that SLURM offerings may connect to, one per line or comma-separated. Waldur forwards a user's identity provider token only to these URLs; an offering pointing elsewhere runs no jobs through Waldur. Append |audience (and optionally |client-scope) to an entry to send a token exchanged for that audience instead of the sign-in token, e.g. https://firecrest.example.org|firecrest.

#### SLURM_MONITOR_ALLOWED_API_URLS

**Type:** str

slurm-monitor API URLs (ending in /api/v2) that SLURM offerings may read job performance from, one per line or comma-separated; an offering with one of these but no FirecREST gets a read-only HPC workspace from it. Waldur forwards a user's identity provider token only to these URLs. Append |audience (and optionally |client-scope) to an entry to send a token exchanged for that audience instead of the sign-in token.

#### OIDC_TOKEN_MAX_IDLE_DAYS

**Type:** int

**Default value:** 30

Days without a sign-in after which Waldur deletes and revokes a user's stored identity provider refresh token. The user signs in again to use HPC services.

### Usage Polling

#### USAGE_POLL_RECORD_RETENTION_MONTHS

**Type:** int

**Default value:** 3

Number of months to retain usage poll records before automatic cleanup.

### Custom Metrics

#### METRICS_LATE_DATA_DAYS

**Type:** int

**Default value:** 7

How many days back a reported metric point may be timestamped.

#### METRICS_MAX_SERIES_PER_RESOURCE_METRIC

**Type:** int

**Default value:** 500

Most attribute combinations one resource may report for one metric.

#### METRICS_MAX_POINTS_PER_REQUEST

**Type:** int

**Default value:** 10000

Most metric points accepted in a single report request.

#### METRICS_MAX_OTLP_BODY_BYTES

**Type:** int

**Default value:** 20971520

Largest OTLP metrics body accepted, after decompression, in bytes.

#### METRICS_DEFAULT_RETENTION_POLICY

**Type:** str

**Default value:** standard

Name of the retention policy used by metric definitions that set none.

#### METRICS_ARCHIVE_GRACE_DAYS

**Type:** int

**Default value:** 30

Days an archived offering metric keeps its data before it is purged.

### Identity Bridge

#### FEDERATED_IDENTITY_SYNC_ENABLED

**Type:** bool

Enable the Identity Bridge API for push-based ISD user attribute synchronization.

#### FEDERATED_IDENTITY_SYNC_ALLOWED_ATTRIBUTES

**Type:** multiple_choice_field

**Default value:** ['first_name', 'last_name', 'email', 'organization', 'affiliations']

User attributes settable via Identity Bridge.

#### FEDERATED_IDENTITY_AUTHORITATIVE_ISD

**Type:** str

ISD source identifier that is authoritative for FEDERATED_IDENTITY_LOCKED_FIELDS (e.g. 'isd:efp'). When set and present in a user's active ISDs, other identity sources (eduTEAMS, OIDC logins, ...) cannot overwrite the locked fields on sync. Empty disables the protection.

#### FEDERATED_IDENTITY_LOCKED_FIELDS

**Type:** multiple_choice_field

User attributes that only FEDERATED_IDENTITY_AUTHORITATIVE_ISD may set. Other identity sources cannot overwrite these once the authoritative ISD has asserted the user (e.g. first_name, last_name). Empty disables the protection.

#### FEDERATED_IDENTITY_DEACTIVATION_POLICY

**Type:** choice_field

**Default value:** any_isd_removed

When to deactivate a federated user.

### Project Digest

#### ENABLE_PROJECT_DIGEST

**Type:** bool

Enable project digest email notifications for organizations.

### SSH keys

#### SSH_KEY_ALLOWED_TYPES

**Type:** multiple_choice_field

**Default value:** ['ssh-ed25519', 'ecdsa-sha2-nistp256', 'ecdsa-sha2-nistp384', 'ecdsa-sha2-nistp521', 'ssh-rsa', 'sk-ssh-ed25519@openssh.com', 'sk-ecdsa-sha2-nistp256@openssh.com']

List of allowed SSH key types. Empty list means all types are allowed.

#### SSH_KEY_MIN_RSA_KEY_SIZE

**Type:** int

**Default value:** 2048

Minimum allowed RSA key size in bits. Set to 0 to disable the check.

#### ENABLE_ISSUES_FOR_USER_SSH_KEY_CHANGES

**Type:** bool

If true, a support ticket is created when a user adds or removes an SSH public key.

### Reporting

#### ENABLED_REPORTING_SCREENS

**Type:** multiple_choice_field

**Default value:** ['resource-usage', 'user-usage', 'quotas', 'usage-monitoring', 'usage-trends', 'organization-summary', 'project-detail', 'resources-geography', 'project-classification', 'usage-by-customer', 'usage-by-org-type', 'usage-by-creator', 'projects-by-affiliated-organization', 'call-reports', 'capacity', 'provider-overview', 'provider-revenue', 'provider-orders', 'provider-resources', 'provider-customers', 'provider-offerings', 'openstack-instances', 'offering-usage', 'user-analytics', 'user-demographics', 'user-organizations', 'user-affiliations', 'user-roles', 'growth', 'revenue', 'pricelist', 'orders', 'offering-costs', 'maintenance-overview', 'provisioning-stats']

Select which reporting screens should be visible to users. Uncheck to disable specific reports.

### POSIX ID pools

#### POSIX_ID_POOL_UTILIZATION_THRESHOLD

**Type:** int

**Default value:** 90

Utilization percentage of a POSIX ID pool namespace that triggers a warning event.

### Affiliates

#### AFFILIATES_ENABLED

**Type:** bool

Enable the affiliate program: staff-configured affiliate links, fee accrual from finalized invoices, and the customer-affiliates API.

### VAT

#### VAT_TAXATION_ENABLED

**Type:** bool

Calculate invoice VAT from EU VAT rules and rates instead of the organization's default tax percent.

#### VAT_OSS_ENABLED

**Type:** bool

Charge EU private persons the VAT rate of their own country (One-Stop Shop). When disabled, the operator's country rate is used, which is only allowed while the operator's cross-border sales to EU private persons stay under EUR 10,000 a year.

### Matrix chat

#### MATRIX_ENABLED

**Type:** bool

Enable Matrix chat integration.

#### MATRIX_CHAT_NOTIFICATIONS_ENABLED

**Type:** bool

Notify members of chat activity: in-app toasts, desktop notifications and the chat mail. The mail also needs its notification type (matrix_chat.chat_digest) enabled. Nothing is recorded for the mail while this is off.

#### MATRIX_AUTO_CREATE_PROJECT_ROOMS

**Type:** bool

Automatically create a Matrix room for every newly created project. Off by default; existing projects are backfilled with the provision_matrix_rooms management command.

#### MATRIX_HOMESERVER_URL

**Type:** url_field

Matrix homeserver base URL, e.g. https://matrix.example.com

#### MATRIX_HOMESERVER_PUBLIC_URL

**Type:** url_field

Matrix homeserver URL used by browser clients. Falls back to MATRIX_HOMESERVER_URL when blank. Set this when the homeserver is reachable from servers and browsers at different addresses (e.g. a Docker-internal name vs. a public Caddy-proxied URL).

#### MATRIX_HOMESERVER_DOMAIN

**Type:** str

Matrix homeserver domain name, e.g. matrix.example.com

#### MATRIX_APPSERVICE_AS_TOKEN

**Type:** secret_field

Application service token for authenticating to the homeserver.

#### MATRIX_APPSERVICE_HS_TOKEN

**Type:** secret_field

Homeserver token for authenticating webhook requests.

#### MATRIX_APPSERVICE_SENDER_LOCALPART

**Type:** str

**Default value:** waldur-bot

Localpart for the appservice bot user.

#### MATRIX_TOKENS_MANAGED_BY

**Type:** str

Set to 'deployment' by the init_matrix_settings management command to record that the appservice tokens come from the deployment's own secret and are re-seeded on every sync. While it is set, the Setup wizard refuses to rotate them, because the rotation would be reverted at the next deploy while the homeserver kept the old registration. Blank means the deployment was configured by hand and the wizard owns the tokens. Clear it when the deployment stops seeding Matrix, so the wizard can rotate them again.

#### MATRIX_HISTORY_EXPORT_ENABLED

**Type:** bool

Enable periodic history export of Matrix rooms.

#### MATRIX_EXPORT_MEDIA

**Type:** bool

Include media files when exporting Matrix room history.

#### MATRIX_HISTORY_EXPORT_RETENTION_DAYS

**Type:** int

**Default value:** 90

Days to keep Matrix room history exports, files included, before they are deleted. Each room's newest completed export is kept regardless of age. Set to 0 or less to keep them forever.

#### MATRIX_TICKET_CONTEXT_MESSAGES

**Type:** <class 'int'>

**Default value:** 20

How many messages the !ticket bot command reads as its context: the latest of its thread, or the replied-to message and those before it.

#### MATRIX_TICKET_DRAFT_TTL_MINUTES

**Type:** <class 'int'>

**Default value:** 15

Minutes a support ticket draft made by the !ticket bot command can be sent before it expires; its content is then erased.

#### MATRIX_CHAT_MAIL_MORNING_HOUR

**Type:** <class 'int'>

**Default value:** 8

Hour of the day, 0 to 23 in UTC, of the daily chat mail check for members at email level All: unread messages alone are mailed then.

#### MATRIX_USER_REGISTRATION_SECRET

**Type:** secret_field

Registration token the homeserver requires for sign-up (its registration_token). With zero-touch setup it is also the homeserver's registration_shared_secret, which can create homeserver admins. Protect it like the appservice tokens.

#### MATRIX_USER_ID_FORMAT

**Type:** str

**Default value:** username

Format for generating Matrix user IDs: username, uuid, or email_local. Applies only to users provisioned afterwards; existing users keep their Matrix ID.

#### MATRIX_EXTERNAL_LOGIN_METHOD

**Type:** choice_field

**Default value:** none

How users sign in to an external Matrix client such as Element: 'none' (Waldur offers no external sign-in), 'password' (for testing and sites without an identity provider: users generate a password in Waldur; needs the Waldur bot to be a homeserver admin), or 'oidc' (single sign-on configured on the homeserver; use this in production). Switching away from 'password' revokes no generated password and signs out no external client; to refuse password logins, set login_with_password = false on the homeserver.

#### MATRIX_SSO_REGISTRATION_METHOD

**Type:** str

With MATRIX_EXTERNAL_LOGIN_METHOD 'oidc': the registration method of the Waldur users who sign in to Waldur through the identity provider the homeserver's single sign-on uses, i.e. that identity provider's name in Waldur, such as 'keycloak'. Waldur gives a Matrix account only to those users, because the homeserver signs in any subject of that provider to the account its claim names. While blank, no user is given a Matrix account.

#### MATRIX_LIVEKIT_KEY

**Type:** str

LiveKit API key for the call SFU.

#### MATRIX_LIVEKIT_SECRET

**Type:** secret_field

LiveKit API secret used to mint admin and call tokens.

#### MATRIX_LIVEKIT_URL

**Type:** url_field

Internal LiveKit base URL. Falls back to http://livekit:7880 when blank.

#### MATRIX_LIVEKIT_PUBLIC_URL

**Type:** str

Public LiveKit signaling URL that browsers connect to for calls, e.g. wss://matrix.example.org. Waldur issues call tokens only when this and the LiveKit key and secret are set.

### Personal Access Tokens

#### PAT_ENABLED

**Type:** bool

Give personal access tokens to every user. While off, only users with the per-user personal access tokens flag can create and use them.

#### PAT_MAX_LIFETIME_DAYS

**Type:** int

**Default value:** 365

Maximum PAT lifetime in days.

#### PAT_MAX_TOKENS_PER_USER

**Type:** int

**Default value:** 20

Maximum number of active PATs per user.

#### PAT_MAX_ACL_ENTRIES

**Type:** int

**Default value:** 20

Maximum number of network ACL entries per personal access token.

#### PAT_MAX_AUDIT_EVENTS_PER_HOUR

**Type:** int

**Default value:** 50

Maximum audit events a single personal access token may generate per hour, counted separately for source-address changes and for rejections. Bounds the event table against a caller who holds one valid token and rotates source addresses.

### MCP server

#### MCP_ENABLED

**Type:** bool

Serve the remote MCP endpoint (/mcp) from the `waldur mcp_server` process, so AI agent clients can act as the signed-in user.

#### MCP_RESOURCE_URLS

**Type:** str

Public URL(s) of the MCP endpoint, space-separated (e.g. https://api.example.com/mcp). OAuth tokens are issued only for these resources, and for the first one when a client names none; while empty, no OAuth token is issued.

### Site Agent Logs

#### SITE_AGENT_LOG_MAX_ROWS_PER_IDENTITY

**Type:** int

**Default value:** 10000

Maximum number of log rows to keep per agent identity. Oldest rows are deleted when exceeded.

### Feedback

#### FEEDBACK_SCREENSHOT_RETENTION_DAYS

**Type:** int

**Default value:** 180

Days to keep the screenshot of a closed feedback report. Set to 0 to keep them.

### Event consumers

#### EVENT_CONSUMER_EPHEMERAL_IDLE_HOURS

**Type:** int

**Default value:** 24

Hours an ephemeral event consumer (one registered by a browser tab) may go without a reader before it and its RabbitMQ queue are deleted. Checked hourly, so deletion can come up to an hour later. Integrations register non-ephemeral consumers and are never deleted this way.
